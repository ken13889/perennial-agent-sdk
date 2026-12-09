"""Lab runner: seeds a workspace, drives the SDK, force-stops after N compactions,
then verifies and publishes a machine-readable report for the UI.

Run with:  python -m harness.runner
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from perennial_agent import AgentSDK, ToolContext, ToolResult
from perennial_agent import schema as s
from perennial_agent.json_logging import JsonEventFormatter

from .async_tools import build_skills as build_async_skills
from .async_tools import build_tools as build_async_tools
from .async_tools import wrap_executor
from .settings import LabSettings, build_sdk_config
from .token_counter import ServerTokenCounter
from .verification import build_report, render_markdown

log = logging.getLogger("lab.runner")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temporary.replace(path)


class JsonlWriter:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._handle = path.open("a", encoding="utf-8", buffering=1)
        self._lock = asyncio.Lock()

    async def write(self, record: dict[str, Any]) -> None:
        payload = {"ts": time.time(), **record}
        line = json.dumps(payload, ensure_ascii=False, default=str)
        async with self._lock:
            self._handle.write(line + "\n")
            self._handle.flush()

    def close(self) -> None:
        try:
            self._handle.close()
        except OSError:
            pass


class ExecutorClient:
    """Application-owned tool callbacks backed by the lab executor container."""

    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def _dispatch(self, name: str, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        response = await self.client.post(
            self.base_url + "/" + name,
            json={"arguments": arguments, "context": asdict(context)},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"executor returned HTTP {response.status_code}")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise RuntimeError("executor returned an invalid payload")
        return ToolResult(data["content"], bool(data.get("is_error", False)))

    async def run_command(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        return await self._dispatch("run_command", arguments, context)

    async def execute_skill(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        return await self._dispatch("execute_skill", arguments, context)

    async def verify_project(self) -> dict[str, Any]:
        """Final verification through the executor (restores spec tests first)."""
        response = await self.client.post(self.base_url + "/verify_project", timeout=320)
        if response.status_code >= 400:
            raise RuntimeError(f"executor returned HTTP {response.status_code}")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise RuntimeError("executor returned an invalid payload")
        return data

    async def run_direct(self, command: str, timeout: float = 300) -> dict[str, Any]:
        context = ToolContext(
            conversation_id="lab-smoke",
            run_id="lab-smoke",
            message_id=0,
            call_id="smoke",
            idempotency_key=f"smoke:{time.time_ns()}",
        )
        response = await self.client.post(
            self.base_url + "/run_command",
            json={
                "arguments": {"command": command, "timeout_seconds": timeout},
                "context": asdict(context),
            },
        )
        if response.status_code >= 400:
            raise RuntimeError(f"executor returned HTTP {response.status_code}")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise RuntimeError("executor returned an invalid payload")
        return data


async def recover_pending_tools(
    sdk: AgentSDK,
    settings: LabSettings,
    http: httpx.AsyncClient,
    writer: JsonlWriter,
) -> int:
    """Resolve tools interrupted by the forced stop, using the executor's durable cache.

    The SDK intentionally leaves an external action 'uncertain' when its HTTP call is
    cancelled. The host is responsible for confirming or rejecting the outcome. This
    demonstrates the documented resolve_tool recovery path instead of editing rows.
    """
    def operation(conn: Any) -> list[dict[str, Any]]:
        query = (
            select(s.tool_executions)
            .where(
                s.tool_executions.c.conversation_id == settings.conversation_id,
                s.tool_executions.c.status != "completed",
            )
            .order_by(s.tool_executions.c.assistant_message_id, s.tool_executions.c.ordinal)
        )
        return [dict(row) for row in conn.execute(query).mappings()]

    pending = await sdk.store.call(operation, write=False)
    recovered = 0
    for tool in pending:
        cached: dict[str, Any] | None = None
        try:
            response = await http.get(settings.executor_url + "/idempotency/" + tool["key"], timeout=5)
            if response.status_code == 200:
                value = response.json()
                if isinstance(value, dict) and isinstance(value.get("content"), str):
                    cached = value
        except Exception:
            cached = None
        if cached is not None:
            result = ToolResult(cached["content"], bool(cached.get("is_error", False)))
            source = "executor idempotency cache"
        else:
            result = ToolResult(
                "The run was force-stopped before this tool call had a confirmed result. "
                "The executor cache has no outcome. Inspect the workspace/index before retrying; "
                "do not assume the side effect happened.",
                True,
            )
            source = "host force-stop, no confirmed result"
        try:
            await sdk.resolve_tool(settings.conversation_id, tool["key"], result)
            recovered += 1
            await writer.write(
                {
                    "type": "phase",
                    "phase": "tool_recovered",
                    "tool": tool["name"],
                    "previous_status": tool["status"],
                    "source": source,
                }
            )
            log.info("tool_recovered name=%s status=%s source=%s", tool["name"], tool["status"], source)
        except Exception as exc:
            log.warning("tool_recovery_failed name=%s error=%s", tool["name"], type(exc).__name__)
            await writer.write(
                {
                    "type": "phase",
                    "phase": "tool_recovery_failed",
                    "tool": tool["name"],
                    "error": type(exc).__name__,
                }
            )
    return recovered


from .protocol import COMPLETE_FAIL, COMPLETE_OK, CONTINUATION_MARKER


@dataclass
class RunState:
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)
    stop_reason: str = ""
    compactions: int = 0
    cancelled: bool = False
    agent_error: str | None = None
    agent_result: dict[str, Any] | None = None
    task_complete_seen: bool = False
    task_complete_at: float | None = None
    completion_attempts: int = 0
    completion_failures: int = 0
    nudges: int = 0
    resumes: int = 0


def setup_logging(settings: LabSettings) -> None:
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    file_handler = logging.FileHandler(settings.runner_log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.handlers[:] = [stream, file_handler]

    sdk_logger = logging.getLogger("perennial_agent")
    sdk_logger.setLevel(logging.INFO)
    sdk_stream = logging.StreamHandler(sys.stdout)
    sdk_stream.setFormatter(JsonEventFormatter())
    sdk_file = logging.FileHandler(settings.sdk_log_file, encoding="utf-8")
    sdk_file.setFormatter(JsonEventFormatter())
    sdk_logger.handlers[:] = [sdk_stream, sdk_file]
    sdk_logger.propagate = False


def seed_workspace(settings: LabSettings) -> None:
    workspace = settings.workspace_dir
    workspace.mkdir(parents=True, exist_ok=True)
    existing = [child for child in workspace.iterdir() if child.name != ".gitkeep"]
    if settings.reset_workspace:
        for child in existing:
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError:
                log.warning("workspace_cleanup_failed name=%s", child.name)
        shutil.copytree(settings.seed_dir, workspace, dirs_exist_ok=True)
        log.info("workspace_seeded mode=reset")
    elif not existing:
        shutil.copytree(settings.seed_dir, workspace, dirs_exist_ok=True)
        log.info("workspace_seeded mode=empty")
    else:
        # Keep the agent's work. A previous copytree(dirs_exist_ok=True) silently
        # overwrote the finished project with seed files; never do that again.
        log.info("workspace_kept files=%s", len(existing))
    # The task text is always refreshed; it is instructions, not agent output.
    shutil.copy2(settings.task_file, workspace / "TASK.md")
    settings.control_dir.mkdir(parents=True, exist_ok=True)
    settings.stop_file.unlink(missing_ok=True)
    (settings.data_dir / "executor").mkdir(parents=True, exist_ok=True)


def current_payload(settings: LabSettings, status: str, **extra: Any) -> dict[str, Any]:
    return {
        "run_id": settings.run_id,
        "run_dir": str(settings.run_dir),
        "events_file": str(settings.events_file),
        "report_file": str(settings.report_file),
        "workspace": str(settings.workspace_dir),
        "conversation_id": settings.conversation_id,
        "started_at": extra.pop("started_at", None),
        "status": status,
        "model_mode": settings.model_mode,
        "summary_mode": settings.summary_mode,
        **extra,
    }


class EventRecorder:
    def __init__(self, sdk: AgentSDK, settings: LabSettings, writer: JsonlWriter, state: RunState) -> None:
        self.sdk = sdk
        self.settings = settings
        self.writer = writer
        self.state = state
        self.conversation_id = settings.conversation_id

    async def record(self, event: Any) -> None:
        await self.writer.write(
            {
                "type": "event",
                "seq": event.id,
                "kind": event.kind,
                "data": event.data,
                "run_id": event.run_id,
                "created_at": event.created_at,
            }
        )
        try:
            if event.kind == "compaction_completed":
                await self._compaction_completed(event)
            elif event.kind == "model.generation.completed":
                await self._model_turn(event)
            elif event.kind in {"tool.completed", "tool.failed"}:
                await self._tool_result(event)
        except Exception as exc:
            log.warning("event_enrichment_failed kind=%s error=%s", event.kind, type(exc).__name__)

    async def _compaction_completed(self, event: Any) -> None:
        self.state.compactions += 1
        summary_id = event.data.get("summary_id")
        summary = await self.sdk.store.get_summary(summary_id) if isinstance(summary_id, str) else None
        await self.writer.write(
            {
                "type": "summary",
                "index": self.state.compactions,
                "summary_id": summary_id,
                "through_id": event.data.get("through_id"),
                "mode": event.data.get("mode"),
                "estimated_tokens_before": event.data.get("estimated_tokens_before"),
                "estimated_tokens_after": event.data.get("estimated_tokens_after"),
                "text": summary["text"] if summary else None,
            }
        )
        log.info(
            "compaction_completed count=%s target=%s stop_mode=%s through_id=%s",
            self.state.compactions,
            self.settings.stop_after_compactions,
            self.settings.stop_mode,
            event.data.get("through_id"),
        )
        if (
            self.settings.stop_mode == "compactions"
            and self.state.compactions >= self.settings.stop_after_compactions
            and not self.state.stop_requested.is_set()
        ):
            self.state.stop_reason = "compaction_limit"
            self.state.stop_requested.set()

    async def _model_turn(self, event: Any) -> None:
        message_id = event.data.get("message_id")
        if not isinstance(message_id, int):
            return
        rows = await self.sdk.store.read_messages(self.conversation_id, message_id, message_id)
        if not rows:
            return
        message = rows[0]
        calls = []
        for call in message.tool_calls:
            function = call.get("function") if isinstance(call, dict) else {}
            calls.append(
                {
                    "name": function.get("name"),
                    "arguments": str(function.get("arguments", ""))[:800],
                }
            )
        await self.writer.write(
            {
                "type": "model_turn",
                "message_id": message_id,
                "finish_reason": message.finish_reason,
                "content": message.content[:1200],
                "reasoning": message.reasoning[:1200],
                "tool_calls": calls,
            }
        )

    async def _tool_result(self, event: Any) -> None:
        message_id = event.data.get("message_id")
        if not isinstance(message_id, int):
            return
        rows = await self.sdk.store.read_messages(self.conversation_id, message_id, message_id)
        if not rows:
            return
        message = rows[0]
        await self.writer.write(
            {
                "type": "tool_result",
                "message_id": message_id,
                "name": event.data.get("name"),
                "is_error": event.data.get("is_error"),
                "result_chars": event.data.get("result_chars"),
                "content": message.content[:2000],
            }
        )
        await self._completion_signal(event, message)

    async def _completion_signal(self, event: Any, message: Any) -> None:
        """Detect the lab's completion marker and automatic-continuation nudges."""
        content = message.content or ""
        if self.settings.stop_mode == "task_complete":
            if content.startswith(COMPLETE_OK):
                self.state.completion_attempts += 1
                if not self.state.task_complete_seen:
                    self.state.task_complete_seen = True
                    self.state.task_complete_at = time.time()
                log.info("task_complete accepted attempt=%s", self.state.completion_attempts)
                if not self.state.stop_reason:
                    self.state.stop_reason = "task_complete"
                await self.writer.write(
                    {"type": "phase", "phase": "task_complete_accepted", "message_id": message.id}
                )
            elif content.startswith(COMPLETE_FAIL):
                self.state.completion_attempts += 1
                self.state.completion_failures += 1
                log.info("task_complete rejected attempt=%s", self.state.completion_attempts)
                await self.writer.write(
                    {"type": "phase", "phase": "task_complete_rejected", "message_id": message.id}
                )
        if content.startswith(CONTINUATION_MARKER):
            self.state.nudges += 1
            log.info("continuation_nudge issued count=%s", self.state.nudges)
            await self.writer.write(
                {"type": "phase", "phase": "continuation_nudge", "message_id": message.id}
            )


async def watch_events(sdk: AgentSDK, settings: LabSettings, recorder: EventRecorder) -> None:
    try:
        async for event in sdk.as_owner("local-lab").events(settings.conversation_id, after=0, follow=True):
            await recorder.record(event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("event_watcher_failed error=%s", type(exc).__name__)


async def watch_control(settings: LabSettings, state: RunState, done: asyncio.Event) -> None:
    while not done.is_set():
        if settings.stop_file.exists():
            try:
                payload = json.loads(settings.stop_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = {}
            state.stop_reason = str(payload.get("reason") or "ui_stop")
            state.stop_requested.set()
            return
        try:
            await asyncio.wait_for(done.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            continue


async def watch_wallclock(settings: LabSettings, state: RunState, done: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(done.wait(), timeout=settings.max_wall_seconds)
    except asyncio.TimeoutError:
        state.stop_reason = state.stop_reason or "wallclock_limit"
        state.stop_requested.set()


async def drain_embeddings(sdk: AgentSDK, settings: LabSettings, writer: JsonlWriter) -> bool:
    """Wait until the durable embedding queue is empty, bounded by a timeout."""
    deadline = time.time() + settings.embedding_drain_seconds
    last: dict[str, Any] = {}
    while time.time() < deadline:
        try:
            last = await sdk.store.memory_stats(settings.conversation_id)
        except Exception:
            return False
        jobs = last.get("jobs") or {}
        pending = int(jobs.get("pending", 0)) + int(jobs.get("running", 0))
        if pending == 0:
            await writer.write(
                {
                    "type": "phase",
                    "phase": "embeddings_drained",
                    "chunks": last.get("chunks"),
                    "dense_ready": last.get("dense_ready"),
                }
            )
            return True
        await asyncio.sleep(2)
    log.warning("embedding_drain_timeout pending=%s", last.get("jobs"))
    return False


async def watch_completion_grace(settings: LabSettings, state: RunState, done: asyncio.Event) -> None:
    """After an accepted completion, allow a final answer but not an endless loop."""
    while not done.is_set():
        if (
            settings.stop_mode == "task_complete"
            and state.task_complete_seen
            and state.task_complete_at is not None
            and not state.stop_requested.is_set()
            and time.time() - state.task_complete_at > settings.task_complete_grace_seconds
        ):
            state.stop_reason = "task_complete_grace"
            state.stop_requested.set()
            return
        try:
            await asyncio.wait_for(done.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            continue


async def open_agent(
    settings: LabSettings,
    http: httpx.AsyncClient,
    executor: ExecutorClient,
    writer: JsonlWriter,
) -> AgentSDK:
    config = build_sdk_config(settings)
    counter = ServerTokenCounter(
        settings.tokenizer_url,
        # The local llama-server is a good proxy tokenizer when it is running. When it
        # is not (hosted model, no local server), the fallback must not be the SDK's
        # pessimistic bytes/4: that would compact at a fraction of the configured
        # window. 3.6 bytes/token is close to a real BPE tokenizer on code and prose.
        fallback_bytes_per_token=float(os.getenv("LAB_TOKENIZER_BYTES_PER_TOKEN", "3.6")),
    )
    last_error: Exception | None = None
    for attempt in range(1, 61):
        # Fake-delay tools exist only in the lab: they make supervised execution
        # observable against a real model without changing the SDK.
        lab_tools = build_async_tools(executor)
        lab_skills = build_async_skills()
        # Artificial delay so some commands cross the foreground threshold.
        callbacks = wrap_executor(executor)
        sdk = AgentSDK(
            config,
            run_command=callbacks.run_command,
            execute_skill=callbacks.execute_skill,
            token_counter=counter,
            tools=lab_tools,
            skills=lab_skills,
        )
        try:
            await sdk.__aenter__()
            # Surface the counting mode: real tokens from the model, or the byte fallback.
            probe = [{"role": "user", "content": "tokenizer probe"}]
            counted = counter.count(probe)
            estimate = int(len(json.dumps(probe).encode()) / 4)
            source = "model" if counter._server_ok else "byte-fallback"
            await writer.write(
                {
                    "type": "phase",
                    "phase": "tokenizer_ready",
                    "attempt": attempt,
                    "source": source,
                    "probe_tokens": counted,
                    "probe_estimate": estimate,
                    "context_window": settings.context_window,
                }
            )
            log.info(
                "tokenizer_ready source=%s probe_tokens=%s context_window=%s",
                source,
                counted,
                settings.context_window,
            )
            sdk._lab_token_counter = counter  # closed in the finally block below
            return sdk
        except Exception as exc:
            last_error = exc
            await sdk.close()
            log.warning("service_init_retry attempt=%s error=%s", attempt, type(exc).__name__)
            await writer.write(
                {"type": "phase", "phase": "services_waiting", "attempt": attempt, "error": type(exc).__name__}
            )
            await asyncio.sleep(2)
    counter.close()
    raise RuntimeError("services did not become ready") from last_error


async def amain() -> int:
    settings = LabSettings.from_env()
    started_at = time.time()
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(settings)
    seed_workspace(settings)
    writer = JsonlWriter(settings.events_file)
    state = RunState()
    done = asyncio.Event()

    metadata = {
        "run_id": settings.run_id,
        "conversation_id": settings.conversation_id,
        "started_at": started_at,
        "model_mode": settings.model_mode,
        "summary_mode": settings.summary_mode,
        "stop_after_compactions": settings.stop_after_compactions,
        "stop_mode": settings.stop_mode,
        "task_complete_grace_seconds": settings.task_complete_grace_seconds,
        "context_window": settings.context_window,
        "max_output_tokens": settings.max_output_tokens,
        "summary_output_tokens": settings.summary_output_tokens,
        "compaction_ratio": settings.compaction_ratio,
        "safety_tokens": settings.safety_tokens,
        "history_search": settings.history_search,
        "required_files": list(settings.required_files),
    }
    _write_json(settings.metadata_file, metadata)
    _write_json(
        settings.data_dir / "current.json",
        current_payload(settings, "starting", started_at=started_at, metadata=metadata),
    )
    await writer.write({"type": "phase", "phase": "starting", "metadata": metadata})
    log.info("lab_run_started run_id=%s mode=%s summary_mode=%s", settings.run_id, settings.model_mode, settings.summary_mode)

    loop = asyncio.get_running_loop()

    def request_stop(reason: str) -> None:
        if not state.stop_requested.is_set():
            state.stop_reason = state.stop_reason or reason
            state.stop_requested.set()

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop, f"signal_{sig.name.lower()}")
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    report: dict[str, Any] = {}
    gateway_stats: dict[str, Any] | None = None
    smoke_test: dict[str, Any] | None = None
    status: dict[str, Any] | None = None
    sdk: AgentSDK | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(320, connect=10)) as http:
        executor = ExecutorClient(http, settings.executor_url)
        try:
            sdk = await open_agent(settings, http, executor, writer)
        except Exception as exc:
            report = {
                "run_id": settings.run_id,
                "conversation_id": settings.conversation_id,
                "status": "failed",
                "ok": False,
                "task_ok": False,
                "modes": {"model": settings.model_mode, "summary": settings.summary_mode},
                "started_at": started_at,
                "finished_at": time.time(),
                "duration_seconds": round(time.time() - started_at, 2),
                "stop": {"reason": "service_init_failed", "cancelled": False,
                         "requested_after_compactions": settings.stop_after_compactions,
                         "compactions_observed": 0},
                "agent": {"error": f"{type(exc).__name__}: {exc}"},
                "checks": [{"id": "services_ready", "ok": False, "severity": "required",
                            "detail": f"{type(exc).__name__}: {exc}"}],
                "warnings": [],
                "metrics": {}, "summaries": [], "summary_attempts": [],
                "events": {"total": 0, "by_kind": {}, "failures": [], "paused": []},
                "tools": {"counts": {}, "unfinished": []},
                "memory": {}, "workspace": {}, "smoke_test": None, "gateway": None,
                "last_summary": {"summary_id": None, "through_id": None, "text": None},
            }
            _write_json(settings.report_file, report)
            settings.report_markdown_file.write_text(render_markdown(report), encoding="utf-8")
            await writer.write({"type": "phase", "phase": "services_failed", "error": type(exc).__name__})
            await writer.write({"type": "report", "report": report})
            _write_json(
                settings.data_dir / "current.json",
                current_payload(settings, "failed", started_at=started_at, finished_at=time.time(),
                                errors=[f"{type(exc).__name__}: {exc}"]),
            )
            writer.close()
            return 1
        recorder = EventRecorder(sdk, settings, writer, state)
        watcher = asyncio.create_task(watch_events(sdk, settings, recorder), name="event-watcher")
        control = asyncio.create_task(watch_control(settings, state, done), name="control-watcher")
        wallclock = asyncio.create_task(watch_wallclock(settings, state, done), name="wallclock-watcher")
        grace = asyncio.create_task(
            watch_completion_grace(settings, state, done), name="completion-grace-watcher"
        )
        try:
            await writer.write({"type": "phase", "phase": "agent_starting"})
            task_text = settings.task_file.read_text(encoding="utf-8")
            agent_task = asyncio.create_task(
                sdk.as_owner("local-lab").run(settings.conversation_id, task_text, request_id=settings.run_id,
                        history_search=settings.history_search),
                name="agent-run",
            )
            stop_wait = asyncio.create_task(state.stop_requested.wait(), name="stop-wait")
            finished, _ = await asyncio.wait(
                {agent_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED
            )

            # A step-limit pause is normal for a long build; continue it with the SDK's
            # documented resume path instead of reporting a premature stop.
            resumes = 0
            while (
                agent_task in finished
                and not state.stop_requested.is_set()
                and resumes < settings.max_resumes
            ):
                try:
                    result = agent_task.result()
                except (asyncio.CancelledError, Exception):
                    break
                if result.status != "paused" or result.reason != "step_limit":
                    break
                resumes += 1
                state.resumes = resumes
                log.info("resuming_after_step_limit count=%s steps=%s", resumes, result.steps)
                await writer.write(
                    {
                        "type": "phase",
                        "phase": "resume_after_step_limit",
                        "count": resumes,
                        "steps_so_far": result.steps,
                    }
                )
                agent_task = asyncio.create_task(
                    sdk.as_owner("local-lab").resume(settings.conversation_id), name=f"agent-resume-{resumes}"
                )
                finished, _ = await asyncio.wait(
                    {agent_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED
                )

            stop_wait.cancel()
            if agent_task in finished:
                try:
                    result = agent_task.result()
                    state.agent_result = asdict(result)
                    await writer.write(
                        {
                            "type": "phase",
                            "phase": "agent_finished",
                            "status": result.status,
                            "steps": result.steps,
                            "content": result.content[:1200],
                        }
                    )
                except asyncio.CancelledError:
                    state.cancelled = True
                except Exception as exc:
                    state.agent_error = f"{type(exc).__name__}: {exc}"
                    await writer.write(
                        {"type": "phase", "phase": "agent_failed", "error": type(exc).__name__, "message": str(exc)[:500]}
                    )
            else:
                state.cancelled = True
                await writer.write(
                    {"type": "phase", "phase": "stopping", "reason": state.stop_reason or "stop_requested"}
                )
                agent_task.cancel()
                try:
                    await agent_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    state.agent_error = f"{type(exc).__name__}: {exc}"

            # The SDK leaves a cancelled external action uncertain. Resolve it through
            # the documented host recovery path, using the executor's durable cache.
            try:
                recovered = await recover_pending_tools(sdk, settings, http, writer)
                if recovered:
                    await writer.write({"type": "phase", "phase": "tools_recovered", "count": recovered})
            except Exception as exc:
                log.warning("tool_recovery_phase_failed error=%s", type(exc).__name__)
            # Give the event watcher time to persist the final cancellation/summary events.
            await asyncio.sleep(1.5)
            try:
                status = await sdk.as_owner("local-lab").status(settings.conversation_id)
            except Exception as exc:
                log.warning("status_unavailable error=%s", type(exc).__name__)
            try:
                response = await http.get(settings.gateway_url + "/stats", timeout=5)
                gateway_stats = response.json() if response.status_code == 200 else {"error": f"HTTP {response.status_code}"}
            except Exception as exc:
                gateway_stats = {"error": type(exc).__name__}

            await writer.write({"type": "phase", "phase": "verifying"})
            # Dense indexing is asynchronous by design. Wait (bounded) so the report
            # reflects a settled index instead of a mid-drain snapshot.
            try:
                drained = await drain_embeddings(sdk, settings, writer)
                if not drained:
                    log.warning("embedding_drain_timeout")
            except Exception as exc:
                log.warning("embedding_drain_failed error=%s", type(exc).__name__)
            try:
                smoke = await executor.verify_project()
                smoke_test = {
                    "content": str(smoke.get("content", ""))[:12000],
                    "is_error": bool(smoke.get("is_error")),
                    "exit_code": smoke.get("exit_code"),
                    "timed_out": smoke.get("timed_out"),
                    "elapsed_seconds": smoke.get("elapsed_seconds"),
                    "spec_tests": smoke.get("spec_tests"),
                }
                tampered = (smoke.get("spec_tests") or {})
                if tampered.get("modified") or tampered.get("removed"):
                    await writer.write(
                        {
                            "type": "phase",
                            "phase": "spec_tests_restored",
                            "modified": tampered.get("modified"),
                            "removed": tampered.get("removed"),
                        }
                    )
            except Exception as exc:
                smoke_test = {"content": f"Smoke test could not run: {exc}", "is_error": True, "exit_code": None}

            try:
                report = await build_report(
                    sdk,
                    settings,
                    started_at=started_at,
                    stop_reason=state.stop_reason or ("agent_finished" if not state.cancelled else "unknown"),
                    compactions_observed=state.compactions,
                    agent_result=state.agent_result,
                    agent_error=state.agent_error,
                    cancelled=state.cancelled,
                    gateway_stats=gateway_stats,
                    smoke_test=smoke_test,
                    task_complete_seen=state.task_complete_seen,
                    completion_attempts=state.completion_attempts,
                    completion_failures=state.completion_failures,
                    nudges=state.nudges,
                )
            except Exception as exc:
                log.exception("report_failed")
                report = {
                    "run_id": settings.run_id,
                    "conversation_id": settings.conversation_id,
                    "status": "failed",
                    "ok": False,
                    "task_ok": False,
                    "modes": {"model": settings.model_mode, "summary": settings.summary_mode},
                    "started_at": started_at,
                    "finished_at": time.time(),
                    "duration_seconds": round(time.time() - started_at, 2),
                    "stop": {"reason": state.stop_reason, "cancelled": state.cancelled,
                             "requested_after_compactions": settings.stop_after_compactions,
                             "compactions_observed": state.compactions},
                    "agent": {"error": state.agent_error, "result": state.agent_result},
                    "checks": [{"id": "report_built", "ok": False, "severity": "required",
                                "detail": f"{type(exc).__name__}: {exc}"}],
                    "warnings": [],
                    "metrics": {},
                    "summaries": [],
                    "summary_attempts": [],
                    "events": {"total": 0, "by_kind": {}, "failures": [], "paused": []},
                    "tools": {"counts": {}, "unfinished": []},
                    "memory": {},
                    "workspace": {},
                    "smoke_test": smoke_test,
                    "gateway": gateway_stats,
                    "last_summary": {"summary_id": None, "through_id": None, "text": None},
                }
            _write_json(settings.report_file, report)
            settings.report_markdown_file.write_text(render_markdown(report), encoding="utf-8")
            await writer.write(
                {
                    "type": "phase",
                    "phase": "done",
                    "ok": bool(report.get("ok")),
                    "task_ok": bool(report.get("task_ok")),
                    "duration_seconds": report.get("duration_seconds"),
                }
            )
            _write_json(
                settings.data_dir / "current.json",
                current_payload(
                    settings,
                    "done" if report.get("ok") else "failed",
                    started_at=started_at,
                    finished_at=time.time(),
                    conversation_status=status,
                    ok=bool(report.get("ok")),
                    task_ok=bool(report.get("task_ok")),
                ),
            )
            await writer.write({"type": "report", "report": report})
            log.info(
                "lab_run_finished ok=%s task_ok=%s compactions=%s reason=%s report=%s",
                report.get("ok"),
                report.get("task_ok"),
                state.compactions,
                state.stop_reason,
                settings.report_file,
            )
        finally:
            done.set()
            watcher.cancel()
            control.cancel()
            wallclock.cancel()
            grace.cancel()
            await asyncio.gather(watcher, control, wallclock, grace, return_exceptions=True)
            if sdk is not None:
                await sdk.close()
                counter = getattr(sdk, "_lab_token_counter", None)
                if counter is not None:
                    counter.close()
            for sig in installed_signals:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            writer.close()

    if report.get("ok"):
        return 0
    return 0 if not settings.strict else 1


def main() -> int:
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
