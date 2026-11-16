"""Loopback UI and bounded run/review endpoints. Start with python -m local_testing."""
from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from .engine import DATA, HERE, read_json, run_experiment, save_json
from .review import decide, request_review


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repetitions: int = Field(default=2, ge=1, le=4)
    offline: bool = False


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(approved|denied)$")
    simulated: bool = False


def create_app(data: Path = DATA):
    tasks = set()
    lock = asyncio.Lock()
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(data.mkdir, parents=True, exist_ok=True)
        # Do not silently rerun model generations if the previous server died.
        for path in await asyncio.to_thread(lambda: list(data.glob("*/summary.json"))):
            summary = read_json(path)
            if summary["state"] == "running":
                summary.update(state="interrupted", error="Previous server stopped; retained data was not reset.")
                save_json(path, summary)
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Continuum local integration lab", lifespan=lifespan)

    def root(run_id):
        if not re.fullmatch(r"run-[a-f0-9]{12}", run_id):
            raise HTTPException(404, "Unknown run")
        path = data / run_id
        if not (path / "summary.json").is_file():
            raise HTTPException(404, "Unknown run")
        return path

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # Prevent browser drive-by generation requests and DNS rebinding.
        if request.url.hostname not in {"127.0.0.1", "localhost", "testserver"}:
            return HTMLResponse("Loopback host required", status_code=403)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if (origin and origin != str(request.base_url).rstrip("/")) or not secrets.compare_digest(
                request.headers.get("x-lab-token", ""), token
            ):
                return HTMLResponse("Local UI token required", status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return (HERE / "index.html").read_text(encoding="utf-8").replace("__LAB_TOKEN__", token)

    @app.get("/api/runs")
    async def runs():
        return await asyncio.to_thread(lambda: [read_json(path) for path in sorted(
            data.glob("*/summary.json"), key=lambda p: p.stat().st_mtime, reverse=True)])

    async def execute(path, settings):
        try:
            await run_experiment(path, repetitions=settings.repetitions, offline=settings.offline)
            await request_review(path)
        except Exception as exc:
            # Exceptions may contain provider URLs; publish only the type.
            summary = read_json(path / "summary.json")
            summary.update(state="failed", error=type(exc).__name__ + ": inspect retained local data.")
            save_json(path / "summary.json", summary)
        finally:
            lock.release()

    @app.post("/api/runs", status_code=202)
    async def start(settings: StartRequest):
        if lock.locked():
            raise HTTPException(409, "An operation is already running")
        await lock.acquire()
        run_id = "run-" + secrets.token_hex(6)
        path = data / run_id
        save_json(path / "summary.json", {"run_id": run_id, "state": "running", "trials": []})
        task = asyncio.create_task(execute(path, settings))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"run_id": run_id}

    @app.get("/api/runs/{run_id}")
    async def detail(run_id: str):
        return read_json(root(run_id) / "summary.json")

    @app.get("/api/runs/{run_id}/traces")
    async def traces(run_id: str):
        return [read_json(path) for path in sorted(root(run_id).glob("agents/*/trace.json"))]

    @app.post("/api/runs/{run_id}/decision")
    async def review(run_id: str, settings: DecisionRequest):
        if lock.locked():
            raise HTTPException(409, "An operation is already running")
        async with lock:
            path = root(run_id)
            summary = read_json(path / "summary.json")
            if summary["state"] not in {"awaiting_review", "succeeded", "denied"}:
                raise HTTPException(409, "This run has no pending review")
            try:
                return await decide(path, settings.decision, simulated=settings.simulated)
            except Exception as exc:
                raise HTTPException(409, type(exc).__name__ + ": decision could not be applied") from None

    return app
