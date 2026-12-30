#!/usr/bin/env python3
"""
TaskMapper Fast ZIP / Report Downloader (1x-32x HTTP Range Edition)
-------------------------------------------------------------------
Modeled directly on the TaskMapper API contract:
  Base API : https://api.taskmapper.com/core/v0/resource (override via --api-base)
  Claims   : GET /claims/
  Group    : GET /groups/{group_uid}/
  Reports  : GET /groups/{group_uid}/reports/?page=1&page_size=50&datas=false
  Project  : GET /projects/{project_uid}/reports/?page=1&page_size=100&datas=false
  Download : GET /projects/{project_uid}/reports/{report_uid}/download/ -> {"url": "<presigned_url>"}

Accepts a TaskMapper Group/Project URL (e.g. app-1.dev-taskmapper.com/groups/<gid>/projects/<pid>),
a Group/Project ID, or a direct presigned S3 .zip URL, and downloads at 1x-32x parallel connections.

Examples:
    # From a TaskMapper Project URL (API key stored in env var)
    $env:TASKMAPPER_API_KEY = "your-api-key"
    python taskmapper_zip_downloader.py "https://app-1.dev-taskmapper.com/groups/vcy9QMxv3X/projects/x6CmMsLj3D/images" -c 32 -o "D:\\Downloads"

    # Directly from a presigned S3 .zip URL at 32x
    python taskmapper_zip_downloader.py "https://tm-prod-pilot-california.s3.dualstack.us-west-1.amazonaws.com/..." -c 32 -o "D:\\Downloads\\M17.zip"
"""

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import requests as _requests
    from requests.adapters import HTTPAdapter as _HTTPAdapter
except ImportError:
    _requests = None
    _HTTPAdapter = None

DEFAULT_API_BASE = "https://api.taskmapper.com/core/v0/resource"
CHUNK_BYTES = 4 * 1024 * 1024
MIN_MULTIPART_BYTES = 8 * 1024 * 1024
MAX_RETRIES = 4
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60


def parse_target(url_or_id: str) -> tuple[str, str | None, str | None]:
    """Returns (mode, group_id, project_id) where mode is 'direct', 'project', or 'group'."""
    t = url_or_id.strip()
    if re.search(r"\.zip(\?|$)", t, re.I) or "amazonaws.com" in t or "X-Amz-Signature" in t:
        return ("direct", None, None)
    gm = re.search(r"/groups?/([A-Za-z0-9_-]+)", t)
    pm = re.search(r"/projects?/([A-Za-z0-9_-]+)", t)
    if pm:
        return ("project", gm.group(1) if gm else None, pm.group(1))
    if gm:
        return ("group", gm.group(1), None)
    if re.fullmatch(r"[A-Za-z0-9_-]{6,32}", t):
        return ("group", t, None)
    raise ValueError(f"Could not parse TaskMapper URL or ID from: {t}")


def sanitize(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip().rstrip(".") or "download"


class FastDownloader:
    def __init__(self, api_base: str, api_key: str = "", org_uid: str = "", max_pool: int = 32):
        self.api_base = api_base.rstrip("/")
        self.raw_key = api_key.strip()
        self.org_uid = org_uid.strip()
        self.auth_header = ""
        self._max_pool = max(16, max_pool)
        self._local = threading.local()
        self._sessions = []
        self._lock = threading.Lock()

    def _session(self):
        if _requests is None:
            return None
        s = getattr(self._local, "session", None)
        if s is None:
            s = _requests.Session()
            if _HTTPAdapter is not None:
                ad = _HTTPAdapter(pool_connections=self._max_pool, pool_maxsize=self._max_pool, max_retries=0)
                s.mount("https://", ad)
                s.mount("http://", ad)
            self._local.session = s
            with self._lock:
                self._sessions.append(s)
        return s

    def close(self) -> None:
        with self._lock:
            for s in self._sessions:
                try:
                    s.close()
                except Exception:
                    pass
            self._sessions.clear()

    def _build_url(self, path: str, params: dict | None = None, include_org: bool = True) -> str:
        url = f"{self.api_base}/{path.strip('/')}/"
        q = dict(params or {})
        if include_org and self.org_uid and "organization" not in q:
            q["organization"] = self.org_uid
        return url + ("?" + urllib.parse.urlencode(q) if q else "")

    def _http_json(self, url: str, headers: dict | None = None, timeout: int = 30):
        h = {"Accept": "application/json", "User-Agent": "HelioMap-TMDownloader/1.0"}
        if self.auth_header:
            h["Authorization"] = self.auth_header
        if headers:
            h.update(headers)
        sess = self._session()
        if sess is not None:
            r = sess.get(url, headers=h, timeout=(CONNECT_TIMEOUT, timeout))
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} on {url}: {r.text[:250]}")
            return r.json() if r.content else {}
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}

    def authenticate(self) -> None:
        if not self.raw_key:
            raise ValueError("API key required for TaskMapper page URLs. Set TASKMAPPER_API_KEY or pass --api-key.")
        candidates = [self.raw_key] if " " in self.raw_key else [
            self.raw_key, f"Token {self.raw_key}", f"Api-Key {self.raw_key}", f"jwt {self.raw_key}", f"Bearer {self.raw_key}"
        ]
        last_err = None
        for probe in ("claims", "organizations"):
            url = self._build_url(probe, {"page": 1, "page_size": 1} if probe == "organizations" else None, include_org=False)
            for cand in candidates:
                try:
                    res = self._http_json(url, headers={"Authorization": cand})
                    self.auth_header = cand
                    who = res.get("email") or res.get("user_id") or "authenticated"
                    print(f"[auth] OK ({who})")
                    return
                except Exception as exc:
                    last_err = exc
        raise RuntimeError(f"Authentication failed: {last_err}")

    def resolve_org(self, group_id: str | None) -> None:
        if self.org_uid or not group_id:
            return
        try:
            grp = self._http_json(self._build_url(f"groups/{group_id}"))
            org = grp.get("organization")
            self.org_uid = org["uid"] if isinstance(org, dict) and org.get("uid") else (org if isinstance(org, str) else "")
        except Exception:
            pass

    def list_project_reports(self, project_uid: str, report_filter: str) -> list[dict]:
        found = []
        page = 1
        while True:
            url = self._build_url(f"projects/{project_uid}/reports", {"page": page, "page_size": 100, "datas": "false"})
            data = self._http_json(url)
            batch = data.get("results", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for rep in batch:
                rtype = str(rep.get("report_type") or "").lower()
                name = str(rep.get("name") or "")
                if report_filter == "all":
                    match = True
                elif report_filter == "zip":
                    match = name.lower().endswith(".zip") or "zip" in rtype
                else:
                    match = rtype == report_filter.lower()
                if match:
                    found.append({"project_uid": project_uid, "report_uid": rep.get("uid"), "name": name or f"{rep.get('uid')}.zip", "report_type": rtype})
            if not batch or not (isinstance(data, dict) and data.get("next")):
                break
            page += 1
        return found

    def get_download_url(self, project_uid: str, report_uid: str) -> str:
        url = self._build_url(f"projects/{project_uid}/reports/{report_uid}/download")
        data = self._http_json(url)
        if isinstance(data, dict) and isinstance(data.get("url"), str) and data["url"].startswith("http"):
            return data["url"]
        if isinstance(data, dict) and isinstance(data.get("data"), dict) and isinstance(data["data"].get("url"), str):
            return data["data"]["url"]
        raise RuntimeError(f"No download URL returned for {report_uid}: {data}")

    def _dl_headers(self, url: str, extra: dict | None = None) -> dict:
        presigned = any(m in url for m in ("X-Amz-Signature", "Signature=", "amazonaws.com", "storage.taskmapper.com"))
        h = {"User-Agent": "HelioMap-TMDownloader/1.0", "Accept-Encoding": "identity"}
        if not presigned and self.auth_header:
            h["Authorization"] = self.auth_header
        if extra:
            h.update(extra)
        return h

    def download_file(self, url: str, dest: Path, connections: int) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        conns = max(1, min(32, connections))
        total = 0
        supports_range = False

        # Safe GET bytes=0-0 probe (works on S3 presigned URLs that don't sign HEAD)
        hdrs = self._dl_headers(url, {"Range": "bytes=0-0"})
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=READ_TIMEOUT) as resp:
                if resp.status == 206:
                    cr = resp.headers.get("Content-Range", "")
                    m = re.search(r"/(\d+)$", cr.strip())
                    if m:
                        total = int(m.group(1))
                        supports_range = total >= MIN_MULTIPART_BYTES
        except Exception:
            pass

        t0 = time.monotonic()
        if conns > 1 and supports_range:
            with part.open("wb") as f:
                f.truncate(total)
            seg_size = (total + conns - 1) // conns
            ranges = [(idx, s, min(total - 1, s + seg_size - 1)) for idx, s in enumerate(range(0, total, seg_size))]
            done_bytes = {"n": 0, "last_print": 0.0}
            wlock = threading.Lock()

            def fetch_seg(seg_id: int, start: int, end: int) -> int:
                for attempt in range(MAX_RETRIES):
                    try:
                        rh = self._dl_headers(url, {"Range": f"bytes={start}-{end}"})
                        rq = urllib.request.Request(url, headers=rh)
                        sess = self._session()
                        if sess is not None:
                            ctx = sess.get(url, headers=rh, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
                            chunks = ctx.iter_content(chunk_size=CHUNK_BYTES)
                        else:
                            ctx = urllib.request.urlopen(rq, timeout=READ_TIMEOUT)
                            chunks = iter(lambda: ctx.read(CHUNK_BYTES), b"")
                        written = 0
                        with ctx, part.open("r+b", buffering=CHUNK_BYTES) as out_f:
                            out_f.seek(start)
                            for c in chunks:
                                if not c:
                                    continue
                                out_f.write(c)
                                written += len(c)
                                with wlock:
                                    done_bytes["n"] += len(c)
                                    now = time.monotonic()
                                    if now - done_bytes["last_print"] >= 0.25:
                                        done_bytes["last_print"] = now
                                        dt = max(now - t0, 1e-3)
                                        spd = (done_bytes["n"] / (1024 * 1024)) / dt
                                        pct = 100.0 * done_bytes["n"] / total
                                        print(f"\r[{conns}x] {done_bytes['n']/(1024*1024):.1f}/{total/(1024*1024):.1f} MB ({pct:.1f}%) {spd:.1f} MB/s", end="", flush=True)
                        return written
                    except Exception:
                        if attempt == MAX_RETRIES - 1:
                            raise
                        time.sleep(1.0 * (2 ** attempt))
                return 0

            with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
                futs = [pool.submit(fetch_seg, sid, s, e) for sid, s, e in ranges]
                total_written = sum(f.result() for f in as_completed(futs))
            if total_written != total:
                raise IOError(f"Size mismatch: {total_written} != {total}")
            os.replace(part, dest)
            dt = max(time.monotonic() - t0, 1e-3)
            print(f"\n[ok] {dest.name} ({total/(1024*1024):.1f} MB in {dt:.1f}s, avg {(total/(1024*1024))/dt:.1f} MB/s)")
            return total

        # Single-stream fallback
        rq = urllib.request.Request(url, headers=self._dl_headers(url))
        written = 0
        with urllib.request.urlopen(rq, timeout=READ_TIMEOUT) as resp, part.open("wb") as f:
            while True:
                c = resp.read(CHUNK_BYTES)
                if not c:
                    break
                f.write(c)
                written += len(c)
                dt = max(time.monotonic() - t0, 1e-3)
                print(f"\r[1x] {written/(1024*1024):.1f} MB {(written/(1024*1024))/dt:.1f} MB/s", end="", flush=True)
        os.replace(part, dest)
        print(f"\n[ok] {dest.name} ({written/(1024*1024):.1f} MB)")
        return written


def main() -> int:
    p = argparse.ArgumentParser(description="TaskMapper 1x-32x fast ZIP/report downloader")
    p.add_argument("target", help="TaskMapper Project/Group URL, ID, or direct presigned S3 .zip URL")
    p.add_argument("-o", "--output", default=".", help="Output folder (or file path for direct URL)")
    p.add_argument("-c", "--connections", type=int, default=16, help="Parallel connections per file (1..32)")
    p.add_argument("--api-base", default=DEFAULT_API_BASE, help="TaskMapper API base URL")
    p.add_argument("--api-key", default=os.getenv("TASKMAPPER_API_KEY", ""), help="API key (prefer TASKMAPPER_API_KEY env var)")
    p.add_argument("--org-uid", default="", help="Optional Organization UID")
    p.add_argument("--type", dest="report_type", default="zip", help="Filter: zip (default), ortho, or all")
    args = p.parse_args()

    mode, group_id, project_id = parse_target(args.target)
    conns = max(1, min(32, args.connections))
    dl = FastDownloader(args.api_base, args.api_key, args.org_uid, max_pool=conns + 4)
    try:
        if mode == "direct":
            out_path = Path(args.output)
            if out_path.is_dir() or str(args.output).endswith(("/", "\\")):
                fname = urllib.parse.unquote(Path(urllib.parse.urlparse(args.target).path).name) or "download.zip"
                out_path = out_path / sanitize(fname)
            dl.download_file(args.target, out_path, conns)
            return 0

        dl.authenticate()
        dl.resolve_org(group_id)
        out_dir = Path(args.output)
        out_dir.mkdir(parents=True, exist_ok=True)

        items = dl.list_project_reports(project_id, args.report_type) if mode == "project" else []
        if not items and mode == "group" and group_id:
            projs_data = dl._http_json(dl._build_url(f"groups/{group_id}/projects", {"page": 1, "page_size": 100}))
            for proj in (projs_data.get("results", []) if isinstance(projs_data, dict) else []):
                items.extend(dl.list_project_reports(proj["uid"], args.report_type))

        if not items:
            print(f"No reports matching --type={args.report_type}. Try --type all to list everything available.")
            return 1

        print(f"Found {len(items)} item(s):")
        for idx, it in enumerate(items, 1):
            print(f"  [{idx}/{len(items)}] {it['name']} ({it['report_type']})")
            signed = dl.get_download_url(it["project_uid"], it["report_uid"])
            dl.download_file(signed, out_dir / sanitize(it["name"]), conns)
        return 0
    finally:
        dl.close()


if __name__ == "__main__":
    sys.exit(main())
