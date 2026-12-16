"""Vendors, sealed keys, key rotation and the platform that builds agents on them."""
from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from perennial_agent import ConfigurationError, Perennial, ProviderError, SecretBox
from perennial_agent import schema as s
from perennial_agent.blobcrypt import Keyring
from perennial_agent.manage import main
from perennial_agent.providers import OpenAICompatible
from perennial_agent.secretbox import write_key_file
from perennial_agent.types import GenerationScope, current_generation
from tests.helpers import FakeEmbedder, FakeIndex, TestCounter

URL = "https://api.example.com/v1"
FIRST, SECOND = "sk-first-0000000000-AAAA", "sk-second-000000000-BBBB"


def box(*ids: str) -> SecretBox:
    keys = {key_id: (key_id.encode() * 32)[:32] for key_id in ids or ("a",)}
    return SecretBox(Keyring(keys, next(iter(keys))))


@pytest_asyncio.fixture
async def platform(config):
    async with Perennial(config, secrets=box()) as instance:
        yield instance


async def vendor_with_keys(platform, *secrets: str) -> None:
    await platform.vendors.add("work", base_url=URL)
    for number, secret in enumerate(secrets):
        await platform.vendors.add_key("work", f"k{number}", secret)
    await platform.vendors.set_model("work", "small-model")


def test_a_sealed_secret_opens_only_with_its_key_and_context():
    sealed = box("a").seal(FIRST, "vendor|https://api.example.com")
    assert FIRST not in sealed and sealed != box("a").seal(FIRST, "vendor|https://api.example.com")
    assert box("a").open(sealed, "vendor|https://api.example.com") == FIRST
    with pytest.raises(ConfigurationError, match="another endpoint"):
        box("a").open(sealed, "vendor|https://attacker.example")
    with pytest.raises(ConfigurationError, match="not configured"):
        box("b").open(sealed, "vendor|https://api.example.com")
    rotated = box("b", "a").rewrap(sealed, "vendor|https://api.example.com")
    assert box("b").open(rotated, "vendor|https://api.example.com") == FIRST


async def test_the_key_file_is_created_once_and_read_back(tmp_path, monkeypatch):
    path = tmp_path / "secrets.key"
    assert await main(["secrets-key", str(path)]) == 0
    with pytest.raises(FileExistsError):
        write_key_file(path)
    monkeypatch.setenv("PERENNIAL_SECRETS_KEY_FILE", str(path))
    loaded = SecretBox.from_env()
    assert loaded is not None and loaded.open(loaded.seal("x", "c"), "c") == "x"
    path.write_text("not a key\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="key file"):
        SecretBox.from_env()


async def test_keys_are_write_only_and_stored_sealed(platform):
    await vendor_with_keys(platform, FIRST)
    listed = await platform.vendors.list_keys("work")
    assert listed == [{"label": "k0", "hint": "AAAA", "enabled": True,
                       "held_until": None, "held_reason": None}]
    stored = await platform._store.call(lambda c: c.scalar(select(s.vendor_keys.c.secret)), write=False)
    assert FIRST not in stored
    assert (await platform.vendors.get("work"))["keys"] == 1


async def test_a_key_is_bound_to_its_url(platform):
    await vendor_with_keys(platform, FIRST)
    with pytest.raises(ValueError, match="bound to their URL"):
        await platform.vendors.update("work", base_url="https://attacker.example/v1")
    # Editing the database directly does not redirect the key either.
    await platform._store.call(lambda c: c.execute(update(s.vendors).values(base_url="https://attacker.example/v1")))
    pool = await platform.vendors.keys("work", "https://attacker.example/v1")
    with pytest.raises(ConfigurationError, match="another endpoint"):
        await pool.acquire(set())


async def test_keys_need_a_master_key(config):
    async with Perennial(config) as platform:
        await platform.vendors.add("work", base_url=URL)
        with pytest.raises(ConfigurationError, match="PERENNIAL_SECRETS_KEY_FILE"):
            await platform.vendors.add_key("work", "k", FIRST)


async def test_a_conversation_stays_on_one_key_and_conversations_spread(platform):
    await vendor_with_keys(platform, FIRST, SECOND)
    pool = await platform.vendors.keys("work", URL)
    used: Counter[str] = Counter()
    for number in range(40):
        token = current_generation.set(GenerationScope(f"conversation-{number}", "run", "agent"))
        try:
            lease = await pool.acquire(set())
            assert lease == await pool.acquire(set())
            used[lease.secret] += 1
        finally:
            current_generation.reset(token)
    assert set(used) == {FIRST, SECOND}


def reply(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})


async def adapter(platform, handler, **options) -> OpenAICompatible:
    endpoint = await platform.vendors.endpoint("work", "small-model", stream=False,
                                               retry_base_seconds=0, **options)
    return OpenAICompatible(endpoint, httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                            keys=await platform.vendors.keys("work", endpoint.base_url))


@pytest.mark.parametrize(("status", "reason"), [(429, "rate_limited"), (401, "refused")])
async def test_a_limited_or_refused_key_hands_the_request_to_the_next(platform, status, reason):
    await vendor_with_keys(platform, FIRST, SECOND)
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(status, headers={"Retry-After": "600"}, json={})
        return reply("done")

    model = await adapter(platform, handler)
    assert (await model.complete([{"role": "user", "content": "hi"}], max_output_tokens=10)).content == "done"
    assert len(set(seen)) == 2
    held = [key for key in await platform.vendors.list_keys("work") if key["held_reason"]]
    assert [key["held_reason"] for key in held] == [reason]
    # The held key is left alone until the hold ends or the user lifts it.
    await model.complete([{"role": "user", "content": "again"}], max_output_tokens=10)
    assert seen[2] == seen[1]
    await platform.vendors.update_key("work", held[0]["label"], release=True)
    assert not any(key["held_reason"] for key in await platform.vendors.list_keys("work"))


async def test_every_key_limited_is_a_rate_limit(platform):
    await vendor_with_keys(platform, FIRST, SECOND)
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(429, headers={"Retry-After": "600"}, json={})

    model = await adapter(platform, handler, retries=0)
    with pytest.raises(ProviderError) as raised:
        await model.complete([{"role": "user", "content": "hi"}], max_output_tokens=10)
    assert raised.value.status_code == 429 and len(seen) == 2


async def test_models_are_listed_from_the_vendor_and_manual_ones_stay(platform):
    await vendor_with_keys(platform, FIRST)
    listing = {"data": [{"id": "big-model", "context_length": 200_000}, {"id": "small-model"}]}
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=listing)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        models = await platform.vendors.refresh_models("work", client=client)
        assert [(m["model"], m["context_window"], m["source"]) for m in models] == [
            ("big-model", 200_000, "listed"), ("small-model", None, "manual")]
        assert str(requests[0].url) == URL + "/models"
        assert requests[0].headers["authorization"] == "Bearer " + FIRST
        listing["data"] = []
        assert [m["model"] for m in await platform.vendors.refresh_models("work", client=client)] == [
            "small-model"]


async def test_agents_on_vendors_share_the_database_and_hand_over_conversations(platform):
    await vendor_with_keys(platform, FIRST)
    await platform.vendors.set_model("work", "large-model", context_window=64_000)
    fakes = {"embedder": FakeEmbedder(), "index": FakeIndex(), "token_counter": TestCounter()}
    with pytest.raises(KeyError, match="no model"):
        await platform.agent("coder", vendor="work", model="unknown")
    small = await platform.agent("coder", vendor="work", model="small-model", **fakes)
    assert await platform.agent("coder", vendor="work", model="small-model") is small
    large = await platform.agent("coder", vendor="work", model="large-model", **fakes)
    assert large.partition != small.partition
    assert large.config.model.context_window == 64_000 and large.config.model.base_url == URL

    authorizations: list[tuple[str, str]] = []

    def handler(request):
        authorizations.append((json.loads(request.content)["model"], request.headers["authorization"]))
        chunk = {"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    for agent in (small, large):
        await agent.model.client.aclose()
        agent.model.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert (await small.as_owner("owner").run("chat", "hello")).status == "completed"
    moved = await platform.move("chat", source=small, target=large)
    assert moved["partition"] == large.partition
    assert (await large.as_owner("owner").run("chat", "again")).status == "completed"
    assert authorizations == [("small-model", "Bearer " + FIRST), ("large-model", "Bearer " + FIRST)]


async def test_a_claude_subscription_vendor_takes_no_keys(platform, tmp_path):
    await platform.vendors.add("claude", kind="claude_subscription",
                               settings={"config_dir": str(tmp_path / "claude")})
    assert [m["model"] for m in await platform.vendors.list_models("claude")] == ["haiku", "opus", "sonnet"]
    endpoint = await platform.vendors.endpoint("claude", "opus")
    assert endpoint.api_style == "claude_code"
    assert endpoint.claude_code.config_dir == str(tmp_path / "claude")
    with pytest.raises(ValueError, match="signed in"):
        await platform.vendors.add_key("claude", "k", FIRST)


async def test_removing_a_vendor_removes_its_keys_and_models(platform):
    await vendor_with_keys(platform, FIRST)
    await platform.vendors.remove("work")
    assert await platform.vendors.list() == []
    for table in (s.vendor_keys, s.vendor_models):
        assert not await platform._store.call(lambda c, t=table: c.execute(select(t)).all(), write=False)
