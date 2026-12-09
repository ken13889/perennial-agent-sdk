"""Deterministic lifecycle tests for supervised tool execution.

These use scripted models and controllable futures/events. Nothing sleeps for the
real 30-second threshold: the configuration lowers it to milliseconds, and completion
is triggered by an explicit event so the ordering is reproducible.
"""
from __future__ import annotations

import asyncio
import json
import sys

import pytest
from pydantic import Field

from perennial_agent import (
    AgentSDK,
    AsyncToolConfig,
    Completion,
    JobLogPage,
    SkillSpec,
    ToolPending,
    ToolSpec,
)
from perennial_agent import schema as s
from perennial_agent.tools import Arguments
from tests.helpers import (
    FakeEmbedder,
    FakeIndex,
    ScriptedModel,
    TestCounter,
    code_of,
    job_call,
    job_entry,
    tool_completion,
)


class SlowArgs(Arguments):
    label: str = Field(default="x", min_length=1)


class FastArgs(Arguments):
    label: str = Field(default="x", min_length=1)


def async_config(config, **updates):
    values = dict(
        enabled=True,
        unread_grace_turns=0,
        # A threshold measured in tens of milliseconds is a race against the machine, not
        # a behaviour: dispatch and settlement perform several durable writes, so a
        # trivial handler could hand off on a loaded database. Tests that assert a
        # synchronous reply get a threshold that only genuinely slow work exceeds; tests
        # that assert handoff use a handler that actually outlives it.
        foreground_yield_after_seconds=1.0,
        # These tests exercise every mode, including the one offered only on request.
        model_modes=("foreground", "background", "detached"),
        execution_timeout_seconds=5,
        scheduler_poll_seconds=0.01,
        wait_default_seconds=1,
        wait_max_seconds=2,
        heartbeat_seconds=0.05,
        shutdown_grace_seconds=1,
        result_preview_chars=2048,
    )
    values.update(updates)
    return config.model_copy(update={"async_tools": AsyncToolConfig(**values)})


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


async def required_jobs(sdk, run_id):
    """The durable dependency list is authoritative, regardless of list views."""
    state = await sdk.store.run_async_state(run_id)
    pending = list((state or {}).get("required_jobs") or [])
    if pending:
        return pending
    run = await sdk.store.get_run(run_id)
    rows, _ = await sdk.store.list_jobs(run["conversation_id"], view="all", limit=100)
    return [row["id"] for row in rows if row["run_id"] == run_id]


async def until(predicate, *, timeout=30.0, interval=0.01):  # noqa: ASYNC109 -- test polling budget
    """Poll a durable condition against a wall-clock budget.

    A fixed iteration count is not a budget: `asyncio.sleep(0.01)` is only a lower
    bound, so an iteration-bounded poll can expire in a fraction of the intended time
    and report a latency bug that does not exist. A scheduler retry is bounded by a
    retry interval, so the deadline must be expressed in seconds.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    result = await predicate()
    while not result and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(interval)
        result = await predicate()
    return result


async def _terminal(sdk, job_id, conversation_id="c"):
    """The job row once its execution outcome is durably terminal, else None."""
    job = await sdk.store.get_job(conversation_id, job_id)
    if job is None or job["state"] not in {"completed", "failed", "cancelled"}:
        return None
    return job


async def _lease_free(store, conversation_id="c"):
    """Whether the run lease is no longer held by a live owner.

    A previous SDK releases the lease as it closes. Waiting for that release is a
    bounded, durable condition; assuming it already happened turned a slow release into
    a spurious `ConversationBusy` from the next client.
    """
    return not (await store.lease_status("run:" + conversation_id))["live"]


async def _stop_scheduler(sdk) -> None:
    """Stop the SDK's background scheduler without closing the instance."""
    scheduler = getattr(sdk, "_scheduler", None)
    if scheduler is None:
        return
    scheduler.cancel()
    await asyncio.gather(scheduler, return_exceptions=True)
    sdk._scheduler = None


async def async_state_report(sdk, run_id, conversation_id="c"):
    """Failure diagnostics for scheduling assertions."""
    conversation = await sdk.store.conversation(conversation_id)
    state = await sdk.store.run_async_state(run_id)
    pending = await sdk.store.pending_work_conversations()
    messages = await sdk.store.read_messages(conversation_id)
    trail = [(m.id, m.role, m.raw.get("sdk_generated"), m.finish_reason)
             for m in messages]
    jobs = [await sdk.store.get_job(conversation_id, job_id)
            for job_id in list((state or {}).get("required_jobs") or [])]
    return (f"conversation_status={conversation.get('status')} "
            f"active_run={conversation.get('active_run_id')} state={state} "
            f"pending_work={pending} messages={trail} "
            f"jobs={[(j or {}).get('job_id', '')[:8] + ':' + (j or {}).get('state', '') for j in jobs]}")


async def test_fast_foreground_tool_returns_one_normal_reply(config):
    """A fast call must not produce an envelope or a duplicate delivery."""
    calls = []

    async def handler(arguments, controller):
        calls.append(arguments["label"])
        return f"done {arguments['label']}"

    spec = ToolSpec(name="quick", description="d", arguments=FastArgs, handler=handler)
    model = ScriptedModel([
        tool_completion("quick", {"label": "a"}, "c1"),
        Completion("finished"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        assert calls == ["a"]
        messages = await sdk.store.read_messages("c")
        replies = [m for m in messages if m.role == "tool"]
        assert len(replies) == 1
        assert "done a" in replies[0].content
        assert "job_id" not in replies[0].content
        status = await sdk.as_owner("test-owner").status("c")
        assert status["jobs"]["by_state"].get("completed") == 1
        # A foreground result arrives in its own tool reply, so it counts as read.
        assert status["jobs"]["unretrieved"] == 0
        jobs = await sdk.as_owner("test-owner").jobs("c", view="terminal")
        assert len(jobs["jobs"]) == 1
        assert jobs["jobs"][0]["retrieved"] is True


async def test_slow_foreground_hands_off_and_handler_runs_once(config):
    release = asyncio.Event()
    started = asyncio.Event()
    attempts = []

    async def handler(arguments, controller):
        attempts.append(1)
        started.set()
        await release.wait()
        return "late result"

    spec = ToolSpec(name="slow", description="d", arguments=SlowArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("slow", {"label": "s"}, "c1"),
        Completion("I will continue"),
        Completion("final"),
    ])
    # handoff_mode="background": the run waits for the handed-off job (the default,
    # detached, is covered in test_detached_jobs).
    async with sdk_for(async_config(config, handoff_mode="background"), model, tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=2)
        # The tool reply is the handoff envelope, and the run must not finish while
        # required work is outstanding.
        first = await asyncio.wait_for(run_task, timeout=3)
        assert first.status == "paused"
        assert first.reason == "awaiting_background_jobs"
        messages = await sdk.store.read_messages("c")
        replies = [m for m in messages if m.role == "tool"]
        assert len(replies) == 1
        envelope = json.loads(replies[0].content)
        assert envelope["background_reason"] == "foreground_wait_exceeded"
        assert envelope["state"] in {"running", "queued"}
        assert envelope["job_id"] == "aaa", "the model names the job by its short code"
        job_id = await sdk.store.job_by_code("c", envelope["job_id"])
        assert attempts == [1]

        owner = sdk.as_owner("test-owner")
        listed = (await owner.jobs("c"))["jobs"][0]
        running = await owner.get_job("c", job_id)
        assert listed["state"] == running["state"] == "running"
        assert 0 < envelope["elapsed_seconds"] <= listed["elapsed_seconds"] <= running["elapsed_seconds"]

        release.set()
        job = await owner.wait_for_job("c", job_id, timeout_seconds=2)
        assert job["state"] == "completed"
        assert job["elapsed_seconds"] == round(job["finished_at"] - job["started_at"], 2)
        assert (await owner.get_job("c", job_id))["elapsed_seconds"] == job["elapsed_seconds"]
        assert attempts == [1], "the handler must not be re-invoked for the same execution"


async def test_explicit_background_returns_envelope_even_when_fast(config):
    calls = []

    async def handler(arguments, controller):
        calls.append(1)
        return "immediate"

    spec = ToolSpec(name="bg", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("bg", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("waiting"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status in {"paused", "completed"}
        messages = await sdk.store.read_messages("c")
        envelope = json.loads([m for m in messages if m.role == "tool"][0].content)
        assert envelope["background_reason"] == "requested"
        assert envelope["execution_mode"] == "background"
        assert envelope["state"] == "queued" and envelope["elapsed_seconds"] == 0.0
        assert calls == [1]


async def test_host_call_waits_for_the_sdks_own_scheduler_resume(config):
    """An internal scheduler race must not surface as ConversationBusy to the host.

    Two *host* calls stay mutually exclusive (see
    `test_second_runner_same_conversation_is_rejected`); only the SDK's own automatic
    resume is joined, because that collision is an implementation detail.
    """
    from perennial_agent.sdk import RunResult

    model = ScriptedModel([Completion("done")])
    async with sdk_for(config, model) as sdk:
        scheduled: asyncio.Future = asyncio.get_running_loop().create_future()
        sdk._scheduler_runs["c"] = scheduled
        joined = asyncio.create_task(
            sdk._with_runner("c", None, None, join_scheduler=True))
        # It must still be waiting, not raising ConversationBusy.
        await asyncio.sleep(0.05)
        assert not joined.done(), "the host call must join the scheduler resume"
        scheduled.set_result(RunResult("c", "run-1", "paused", "", None, 1,
                                       "awaiting_background_jobs"))
        result = await asyncio.wait_for(joined, timeout=2)
        assert result.run_id == "run-1"


async def test_mode_is_stripped_before_business_validation(config):
    received = {}

    async def handler(arguments, controller):
        received.update(arguments)
        return "ok"

    spec = ToolSpec(name="strip", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("strip", {"label": "z", "execution_mode": "foreground"}, "c1"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        assert received == {"label": "z"}


async def test_foreground_only_tool_rejects_background_without_side_effects(config):
    calls = []

    async def handler(arguments, controller):
        calls.append(1)
        return "ok"

    spec = ToolSpec(name="fg", description="d", arguments=FastArgs, handler=handler,
                    background_supported=False)
    model = ScriptedModel([
        tool_completion("fg", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert "foreground-only" in replies[0].content
        assert replies[0].raw.get("is_error") is True
        assert calls == [], "a rejected capability request must not run the handler"


async def test_skill_capability_is_resolved_per_name(config):
    calls = []

    async def handler(arguments, controller):
        calls.append(arguments)
        return "researched"

    skills = [SkillSpec(name="research", handler=handler, background_supported=True)]
    model = ScriptedModel([
        tool_completion("execute_skill", {"skill": "nonexistent", "arguments": {},
                                          "execution_mode": "background"}, "c1"),
        tool_completion("execute_skill", {"skill": "research", "arguments": {"topic": "t"},
                                          "execution_mode": "foreground"}, "c2"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config), model, skills=skills) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert "cannot run in the background" in replies[0].content
        # The skill handler receives the documented nested payload, unchanged.
        assert calls == [{"skill": "research", "arguments": {"topic": "t"}}]


async def test_disabled_background_still_uses_the_foreground_lifecycle(config):
    calls = []

    async def execute(arguments, context):
        calls.append(arguments)
        return "foreground ok"

    model = ScriptedModel([
        tool_completion("run_command", {"command": "ls"}, "c1"),
        Completion("done"),
    ])
    async with sdk_for(config, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        # Callbacks receive the validated business payload, including model defaults.
        assert calls == [{"command": "ls", "cwd": None, "timeout_seconds": 120}]
        names = [schema["function"]["name"] for schema in sdk.tool_schemas]
        assert names == ["search_history", "read_history", "read_tool_result", "run_command", "execute_skill"]
        # One contract: the orchestration argument is always present, even when this
        # deployment only accepts its foreground value.
        assert "execution_mode" in json.dumps(sdk.tool_schemas)


async def test_disabled_background_is_refused_without_running(config):
    calls = []

    async def execute(arguments, context):
        calls.append(arguments)
        return "must not run"

    model = ScriptedModel([
        tool_completion("run_command", {"command": "ls", "execution_mode": "background"},
                        "c1"),
        Completion("done"),
    ])
    async with sdk_for(config, model, run_command=execute) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert "Background execution is disabled" in replies[0].content
        assert replies[0].raw.get("is_error") is True
        assert calls == []


async def test_job_tools_are_exposed_only_when_enabled(config):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(async_config(config), model) as sdk:
        names = [schema["function"]["name"] for schema in sdk.tool_schemas]
        assert "background_jobs" in names
        assert "execution_mode" in json.dumps(
            [s for s in sdk.tool_schemas if s["function"]["name"] == "run_command"])
    model2 = ScriptedModel([Completion("done")])
    async with sdk_for(async_config(config, expose_job_tools=False, default_delivery="manual"), model2, partition="no-job-tools") as sdk:
        names = [schema["function"]["name"] for schema in sdk.tool_schemas]
        assert "background_jobs" not in names


async def test_a_job_status_returns_the_whole_result(config):
    calls = []

    async def handler(arguments, controller):
        calls.append(1)
        return "R" * 900

    spec = ToolSpec(name="big", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("big", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config, result_preview_chars=300), model,
                       tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        # `wait_for_job` is a bounded wait, not a promise; the handler is instant, but a
        # loaded machine can still return before the terminal write lands. Poll the
        # durable state so the rest of the test never depends on that timing.
        await until(lambda: _terminal(sdk, job_id), timeout=15)
        code = await code_of(sdk, job_id)
        # This client wrote the work; the *next* client must read it. Left running, this
        # scheduler would auto-resume the paused run itself and consume the scripted
        # responses that belong to the reader, making the assertions a race.
        await _stop_scheduler(sdk)

    # A second client resumes the paused run, which is the restart path a host uses.
    # The first client is closed so its scheduler cannot hold the conversation lease.
    model2 = ScriptedModel([
        job_call(code, "c2"),
        Completion("read"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config, result_preview_chars=300), model2,
                       tools=[spec]) as sdk2:
        # The reader drives the resume explicitly below. Left running, this client's own
        # scheduler would also claim the pending wakeup, so the two would alternate
        # ownership of the run lease and consume each other's scripted responses.
        await _stop_scheduler(sdk2)
        assert await until(lambda: _lease_free(sdk2.store), timeout=15), (
            "a previous owner must release the run lease",
            await sdk2.store.lease_status("run:c"))
        conversation = await sdk2.store.conversation("c")
        if conversation["active_run_id"]:
            continued = await sdk2.as_owner("test-owner").resume("c")
        else:
            continued = await sdk2.as_owner("test-owner").run("c", "read the earlier result")
        assert continued.status in {"paused", "completed"}
        replies = [m for m in await sdk2.store.read_messages("c") if m.role == "tool"]
        payload = job_entry(replies[-1].content)
        assert len(payload["result"]) == 900
        assert "next_cursor" not in payload
        # Every recorded range stays inside the payload it describes.
        for row in await sdk2.store.recorded_deliveries("c", job_id):
            assert row["end_char"] <= 900


@pytest.mark.parametrize("reader_mode", ["missing", "broken", "invalid", "timeout", "ready"])
async def test_pending_job_log_lookup_preserves_job_state(config, reader_mode, monkeypatch):
    if reader_mode == "timeout":
        monkeypatch.setattr("perennial_agent.sdk.JOB_LOG_READ_SECONDS", 0.01)

    async def run_command(arguments, context):
        return ToolPending("executor-operation")

    async def read_logs(operation, *, job_id, cursor, tail_lines, max_chars):
        assert operation.operation_id == "executor-operation"
        assert job_id == (await pending_job())["id"]
        assert tail_lines == 5
        if reader_mode == "broken":
            raise KeyError("private executor detail")
        if reader_mode == "invalid":
            return JobLogPage("x" * (max_chars + 1), "skip")
        if reader_mode == "timeout":
            await asyncio.Event().wait()
        return JobLogPage("first\n", "position") if cursor is None else JobLogPage("", "position")

    async def pending_job():
        jobs, _ = await sdk.store.list_jobs("c", view="active")
        return next((job for job in jobs if job["state"] == "pending"), None)

    async def ask_for_logs(messages):
        job = await until(pending_job)
        assert job
        return job_call(job["code"], "logs", view="logs", tail_lines=5)

    async def after_logs(messages):
        content = messages[-1]["content"]
        payload = job_entry(content)
        expected = {"missing": "unavailable", "broken": "read_failed", "invalid": "read_failed", "timeout": "read_failed",
                    "ready": "ok"}[reader_mode]
        assert payload["state"] == "pending"
        assert payload["logs"]["status"] == expected
        assert "private executor detail" not in content
        if reader_mode == "ready":
            assert payload["logs"]["text"] == "first\n"
            assert payload["logs"]["next_cursor"].startswith(payload["job_id"] + ":")
            return job_call(payload["job_id"], "more", view="logs", tail_lines=5,
                            cursor=payload["logs"]["next_cursor"])
        return Completion("Keep waiting")

    def after_cursor(messages):
        assert job_entry(messages[-1]["content"])["logs"] == {
            "status": "empty", "text": "", "next_cursor": job_entry(messages[-3]["content"])["logs"]["next_cursor"],
            "stream_closed": False, "truncated": False,
        }
        return Completion("Keep waiting")

    responses = [
        tool_completion("run_command", {"command": "build", "execution_mode": "background"}, "start"),
        ask_for_logs, after_logs,
    ]
    if reader_mode == "ready":
        responses.append(after_cursor)
    readers = {} if reader_mode == "missing" else {"run_command": read_logs}
    async with sdk_for(async_config(config), ScriptedModel(responses),
                       run_command=run_command, job_log_readers=readers) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "build")
        assert result.status == "paused"
        assert await pending_job()


async def test_handler_job_logs_do_not_acknowledge_the_final_result(config):
    handler_logs = {}

    async def handler(arguments, controller):
        handler_logs[controller.job_id] = "diagnostic output"
        return "authoritative outcome"

    async def read_logs(operation, *, job_id, cursor, tail_lines, max_chars):
        assert operation is None
        return JobLogPage(handler_logs[job_id], stream_closed=True)

    async def ask_for_logs(messages):
        envelope = json.loads(messages[-1]["content"])
        job_id = await sdk.store.job_by_code("c", envelope["job_id"])
        assert await until(lambda: _terminal(sdk, job_id))
        return job_call(envelope["job_id"], "logs", view="logs")

    async def ask_for_result(messages):
        payload = job_entry(messages[-1]["content"])
        assert payload["state"] == "completed"
        assert payload["logs"]["text"] == "diagnostic output"
        assert payload["elapsed_seconds"] == round(payload["finished_at"] - payload["started_at"], 2)
        assert "result" not in payload
        return job_call(payload["job_id"], "result")

    async def after_result(messages):
        payload = job_entry(messages[-1]["content"])
        assert payload["result"] == "authoritative outcome"
        assert not await sdk.store.recorded_deliveries("c", await sdk.store.job_by_code("c", payload["job_id"]))
        return Completion("Done")

    model = ScriptedModel([
        tool_completion("local_task", {"execution_mode": "background"}, "start"),
        ask_for_logs, ask_for_result, after_result,
    ])
    spec = ToolSpec("local_task", "Local task", FastArgs, handler, background_supported=True)
    async with sdk_for(async_config(config, default_delivery="manual"), model,
                       tools=[spec], job_log_readers={"local_task": read_logs}) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "run the task")
        assert result.status == "completed"
        job_id = next(iter(handler_logs))
        assert (await sdk.store.get_job("c", job_id))["retrieved_at"] is not None


async def test_subprocess_log_tail_is_available_before_exit_and_incremental():
    # Release the child explicitly after the first read to avoid a race with its exit.
    import tempfile
    from pathlib import Path

    from examples.subprocess_adapter import SubprocessAdapter
    from perennial_agent import AsyncJobController

    with tempfile.TemporaryDirectory() as directory:
        release = Path(directory) / "release"
        adapter = SubprocessAdapter([sys.executable, "-u", "-c",
                                    "import pathlib, sys, time\n"
                                    "print('first')\n"
                                    "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.01)\n"
                                    "print('second')", str(release)])
        operation = await adapter.start({}, AsyncJobController("job", "execution", 1))

        async def live_page():
            page = await adapter.read_logs(operation, job_id="job", cursor=None, tail_lines=100, max_chars=100)
            return page if page and "first" in page.text else None

        async def finished():
            status = await adapter.status(operation)
            return status if status.state == "completed" else None

        try:
            first = await until(live_page)
            assert first and first.text.splitlines() == ["first"] and not first.stream_closed
            release.touch()
            status = await until(finished)
            assert status and "first" in status.content and "second" in status.content
            final_page = await adapter.read_logs(operation, job_id="job", cursor=first.next_cursor,
                                                 tail_lines=100, max_chars=100)
            assert final_page and final_page.text.splitlines() == ["second"] and final_page.stream_closed
        finally:
            await adapter.close()


async def test_explicit_get_acknowledges_the_whole_inline_result(config):
    """Reading page one must not acknowledge characters the model never received."""
    async def handler(arguments, controller):
        return "R" * 900

    spec = ToolSpec(name="big", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("big", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    # manual delivery: nothing is pushed to the transcript, so coverage is driven purely
    # by the model's own reads.
    tuned = async_config(config, result_preview_chars=300, default_delivery="manual")
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        await until(lambda: _terminal(sdk, job_id), timeout=15)
        code = await code_of(sdk, job_id)
        # The reader below calls background_jobs itself; an auto-resume here would
        # answer that tool round with this client instead.
        await _stop_scheduler(sdk)

    model2 = ScriptedModel([
        job_call(code, "c2"),
        Completion("read"),
        Completion("final"),
    ])
    async with sdk_for(tuned, model2, tools=[spec]) as sdk2:
        # See the pagination test: the explicit resume below must be the only driver.
        await _stop_scheduler(sdk2)
        assert await until(lambda: _lease_free(sdk2.store), timeout=15), (
            "a previous owner must release the run lease",
            await sdk2.store.lease_status("run:c"))
        conversation = await sdk2.store.conversation("c")
        if conversation["active_run_id"]:
            await sdk2.as_owner("test-owner").resume("c")
        else:
            await sdk2.as_owner("test-owner").run("c", "read the earlier result")

        async def page_read():
            return [row for row in await sdk2.store.recorded_deliveries("c", job_id)
                    if row["retrieved_at"] is not None]

        acknowledged = await until(page_read)
        assert acknowledged, "the page that was returned must be acknowledged"
        assert all(row["end_char"] == 900 for row in acknowledged), (
            f"a page read acknowledged beyond the returned range: {acknowledged}")
        assert (await sdk2.as_owner("test-owner").get_job("c", job_id))["retrieved"] is True


async def test_cancellation_of_queued_and_running_jobs(config):
    release = asyncio.Event()
    started = asyncio.Event()
    observed_cancel = []

    async def handler(arguments, controller):
        started.set()
        while not release.is_set():
            if controller.cancel_requested:
                observed_cancel.append(True)
                controller.raise_if_cancelled()
            await asyncio.sleep(0.01)
        return "finished anyway"

    spec = ToolSpec(name="cancellable", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("cancellable", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=2)
        run = await asyncio.wait_for(run_task, timeout=3)
        assert run.status == "paused"
        job_id = (await required_jobs(sdk, run.run_id))[0]
        before = await sdk.as_owner("test-owner").cancel_job("c", job_id, "not needed")
        assert before["cancellation"] in {"requested", "confirmed"}
        for _ in range(200):
            if observed_cancel:
                break
            await asyncio.sleep(0.01)
        job = await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        assert job["state"] == "cancelled"
        release.set()


async def test_scheduler_resumes_the_paused_run_after_completion(config):
    """A durable wakeup must continue the same run without a host resume()."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def handler(arguments, controller):
        started.set()
        await release.wait()
        return "background payload"

    spec = ToolSpec(name="deferred", description="d", arguments=SlowArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("deferred", {"label": "s", "execution_mode": "background"}, "c1"),
        Completion("waiting for it"),
        Completion("used the result"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=2)
        first = await asyncio.wait_for(run_task, timeout=3)
        assert first.status == "paused" and first.reason == "awaiting_background_jobs"
        run_id = first.run_id
        release.set()
        # No explicit resume: the scheduler must notice the completion and continue.
        for _ in range(400):
            run = await sdk.store.get_run(run_id)
            if run["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        run = await sdk.store.get_run(run_id)
        assert run["status"] == "completed", f"run stayed {run['status']}"
        messages = await sdk.store.read_messages("c")
        assert any(m.raw.get("sdk_generated") == "background_delivery" for m in messages)
        assert any("background payload" in m.content for m in messages)
        # The batch was materialized once, not once per loop iteration.
        assert sum(m.role == "assistant" and m.raw.get("sdk_generated") == "background_delivery" for m in messages) == 1


async def test_automatic_resume_preserves_the_step_budget(config):
    """An automatic wakeup must not hand the run a fresh step allowance."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def handler(arguments, controller):
        started.set()
        await release.wait()
        return "late"

    spec = ToolSpec(name="budgeted", description="d", arguments=SlowArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("budgeted", {"label": "s", "execution_mode": "background"}, "c1"),
        Completion("waiting"),
        Completion("second"),
        Completion("third"),
    ])
    # max_steps=2: the original request plus one step. The automatic resume must not
    # restart the count, so the run pauses for the step limit instead of looping.
    tuned = config.model_copy(update={"agent": config.agent.model_copy(update={"max_steps": 2})})
    async with sdk_for(async_config(tuned), model, tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(run_task, timeout=3)
        run_id = (await sdk.store.conversation("c"))["active_run_id"]
        release.set()
        for _ in range(400):
            run = await sdk.store.get_run(run_id)
            if run["status"] != "running":
                break
            await asyncio.sleep(0.01)
        run = await sdk.store.get_run(run_id)
        assert run["status"] == "paused"
        # The point is the budget, not which pause reason wins the race: an automatic
        # wakeup must not grant extra model steps beyond max_steps.
        assert int(run["steps"]) <= 2


async def test_busy_lease_retains_the_wakeup_instead_of_losing_it(config):
    """A completion arriving while another runner holds the lease must not be dropped.

    Acknowledge-then-resume loses the wakeup exactly in the case the scheduler exists
    for: a live runner is busy. The work revision must survive for a later attempt.
    """
    async def handler(arguments, controller):
        return "done"

    spec = ToolSpec(name="busy", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("busy", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        # This test needs a *foreign* runner to hold the lease. The SDK's own scheduler
        # also wants it now that this conversation has pending work, so stop it first —
        # otherwise the acquisition is a race against the code under test.
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        sdk._scheduler = None
        rival = None
        deadline = asyncio.get_running_loop().time() + 5
        while rival is None and asyncio.get_running_loop().time() < deadline:
            rival = await sdk.store.acquire("run:c", 60)
            if rival is None:
                await asyncio.sleep(0.02)
        assert rival is not None
        try:
            work = await sdk.store.pending_work("c")
            if work is not None and int(work["pending_revision"]) > int(work["handled_revision"]):
                before = int(work["pending_revision"])
                # Force the scheduler's path for this revision.
                await sdk.store.ack_work("c", int(work["handled_revision"]))
                row = {**work, "handled_revision": int(work["handled_revision"])}
                await sdk._handle_work(row)
                after = await sdk.store.pending_work("c")
                assert int(after["handled_revision"]) <= before, (
                    "a busy lease must not acknowledge work it could not handle")
        finally:
            await sdk.store.release(rival)


async def test_retention_archives_retrieved_and_purges_expired(config):
    async def handler(arguments, controller):
        return "retained payload"

    spec = ToolSpec(name="kept", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("kept", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    # Zero retention windows make eligibility immediate and keep the test fast. Manual
    # delivery keeps the result unread until this test acknowledges it explicitly, and a
    # long sweep interval keeps the background scheduler from racing the assertions.
    tuned = async_config(config, retrieved_retention_seconds=0,
                         archived_retention_seconds=3600, default_delivery="manual",
                         reconcile_interval_seconds=3600)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)

        # Unread work is never archived, even with a zero retention window.
        await sdk.supervisor.run_retention()
        unread = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert unread is not None and unread["archived"] is False

        await sdk.as_owner("test-owner").acknowledge_job_result("c", job_id)
        outcome = await sdk.supervisor.run_retention()
        assert job_id in outcome["archived"]
        assert (await sdk.as_owner("test-owner").get_job("c", job_id))["archived"] is True

        # The archive window protects the row; a zero window purges it, and the
        # permanent transcript keeps the result either way.
        protected = await sdk.store.purge_archived_jobs(older_than_seconds=3600)
        assert job_id not in protected["purged"], "the 1h archive window must protect it"
        assert await sdk.as_owner("test-owner").get_job("c", job_id) is not None
        # Publication is a precondition for deleting the row: an unpublished outbox event
        # is durable intent, and the FK would cascade it away with the job. The store-level
        # guarantee is pinned in test_async_hardening.py; here we only publish and purge.
        await sdk.supervisor.publish_outbox()
        await sdk.store.purge_archived_jobs(older_than_seconds=0)
        # The scheduler's own sweep may have purged it first, so assert the end state.
        historical = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert historical["expired"] is True
        original = await sdk.store.read_messages("c", historical["history_message_id"], historical["history_message_id"])
        assert original[0].content == "retained payload"
        messages = await sdk.store.read_messages("c")
        assert any(m.role == "tool" for m in messages), "transcript must survive a purge"


async def test_retained_job_bound_refuses_admission(config):
    async def handler(arguments, controller):
        return "ok"

    spec = ToolSpec(name="bounded", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("bounded", {"label": "a", "execution_mode": "background"}, "c1"),
        tool_completion("bounded", {"label": "b", "execution_mode": "background"}, "c2"),
        Completion("done"),
        Completion("done"),
        Completion("done"),
    ])
    tuned = async_config(config, max_retained_jobs_per_conversation=1)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool" and m.name == "bounded"]
        assert "Capacity" in replies[1].content


async def test_endpoint_notice_mode_does_not_count_as_retrieval(config):
    """A notice says the result exists; it is not evidence the model read it."""
    async def handler(arguments, controller):
        return "payload that must be fetched explicitly"

    spec = ToolSpec(name="noticed", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("noticed", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
        Completion("final"),
    ])
    tuned = async_config(config, default_delivery="automatic").model_copy(update={
        "model": config.model.model_copy(update={"synthetic_tool_calls": "never"})})
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        # The notice is materialized at the next safe boundary, which the scheduler
        # triggers when it resumes the paused run. Wait for that effect rather than
        # assuming it happened before run() returned.
        async def noticed():
            messages = await sdk.store.read_messages("c")
            found = [m for m in messages
                     if m.raw.get("sdk_generated") == "background_delivery"]
            return found

        notices = await until(noticed)
        assert notices, ("a notice must be materialized in endpoint notice mode: "
                         + await async_state_report(sdk, result.run_id))
        assert "payload that must be fetched" not in notices[0].content
        # The payload was never delivered, so the job is still unretrieved.
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert job["retrieved"] is False
        # The message and its links commit together, so this read cannot
        # observe the notice without the delivery row that accounts for it.
        deliveries = await sdk.store.recorded_deliveries("c", job_id)
        assert any(row["kind"] == "synthetic" and row["retrieved_at"] is None
                   for row in deliveries), (
            "the notice was visible before its delivery link committed")


async def test_materialized_notice_is_never_visible_before_its_delivery_link(config):
    """Regression: message and links were two transactions, so a reader could see a
    notice that no delivery row accounted for and re-deliver or lose it."""
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="linked", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("linked", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
        Completion("final"),
    ])
    tuned = async_config(config, default_delivery="automatic").model_copy(update={
        "model": config.model.model_copy(update={"synthetic_tool_calls": "never"})})
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)

        async def noticed():
            messages = await sdk.store.read_messages("c")
            return any(m.raw.get("sdk_generated") == "background_delivery"
                       for m in messages)

        assert await until(noticed), (
            "a notice must be materialized: "
            + await async_state_report(sdk, result.run_id))
        # One read, no grace period: a two-transaction implementation fails here.
        deliveries = await sdk.store.recorded_deliveries("c", job_id)
        assert any(row["kind"] == "synthetic" for row in deliveries), (
            "materialization and its delivery link must share one transaction")


async def test_notification_is_not_repeated_for_the_same_revision(config):
    """Re-noticing every boundary would spam the transcript instead of prompting a read."""
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="once", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("once", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
        Completion("final"),
    ])
    tuned = async_config(config, default_delivery="automatic").model_copy(update={
        "model": config.model.model_copy(update={"synthetic_tool_calls": "never"})})
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)

        async def delivered_notice():
            return [row for row in await sdk.store.recorded_deliveries("c", job_id)
                    if row["kind"] == "synthetic"]

        notices = await until(delivered_notice)
        assert len(notices) == 1, "a notice must not repeat for the same revision"


async def test_automatic_batch_is_bounded_and_reports_the_remainder(config):
    """A burst of finished jobs must not overflow the prompt in one message."""
    released = asyncio.Event()
    started = asyncio.Event()
    gate = [0]

    async def handler(arguments, controller):
        gate[0] += 1
        if gate[0] >= 6:
            started.set()
        await released.wait()
        return "X" * 4000

    spec = ToolSpec(name="burst", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    calls = [tool_completion("burst", {"label": str(i), "execution_mode": "background"},
                             f"c{i}") for i in range(6)]
    model = ScriptedModel([*calls, Completion("note"), Completion("final"),
                           Completion("final"), Completion("final"), Completion("final")])
    # Six concurrent executions need capacity well above the per-conversation default.
    tuned = async_config(config, max_running_jobs_per_conversation=8)
    async with sdk_for(tuned, model, tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=3)
        released.set()
        await asyncio.wait_for(run_task, timeout=6)
        messages = await sdk.store.read_messages("c")
        batches = [m for m in messages
                   if m.raw.get("sdk_generated") == "background_delivery"]
        assert batches, "at least one batch must be delivered"
        # Bounded: no message may carry every payload, and each batch is capped.
        delivered = [job_id for m in batches for job_id in (m.raw.get("job_ids") or [])]
        assert all(len(m.raw.get("job_ids") or []) <= 4 for m in batches)
        assert len(delivered) == len(set(delivered)), "a job must not be delivered twice"
        assert any(len(m.raw.get("job_ids") or []) < 6 for m in batches)


async def test_subprocess_adapter_terminates_and_reports_definitively(config, tmp_path):
    """The adapter contract: hard termination is confirmed, not guessed."""
    from examples.subprocess_adapter import SubprocessAdapter

    script = tmp_path / "sleeper.py"
    script.write_text(  # noqa: ASYNC240 -- small test fixture setup
        "import time, sys\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    async def handler(arguments, controller):
        adapter = SubprocessAdapter([sys.executable, str(script)],
                                    terminate_grace_seconds=5)
        operation = await adapter.start({}, controller)
        # Wait for real output so the process is genuinely alive before cancelling.
        for _ in range(200):
            status = await adapter.status(operation)
            if status.state == "running":
                await asyncio.sleep(0.02)
                break
            return "unexpected state"
        cancelled = await adapter.cancel(operation)
        await adapter.close()
        return f"cancel-state={cancelled.state} cancelled={cancelled.state == 'cancelled'}"

    spec = ToolSpec(name="proc", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("proc", {"label": "a"}, "c1"),
        Completion("done"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config, foreground_yield_after_seconds=5,
                                   execution_timeout_seconds=30), model,
                       tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert "cancel-state=cancelled" in replies[0].content


async def test_unknown_job_ids_are_scoped_to_the_conversation(config):
    async def handler(arguments, controller):
        return "ok"

    spec = ToolSpec(name="scoped", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("scoped", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c1", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").create_conversation("c2")
        assert await sdk.as_owner("test-owner").get_job("c2", job_id) is None
        assert await sdk.as_owner("test-owner").cancel_job("c2", job_id) is None
        assert await sdk.as_owner("test-owner").wait_for_job("c2", job_id, timeout_seconds=0.05) is None


async def test_cleanup_requires_retrieval_and_is_idempotent(config):
    async def handler(arguments, controller):
        return "payload"

    spec = ToolSpec(name="clean", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("clean", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    # Manual delivery leaves the outcome unread, which is the interesting case here.
    async with sdk_for(async_config(config, default_delivery="manual"), model,
                       tools=[spec]) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").wait_for_job("c", job_id, timeout_seconds=2)
        # Unretrieved terminal work is not cleanup-eligible.
        outcome = await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id])
        assert outcome["archived"] == []
        assert outcome["skipped"][0]["reason"] == "not_retrieved"
        await sdk.as_owner("test-owner").acknowledge_job_result("c", job_id)
        again = await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id])
        assert again["archived"] == [job_id]
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == []


async def test_uncertain_job_blocks_cleanup_and_can_be_resolved(config):
    gate = asyncio.Event()
    started = asyncio.Event()

    async def handler(arguments, controller):
        started.set()
        await gate.wait()
        return "ok"

    spec = ToolSpec(name="risky", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("risky", {"label": "a", "execution_mode": "background"}, "c1"),
        Completion("note"),
        Completion("final"),
    ])
    async with sdk_for(async_config(config, default_delivery="manual"), model,
                       tools=[spec]) as sdk:
        run_task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), timeout=2)
        result = await asyncio.wait_for(run_task, timeout=3)
        job_id = (await required_jobs(sdk, result.run_id))[0]
        # Reconciliation sweeps only work whose lease actually expired. Forcing the
        # expiry is what a crashed owner looks like from the database's point of view.
        job = await sdk.store.get_job("c", job_id)
        await sdk.store.call(lambda conn: conn.execute(
            s.async_jobs.update().where(s.async_jobs.c.id == job_id).values(lease_until=0)))
        marked = await sdk.store.mark_job_uncertain(
            job_id, None, "ProcessGone",
            expected_generation=int(job["claim_generation"] or 0))
        assert marked is not None, "an expired claim must be reconcilable"
        assert (await sdk.as_owner("test-owner").get_job("c", job_id))["state"] == "uncertain"
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == []
        resolved = await sdk.as_owner("test-owner").resolve_async_job("c", job_id, "confirmed by backend")
        assert resolved["state"] == "completed"
        assert resolved["side_effects_certain"] is True
        gate.set()


async def test_capacity_refusal_happens_before_side_effects(config):
    calls = []
    gate = asyncio.Event()

    async def handler(arguments, controller):
        calls.append(1)
        await gate.wait()
        return "ok"

    spec = ToolSpec(name="cap", description="d", arguments=FastArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("cap", {"label": "a", "execution_mode": "background"}, "c1"),
        tool_completion("cap", {"label": "b", "execution_mode": "background"}, "c2"),
        Completion("done"),
    ])
    async with sdk_for(async_config(config, max_running_jobs_per_conversation=1), model,
                       tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool" and m.name == "cap"]
        assert "Capacity" in replies[1].content
        assert len(calls) == 1
        gate.set()


def test_background_work_is_on_by_default():
    """Any agent built on the SDK hands slow calls off without configuring anything:
    executable tools support it, and a call that outlives the wait is detached."""
    from perennial_agent.config import SDKConfig
    assert AsyncToolConfig().enabled and AsyncToolConfig().handoff_mode == "detached"
    assert AsyncToolConfig().model_modes == ("foreground", "detached")
    assert SDKConfig().async_tools.enabled
    spec = ToolSpec(name="t", description="d", arguments=SlowArgs, handler=lambda a, c: "x")
    assert spec.background_supported


async def test_the_model_is_offered_only_the_configured_modes(config):
    """Models read "background" as "do not wait", so by default they choose between
    waiting now and detaching; a mode that is not offered is refused before any effect."""
    calls = []
    spec = ToolSpec(name="slow", description="d", arguments=SlowArgs,
                    handler=lambda arguments, controller: calls.append(1) or "done")
    model = ScriptedModel([tool_completion("slow", {"label": "s", "execution_mode": "background"}, "c1"),
                           Completion("ok")])
    offered = async_config(config, model_modes=("foreground", "detached"))
    async with sdk_for(offered, model, tools=[spec]) as sdk:
        mode = {t["function"]["name"]: t for t in sdk.tool_schemas}["slow"]["function"]["parameters"][
            "properties"]["execution_mode"]
        assert mode["enum"] == ["foreground", "detached"] and "background:" not in mode["description"]
        await sdk.as_owner("test-owner").run("c", "go")
        replies = [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert any("is not offered here" in r for r in replies) and calls == []
    with pytest.raises(ValueError, match="model_modes"):
        AsyncToolConfig(model_modes=("detached",))
