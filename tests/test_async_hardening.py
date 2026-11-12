"""Regression tests for the audited failure modes.

Each test pins a specific defect that was reproduced during the audit, so a future
change cannot silently reintroduce it. They use scripted models, controllable events,
and fake adapters: nothing here depends on a live model or a real backend.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import Field

from continuum_agent import (
    Completion,
    ToolResult,
    ToolSpec,
)
from continuum_agent.errors import ConversationBusy
from continuum_agent.execution import (
    decode_cursor,
    decode_offset_cursor,
    encode_cursor,
    encode_offset_cursor,
)
from continuum_agent.tools import Arguments
from continuum_agent.types import AdapterStatus, RemoteOperation
from tests.helpers import ScriptedModel, tool_completion
from tests.test_async_jobs import async_config, required_jobs, sdk_for, until


class Args(Arguments):
    label: str = Field(default="x", min_length=1)


# -- F02: cancellation must reach the backend --------------------------------- #
class TerminableAdapter:
    """A backend that records whether it was really asked to stop."""

    name = "fake-terminable"

    def __init__(self, *, confirm: bool = True) -> None:
        self.confirm = confirm
        self.cancel_calls = 0
        self.state = "running"
        self.started = asyncio.Event()

    async def start(self, arguments, controller):
        self.started.set()
        return RemoteOperation(operation_id="op-1")

    async def status(self, operation):
        return AdapterStatus(state=self.state)

    async def cancel(self, operation):
        self.cancel_calls += 1
        self.state = "cancelled" if self.confirm else "running"
        return AdapterStatus(state=self.state)

    async def reconnect(self, operation):
        return operation


class UnterminableAdapter(TerminableAdapter):
    """A backend with no way to confirm termination."""

    name = "fake-unterminable"

    async def cancel(self, operation):  # pragma: no cover - must never be called
        raise AssertionError("cancel must not be invoked on an uncancellable backend")

    def __delattr__(self, item):  # pragma: no cover
        super().__delattr__(item)


async def test_sdk_cancellation_calls_the_backend_and_confirms_it(config):
    """A stored `cancelled` state must mean the backend was actually asked."""
    adapter = TerminableAdapter()
    spec = ToolSpec(name="job", description="d", arguments=Args, handler=None,
                    background_supported=True, adapter=adapter)
    model = ScriptedModel([
        tool_completion("job", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(adapter.started.wait(), timeout=2)
        run_result = await asyncio.wait_for(task, timeout=3)
        job_id = (await required_jobs(sdk, run_result.run_id))[0]
        cancelled = await sdk.as_owner("test-owner").cancel_job("c", job_id)
        assert cancelled["cancellation"] in {"requested", "confirmed"}
        # The confirmation is what makes the state honest; it must come from the backend.
        final = await until(state_is(sdk, job_id, "cancelled"))
        assert final, "a confirmable backend must reach the cancelled state"
        assert adapter.cancel_calls >= 1, "sdk.cancel_job must invoke adapter.cancel"
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert job["cancel_confirmed"] is True
        assert job["side_effects_certain"] is True


async def _job_state(sdk, job_id, expected):
    job = await sdk.as_owner("test-owner").get_job("c", job_id)
    return job if job and job["state"] == expected else None


def state_is(sdk, job_id, expected):
    async def check():
        return await _job_state(sdk, job_id, expected)
    return check


def _dispatched(event: asyncio.Event):
    async def check():
        return event.is_set()
    return check


async def test_backend_that_cannot_confirm_is_uncertain_not_cancelled(config):
    """A false confirmation is worse than an honest uncertainty."""
    class NoCancelAdapter:
        name = "no-cancel"

        def __init__(self):
            self.started = asyncio.Event()

        async def start(self, arguments, controller):
            self.started.set()
            return RemoteOperation(operation_id="op-2")

        async def status(self, operation):
            return AdapterStatus(state="running")

        async def reconnect(self, operation):
            return operation

    adapter = NoCancelAdapter()
    spec = ToolSpec(name="stuck", description="d", arguments=Args, handler=None,
                    background_supported=True, adapter=adapter)
    model = ScriptedModel([
        tool_completion("stuck", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config, heartbeat_seconds=0.05), model,
                       tools=[spec]) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(adapter.started.wait(), timeout=2)
        run_result = await asyncio.wait_for(task, timeout=3)
        job_id = (await required_jobs(sdk, run_result.run_id))[0]
        await sdk.as_owner("test-owner").cancel_job("c", job_id)
        settled = await until(state_is(sdk, job_id, "uncertain"))
        assert settled, "an unconfirmable cancellation must be recorded as uncertain"
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert job["cancel_confirmed"] is False
        assert job["side_effects_certain"] is False


# -- F13: backend verdicts survive persistence -------------------------------- #
async def test_adapter_uncertain_state_is_preserved(config):
    class UncertainAdapter:
        name = "uncertain"

        async def start(self, arguments, controller):
            return RemoteOperation(operation_id="op-3")

        async def status(self, operation):
            return AdapterStatus(state="uncertain", content="backend disagrees",
                                 is_error=True)

        async def reconnect(self, operation):
            return operation

    spec = ToolSpec(name="maybe", description="d", arguments=Args, handler=None,
                    background_supported=True, adapter=UncertainAdapter())
    model = ScriptedModel([
        tool_completion("maybe", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await until(lambda: _job_state(sdk, job_id, "uncertain"))
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        # The audit found this collapsed into `failed` with certainty asserted.
        assert job["state"] == "uncertain"
        assert job["side_effects_certain"] is False


# -- F04: the deadline is a real bound ---------------------------------------- #
async def test_short_deadline_times_out_instead_of_running_to_completion(config):
    async def handler(arguments, controller):
        await asyncio.sleep(0.5)
        return "finished anyway"

    spec = ToolSpec(name="slow", description="d", arguments=Args, handler=handler,
                    background_supported=True, execution_timeout_seconds=0.15)
    model = ScriptedModel([
        tool_completion("slow", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await until(state_is(sdk, job_id, "uncertain"), timeout=3), (
            "a 0.15s deadline must stop a 0.5s handler")
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert job["error_type"] == "ExecutionTimeout"


# -- F16: the effective registry is an allowlist ------------------------------ #
async def test_hidden_job_tools_cannot_be_called(config):
    spec = ToolSpec(name="visible", description="d", arguments=Args,
                    handler=lambda a, c: "ok", background_supported=True)
    model = ScriptedModel([
        # `cleanup_background_jobs` is not exposed with allow_model_cleanup=False.
        tool_completion("cleanup_background_jobs", {}, "c1"),
        Completion("done"),
        Completion("done"),
    ])
    tuned = async_config(config, allow_model_cleanup=False)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        payload = json.loads(replies[-1].content) if replies[-1].content.strip().startswith("{") else {
            "content": replies[-1].content}
        text = json.dumps(payload)
        assert "not available" in replies[-1].content or "not available" in text
        assert "archived" not in text


async def test_unknown_tool_name_is_rejected_without_side_effects(config):
    calls = []

    async def handler(arguments, controller):
        calls.append(1)
        return "ran"

    spec = ToolSpec(name="real", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("not_registered", {"label": "a"}, "c1"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        assert calls == [], "an unregistered name must never reach a handler"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert "not available" in replies[-1].content


# -- F19: foreground-only capability never promotes --------------------------- #
async def test_foreground_only_tool_is_never_handed_off(config):
    async def handler(arguments, controller):
        await asyncio.sleep(0.2)
        return "inline result"

    spec = ToolSpec(name="inline", description="d", arguments=Args, handler=handler,
                    background_supported=False)
    model = ScriptedModel([
        tool_completion("inline", {"label": "a"}, "c1"),
        Completion("done"),
    ])
    # A yield threshold far below the handler duration would have promoted it.
    tuned = async_config(config, foreground_yield_after_seconds=0.01)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies[-1].content == "inline result", "the caller must get the result"
        jobs, _ = await sdk.store.list_jobs("c", view="archived", limit=10)
        stats = await sdk.store.job_stats("c")
        assert stats["by_state"].get("running", 0) == 0
        assert jobs == []


# -- F01/F09/F10: result accounting ------------------------------------------- #
async def test_oversized_result_reports_explicit_contract_failure(config):
    body = "HEAD" + ("M" * 4000) + "UNIQUE-TAIL"
    async def handler(arguments, controller):
        return body

    spec = ToolSpec(name="big", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("big", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, max_result_bytes=1024, default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        raw = await sdk.store.get_job("c", job_id)
        assert raw["state"] == "failed"
        assert raw["error_type"] == "ResultTooLarge"
        assert "ResultTooLarge" in raw["result"]
        assert raw["result_truncated"] is False
        # The host can read the complete payload through the public API.
        page = await sdk.as_owner("test-owner").get_job("c", job_id, max_chars=100000)
        assert "ResultTooLarge" in page["result"]


async def test_sparse_ranges_do_not_count_as_full_retrieval(config):
    async def handler(arguments, controller):
        return "0123456789"

    spec = ToolSpec(name="digits", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("digits", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        # Two ends, eight unread characters in the middle.
        await sdk.store.acknowledge_retrieval("c", job_id, start_char=0, end_char=1,
                                              model_message_id=None)
        await sdk.store.acknowledge_retrieval("c", job_id, start_char=9, end_char=10,
                                              model_message_id=None)
        assert (await sdk.as_owner("test-owner").get_job("c", job_id))["retrieved"] is False, (
            "min-start/max-end is not contiguous coverage")
        await sdk.store.acknowledge_retrieval("c", job_id, start_char=1, end_char=9,
                                              model_message_id=None)
        assert (await sdk.as_owner("test-owner").get_job("c", job_id))["retrieved"] is True


async def test_preview_delivery_does_not_acknowledge_the_tail(config):
    async def handler(arguments, controller):
        return "S" * 3000

    spec = ToolSpec(name="long", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("long", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, result_preview_chars=256)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        assert await until(has_automatic_delivery(sdk, job_id), timeout=3)
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert job["retrieved"] is False, (
            "a rendered preview must not mark the unread tail retrieved")
        # Cleanup must therefore refuse it.
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == []


async def _has_automatic_delivery(sdk, job_id):
    rows = await sdk.store.recorded_deliveries("c", job_id)
    return any(row["kind"] == "automatic" for row in rows)


def has_automatic_delivery(sdk, job_id):
    async def check():
        return await _has_automatic_delivery(sdk, job_id)
    return check


async def test_cleanup_refuses_a_job_with_no_authoritative_copy(config):
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="copy", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("copy", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == []
        await sdk.as_owner("test-owner").acknowledge_job_result("c", job_id)
        assert job_id in (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id],
                                                 older_than_seconds=0))["archived"]


# -- F15: a chatty subprocess cannot deadlock on its own pipe ------------------ #
async def test_subprocess_adapter_drains_large_output_while_running(tmp_path):
    """A child that outwrites the OS pipe buffer must still finish."""
    import sys

    from examples.subprocess_adapter import SubprocessAdapter

    script = tmp_path / "chatty.py"
    script.write_text(
        "import sys\n"
        "chunk = 'x' * 65536\n"
        "for _ in range(48):\n"          # ~3 MB, far past any pipe buffer
        "    sys.stdout.write(chunk)\n"
        "sys.stdout.write('TAIL-MARKER')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    adapter = SubprocessAdapter([sys.executable, str(script)], max_output_chars=4096)
    try:
        operation = await adapter.start({}, _NullController())
        status = None
        for _ in range(300):
            status = await adapter.status(operation)
            if status.state != "running":
                break
            await asyncio.sleep(0.02)
        assert status is not None and status.state == "completed", (
            "the adapter must not block on a child that fills the pipe")
        assert "TAIL-MARKER" in (status.content or ""), (
            "the bounded buffer must keep the end of the output")
        assert len(status.content or "") < 20000, "output must stay bounded"
    finally:
        await adapter.close()


class _NullController:
    job_id = "test-job"
    idempotency_key = "test-key"
    attempt = 1
    deadline = None

    @property
    def cancel_requested(self) -> bool:
        return False

    def raise_if_cancelled(self) -> None:
        return None

    async def report_progress(self, **_kwargs) -> None:
        return None


# -- F12: an uncertain outcome never loops ------------------------------------ #
async def test_uncertain_outcome_is_notified_once_and_pauses_for_the_host(config):
    """An uncertain result can never become retrieved, so re-pushing it is futile."""
    class UncertainAdapter:
        name = "uncertain-loop"

        async def start(self, arguments, controller):
            return RemoteOperation(operation_id="op-u")

        async def status(self, operation):
            return AdapterStatus(state="uncertain", content="backend disagrees")

        async def reconnect(self, operation):
            return operation

    spec = ToolSpec(name="maybe", description="d", arguments=Args, handler=None,
                    background_supported=True, adapter=UncertainAdapter())
    model = ScriptedModel([
        tool_completion("maybe", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"), Completion("final"),
        Completion("final"), Completion("final"),
    ])
    async with sdk_for(async_config(config, scheduler_poll_seconds=0.01), model,
                       tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await until(state_is(sdk, job_id, "uncertain"))

        async def settled() -> bool:
            # "Settled" means the wakeup was retired, not merely that it is not due yet:
            # a deferred retry is absent from the due list while still being owed.
            current = await sdk.store.conversation("c")
            work = await sdk.store.pending_work("c")
            retired = (work is None
                       or int(work["pending_revision"]) <= int(work["handled_revision"]))
            return current["status"] == "paused" and retired

        assert await until(settled, timeout=20), (
            "uncertain work must settle rather than stay auto-resumable")
        messages = await sdk.store.read_messages("c")
        announcements = [
            m for m in messages
            if m.raw.get("sdk_generated") == "background_job_result"
            and job_id in (m.raw.get("job_ids") or [])
        ]
        assert len(announcements) == 1, (
            f"an uncertain outcome must be announced exactly once, got {len(announcements)}")
        conversation = await sdk.store.conversation("c")
        assert conversation["status"] == "paused"


@pytest.mark.parametrize("finish_reason,expected,usage", [
    ("length", "output_budget_exhausted", {"completion_tokens": 4096}),
    ("length", "model_stalled", None),
    ("stop", "model_stalled", None),
])
async def test_consecutive_unusable_responses_pause_instead_of_looping(
        config, finish_reason, expected, usage):
    """A looping model must not be prompted forever.

    Three shapes matter and they need different handling. A truncated response that
    *reports* spending its output budget means the budget is too small. An empty `length`
    with no reported usage is what a front end returns when it answers on the model's
    behalf (the lab gateway does exactly this), and an empty `stop` is a hosted-endpoint
    glitch. The live lab produced 518 continuation prompts from a looping model, and a
    single empty `stop` killed a 30-step build before these were bounded. None may fail
    the run outright, none may loop without a bound, and the reason must name the cause: a
    host that retries `model_stalled` when the budget is the problem burns the same
    generations again, while stopping early on a synthetic continuation aborts healthy
    work.
    """
    unusable = [Completion("", finish_reason=finish_reason, usage=usage) for _ in range(10)]
    model = ScriptedModel(unusable)
    tuned = config.model_copy(update={
        "agent": config.agent.model_copy(update={"max_stalled_responses": 2,
                                                 "max_truncated_responses": 2})})
    async with sdk_for(tuned, model) as sdk:
        # A distinct conversation: the system prompt is a function of the enabled tool
        # surface, so reusing another test's id would be rejected by design.
        result = await sdk.as_owner("test-owner").run(f"stalled-{finish_reason}-{expected}", "task")
    assert result.status == "paused"
    assert result.reason == expected, (
        f"a looping model must pause with the cause, got {result.reason!r}")


async def test_truncation_streak_is_bounded_tighter_than_empty_responses(config):
    """A truncation that spent the budget costs a full generation, so its bound bites first.

    The live variant run produced eight consecutive 8192-token generations that emitted
    nothing before the generic bound fired. The default truncation bound is deliberately
    lower than the empty-response bound, and the reminder must name the output limit
    instead of suggesting an unspecified "different action".
    """
    spent = {"completion_tokens": config.agent.max_output_tokens}
    model = ScriptedModel([Completion("", finish_reason="length", usage=spent)
                           for _ in range(10)])
    async with sdk_for(config, model) as sdk:
        result = await sdk.as_owner("test-owner").run("truncated-bound", "task")
        assert result.reason == "output_budget_exhausted"
        assert len(model.calls) == config.agent.max_truncated_responses, (
            f"expected {config.agent.max_truncated_responses} attempts, got {len(model.calls)}")
        assert (config.agent.max_truncated_responses
                < config.agent.max_stalled_responses), "the truncation bound must be tighter"
        messages = await sdk.store.read_messages("truncated-bound")
    reminders = [m for m in messages
                 if m.raw.get("sdk_generated") == "truncated_response_continuation"]
    assert reminders, "a truncation stall must be told the output limit was hit"
    assert "output limit" in reminders[0].content


async def test_unreported_output_usage_is_not_called_a_truncation(config):
    """A `length` turn with no reported usage must not be diagnosed as truncation.

    This is the exact shape a lab gateway returns for a synthetic continuation: empty
    content, `finish_reason="length"`, usage zeros. Counting it as budget exhaustion
    stopped a healthy run after three nudges — the expensive direction of this guess.
    """
    model = ScriptedModel([Completion("", finish_reason="length") for _ in range(10)])
    async with sdk_for(config, model) as sdk:
        result = await sdk.as_owner("test-owner").run("unknown-usage", "task")
        assert result.reason == "model_stalled"
        assert len(model.calls) == config.agent.max_stalled_responses
        messages = await sdk.store.read_messages("unknown-usage")
    kinds = {m.raw.get("sdk_generated") for m in messages}
    assert "truncated_response_continuation" not in kinds


# -- F17: an automatic resume revalidates under the lease --------------------- #
@pytest.mark.parametrize("pause_reason", ["step_limit", "awaiting_reconciliation",
                                          "awaiting_result_read"])
async def test_automatic_resume_refuses_a_run_paused_for_another_reason(config, pause_reason):
    """Only a background wait is auto-resumable.

    A step limit, an unknown external outcome, and unread required results all need the
    host: auto-resuming would reset the budget, retry an unknown side effect, or keep
    prompting past work the model already ignored.
    """
    model = ScriptedModel([])
    async with sdk_for(async_config(config), model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "req-1")
        await sdk.store.set_run_waiting(lease, run["id"], reason=pause_reason,
                                        required_jobs=[])
        await sdk.store.set_run_status(lease, run["id"], "paused", reason=pause_reason)
        await sdk.store.release(lease)
        # A wakeup that arrives after the run changed reason must not resume it.
        result = await sdk._with_runner("c", None, None, automatic=True)
        assert result.status == "paused"
        assert result.reason in {"not_resumable", "not_paused"}
        current = await sdk.store.get_run(run["id"])
        assert current["status"] == "paused"


# -- F20: a callback can opt in to the controller, and the context stays JSON-safe - #
async def test_tool_context_stays_json_serializable_for_callbacks(config, tmp_path):
    """A live controller must never end up inside application data.

    A real run failed every job with "Object of type AsyncJobController is not JSON
    serializable" because the controller was injected into ``ToolContext``. Hosts log
    and transmit that object, so it must remain plain data.
    """
    async def executor(arguments, context):
        # Exactly what an application does with a context.
        json.dumps({"conversation": context.conversation_id,
                    "key": context.idempotency_key,
                    "execution": context.execution})
        return "ok"

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "c1"),
                           Completion("done")])
    async with sdk_for(async_config(config), model) as sdk:
        sdk.callbacks["run_command"] = executor
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies[-1].content == "ok", (
            "a JSON-safe ToolContext must still let the callback run")


async def test_callback_that_declares_three_parameters_receives_the_controller(config):
    """The opt-in path: a third positional parameter yields the controller."""
    observed: dict[str, object] = {}

    async def executor(arguments, context, controller):
        observed["job_id"] = getattr(controller, "job_id", None)
        observed["context_json"] = json.dumps({"key": context.idempotency_key})
        return "ok"

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "c1"),
                           Completion("done")])
    async with sdk_for(async_config(config), model) as sdk:
        sdk.callbacks["run_command"] = executor
        await sdk.as_owner("test-owner").run("c", "task")
        assert observed["job_id"], "the declared third parameter must be the controller"
        assert observed["context_json"]


# -- F21: cursors ------------------------------------------------------------- #
def test_job_cursor_preserves_precision():
    cursor = encode_cursor((1700000000.1234567, "abc"))
    assert decode_cursor(cursor) == (1700000000.1234567, "abc")


def test_malformed_cursors_are_safe():
    assert decode_cursor("bogus") is None
    assert decode_cursor("NaN|") is None
    assert decode_cursor("") is None
    assert decode_offset_cursor("NaN|") == 0
    assert decode_offset_cursor("Infinity|") == 0
    assert decode_offset_cursor("bogus") == 0
    assert decode_offset_cursor(encode_offset_cursor(42)) == 42


# -- F22: notices name exactly the jobs they link ----------------------------- #
async def test_notice_links_only_the_jobs_it_names(config):
    async def handler(arguments, controller):
        return "ok"

    spec = ToolSpec(name="many", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    calls = [tool_completion("many", {"label": str(i), "execution_mode": "background"},
                             f"c{i}") for i in range(10)]
    model = ScriptedModel([*calls, Completion("note"), Completion("final"),
                           Completion("final"), Completion("final")])
    tuned = async_config(config, default_delivery="notifications",
                         max_running_jobs=12, max_running_jobs_per_conversation=12)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        jobs = (await required_jobs(sdk, result.run_id))
        for job_id in jobs:
            await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        notices = await until(notices_now(sdk))
        named: set[str] = set()
        linked: set[str] = set()
        for message in notices:
            job_ids = message.raw.get("job_ids") or []
            named.update(job_ids)
            # Text, metadata, and links must describe the same subset: a job the notice
            # does not name must never be recorded as notified, or it will be silently
            # suppressed forever.
            for job_id in job_ids:
                assert job_id in message.content, (
                    f"notice metadata names {job_id} but the text does not")
                rows = await sdk.store.recorded_deliveries("c", job_id)
                if any(row["kind"] == "notice" for row in rows):
                    linked.add(job_id)
        assert linked <= named, "a job may only be recorded as notified if it was named"
        # Every job that got a notice row was named at least once; jobs that were never
        # named may still be pending, which is the correct outcome.
        for job_id in linked:
            assert job_id in named


async def _notices(sdk):
    messages = await sdk.store.read_messages("c")
    return [m for m in messages if m.raw.get("sdk_generated") == "background_job_notice"]


def notices_now(sdk):
    async def check():
        return await _notices(sdk)
    return check


# -- F14: bounded shutdown ---------------------------------------------------- #
async def test_shutdown_is_bounded_even_when_a_handler_ignores_cancellation(config):
    release = asyncio.Event()

    async def handler(arguments, controller):
        while not release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                # A handler that suppresses cancellation must not hang shutdown.
                continue
        return "done"

    spec = ToolSpec(name="stubborn", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("stubborn", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, shutdown_grace_seconds=0.05)
    sdk = sdk_for(tuned, model, tools=[spec])
    await sdk.__aenter__()
    result = await sdk.as_owner("test-owner").run("c", "task")
    job_id = (await required_jobs(sdk, result.run_id))[0]
    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.wait_for(sdk.close(), timeout=5)
    elapsed = loop.time() - started
    release.set()
    assert elapsed < 4.0, f"close() took {elapsed:.1f}s with a {0.05}s grace period"
    # The abandoned job must be recorded as unknown, not left silently `running`: the
    # shutdown settlement has to present the claim generation or the fence rejects it.
    from continuum_agent.store import Store
    with pytest.raises(RuntimeError, match="closing"):
        await sdk.store.get_job("c", job_id)
    reader = Store(config.database)
    try:
        raw = await reader.get_job("c", job_id)
        assert raw is not None and raw["state"] == "uncertain", (
            "an abandoned execution must be recorded as uncertain at shutdown")
    finally:
        await reader.close()


# -- F03: a new request is never answered by another request's result ---------- #
async def test_new_user_message_is_not_replaced_by_a_scheduler_resume(config):
    """A new request must be rejected explicitly, never answered by another result.

    The audit found `run(conversation, new_message)` returning the *scheduler's* run
    result, silently discarding the new user text. Only an equivalent `resume()` may
    join, because that is the same request.

    The lease is held explicitly rather than by a live run: a real run returns as soon
    as its tool round is answered, so relying on it made the race non-deterministic.
    """
    model = ScriptedModel([])
    async with sdk_for(async_config(config), model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        held = await sdk.store.acquire("run:c", 30)
        assert held is not None, "the lease must be held to simulate a concurrent run"

        # Simulate the internal race: the scheduler is already resuming this run.
        pending: asyncio.Future = asyncio.get_running_loop().create_future()
        sdk._scheduler_runs["c"] = pending

        # A new message is a different request: rejected explicitly, never answered by
        # the scheduler's result.
        with pytest.raises(ConversationBusy):
            await sdk.as_owner("test-owner").run("c", "second task")
        messages = await sdk.store.read_messages("c")
        assert not any(m.content == "second task" for m in messages), (
            "a rejected request must not be persisted as if it had run")

        # An equivalent resume *is* the same request, so it may join that in-flight one.
        join_task = asyncio.create_task(
            sdk._with_runner("c", None, None, join_scheduler=True))
        await asyncio.sleep(0.01)
        assert not join_task.done(), "the resume must be waiting on the scheduler"
        from continuum_agent.sdk import RunResult
        pending.set_result(RunResult("c", "run-x", "paused", "", None, 1,
                                     "awaiting_background_jobs"))
        joined = await asyncio.wait_for(join_task, timeout=2)
        assert joined.run_id == "run-x"
        await sdk.store.release(held)


# -- F11: never-dispatched work is recovered ---------------------------------- #
async def test_never_dispatched_work_is_recovered(config):
    dispatched = asyncio.Event()

    async def handler(arguments, controller):
        dispatched.set()
        return "recovered result"

    spec = ToolSpec(name="late", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("late", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        sdk._scheduler = None
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        # Simulate a crash that left a registered-but-never-started row behind.
        raw = await sdk.store.get_job("c", job_id)
        await sdk.store.settle_job(job_id, raw["owner"] or "x", None,
                                   state="completed", content="done")
        await _reset_to_queued(sdk, job_id)
        recovered = await sdk.supervisor.reconcile_expired()
        assert job_id in recovered["recovered"]
        assert await until(_dispatched(dispatched)), (
            "a never-dispatched record must actually be relaunched")


async def _reset_to_queued(sdk, job_id):
    from continuum_agent import schema as s
    await sdk.store.call(lambda conn: conn.execute(
        s.async_jobs.update().where(s.async_jobs.c.id == job_id).values(
            state="queued", owner=None, started_at=None, attempts=0, lease_until=0,
            finished_at=None, result=None, result_bytes=0, retrieved_at=None,
            claim_generation=1)))


# -- F24: an owed event is never erased by retention -------------------------- #
async def test_purge_refuses_a_job_with_an_unpublished_event(pytestconfig):
    """Retention must not delete the row that still owes an observer event."""
    import tempfile

    from continuum_agent import DatabaseConfig, SDKConfig
    from continuum_agent import schema as s
    from continuum_agent.store import Store

    tmp = tempfile.mkdtemp()
    config = SDKConfig(database=DatabaseConfig(url=f"sqlite:///{tmp}/a.db",
                                              auto_migrate=True))
    store = Store(config.database)
    try:
        await store.migrate()
        await store.create_conversation("c", "system", owner_id="test-owner")
        lease = await store.acquire("run:c", 30)
        run = await store.start_run(lease, "c", "task", "req")
        await store.record_completion(lease, "c", run["id"], tool_completion("t", {}, "call1"))
        execution = (await store.pending_tools(run["id"]))[0]
        job = await store.register_execution(
            lease, "c", run_id=run["id"], execution_key=execution["key"], tool_name="t",
            arguments={}, requested_mode="background", timeout_seconds=5)
        claimed = await store.claim_job(job["id"], "owner", 30)
        await store.settle_job(
            job["id"], "owner", int(claimed["claim_generation"]),
            state="completed", content="payload")
        await store.acknowledge_retrieval("c", job["id"], start_char=0, end_char=7,
                                         model_message_id=None)
        await store.finish_tool(lease, execution["key"], ToolResult("payload"))
        await store.materialize_job_archive(lease, "c", job["id"])
        await store.archive_jobs("c", [job["id"]])
        # The completion event has not been published yet.
        assert (await store.purge_archived_jobs(older_than_seconds=0))["purged"] == []
        assert await store.get_job("c", job["id"]) is not None
        # Re-read after claiming so each row carries its live owner, generation and
        # retry_at: publish_outbox_event is fenced on all three.
        await store.claim_outbox("owner")
        rows = await store.call(lambda conn: [dict(r) for r in conn.execute(
            s.async_job_outbox.select()).mappings()], write=False)
        for row in rows:
            await store.publish_outbox_event(row)
        purged = await store.purge_archived_jobs(older_than_seconds=0)
        assert job["id"] in purged["purged"]
        assert purged["by_conversation"]["c"] == 1
    finally:
        await store.close()


# -- F26: cleanup semantics --------------------------------------------------- #
async def test_zero_age_cleanup_actually_runs(config):
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="zero", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("zero", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, retrieved_retention_seconds=3600,
                         default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        await sdk.as_owner("test-owner").acknowledge_job_result("c", job_id)
        # The 1h default would refuse this; an explicit zero must mean "now".
        assert job_id in (await sdk.as_owner("test-owner").cleanup_jobs("c", older_than_seconds=0))["archived"]


# -- F06: a stale claim cannot settle ----------------------------------------- #
async def test_stale_claim_generation_cannot_overwrite_the_outcome(config):
    from continuum_agent import schema as s
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="stale", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("stale", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    tuned = async_config(config, default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        owner = (await sdk.store.get_job("c", job_id))["owner"]
        # A successor claimed the job, so an old attempt must be rejected.
        await sdk.store.call(lambda conn: conn.execute(
            s.async_jobs.update().where(s.async_jobs.c.id == job_id).values(
                state="running", owner=owner, claim_generation=99)))
        settled = await sdk.store.settle_job(
            job_id, owner, 98, state="completed", content="late overwrite")
        assert settled is None, "a stale generation must not settle the job"
        assert (await sdk.store.get_job("c", job_id))["result"] != "late overwrite"


# -- F28: registration contracts ---------------------------------------------- #
def test_adapter_only_tool_registration_is_allowed():
    spec = ToolSpec(name="adapter_only", description="d", arguments=Args,
                    handler=None, adapter=TerminableAdapter())
    assert spec.handler is None and spec.adapter is not None


def test_tool_without_handler_or_adapter_is_rejected():
    with pytest.raises(ValueError):
        ToolSpec(name="empty", description="d", arguments=Args, handler=None)


def test_provider_incompatible_tool_name_is_rejected():
    for bad in ("tool.name", "tool name", "x" * 65, "tòol"):
        with pytest.raises(ValueError):
            ToolSpec(name=bad, description="d", arguments=Args, handler=lambda a, c: "ok")
