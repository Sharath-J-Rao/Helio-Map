"""Helio Map MCP Server (JSON-RPC 2.0 over stdio, zero extra dependencies).

Supports two access modes scoped to the provided parent folder (`--root`):
  - `scoped` (default): read/list/search source files + Helio Map pipeline/settings/calibration tools;
    write/edit restricted to `files/` outputs/settings/profiles.
  - `full`: full read/write/edit/create/delete/run-command access to everything inside `--root`
    (including modifying source code), with strict parent-folder containment.

Usage:
  python sidecars/heliomap_mcp_server.py --root "D:/Python_Projects/Orthomosaic generation" --mode scoped
  python sidecars/heliomap_mcp_server.py --root "D:/Python_Projects/Orthomosaic generation" --mode full
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))


def _resolve_contained(root: Path, rel_or_abs: str) -> Path:
    """Resolve a path and enforce strict containment inside `root`."""
    cand = Path(rel_or_abs)
    target = (cand if cand.is_absolute() else (root / cand)).resolve()
    root_res = root.resolve()
    if target != root_res and root_res not in target.parents:
        raise PermissionError(f"Path '{target}' escapes MCP root '{root_res}'.")
    return target


def _is_under_files_dir(target: Path, root: Path) -> bool:
    files_res = (root / "Helio Map" / "files").resolve()
    local_files = (PROJECT_DIR / "files").resolve()
    return (
        target == files_res
        or files_res in target.parents
        or target == local_files
        or local_files in target.parents
    )


def _tool_defs(mode: str) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "list_dir",
            "description": "List files and folders under a directory inside the MCP root.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string", "default": "."}},
            },
        },
        {
            "name": "read_file",
            "description": "Read UTF-8 text contents of a file inside the MCP root.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer", "default": 400},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Create or overwrite a file (in `scoped` mode restricted to files/; in `full` mode anywhere inside root).",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
        {
            "name": "edit_file",
            "description": "Replace exact target text inside a file (requires `full` mode for source code).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "target": {"type": "string"},
                    "replacement": {"type": "string"},
                },
                "required": ["path", "target", "replacement"],
            },
        },
        {
            "name": "calibration_status",
            "description": "Read learned camera calibration profiles and evaluate quality gates for a run_id.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string", "default": ""}},
            },
        },
        {
            "name": "suggest_settings",
            "description": "Run closed-loop Auto-Tune against a run_id manifest.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
            },
        },
        {
            "name": "mcp_info",
            "description": "Return active MCP root folder and permission mode (scoped vs full).",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]
    if mode == "full":
        tools.append(
            {
                "name": "run_command",
                "description": "Execute a shell command inside the MCP root (available ONLY in `full` mode).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                    },
                    "required": ["command"],
                },
            }
        )
    return tools


def _call_tool(root: Path, mode: str, name: str, args: dict[str, Any]) -> str:
    if name == "mcp_info":
        return json.dumps({"root": str(root.resolve()), "mode": mode, "project_dir": str(PROJECT_DIR)}, indent=2)

    if name == "list_dir":
        target = _resolve_contained(root, str(args.get("path", ".")))
        if not target.is_dir():
            raise FileNotFoundError(f"Not a directory: {target}")
        items = sorted(
            ({"name": p.name, "type": "dir" if p.is_dir() else "file", "size": (0 if p.is_dir() else p.stat().st_size)} for p in target.iterdir()),
            key=lambda x: (x["type"] != "dir", x["name"].lower()),
        )
        return json.dumps({"path": str(target), "entries": items[:200]}, indent=2)

    if name == "read_file":
        target = _resolve_contained(root, str(args["path"]))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, int(args.get("start_line", 1)))
        e = min(len(lines), int(args.get("end_line", 400)))
        out = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        return f"# {target} (lines {s}-{e} of {len(lines)})\n{out}"

    if name == "write_file":
        target = _resolve_contained(root, str(args["path"]))
        if mode != "full" and not _is_under_files_dir(target, root):
            raise PermissionError("In 'scoped' mode, writes are limited to files/. Launch with --mode full to edit source code.")
        target.parent.mkdir(parents=True, exist_ok=True)
        content = str(args["content"])
        target.write_text(content, encoding="utf-8")
        return json.dumps({"ok": True, "path": str(target), "bytes": len(content.encode("utf-8"))})

    if name == "edit_file":
        target = _resolve_contained(root, str(args["path"]))
        if mode != "full" and not _is_under_files_dir(target, root):
            raise PermissionError("In 'scoped' mode, edits are limited to files/. Launch with --mode full to edit source code.")
        text = target.read_text(encoding="utf-8")
        old = str(args["target"])
        new = str(args["replacement"])
        if old not in text:
            raise ValueError("Target text not found in file.")
        count = text.count(old)
        target.write_text(text.replace(old, new), encoding="utf-8")
        return json.dumps({"ok": True, "path": str(target), "replacements": count})

    if name == "calibration_status":
        import calibration_memory
        pdir = PROJECT_DIR / "files" / "calibration_profiles"
        profs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(pdir.glob("*.json"))] if pdir.exists() else []
        run_id = str(args.get("run_id", "")).strip()
        gates = None
        if run_id:
            outputs_root = (PROJECT_DIR / "files" / "outputs").resolve()
            mp = _resolve_contained(outputs_root, f"{run_id}/run_manifest.json")
            if mp.exists():
                gates_raw = json.loads(mp.read_text(encoding="utf-8"))
                ok, details = calibration_memory.evaluate_quality_gates(gates_raw)
                gates = {"passed": ok, "details": details}
        return json.dumps({"profiles": profs, "run_gates": gates}, indent=2)

    if name == "suggest_settings":
        import calibration_memory
        run_id = str(args["run_id"]).strip()
        outputs_root = (PROJECT_DIR / "files" / "outputs").resolve()
        mp = _resolve_contained(outputs_root, f"{run_id}/run_manifest.json")
        if not mp.exists():
            raise FileNotFoundError(f"Manifest not found: {mp}")
        sp = PROJECT_DIR / "files" / "settings.json"
        cur = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
        return json.dumps(calibration_memory.suggest_next_settings(json.loads(mp.read_text(encoding="utf-8")), cur), indent=2)

    if name == "run_command":
        if mode != "full":
            raise PermissionError("run_command requires --mode full.")
        cwd = _resolve_contained(root, str(args.get("cwd", ".")))
        argv = shlex.split(str(args["command"]), posix=(os.name != "nt"))
        if not argv:
            raise ValueError("Empty command.")
        res = subprocess.run(argv, shell=False, cwd=str(cwd), capture_output=True, text=True, timeout=120)
        return json.dumps({"returncode": res.returncode, "stdout": res.stdout[-8000:], "stderr": res.stderr[-4000:]}, indent=2)

    raise ValueError(f"Unknown tool: {name}")


def _respond(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Helio Map MCP Server")
    parser.add_argument("--root", default=os.environ.get("HELIOMAP_MCP_ROOT", str(PROJECT_DIR.parent)))
    parser.add_argument("--mode", choices=("scoped", "full"), default=os.environ.get("HELIOMAP_MCP_MODE", "scoped"))
    args = parser.parse_args()
    root = Path(args.root).resolve()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            _respond({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": f"helio-map-{args.mode}", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _respond({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_defs(args.mode)}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                out = _call_tool(root, args.mode, tname, targs)
                _respond({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": out}]}})
            except Exception as exc:
                _respond({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
                })
        elif req_id is not None:
            _respond({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
