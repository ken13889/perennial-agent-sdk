"""Revision 28: the model names background jobs by short per-conversation codes (``aaa``,
``aab``, ...) and manages them with one tool, ``background_jobs``. Hosts keep the UUID."""
from __future__ import annotations

import asyncio
import json

import pytest

from continuum_agent import Completion
from continuum_agent.shortcodes import next_code, normalized
from tests.helpers import ScriptedModel, tool_completion
from tests.test_async_jobs import async_config, sdk_for
from tests.test_detached_jobs import OWNER, detached, slow_tool


def test_codes_count_up_and_grow_instead_of_wrapping():
    assert next_code(None) == "aaa"
    assert [next_code(c) for c in ("aaa", "aaz", "azz", "zzy")] == ["aab", "aba", "baa", "zzz"]
    assert next_code("zzz") == "aaaa", "a code is never reused"
    assert next_code("zzzz") == "aaaaa"
    assert normalized(" AAB ") == "aab"
    assert normalized("ab") is None and normalized("a1b") is None and normalized(7) is None


def jobs_call(ids, call_id, action="status", **arguments):
    return tool_completion("background_jobs", {"action": action, "ids": ids, **arguments}, call_id)


async def test_one_call_reads_several_jobs_and_says_which_ids_are_unknown(config):
    release = asyncio.Event()
    release.set()
    replies = []

    def read_all(messages):
        return jobs_call(["aaa", "AAB", "zzz"], "read", action="wait", timeout_seconds=5)

    def done(messages):
        replies.append(json.loads(messages[-1]["content"]))
        return Completion("both read")

    model = ScriptedModel([detached("first", "c1"), detached("second", "c2"), read_all, done])
    tools = [slow_tool("first", release, "payload-one"), slow_tool("second", release, "payload-two")]
    async with sdk_for(async_config(config, default_delivery="manual"), model, tools=tools) as sdk:
        result = await sdk.as_owner(OWNER).run("c", "two reports")
        assert result.content == "both read"
        rows = (await sdk.store.list_jobs("c", view="all", limit=10))[0]
        assert sorted(j["code"] for j in rows) == ["aaa", "aab"]
        entries = replies[0]["jobs"]
        assert [e["job_id"] for e in entries] == ["aaa", "aab", "zzz"]
        assert [e.get("result") for e in entries[:2]] == ["payload-one", "payload-two"]
        assert entries[2]["error"] == "No such background job in this conversation."
        assert not any(j["id"] in json.dumps(replies) for j in rows), "the model never sees a UUID"
        # Both results were read in that reply, so both are retrieved.
        for job in rows:
            assert (await sdk.store.get_job("c", job["id"]))["retrieved_at"] is not None
        # The host's view keeps the UUID and shows the code.
        listed = (await sdk.as_owner(OWNER).jobs("c", view="all"))["jobs"]
        assert {(j["job_id"], j["code"]) for j in listed} == {(j["id"], j["code"]) for j in rows}


async def test_a_fork_continues_after_its_lineages_codes(config):
    release = asyncio.Event()
    model = ScriptedModel([detached("report", "c1"), Completion("started"),
                           detached("report", "c2"), Completion("started again")])
    async with sdk_for(async_config(config), model, tools=[slow_tool("report", release, "x")]) as sdk:
        owner = sdk.as_owner(OWNER)
        await owner.run("c", "go")
        await owner.fork_conversation("c", "f")
        await owner.run("f", "go again")
        mine = (await sdk.store.list_jobs("f", view="all", limit=10))[0]
        assert [j["code"] for j in mine] == ["aab"], "aaa is the job the fork inherited"
        assert await sdk.store.job_by_code("f", "aab") == mine[0]["id"]
        inherited = (await sdk.store.list_jobs("c", view="all", limit=10))[0][0]
        assert await sdk.store.job_by_code("f", "aaa") == inherited["id"]
        release.set()


@pytest.mark.parametrize("allowed", [True, False])
async def test_the_tool_offers_cancel_only_when_the_host_allows_it(config, allowed):
    async with sdk_for(async_config(config, allow_model_cancel=allowed), ScriptedModel([])) as sdk:
        schema = next(t for t in sdk.tool_schemas if t["function"]["name"] == "background_jobs")
        actions = schema["function"]["parameters"]["properties"]["action"]["enum"]
        assert ("cancel" in actions) is allowed
        assert ("cancel:" in schema["function"]["description"]) is allowed
        names = {t["function"]["name"] for t in sdk.tool_schemas}
        assert not names & {"list_background_jobs", "get_background_job",
                            "wait_for_background_job", "cancel_background_job"}
