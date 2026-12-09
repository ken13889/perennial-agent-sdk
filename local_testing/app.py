"""Loopback UI and bounded run/review endpoints. Start with python -m local_testing.

The API exposes a durable phase contract rather than inferring activity from
``state == running``. Every workflow mutation holds a fenced operation lease, so a crash
is recoverable, a second process cannot race a JSON replace, and a stale worker cannot
overwrite a taken-over run.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .engine import DATA, HERE, read_json, run_experiment, save_json
from .review import (
    UnsupportedProfile,
    credential_inventory,
    decide,
    download_evidence,
    export_status,
    read_evidence,
    request_review,
    review_detail,
    revoke_process_credentials,
)
from .state import EVALUATED_PHASES, TERMINAL_PHASES, AppState, Token, WorkflowConflict

logger = logging.getLogger(__name__)

# Terminal phases plus the ones a caller may explicitly retry without inference.
RETRYABLE = {"review_retryable", "interrupted", "finalizing_observation", "review_submitting",
             "awaiting_review", "approved_ready", "executing"}


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repetitions: int = Field(default=2, ge=1, le=4)
    offline: bool = False


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(approved|denied)$")
    simulated: bool = False


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int | None = Field(default=None, ge=1, le=100)


def _summary_phase(summary: dict) -> str:
    if summary.get("phase"):
        return str(summary["phase"])
    legacy = str(summary.get("state") or "queued")
    return {"running": "evaluating", "evaluated": "finalizing_observation",
            "awaiting_review": "awaiting_review", "interrupted": "interrupted",
            "failed": "failed", "denied": "denied", "succeeded": "succeeded"}.get(legacy, legacy)


def create_app(data: Path = DATA):
    tasks: set[asyncio.Task] = set()
    lock = asyncio.Lock()
    token = secrets.token_urlsafe(32)
    state = AppState(data)

    async def adopt_retained() -> None:
        """Adopt retained summaries without revoking live leases or rerunning work."""
        for path in await asyncio.to_thread(lambda: list(data.glob("*/summary.json"))):
            try:
                summary = read_json(path)
            except (OSError, ValueError):
                continue
            phase = _summary_phase(summary)
            await asyncio.to_thread(state.adopt, summary["run_id"], phase)
            row = state.get(summary["run_id"]) or {}
            if state.operation_active(summary["run_id"]):
                continue
            current = str(row.get("phase") or phase)
            recovered = {"evaluating": "interrupted",
                         "finalizing_observation": "review_retryable",
                         "review_submitting": "review_retryable"}.get(current)
            if summary.get("state") == "running":
                recovered = "interrupted"
            if recovered is not None:
                summary.update(state=recovered, phase=recovered,
                               error="Previous server stopped; retained data was not reset.")
                save_json(path, summary)
                await asyncio.to_thread(state.adopt, summary["run_id"], recovered)

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(data.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(state.initialize)
        await adopt_retained()
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await revoke_process_credentials(data)
        finally:
            state.close()

    app = FastAPI(title="Perennial local integration lab", lifespan=lifespan)

    def root(run_id):
        if not re.fullmatch(r"run-[a-f0-9]{12}", run_id):
            raise HTTPException(404, "Unknown run")
        path = data / run_id
        if not (path / "summary.json").is_file():
            raise HTTPException(404, "Unknown run")
        return path

    def view(run_id: str) -> dict:
        path = root(run_id)
        summary = read_json(path / "summary.json")
        row = state.get(run_id) or {}
        phase = str(row.get("phase") or _summary_phase(summary))
        active = state.operation_active(run_id)
        summary.update(
            run_id=run_id, phase=phase, operation_active=active,
            can_retry_review=(phase in RETRYABLE and phase not in TERMINAL_PHASES and not active),
            terminal=phase in TERMINAL_PHASES,
            evaluated=phase in EVALUATED_PHASES,
            operation_kind=row.get("operation_kind"),
            reason=row.get("reason") or summary.get("reason"),
            review_error=row.get("review_error") or summary.get("review_error"),
            revision=row.get("revision"),
        )
        summary.setdefault("state", phase)
        return summary

    @app.middleware("http")
    async def local_only(request: Request, call_next):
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
        def collect() -> list[dict]:
            return [view(path.parent.name) for path in sorted(
                data.glob("*/summary.json"), key=lambda p: p.stat().st_mtime, reverse=True)]
        return await asyncio.to_thread(collect)

    def _release(task_token: Token, phase: str | None = None, error: str | None = None) -> None:
        try:
            state.release(task_token, phase=phase, review_error=error)
        except WorkflowConflict:
            pass
        finally:
            if lock.locked():
                lock.release()

    async def execute(path: Path, settings: StartRequest) -> None:
        run_id = path.name
        task_token: Token | None = None
        try:
            task_token = state.acquire(run_id, kind="evaluate")
            state.transition(task_token, "evaluating")
            summary = read_json(path / "summary.json")
            summary.update(state="evaluating", phase="evaluating")
            save_json(path / "summary.json", summary)
            await run_experiment(path, repetitions=settings.repetitions, offline=settings.offline)
            state.transition(task_token, "finalizing_observation")
            summary = await request_review(path, state=state, token=task_token)
            state.release(task_token, phase=str(summary.get("phase") or "awaiting_review"))
            task_token = None
        except asyncio.CancelledError:
            raise
        except UnsupportedProfile as exc:
            summary = read_json(path / "summary.json")
            summary.update(state="blocked", phase="blocked", blocked_reason=str(exc),
                           review_error="unsupported_profile")
            save_json(path / "summary.json", summary)
            if task_token is not None:
                _release(task_token, "blocked", "unsupported_profile")
                task_token = None
        except Exception as exc:
            # Exceptions may contain provider URLs; publish only the type.
            summary = read_json(path / "summary.json")
            evaluated = bool(summary.get("comparison"))
            phase = "review_retryable" if evaluated else "failed"
            summary.update(state=phase, phase=phase,
                           error=type(exc).__name__ + ": inspect retained local data.",
                           review_error=type(exc).__name__, review_retryable=evaluated)
            save_json(path / "summary.json", summary)
            if task_token is not None:
                _release(task_token, phase, type(exc).__name__)
                task_token = None
        finally:
            if task_token is not None:
                _release(task_token)
            elif lock.locked():
                lock.release()

    @app.post("/api/runs", status_code=202)
    async def start(settings: StartRequest):
        if lock.locked():
            raise HTTPException(409, "An operation is already running")
        await lock.acquire()
        run_id = "run-" + secrets.token_hex(6)
        path = data / run_id
        save_json(path / "summary.json",
                  {"run_id": run_id, "state": "queued", "phase": "queued", "trials": []})
        await asyncio.to_thread(state.create, run_id, "queued")
        task = asyncio.create_task(execute(path, settings))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"run_id": run_id, "phase": "queued"}

    @app.get("/api/runs/{run_id}")
    async def detail(run_id: str):
        def payload() -> dict:
            summary = view(run_id)
            path = data / run_id
            summary["exports"] = export_status(path)
            summary["credentials"] = credential_inventory(path)
            return summary
        return await asyncio.to_thread(payload)

    @app.get("/api/runs/{run_id}/traces")
    async def traces(run_id: str):
        return [read_json(path) for path in sorted(root(run_id).glob("agents/*/trace.json"))]

    async def review_job(path: Path, generation: int | None,
                         allow_new_generation: bool) -> None:
        run_id = path.name
        task_token: Token | None = None
        try:
            task_token = state.acquire(run_id, kind="review")
            state.transition(task_token, "review_submitting")
            summary = await request_review(path, state=state, token=task_token,
                                           generation=generation,
                                           allow_new_generation=allow_new_generation)
            state.release(task_token, phase=str(summary.get("phase") or "review_retryable"))
            task_token = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            summary = read_json(path / "summary.json")
            phase = ("review_retryable"
                     if (summary.get("comparison") or {}).get("eligible") else "failed")
            summary.update(state=phase, phase=phase, review_error=type(exc).__name__,
                           review_retryable=True)
            save_json(path / "summary.json", summary)
            if task_token is not None:
                _release(task_token, phase, type(exc).__name__)
                task_token = None
        finally:
            if task_token is not None:
                _release(task_token)
            elif lock.locked():
                lock.release()

    @app.post("/api/runs/{run_id}/review", status_code=202)
    async def retry_review(run_id: str, settings: RetryRequest | None = None):
        path = root(run_id)
        if lock.locked():
            raise HTTPException(409, "An operation is already running")
        summary = read_json(path / "summary.json")
        phase = str((state.get(run_id) or {}).get("phase") or _summary_phase(summary))
        if phase in TERMINAL_PHASES:
            # A terminal authoritative outcome is preserved; a retry never resets it.
            raise HTTPException(409, f"This run is terminal ({phase})")
        if not (summary.get("comparison") or {}).get("eligible"):
            raise HTTPException(409, "This run has no recoverable review")
        await lock.acquire()
        task = asyncio.create_task(review_job(path,
                                              settings.generation if settings else None,
                                              bool(settings and settings.generation)))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"run_id": run_id, "phase": "review_submitting",
                "generation": settings.generation if settings else None}

    @app.post("/api/runs/{run_id}/decision")
    async def review(run_id: str, settings: DecisionRequest):
        if lock.locked():
            raise HTTPException(409, "An operation is already running")
        async with lock:
            path = root(run_id)
            summary = read_json(path / "summary.json")
            phase = str((state.get(run_id) or {}).get("phase") or _summary_phase(summary))
            if phase not in {"awaiting_review", "approved_ready", "executing", "succeeded",
                             "denied"}:
                raise HTTPException(409, "This run has no pending review")
            try:
                task_token = state.acquire(run_id, kind="decision")
            except WorkflowConflict as exc:
                raise HTTPException(409, str(exc)) from None
            try:
                result = await decide(path, settings.decision, simulated=settings.simulated,
                                      state=state, token=task_token)
            except Exception as exc:
                raise HTTPException(409, type(exc).__name__ + ": decision could not be applied") from None
            finally:
                state.release(task_token,
                              phase=str(read_json(path / "summary.json").get("phase")
                                        or "awaiting_review"))
            return result

    # -- run-qualified review evidence ------------------------------------
    def bound_request_id(path: Path) -> str:
        summary = read_json(path / "summary.json")
        try:
            return str(summary["approval"]["request_id"])
        except (KeyError, TypeError):
            raise HTTPException(404, "This run has no retained review") from None

    @app.get("/api/runs/{run_id}/review")
    async def run_review(run_id: str):
        path = root(run_id)
        request_id = bound_request_id(path)
        try:
            return await review_detail(path, request_id)
        except Exception as exc:
            logger.warning("Review detail is unavailable (%s)", type(exc).__name__)
            raise HTTPException(409, "Review detail is unavailable") from None

    @app.get("/api/runs/{run_id}/review/evidence/{artifact_id:path}")
    async def run_evidence(run_id: str, artifact_id: str):
        path = root(run_id)
        request_id = bound_request_id(path)
        try:
            return await read_evidence(path, request_id, artifact_id)
        except Exception as exc:
            logger.warning("Evidence is unavailable (%s)", type(exc).__name__)
            raise HTTPException(409, "Evidence is unavailable for this review") from None

    @app.get("/api/runs/{run_id}/review/download/{artifact_id:path}")
    async def run_download(run_id: str, artifact_id: str):
        path = root(run_id)
        request_id = bound_request_id(path)
        try:
            body = await download_evidence(path, request_id, artifact_id)
        except Exception as exc:
            logger.warning("Evidence is unavailable (%s)", type(exc).__name__)
            raise HTTPException(409, "Evidence is unavailable for this review") from None
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", artifact_id)
        return Response(body, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{safe}"',
                                 "X-Content-Type-Options": "nosniff"})

    @app.get("/runs/{run_id}/review", response_class=HTMLResponse)
    async def review_deep_link(run_id: str):
        path = root(run_id)
        summary = read_json(path / "summary.json")
        request_id = bound_request_id(path)
        evidence = []
        try:
            detail = await review_detail(path, request_id)
            evidence = detail.get("action", {}).get("evidence") or []
        except Exception:
            detail = None
        rows = "".join(
            f"<tr><td>{_escape(item.get('artifact_id'))}</td>"
            f"<td><code>{_escape(item.get('sha256'))}</code></td>"
            f"<td>{_escape(item.get('byte_size'))}</td>"
            f"<td><a href=\"/api/runs/{_escape(run_id)}/review/evidence/"
            f"{_escape(item.get('artifact_id'))}\">inspect text</a> · "
            f"<a href=\"/api/runs/{_escape(run_id)}/review/download/"
            f"{_escape(item.get('artifact_id'))}\">download</a></td></tr>"
            for item in evidence)
        body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Review · {_escape(run_id)}</title>
<style>body{{font:15px/1.6 system-ui;max-width:1000px;margin:40px auto;padding:0 24px}}
table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:8px;
border-bottom:1px solid #ccc}}code{{word-break:break-all}}</style></head><body>
<h1>Local review deep link</h1>
<p>Run <code>{_escape(run_id)}</code> · phase <code>{_escape(summary.get('phase'))}</code>
· request <code>{_escape(request_id)}</code></p>
<p>This is a local deep link. The upstream authorization receipt is presented separately
and its signed bytes are never modified.</p>
<table><thead><tr><th>Artifact</th><th>SHA-256</th><th>Bytes</th><th>Actions</th></tr></thead>
<tbody>{rows or '<tr><td colspan="4">No bound evidence.</td></tr>'}</tbody></table>
<p><a href="/">Back to the lab</a></p></body></html>"""
        return HTMLResponse(body)

    return app


def _escape(value: object) -> str:
    text = str(value if value is not None else "")
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))
