"""Parallel HTTP Range downloader (1x-32x connections) for large .zip / .tif files.

Designed for TaskMapper / AWS S3 presigned download URLs or authenticated API
download endpoints. Never hardcodes credentials; pass secrets via environment
variables (`--token-env`) or CLI flags.

Examples:
    # Fast 16-connection download from a presigned S3 URL
    python fast_download.py "https://.../file.zip" -o "D:\\Downloads\\file.zip" -c 16

    # Authenticated download using an API key from an environment variable
    $env:TASKMAPPER_API_KEY = "your-key"
    python fast_download.py "https://.../api/download" -o "site.zip" -c 32 --token-env TASKMAPPER_API_KEY

    # Optional: custom header format (default is Authorization: Bearer <token>)
    python fast_download.py "https://.../file.zip" -o "site.zip" -c 16 --token-env TASKMAPPER_API_KEY --header-name "X-API-Key" --no-bearer
"""

import argparse
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def build_headers(args: argparse.Namespace, extra: dict | None = None) -> dict:
    headers = {"User-Agent": "HelioMap-FastDownloader/1.0"}
    token = args.api_key or (os.environ.get(args.token_env) if args.token_env else None)
    if token:
        headers[args.header_name] = token if args.no_bearer else f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def probe_url(url: str, headers: dict, timeout: int) -> tuple[int, bool]:
    req = urllib.request.Request(url, method="HEAD", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            size = int(resp.headers.get("Content-Length", "0"))
            accept_ranges = "bytes" in resp.headers.get("Accept-Ranges", "").lower()
            return size, accept_ranges
    except urllib.error.HTTPError:
        # Some S3 presigned URLs only sign GET, not HEAD. Probe with Range: bytes=0-0.
        r_headers = dict(headers)
        r_headers["Range"] = "bytes=0-0"
        req_get = urllib.request.Request(url, method="GET", headers=r_headers)
        with urllib.request.urlopen(req_get, timeout=timeout) as resp:
            if resp.status == 206:
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    total = cr.split("/")[-1]
                    if total.isdigit():
                        return int(total), True
            return int(resp.headers.get("Content-Length", "0")), False


def download_single(url: str, out_path: Path, headers: dict, timeout: int) -> None:
    part = out_path.with_suffix(out_path.suffix + ".part")
    req = urllib.request.Request(url, headers=headers)
    t0 = time.time()
    downloaded = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, part.open("wb") as f:
        total = int(resp.headers.get("Content-Length", "0"))
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            elapsed = max(time.time() - t0, 1e-3)
            speed = (downloaded / (1024 * 1024)) / elapsed
            if total > 0:
                pct = 100.0 * downloaded / total
                print(
                    f"\r{downloaded/(1024*1024):.1f} / {total/(1024*1024):.1f} MB "
                    f"({pct:.1f}%)  {speed:.2f} MB/s",
                    end="",
                    flush=True,
                )
            else:
                print(f"\r{downloaded/(1024*1024):.1f} MB  {speed:.2f} MB/s", end="", flush=True)
    part.replace(out_path)
    print(f"\nDone -> {out_path}")


def download_parallel(url: str, out_path: Path, headers: dict, total: int, connections: int, chunk_mb: int, timeout: int) -> None:
    part = out_path.with_suffix(out_path.suffix + ".part")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with part.open("wb") as f:
        f.truncate(total)

    chunk_size = chunk_mb * 1024 * 1024
    ranges = [(s, min(s + chunk_size - 1, total - 1)) for s in range(0, total, chunk_size)]

    lock = threading.Lock()
    state = {"bytes": 0}
    t0 = time.time()

    def fetch_range(start: int, end: int) -> None:
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                r_headers = dict(headers)
                r_headers["Range"] = f"bytes={start}-{end}"
                req = urllib.request.Request(url, headers=r_headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"Unexpected HTTP {resp.status}")
                    pos = start
                    with part.open("r+b") as out_f:
                        out_f.seek(pos)
                        while True:
                            buf = resp.read(256 * 1024)
                            if not buf:
                                break
                            out_f.write(buf)
                            with lock:
                                state["bytes"] += len(buf)
                                elapsed = max(time.time() - t0, 1e-3)
                                speed = (state["bytes"] / (1024 * 1024)) / elapsed
                                pct = 100.0 * state["bytes"] / total
                                print(
                                    f"\r[{connections}x] {state['bytes']/(1024*1024):.1f} / "
                                    f"{total/(1024*1024):.1f} MB ({pct:.1f}%)  {speed:.2f} MB/s",
                                    end="",
                                    flush=True,
                                )
                return
            except Exception as exc:
                last_err = exc
                time.sleep(0.5 * (2 ** attempt))
        raise RuntimeError(f"Failed range {start}-{end}: {last_err}")

    with ThreadPoolExecutor(max_workers=connections) as ex:
        futures = [ex.submit(fetch_range, s, e) for s, e in ranges]
        for fut in as_completed(futures):
            fut.result()

    part.replace(out_path)
    elapsed = max(time.time() - t0, 1e-3)
    print(f"\nDone -> {out_path} ({total/(1024*1024):.2f} MB in {elapsed:.1f}s, avg {(total/(1024*1024))/elapsed:.2f} MB/s)")


def main() -> int:
    p = argparse.ArgumentParser(description="1x-32x parallel HTTP Range file downloader")
    p.add_argument("url", help="Direct download URL (e.g. presigned S3 / API zip URL)")
    p.add_argument("-o", "--output", required=True, help="Output file path")
    p.add_argument("-c", "--connections", type=int, default=16, help="Parallel connections (1..32)")
    p.add_argument("--chunk-mb", type=int, default=8, help="Chunk size in MB per range request")
    p.add_argument("--timeout", type=int, default=60, help="Per-request timeout in seconds")
    p.add_argument("--api-key", default=None, help="Optional API key/token (prefer --token-env)")
    p.add_argument("--token-env", default=None, help="Environment variable holding the API key/token")
    p.add_argument("--header-name", default="Authorization", help="Auth header name (default: Authorization)")
    p.add_argument("--no-bearer", action="store_true", help="Send raw token without 'Bearer ' prefix")
    args = p.parse_args()

    conns = max(1, min(32, args.connections))
    headers = build_headers(args)
    out_path = Path(args.output)

    print(f"Probing {args.url[:80]}…")
    total, supports_ranges = probe_url(args.url, headers, args.timeout)
    if conns > 1 and supports_ranges and total > 0:
        download_parallel(args.url, out_path, headers, total, conns, max(1, args.chunk_mb), args.timeout)
    else:
        reason = "1x requested" if conns == 1 else "server does not advertise byte-range support"
        print(f"Using single-stream download ({reason}).")
        download_single(args.url, out_path, headers, args.timeout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
