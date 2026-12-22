"""Parallel execution of the tool calls in one model response.

Every ordering assertion here is made from an explicit event log and asyncio events,
never from elapsed time: a passing test then proves the calls really were concurrent
rather than that the machine happened to be fast enough. A round that intentionally
blocks all its calls uses a foreground yield threshold the test can never reach, so no
run decides to hand off based on how long dispatch took.
"""
from __future__ import annotations

import asyncio

import pytest
from pydantic import Field

from perennial_agent import (
    AgentSDK,
    Completion,
    RecoveryRequired,
    ToolDecision,
    ToolPending,
    ToolResult,
)
from perennial_agent.tools import Arguments
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, call
from tests.orch import callback_hooks
from tests.test_async_jobs import async_config

# A handler may never be reported as "too slow": a round that blocks its calls on an
# event must stay foreground no matter how long dispatch takes on a loaded machine.
BLOCKED_ROUND = dict(foreground_yield_after_seconds=3600, execution_timeout_seconds=7200)
# A liveness cap for a barrier. It is not an ordering assertion; a deadlock fails with
# an actionable message instead of hanging the suite.
BARRIER_TIMEOUT = 60


class LabelArgs(Arguments):
    label: str = Field(default="x", min_length=1)


def multi(*specs: tuple[str, str, str]) -> Completion:
    """One model response carrying several tool calls, in the given order."""
    return Completion("", "", [call(name, {"label": label}, cid)
                               for name, label, cid in specs], "tool_calls")


def multi_args(*specs: tuple[str, dict, str]) -> Completion:
    return Completion("", "", [call(name, arguments, cid)
                               for name, arguments, cid in specs], "tool_calls")


def sdk_for(config, model, **kwargs) -> AgentSDK:
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


def replies(messages) -> list[str]:
    return [m.content for m in messages if m.role == "tool"]


async def until(predicate, *, timeout: float = 10.0) -> bool:  # noqa: ASYNC109
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return await predicate()


class Recorder:
    """Handler factory that records an ordered start/end log.

    Ordering is read from the log, so a test never depends on how fast a call runs.
    An optional barrier holds every call until the expected number have entered, which
    proves real overlap: a sequential executor can never open it.
    """

    def __init__(self, *, expect: int = 0) -> None:
        self.expect = expect
        self.log: list[tuple[str, str]] = []
        self.entered = 0
        self.both = asyncio.Event()

    def handler(self):
        async def run(arguments, _controller):
            label = arguments["label"]
            self.log.append(("start", label))
            if self.expect:
                self.entered += 1
                if self.entered >= self.expect:
                    self.both.set()
                # A sequential executor would never reach `expect`, so this fails with
                # a clear message rather than hanging.
                try:
                    await asyncio.wait_for(self.both.wait(), BARRIER_TIMEOUT)
                except TimeoutError:  # pragma: no cover - only on a real deadlock
                    raise AssertionError(
                        "the calls did not overlap; the barrier never opened") from None
            self.log.append(("end", label))
            return f"done {label}"
        return run

    def starts(self, label: str) -> int:
        return self.log.index(("start", label))

    def ends(self, label: str) -> int:
        return self.log.index(("end", label))


async def test_parallel_safe_calls_overlap_and_default_calls_do_not(config):
    recorder = Recorder(expect=2)
    model = ScriptedModel([multi(("par", "a", "c1"), ("par", "b", "c2")),
                           Completion("finished")])
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, tools=[
            __import__("perennial_agent").ToolSpec("par", "d", LabelArgs,
                                                   recorder.handler(),
                                                   parallel_safe=True)]) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        # Both entries precede both exits; the order within a concurrent batch is not
        # the model order, so compare as a set.
        assert set(recorder.log[:2]) == {("start", "a"), ("start", "b")}
        assert set(recorder.log[2:4]) == {("end", "a"), ("end", "b")}

    sequential = Recorder()
    model = ScriptedModel([multi(("seq", "a", "c1"), ("seq", "b", "c2")),
                           Completion("finished")])
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, partition="sequential", tools=[
            __import__("perennial_agent").ToolSpec("seq", "d", LabelArgs,
                                                   sequential.handler())]) as sdk:
        assert (await sdk.as_owner("test-owner").run("c2", "go")).status == "completed"
        # The second call is only invoked after the first returns; no timing is
        # involved in this assertion.
        assert sequential.log == [
            ("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")]


async def test_batches_preserve_model_order(config):
    recorder = Recorder(expect=2)
    model = ScriptedModel([
        multi(("safe", "a", "c1"), ("safe", "b", "c2"), ("unsafe", "u", "c3"),
              ("safe", "d", "c4")),
        Completion("finished")])
    tools = [
        __import__("perennial_agent").ToolSpec("safe", "d", LabelArgs,
                                               recorder.handler(), parallel_safe=True),
        __import__("perennial_agent").ToolSpec("unsafe", "d", LabelArgs,
                                               recorder.handler()),
    ]
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, tools=tools) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        # The two safe calls entered before either left the barrier.
        assert set(recorder.log[:2]) == {("start", "a"), ("start", "b")}
        assert set(recorder.log[2:4]) == {("end", "a"), ("end", "b")}
        # The unsafe call starts only after both safe calls finished, and the final
        # safe call starts only after the unsafe one finished.
        assert recorder.starts("u") > max(recorder.ends("a"), recorder.ends("b"))
        assert recorder.starts("d") > recorder.ends("u")
        assert [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"] == [
            "done a", "done b", "done u", "done d"]


async def test_replies_are_committed_in_call_order_when_the_second_finishes_first(config):
    fast_done = asyncio.Event()
    finished: list[str] = []

    async def handler(arguments, _controller):
        label = arguments["label"]
        if label == "slow":
            # The slow call cannot finish until the fast one already has, so the reply
            # order below is a property of the product, not of dispatch timing.
            await asyncio.wait_for(fast_done.wait(), BARRIER_TIMEOUT)
        else:
            fast_done.set()
        finished.append(label)
        return f"done {label}"

    model = ScriptedModel([multi(("par", "slow", "c1"), ("par", "fast", "c2")),
                           Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, tools=[spec]) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        assert finished == ["fast", "slow"]
        # Replies are committed in call order even though the second finished first.
        assert replies(await sdk.store.read_messages("c")) == ["done slow", "done fast"]


async def test_a_full_round_runs_and_capacity_bounds_overlap_without_refusal(config):
    release = asyncio.Event()
    all_entered = asyncio.Event()
    active = 0
    peak = 0
    count = 0

    async def handler(arguments, _controller):
        nonlocal active, peak, count
        active += 1
        peak = max(peak, active)
        count += 1
        if count == 16:
            all_entered.set()
        await asyncio.wait_for(release.wait(), BARRIER_TIMEOUT)
        active -= 1
        return f"done {arguments['label']}"

    specs = [("par", f"p{i}", f"c{i}") for i in range(16)]
    model = ScriptedModel([multi(*specs), Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, tools=[spec]) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        assert await until(lambda: asyncio.sleep(0, result=all_entered.is_set()),
                           timeout=BARRIER_TIMEOUT)
        release.set()
        result = await task
        assert result.status == "completed"
        assert peak == 16
        assert count == 16
        assert "Capacity" not in "\n".join(replies(await sdk.store.read_messages("c")))


async def test_capacity_waits_calls_inside_the_round_when_jobs_are_running(config):
    bg_release = asyncio.Event()
    safe_release = asyncio.Event()
    safe_started = asyncio.Event()
    active = 0
    peak = 0
    safe_count = 0

    async def background(arguments, _controller):
        await bg_release.wait()
        return "bg"

    async def safe(arguments, _controller):
        nonlocal active, peak, safe_count
        active += 1
        peak = max(peak, active)
        safe_count += 1
        if safe_count == 13:
            safe_started.set()
        await safe_release.wait()
        active -= 1
        return f"done {arguments['label']}"

    bg_calls = [("bg", {"label": f"b{i}", "execution_mode": "background"}, f"b{i}")
                for i in range(3)]
    safe_calls = [("par", f"p{i}", f"p{i}") for i in range(16)]
    model = ScriptedModel([multi_args(*bg_calls), multi(*safe_calls), Completion("finished")])
    tools = [
        __import__("perennial_agent").ToolSpec("bg", "d", LabelArgs, background,
                                               background_supported=True),
        __import__("perennial_agent").ToolSpec("par", "d", LabelArgs, safe,
                                               parallel_safe=True),
    ]
    async with sdk_for(async_config(config, **BLOCKED_ROUND), model, tools=tools) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        assert await until(lambda: asyncio.sleep(0, result=safe_started.is_set()),
                           timeout=BARRIER_TIMEOUT)
        # 16 per-conversation minus the 3 long-lived background jobs leaves 13 slots.
        assert peak <= 13
        safe_release.set()
        await task
        assert await until(lambda: asyncio.sleep(0, result=safe_count == 16),
                           timeout=BARRIER_TIMEOUT)
        assert peak <= 13
        bg_release.set()


async def test_two_conversations_run_full_rounds_without_a_global_cap(config):
    release = asyncio.Event()
    all_started = asyncio.Event()
    active = 0
    peak = 0
    started = 0

    async def handler(arguments, _controller):
        nonlocal active, peak, started
        active += 1
        peak = max(peak, active)
        started += 1
        if started == 32:
            all_started.set()
        await release.wait()
        active -= 1
        return f"done {arguments['label']}"

    class RoundModel:
        async def complete(self, messages, *, tools=None, max_output_tokens=100,
                           summarizing=False):
            if any(message["role"] == "tool" for message in messages):
                return Completion("finished")
            return multi(*[("par", f"p{i}", f"p{i}") for i in range(16)])

    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    cfg = async_config(config, heartbeat_seconds=2, **BLOCKED_ROUND)
    async with sdk_for(cfg, RoundModel(), tools=[spec]) as sdk:
        owner = sdk.as_owner("test-owner")
        tasks = [asyncio.create_task(owner.run("a", "A")),
                 asyncio.create_task(owner.run("b", "B"))]
        # A database-wide cap of 16 would refuse the seventeenth call and this barrier
        # would never open. Waiting for all 32 proves the cap is gone, independent of
        # how fast the database is.
        assert await until(lambda: asyncio.sleep(0, result=all_started.is_set()),
                           timeout=BARRIER_TIMEOUT)
        release.set()
        results = await asyncio.gather(*tasks)
        assert all(result.status == "completed" for result in results)
        assert started == 32
        assert peak == 32
        for conversation in ("a", "b"):
            assert "Capacity" not in "\n".join(
                replies(await sdk.store.read_messages(conversation)))


async def test_a_response_with_seventeen_calls_is_still_rejected(config):
    calls = [("par", f"p{i}", f"c{i}") for i in range(17)]
    model = ScriptedModel([multi(*calls), Completion("finished")])
    ran = []

    async def handler(arguments, _controller):
        ran.append(arguments["label"])
        return "done"

    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        assert ran == []
        text = "\n".join(replies(await sdk.store.read_messages("c")))
        assert "exceed the limit" in text


async def test_pending_sibling_holds_the_round_but_its_peers_are_not_lost(config):
    seen: list[str] = []

    async def executor(arguments, _context):
        seen.append(arguments["command"])
        if arguments["command"] == "pending":
            return ToolPending(external_job_id="external-1", executor_ref="gw")
        return "fast result"

    model = ScriptedModel([
        Completion("", "", [
            call("run_command", {"command": "pending"}, "c1"),
            call("run_command", {"command": "fast"}, "c2")], "tool_calls"),
        Completion("finished")])
    async with sdk_for(async_config(config), model, run_command=executor,
                       parallel_safe_callbacks=frozenset({"run_command"})) as sdk:
        owner = sdk.as_owner("test-owner")
        result = await owner.run("c", "go")
        assert result.status == "waiting_tool"
        pending = await owner.list_pending_tools("c")
        assert len(pending) == 1
        await owner.submit_tool_result("c", execution_key=pending[0].execution_key,
                                       result="late result", executor_ref="gw")
        resumed = await owner.resume("c")
        assert resumed.status == "completed"
        assert replies(await sdk.store.read_messages("c")) == ["late result", "fast result"]
        # Each executor was invoked exactly once; concurrent dispatch fixes no order.
        assert sorted(seen) == ["fast", "pending"]


async def test_recovery_required_stops_the_round_and_resume_uses_job_rows(config):
    # A generous timeout keeps the instant siblings from racing it; the blocking call
    # never returns, so the timeout is the only way this round can end.
    slow_config = config.model_copy(update={
        "agent": config.agent.model_copy(update={"tool_timeout_seconds": 5})})
    never = asyncio.Event()
    attempts: list[str] = []

    async def handler(arguments, _controller):
        attempts.append(arguments["label"])
        if arguments["label"] == "boom":
            await asyncio.wait_for(never.wait(), BARRIER_TIMEOUT)
        return f"done {arguments['label']}"

    model = ScriptedModel([multi(("par", "ok1", "c1"), ("par", "boom", "c2"),
                                 ("par", "ok2", "c3")), Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(slow_config, model, tools=[spec]) as sdk:
        owner = sdk.as_owner("test-owner")
        try:
            with pytest.raises(RecoveryRequired):
                await owner.run("c", "go")
            conversation = await sdk.store.conversation("c")
            assert (await sdk.store.get_run(conversation["active_run_id"]))["status"] == "needs_recovery"
            run = await sdk.store.get_run(conversation["active_run_id"])
            pending = await sdk.store.pending_tools(run["id"])
            by_name = {tool["name"] + str(tool["ordinal"]): tool for tool in pending}
            keys = {tool["ordinal"]: tool["key"] for tool in pending}
            # The first sibling was committed; the calls from the stopping point onward
            # keep their durable records and are not re-dispatched.
            committed = replies(await sdk.store.read_messages("c"))
            assert committed[:1] == ["done ok1"]
            assert len(committed) == 1
            await owner.resolve_tool("c", keys[1], ToolResult("resolved boom"))
            assert (await owner.resume("c")).status == "completed"
        finally:
            never.set()
        assert attempts.count("ok1") == 1
        assert attempts.count("ok2") == 1
        assert attempts.count("boom") == 1
        assert replies(await sdk.store.read_messages("c")) == [
            "done ok1", "resolved boom", "done ok2"]
        assert by_name  # the journal rows existed for both stopping-point calls


async def test_deferred_authorization_cuts_the_batch_before_that_call(config):
    async def handler(arguments, _controller):
        return f"done {arguments['label']}"

    async def before(request):
        if request.tool_call_id == "c3":
            return ToolDecision.defer("needs approval")
        return ToolDecision.allow()

    model = ScriptedModel([multi(("par", "a", "c1"), ("par", "b", "c2"),
                                 ("par", "c", "c3"), ("par", "d", "c4")),
                           Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config), model, tools=[spec],
                       tool_hooks=callback_hooks(before=before)) as sdk:
        owner = sdk.as_owner("test-owner")
        result = await owner.run("c", "go")
        assert result.status == "waiting_authorization"
        assert replies(await sdk.store.read_messages("c")) == ["done a", "done b"]
        conversation = await sdk.store.conversation("c")
        run = await sdk.store.get_run(conversation["active_run_id"])
        statuses = {tool["ordinal"]: tool["status"]
                    for tool in await sdk.store.pending_tools(run["id"])}
        assert statuses[2] == "prepared" and statuses[3] == "prepared"


async def test_cancelling_the_run_cancels_in_flight_handlers(config):
    started = asyncio.Event()
    entered: list[str] = []
    cancelled: list[str] = []

    async def handler(arguments, _controller):
        try:
            entered.append(arguments["label"])
            if len(entered) == 2:
                started.set()
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(arguments["label"])
            raise
        return "done"

    model = ScriptedModel([multi(("par", "a", "c1"), ("par", "b", "c2")),
                           Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        assert await until(lambda: asyncio.sleep(0, result=started.is_set()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        run = await sdk.store.get_run((await sdk.store.conversation("c"))["active_run_id"])
        assert run["status"] == "interrupted"
        assert await until(lambda: asyncio.sleep(0, result=len(cancelled) == 2))
        jobs = (await sdk.store.list_jobs("c", view="active", limit=50))[0]
        assert {job["state"] for job in jobs} <= {"uncertain", "running", "cancelled"}


async def test_a_crash_between_journal_and_result_is_not_redispatched(config):
    release = asyncio.Event()
    entered: list[str] = []

    async def handler(arguments, _controller):
        entered.append(arguments["label"])
        if len(entered) == 2:
            release.set()
        await asyncio.sleep(30)
        return "done"

    model = ScriptedModel([multi(("par", "a", "c1"), ("par", "b", "c2")),
                           Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    first = sdk_for(async_config(config), model, tools=[spec])
    async with first as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        assert await until(lambda: asyncio.sleep(0, result=release.is_set()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    attempts = []

    async def fresh_handler(arguments, _controller):
        attempts.append(arguments["label"])
        return "done"

    fresh_model = ScriptedModel([Completion("finished")])
    async with sdk_for(async_config(config), fresh_model, tools=[
            __import__("perennial_agent").ToolSpec(
                "par", "d", LabelArgs, fresh_handler, parallel_safe=True)]) as sdk:
        owner = sdk.as_owner("test-owner")
        # Every journaled call is found in-flight/uncertain and none is dispatched
        # again without host resolution. A resume may either report recovery or find
        # the jobs already terminal; what must never happen is a new dispatch.
        try:
            await owner.resume("c")
        except RecoveryRequired:
            pass
        assert attempts == []


async def test_history_tools_run_concurrently(config):
    entered = asyncio.Event()
    both = asyncio.Event()
    seen = 0

    async def fake_search(*_args, **_kwargs):
        nonlocal seen
        seen += 1
        if seen == 2:
            both.set()
        await entered.wait()
        return {"hits": []}

    async def fake_read(*_args, **_kwargs):
        nonlocal seen
        seen += 1
        if seen == 2:
            both.set()
        await entered.wait()
        return {"messages": []}

    model = ScriptedModel([
        Completion("", "", [
            call("search_history", {"query": "x"}, "h1"),
            call("read_history", {"start_id": 1}, "h2")], "tool_calls"),
        Completion("finished")])
    async with sdk_for(async_config(config), model) as sdk:
        sdk.memory.search = fake_search
        sdk.memory.read = fake_read
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        # If the tools were sequential, the second handler could never run and `both`
        # would never be set.
        assert await until(lambda: asyncio.sleep(0, result=both.is_set()))
        entered.set()
        assert (await task).status == "completed"


async def test_a_handler_raising_cancelled_error_does_not_cancel_siblings(config):
    async def fake_search(*_args, **_kwargs):
        raise asyncio.CancelledError()

    async def fake_read(*_args, **_kwargs):
        return {"messages": [1, 2, 3]}

    model = ScriptedModel([
        Completion("", "", [
            call("search_history", {"query": "x"}, "h1"),
            call("read_history", {"start_id": 1}, "h2")], "tool_calls"),
        Completion("finished")])
    async with sdk_for(async_config(config), model) as sdk:
        sdk.memory.search = fake_search
        sdk.memory.read = fake_read
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "completed"
        committed = replies(await sdk.store.read_messages("c"))
        # The cancelled call keeps its ordered slot with an honest reply, and its
        # sibling still commits its result.
        assert "cancelled before it completed" in committed[0]
        assert "messages" in committed[1]


def test_unknown_parallel_safe_callback_is_rejected(config):
    with pytest.raises(ValueError):
        AgentSDK(config, parallel_safe_callbacks=frozenset({"unknown"}))


async def test_batch_size_is_recorded_on_each_dispatched_event(config):
    async def handler(arguments, _controller):
        return "done"

    model = ScriptedModel([multi(("par", "a", "c1"), ("par", "b", "c2")),
                           Completion("finished")])
    spec = __import__("perennial_agent").ToolSpec(
        "par", "d", LabelArgs, handler, parallel_safe=True)
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        dispatched = [event for event in await sdk.store.list_events("c")
                      if event.kind == "tool.dispatched"]
        assert [event.data["batch_size"] for event in dispatched] == [2, 2]
