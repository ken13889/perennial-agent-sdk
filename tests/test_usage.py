"""Token usage totals: token types, project paths and what a run adds to them."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio

from perennial_agent import Perennial, SecretBox
from perennial_agent.blobcrypt import Keyring
from perennial_agent.usage import check_project, prompt_band, token_types
from tests.helpers import FakeEmbedder, FakeIndex, TestCounter

KEY = "sk-usage-0000000000-KEYS"
CHAT = {"prompt_tokens": 2110, "completion_tokens": 40, "total_tokens": 2150,
        "prompt_tokens_details": {"cached_tokens": 2000, "cache_write_tokens": 100, "audio_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 30, "audio_tokens": 0}}


@pytest.mark.parametrize(("usage", "expected"), [
    (CHAT, {"input": 10, "cache_read": 2000, "cache_write": 100, "output": 10, "reasoning": 30}),
    # Responses API, with cache lifetimes.
    ({"input_tokens": 500, "output_tokens": 5, "input_tokens_details": {
        "cache_write_tokens": 400, "cache_write_tokens_details": {"ttl_30m_tokens": 400, "ttl_12h_tokens": 0}}},
     {"input": 100, "cache_write_30m": 400, "output": 5}),
    # DeepSeek.
    ({"prompt_tokens": 100, "completion_tokens": 7, "prompt_cache_hit_tokens": 60},
     {"input": 40, "cache_read": 60, "output": 7}),
    # Claude Code backend: the input total includes cache reads and writes.
    ({"prompt_tokens": 1000, "completion_tokens": 9, "cache_read_input_tokens": 700,
      "cache_creation_input_tokens": 200, "cache_creation": {"ephemeral_1h_input_tokens": 150,
                                                            "ephemeral_5m_input_tokens": 50}},
     {"input": 100, "cache_read": 700, "cache_write_1h": 150, "cache_write_5m": 50, "output": 9}),
    # Reasoning reported outside the output total.
    ({"prompt_tokens": 10, "completion_tokens": 5, "completion_tokens_details": {"reasoning_tokens": 50}},
     {"input": 10, "output": 5, "reasoning": 50}),
    ({}, {}),
])
def test_token_types_do_not_overlap(usage, expected):
    assert token_types(usage) == expected


def test_projects_and_prompt_bands():
    assert check_project(None) == "" and check_project("acme.web_1.check-out") == "acme.web_1.check-out"
    for wrong in ("a..b", ".a", "a b", "a%", ".".join("x" * 9), 5):
        with pytest.raises(ValueError, match="project"):
            check_project(wrong)
    assert [prompt_band(n) for n in (10, 200_000, 200_001, 600_000)] == [0, 128_000, 200_000, 512_000]


@pytest_asyncio.fixture
async def platform(config):
    box = SecretBox(Keyring({"a": b"a" * 32}, "a"))
    async with Perennial(config, secrets=box) as instance:
        await instance.vendors.add("work", base_url="https://api.example.com/v1")
        await instance.vendors.add_key("work", "main", KEY)
        await instance.vendors.set_model("work", "small-model")
        yield instance


async def agent_on(platform, usage: dict | None, *, content: str = "answer"):
    agent = await platform.agent("coder", vendor="work", model="small-model",
                                 embedder=FakeEmbedder(), index=FakeIndex(), token_counter=TestCounter())

    def handler(request):
        assert json.loads(request.content)["stream"]
        chunks = [{"service_tier": "default",
                   "choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}]
        if usage is not None:
            chunks.append({"choices": [], "usage": usage})
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(200, text=body + "data: [DONE]\n\n")

    await agent.model.client.aclose()
    agent.model.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return agent


async def test_each_call_adds_to_the_totals_of_its_project(platform):
    agent = await agent_on(platform, CHAT)
    owner = agent.as_owner("owner")
    for number, project in enumerate(["acme.web", "acme.web", "acme.app.ios", "acmeother", None]):
        assert (await owner.run(f"c{number}", "hi", project=project)).status == "completed"

    one = {"input": 10, "cache_read": 2000, "cache_write": 100, "output": 10, "reasoning": 30}

    def times(n):
        return {kind: count * n for kind, count in one.items()}

    [row] = await platform.usage.totals(project="acme", group_by=("vendor", "key", "model", "service_tier"))
    assert row == {"vendor": "work", "key": "main", "model": "small-model", "service_tier": "default",
                   "tokens": times(3)}
    rows = await platform.usage.totals(project="acme", group_by=("project",))
    assert [(r["project"], r["tokens"]) for r in rows] == [("acme.app.ios", times(1)), ("acme.web", times(2))]
    rows = await platform.usage.totals(group_by=("project",), depth=1)
    assert [(r["project"], r["tokens"]["input"]) for r in rows] == [("", 10), ("acme", 30), ("acmeother", 10)]
    today = datetime.now(UTC).date().isoformat()
    assert [r["day"] for r in await platform.usage.totals(group_by=("day",))] == [today]
    assert await platform.usage.totals(since=datetime.now(UTC) + timedelta(hours=1)) == []
    with pytest.raises(ValueError, match="time zone"):
        await platform.usage.totals(since=datetime(2026, 1, 1))

    events = await agent.store.list_events("c0")
    [recorded] = [e.data for e in events if e.kind == "model.usage.recorded"]
    assert (recorded["project"], recorded["vendor"], recorded["key"]) == ("acme.web", "work", "main")
    assert recorded["cache_write_tokens"] == 100 and recorded["token_types"] == one


async def test_a_queued_run_keeps_its_project_and_a_call_without_usage_is_counted(platform):
    agent = await agent_on(platform, None)
    owner = agent.as_owner("owner")
    await owner.enqueue("c", "later", project="acme.batch")
    assert (await owner.resume("c")).status == "completed"
    await owner.enqueue("c", "queued", project="acme.queue", when_busy="queue")
    assert (await owner.resume("c")).status == "completed"
    rows = await platform.usage.totals(group_by=("project",))
    assert rows == [{"project": "acme.batch", "tokens": {"unreported": 1}},
                    {"project": "acme.queue", "tokens": {"unreported": 1}}]


async def test_totals_survive_deleting_the_conversation(platform):
    agent = await agent_on(platform, CHAT)
    await agent.as_owner("owner").run("c", "hi", project="acme")
    await agent.as_owner("owner").delete_conversation("c")
    [row] = await platform.usage.totals(project="acme")
    assert row["tokens"]["cache_read"] == 2000


async def test_a_run_the_sdk_starts_itself_stays_in_the_project(platform):
    from perennial_agent.leases import run_leased

    agent = await agent_on(platform, CHAT)
    await agent.as_owner("owner").run("c", "hi", project="acme.web")

    async def operation(lease):
        return await agent.store.start_run(lease, "c", "a job finished", "wake-1", wake=True)

    run = await run_leased(agent.store, "run:c", 30, operation)
    assert run["project"] == "acme.web"
