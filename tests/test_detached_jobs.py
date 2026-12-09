"""Revision 27: detached calls. The agent decides whether to wait: a detached call lets the
run finish, and the finished result starts a run of its own while the conversation is
idle. Failures and cancelled runs never cancel detached work, and a fork that holds the
call receives the result when its tool says ``follow``."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from continuum_agent import Completion, Timelines, ToolSpec
from continuum_agent import schema as s
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor
from tests.test_async_jobs import SlowArgs, _stop_scheduler, async_config, sdk_for, until

OWNER = "test-owner"


def slow_tool(name: str, release: asyncio.Event, payload: str, **kwargs) -> ToolSpec:
    async def handler(arguments, controller):
        await release.wait()
        return payload
    return ToolSpec(name=name, description="slow work", arguments=SlowArgs, handler=handler,
                    background_supported=True, **kwargs)


def detached(name: str, call_id: str):
    return tool_completion(name, {"label": "s", "execution_mode": "detached"}, call_id)


def answer_with_results(messages):
    """An answer naming every delivered payload, so concurrent runs stay deterministic."""
    seen = sorted({word for m in messages if m["role"] == "tool"
                   for word in str(m.get("content") or "").replace('"', " ").split()
                   if word.startswith("payload-")})
    return Completion("results: " + ", ".join(seen))


async def runs_of(sdk, conversation_id: str) -> list[dict]:
    return await sdk.store.call(lambda c: [dict(r) for r in c.execute(select(s.runs).where(
        s.runs.c.conversation_id == conversation_id).order_by(s.runs.c.created_at)).mappings()], write=False)


async def woken(sdk, conversation_id: str, count: int = 1):
    async def check():
        runs = [r for r in await runs_of(sdk, conversation_id) if r["request_id"].startswith("wake-")]
        return runs if len(runs) >= count and all(r["status"] == "completed" for r in runs) else None
    return await until(check, timeout=20)


async def test_the_run_finishes_and_the_result_starts_a_run_of_its_own(config):
    release = asyncio.Event()
    model = ScriptedModel([detached("report", "c1"), Completion("I started the report; I will tell you."),
                           answer_with_results])
    async with sdk_for(async_config(config), model, tools=[slow_tool("report", release, "payload-report")]) as sdk:
        first = await sdk.as_owner(OWNER).run("c", "make the report")
        assert first.status == "completed" and first.content == "I started the report; I will tell you."
        assert (await sdk.store.conversation("c"))["active_run_id"] is None, "the agent is idle"
        job = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]
        assert (job["requested_mode"], job["delivery"], job["state"]) == ("detached", "origin", "running")

        release.set()
        wake = await woken(sdk, "c")
        assert wake, [(r["request_id"], r["status"]) for r in await runs_of(sdk, "c")]
        assert (await sdk.store.find_run("c", wake[0]["id"]))["status"] == "completed"
        messages = await sdk.store.read_messages("c")
        notice = next(m for m in messages if m.raw.get("sdk_generated") == "background_wake")
        assert notice.run_id == wake[0]["id"] and "payload-report" not in notice.content
        assert any("payload-report" in m.content for m in messages
                   if m.raw.get("sdk_generated") == "background_delivery")
        # Users see their turn and the two answers, not the SDK's notice.
        beats = await Timelines(sdk.store).as_owner(OWNER).beats("conv-c")
        assert [(b.actor_type, b.text) for b in beats] == [
            ("user", "make the report"), ("model", "I started the report; I will tell you."),
            ("model", "results: payload-report")]
        # The result was delivered once: a repeated wakeup starts nothing.
        assert await sdk._wake_for_results("c") is None
        assert len(await runs_of(sdk, "c")) == 2


async def test_a_turn_that_is_running_receives_the_result_at_a_boundary(config):
    release = asyncio.Event()
    model = ScriptedModel([detached("report", "c1"), Completion("started"), answer_with_results])
    async with sdk_for(async_config(config), model, tools=[slow_tool("report", release, "payload-late")]) as sdk:
        owner = sdk.as_owner(OWNER)
        assert (await owner.run("c", "make the report")).status == "completed"
        await _stop_scheduler(sdk)
        release.set()
        job_id = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]["id"]
        assert await until(lambda: _done(sdk, job_id))
        second = await owner.run("c", "anything new?")
        assert second.content == "results: payload-late"
        delivery = [m for m in await sdk.store.read_messages("c")
                    if m.raw.get("sdk_generated") == "background_delivery"]
        assert delivery and all(m.run_id == second.run_id for m in delivery)
        assert not [r for r in await runs_of(sdk, "c") if r["request_id"].startswith("wake-")]


async def _done(sdk, job_id, conversation_id="c"):
    job = await sdk.store.get_job(conversation_id, job_id)
    return job if job and job["state"] == "completed" else None


async def test_a_failed_run_keeps_its_detached_work_and_gets_the_result_when_resumed(config):
    """A run can fail (for example the provider's credit ran out) and be resumed by the
    user later. Its detached work goes on, and nothing else is started meanwhile."""
    release = asyncio.Event()
    model = ScriptedModel([detached("report", "c1"), RuntimeError("provider credit exhausted"),
                           answer_with_results])
    async with sdk_for(async_config(config), model, tools=[slow_tool("report", release, "payload-kept")]) as sdk:
        owner = sdk.as_owner(OWNER)
        with pytest.raises(RuntimeError, match="credit"):
            await owner.run("c", "make the report")
        failed = (await runs_of(sdk, "c"))[0]
        assert failed["status"] == "failed"
        release.set()
        job_id = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]["id"]
        assert await until(lambda: _done(sdk, job_id))
        await asyncio.sleep(0.2)
        assert len(await runs_of(sdk, "c")) == 1, "the failed run is not replaced by a wake run"
        resumed = await owner.resume("c")
        assert resumed.status == "completed" and resumed.content == "results: payload-kept"
        assert resumed.run_id == failed["id"]


async def test_an_uncertain_outcome_still_wakes_the_agent(config):
    """A detached call whose outcome is unknown (here its handler raised) is reported too:
    otherwise the idle agent would never learn that its work did not finish."""
    release = asyncio.Event()

    async def handler(arguments, controller):
        await release.wait()
        raise AttributeError("broken handler")
    tool = ToolSpec(name="report", description="d", arguments=SlowArgs, handler=handler,
                    background_supported=True)
    model = ScriptedModel([detached("report", "c1"), Completion("started"), Completion("it failed")])
    async with sdk_for(async_config(config), model, tools=[tool]) as sdk:
        assert (await sdk.as_owner(OWNER).run("c", "make the report")).content == "started"
        release.set()
        assert await woken(sdk, "c")
        job = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]
        assert job["state"] == "uncertain"
        delivered = [m for m in await sdk.store.read_messages("c")
                     if m.raw.get("sdk_generated") == "background_delivery"]
        reply = next(m for m in delivered if m.role == "tool")
        assert job["code"] in reply.content and job["id"] not in reply.content and "uncertain" in reply.content
        assert await sdk.store.detached_results("c") == []


async def test_cancelling_a_run_leaves_its_detached_work_running(config):
    release = asyncio.Event()
    model = ScriptedModel([detached("report", "c1"),
                           tool_completion("run_command", {"command": "deploy"}, "c2"),
                           answer_with_results])
    async with sdk_for(async_config(config), model, run_command=PendingExecutor(),
                       tools=[slow_tool("report", release, "payload-survived")]) as sdk:
        owner = sdk.as_owner(OWNER)
        waiting = await owner.run("c", "report, then deploy")
        assert waiting.status == "waiting_tool"
        receipt = await owner.cancel("c", reason="user stopped it")
        assert receipt.state == "cancelled"
        job = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]
        assert job["state"] == "running" and job["cancel_requested_at"] is None
        release.set()
        wake = await woken(sdk, "c")
        assert wake and (await sdk.store.get_job("c", job["id"]))["state"] == "completed"
        beats = await Timelines(sdk.store).as_owner(OWNER).beats("conv-c")
        assert beats[-1].text == "results: payload-survived"


async def test_follow_delivers_to_the_forks_that_hold_the_call_and_origin_does_not(config):
    follow_release, origin_release = asyncio.Event(), asyncio.Event()
    tools = [slow_tool("survey", follow_release, "payload-survey", fork_delivery="follow"),
             slow_tool("report", origin_release, "payload-report")]
    model = ScriptedModel([detached("survey", "c1"), detached("report", "c2"),
                           Completion("both started"), answer_with_results, answer_with_results,
                           answer_with_results])
    async with sdk_for(async_config(config), model, tools=tools) as sdk:
        owner = sdk.as_owner(OWNER)
        assert (await owner.run("c", "survey and report")).content == "both started"
        await owner.fork_conversation("c", "f")
        await owner.fork_conversation("c", "before", through_message_id=1)
        await _stop_scheduler(sdk)
        jobs = {j["tool_name"]: j for j in (await sdk.store.list_jobs("c", view="all", limit=10))[0]}
        assert (jobs["survey"]["delivery"], jobs["report"]["delivery"]) == ("follow", "origin")

        follow_release.set()
        origin_release.set()
        for job in jobs.values():
            assert await until(lambda job=job: _done(sdk, job["id"]))
        pending = await sdk.store.detached_results("f")
        assert [(j["id"], j["_follower"]) for j in pending] == [(jobs["survey"]["id"], True)]
        assert await sdk.store.detached_results("before") == [], "that fork never held the call"
        # The origin reads both and may archive the report; the survey waits for the fork.
        await sdk._wake_for_results("c")
        assert (await runs_of(sdk, "c"))[-1]["status"] == "completed"
        archived = await sdk.store.archive_jobs("c", [jobs["survey"]["id"]])
        assert archived["skipped"] == [{"job_id": jobs["survey"]["id"], "reason": "followers_pending"}]

        await sdk._wake_for_results("f")
        fork_beats = await Timelines(sdk.store).as_owner(OWNER).beats("conv-f")
        assert fork_beats[-1].text == "results: payload-survey"
        assert (await sdk.store.readable_job("f", jobs["survey"]["id"]))["state"] == "completed"
        assert await sdk.store.readable_job("f", jobs["report"]["id"]) is None
        assert await sdk.store.detached_results("f") == []
        assert (await sdk.store.archive_jobs("c", [jobs["survey"]["id"]]))["archived"] == [jobs["survey"]["id"]]


async def test_a_slow_call_is_handed_off_detached_and_the_agent_decides(config):
    """Any tool gets this without opting in: a blocking sync handler runs in a worker
    thread, and once it outlives the foreground wait the call is detached. The run
    finishes, and the result starts a run of its own."""
    import threading
    release = threading.Event()

    def blocking(arguments, controller):
        release.wait(10)
        return "payload-thread"
    tool = ToolSpec(name="report", description="d", arguments=SlowArgs, handler=blocking)
    assert tool.background_supported
    model = ScriptedModel([tool_completion("report", {"label": "s"}, "c1"),
                           Completion("still working on it"), answer_with_results])
    async with sdk_for(async_config(config, foreground_yield_after_seconds=0.3), model,
                       tools=[tool]) as sdk:
        first = await sdk.as_owner(OWNER).run("c", "make the report")
        assert first.status == "completed" and first.content == "still working on it"
        job = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]
        assert (job["requested_mode"], job["background_reason"]) == ("detached", "foreground_wait_exceeded")
        envelope = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "background_jobs" in envelope.content and "detached" in envelope.content
        release.set()
        assert await woken(sdk, "c")
        beats = await Timelines(sdk.store).as_owner(OWNER).beats("conv-c")
        assert beats[-1].text == "results: payload-thread"


async def test_a_fork_is_told_where_its_ancestors_job_goes(config):
    release = asyncio.Event()
    tools = [slow_tool("survey", release, "payload-survey", fork_delivery="follow"),
             slow_tool("report", release, "payload-report")]
    model = ScriptedModel([detached("survey", "c1"), detached("report", "c2"), Completion("started")])
    async with sdk_for(async_config(config), model, tools=tools) as sdk:
        owner = sdk.as_owner(OWNER)
        await owner.run("c", "go")
        await owner.fork_conversation("c", "f")
        rows = (await sdk.store.list_jobs("c", view="all", limit=10))[0]
        jobs = {j["tool_name"]: j["id"] for j in rows}
        codes = {j["tool_name"]: j["code"] for j in rows}
        assert sorted(codes.values()) == ["aaa", "aab"]
        # The fork names its ancestor's jobs by the codes in its history.
        assert await sdk.store.job_by_code("f", codes["report"]) == jobs["report"]
        assert await sdk.store.job_by_code("f", "zzz") is None
        origin = await sdk._job_not_here("f", jobs["report"])
        follow = await sdk._job_not_here("f", jobs["survey"])
        cancel = await sdk._job_not_here("f", jobs["report"], cancel=True)
        unknown = await sdk._job_not_here("f", "no-such-job")
        assert "delivered only there" in origin
        assert "will be delivered here" in follow
        assert "only be cancelled there" in cancel
        assert unknown == "No such background job in this conversation."
        # The origin itself never gets these: the job is its own.
        assert await sdk.store.ancestor_job("c", jobs["report"]) is None
        release.set()


async def test_detached_is_offered_to_the_model_and_refused_for_foreground_only_tools(config):
    release = asyncio.Event()
    foreground = ToolSpec(name="quick", description="q", arguments=SlowArgs,
                          handler=lambda arguments, controller: "done", background_supported=False)
    model = ScriptedModel([tool_completion("quick", {"label": "s", "execution_mode": "detached"}, "c1"),
                           Completion("ok")])
    async with sdk_for(async_config(config), model, tools=[foreground, slow_tool("report", release, "x")]) as sdk:
        schemas = {t["function"]["name"]: t for t in sdk.tool_schemas}
        mode = schemas["report"]["function"]["parameters"]["properties"]["execution_mode"]
        assert mode["enum"] == ["foreground", "background", "detached"]
        assert "execution_mode" not in schemas["quick"]["function"]["parameters"]["properties"]
        await sdk.as_owner(OWNER).run("c", "go")
        replies = [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert any("foreground-only" in r for r in replies)
    with pytest.raises(ValueError, match="fork_delivery"):
        slow_tool("bad", release, "x", fork_delivery="everywhere")
