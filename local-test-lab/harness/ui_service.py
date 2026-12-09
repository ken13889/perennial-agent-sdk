"""Read-only lab dashboard plus a small stop endpoint.

The UI tails the runner's JSONL event stream, lists the live workspace tree, and
serves file previews. It never talks to the model or the SDK.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

HARNESS_DIR = Path(__file__).resolve().parent
LAB_ROOT = HARNESS_DIR.parent
UI_DIR = Path(os.getenv("LAB_UI_DIR", str(LAB_ROOT / "ui")))
DATA_DIR = Path(os.getenv("LAB_DATA_DIR", "/data"))
RUNS_DIR = Path(os.getenv("LAB_RUNS_DIR", str(DATA_DIR / "runs")))
WORKSPACE = Path(os.getenv("WORKSPACE_DIR", "/workspace")).resolve()
CURRENT_FILE = Path(os.getenv("LAB_CURRENT_FILE", str(DATA_DIR / "current.json")))
CONTROL_DIR = Path(os.getenv("LAB_CONTROL_DIR", str(DATA_DIR / "control")))
MAX_PREVIEW_BYTES = int(os.getenv("LAB_PREVIEW_BYTES", str(256 * 1024)))
MAX_TREE_FILES = int(os.getenv("LAB_TREE_FILES", "3000"))
IGNORED = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules", ".mypy_cache", ".ruff_cache"}

APP = FastAPI(title="Perennial Lab UI", version="1.0")
app = APP


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_root(run_id: str | None) -> Path | None:
    if run_id:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", run_id):
            return None
        candidate = (RUNS_DIR / run_id).resolve()
        try:
            candidate.relative_to(RUNS_DIR.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_dir() else None
    current = read_json(CURRENT_FILE)
    if isinstance(current, dict) and isinstance(current.get("run_dir"), str):
        candidate = Path(current["run_dir"])
        try:
            candidate.relative_to(RUNS_DIR.resolve())
        except ValueError:
            return None
        if candidate.is_dir():
            return candidate
    candidates = sorted(
        [path for path in RUNS_DIR.glob("*") if path.is_dir()],
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def tail_state(path: Path, after: int) -> tuple[list[Any], int]:
    if not path.is_file():
        return [], after
    try:
        raw = path.read_bytes()
    except OSError:
        return [], after
    chunks = raw.split(b"\n")
    if chunks and chunks[-1] == b"":
        chunks = chunks[:-1]
    records: list[Any] = []
    index = after
    while index < len(chunks):
        try:
            record = json.loads(chunks[index].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            break
        records.append(record)
        index += 1
        if len(records) >= 1500:
            break
    return records, index


def _tree() -> list[dict[str, Any]]:
    if not WORKSPACE.is_dir():
        return []
    files: list[dict[str, Any]] = []
    for path in sorted(WORKSPACE.rglob("*")):
        if len(files) >= MAX_TREE_FILES:
            break
        if any(part in IGNORED for part in path.relative_to(WORKSPACE).parts):
            continue
        if path.is_dir():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append(
            {
                "path": path.relative_to(WORKSPACE).as_posix(),
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            }
        )
    return files


def _safe_workspace_file(relative: str) -> Path:
    if not relative or len(relative) > 500:
        raise HTTPException(400, "invalid path")
    candidate = (WORKSPACE / relative).resolve()
    try:
        candidate.relative_to(WORKSPACE)
    except ValueError as exc:
        raise HTTPException(400, "path must stay inside the workspace") from exc
    if not candidate.is_file():
        raise HTTPException(404, "file not found")
    return candidate


def _run_files(run_dir: Path) -> dict[str, Path]:
    return {
        "metadata": run_dir / "metadata.json",
        "report": run_dir / "report.json",
        "report_md": run_dir / "report.md",
        "events": run_dir / "events.jsonl",
        "runner": run_dir / "runner.log",
        "sdk": run_dir / "sdk.log",
        "runner_log": run_dir / "runner.log",
        "sdk_log": run_dir / "sdk.log",
    }


@APP.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    path = UI_DIR / "index.html"
    if not path.is_file():
        return HTMLResponse("<h1>UI assets are missing</h1>", status_code=500)
    return HTMLResponse(path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@APP.get("/styles.css")
async def styles() -> FileResponse:
    return FileResponse(UI_DIR / "styles.css", media_type="text/css", headers={"Cache-Control": "no-store"})


@APP.get("/app.js")
async def app_js() -> FileResponse:
    return FileResponse(UI_DIR / "app.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})


@APP.get("/health")
async def health() -> dict[str, Any]:
    root = run_root(None)
    return {
        "status": "ok",
        "workspace": str(WORKSPACE),
        "workspace_exists": WORKSPACE.is_dir(),
        "runs_dir": str(RUNS_DIR),
        "current_run": root.name if root else None,
        "ui_dir": str(UI_DIR),
    }


@APP.get("/api/runs")
async def runs() -> dict[str, Any]:
    items = []
    if RUNS_DIR.is_dir():
        for path in sorted(RUNS_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if not path.is_dir():
                continue
            metadata = read_json(path / "metadata.json") or {}
            report = read_json(path / "report.json") or {}
            items.append(
                {
                    "run_id": path.name,
                    "started_at": metadata.get("started_at"),
                    "model_mode": metadata.get("model_mode"),
                    "summary_mode": metadata.get("summary_mode"),
                    "status": report.get("status") if isinstance(report, dict) and report else "running",
                    "ok": report.get("ok") if isinstance(report, dict) else None,
                    "task_ok": report.get("task_ok") if isinstance(report, dict) else None,
                }
            )
    return {"runs": items[:100]}


@APP.get("/api/state")
async def state(after: int = Query(0, ge=0), run: str | None = None) -> JSONResponse:
    root = run_root(run)
    if root is None:
        return JSONResponse(
            {
                "run_id": None,
                "status": "waiting",
                "events": [],
                "cursor": after,
                "tree": _tree(),
                "metadata": None,
                "report": None,
                "summary_count": 0,
                "server_time": time.time(),
            }
        )
    files = _run_files(root)
    metadata = read_json(files["metadata"])
    report = read_json(files["report"])
    current = read_json(CURRENT_FILE) if not run else None
    if current and isinstance(current, dict) and current.get("status"):
        status = current["status"]
    elif report:
        status = "done" if report.get("ok") else "failed"
    else:
        status = "running"
    records, cursor = tail_state(files["events"], after)
    summary_count = 0
    if files["events"].is_file():
        try:
            summary_count = files["events"].read_text(encoding="utf-8", errors="replace").count('"type": "summary"')
        except OSError:
            summary_count = 0
    return JSONResponse(
        {
            "run_id": root.name,
            "status": status,
            "events": records,
            "cursor": cursor,
            "tree": _tree(),
            "metadata": metadata,
            "report": report,
            "summary_count": summary_count,
            "server_time": time.time(),
            "workspace": str(WORKSPACE),
        }
    )


@APP.get("/api/file", response_class=PlainTextResponse)
async def file_preview(path: str) -> PlainTextResponse:
    candidate = _safe_workspace_file(path)
    try:
        size = candidate.stat().st_size
        if size > MAX_PREVIEW_BYTES:
            raise HTTPException(413, f"file is larger than {MAX_PREVIEW_BYTES} bytes")
        raw = candidate.read_bytes()
    except OSError as exc:
        raise HTTPException(404, "file could not be read") from exc
    if b"\x00" in raw:
        raise HTTPException(415, "binary files are not previewed")
    return PlainTextResponse(raw.decode("utf-8", "replace"), media_type="text/plain; charset=utf-8")


@APP.get("/api/logs", response_class=PlainTextResponse)
async def logs(name: str = "runner", tail: int = Query(400, ge=1, le=5000), run: str | None = None) -> PlainTextResponse:
    root = run_root(run)
    if root is None:
        return PlainTextResponse("")
    files = _run_files(root)
    if name not in files:
        raise HTTPException(400, "unknown log name")
    path = files[name]
    if not path.is_file():
        return PlainTextResponse("")
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return PlainTextResponse("")
    return PlainTextResponse("\n".join(lines[-tail:]) + ("\n" if lines else ""))


@APP.post("/api/stop")
async def stop(request: Request) -> dict[str, Any]:
    CONTROL_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "reason": "ui_stop",
        "requested_at": time.time(),
    }
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("reason"), str):
            payload["reason"] = body["reason"][:100]
    except (ValueError, TypeError):
        pass
    target = CONTROL_DIR / "stop.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(target)
    return {"ok": True, "stop_file": str(target), "requested_at": payload["requested_at"]}


@APP.get("/api/report")
async def report(run: str | None = None) -> JSONResponse:
    root = run_root(run)
    if root is None:
        raise HTTPException(404, "no run")
    payload = read_json(root / "report.json")
    if payload is None:
        raise HTTPException(404, "report is not ready")
    return JSONResponse(payload)


@APP.get("/api/mime")
async def mime(path: str) -> dict[str, str]:
    candidate = _safe_workspace_file(path)
    guessed, _ = mimetypes.guess_type(candidate.name)
    return {"path": path, "mime": guessed or "text/plain"}
