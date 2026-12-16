"""The plan's usage limit (claude_code backend) and picking runs up after a restart."""
from __future__ import annotations

import json
import time

import pytest

cc = pytest.importorskip("claude_agent_sdk")

from perennial_agent import Completion, GenerationDeferred  # noqa: E402
from perennial_agent.claude_code import ClaudeCodeModel, claude_code_command  # noqa: E402
from tests.helpers import ScriptedModel  # noqa: E402
from tests.orch import make_sdk  # noqa: E402
from tests.test_async_jobs import until  # noqa: E402
from tests.test_claude_code import FakeClaude, complete, endpoint, sdk_with  # noqa: E402

HELLO = [{"role": "user", "content": "hi"}]


def rejected(**kwargs):
    return cc.RateLimitInfo("rejected", resets_at=int(time.time()) + 86_400, **kwargs)


def limit_of(model, account="default"):
    return model.accounts.get(account).limit


def due(model):
    """Make the next probe due now."""
    path = limit_of(model).path
    path.write_text(json.dumps({**limit_of(model).state(), "next_try": 0}), encoding="utf-8")


async def test_a_reached_limit_stops_every_conversation_until_a_probe(tmp_path):
    fake = FakeClaude([("text", "no"), ("text", "back")], rate=rejected())
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    with pytest.raises(GenerationDeferred) as first:
        await complete(model, HELLO, conversation="A")
    assert first.value.reason == "provider_usage_limit"
    assert first.value.retry_after_seconds == 900, "a day-long limit is still probed"
    with pytest.raises(GenerationDeferred):
        await complete(model, HELLO, conversation="B")
    assert len(fake.turns) == 1, "no CLI is started while the limit holds"
    # The hold is on disk, so a restarted process keeps it.
    with pytest.raises(GenerationDeferred):
        await complete(ClaudeCodeModel(endpoint(tmp_path), runner=fake), HELLO)
    due(model)
    fake.rate = None
    assert (await complete(model, HELLO, conversation="B")).content == "back"
    assert limit_of(model).state() is None


@pytest.mark.parametrize("allowed", [False, True])
async def test_pay_as_you_go_is_off_unless_allowed(tmp_path, allowed):
    fake = FakeClaude([("text", "paid"), ("text", "more")], rate=rejected(overage_status="allowed"))
    model = ClaudeCodeModel(endpoint(tmp_path, allow_overage=allowed), runner=fake)
    assert (await complete(model, HELLO, conversation="A")).content == "paid", "already billed"
    if allowed:
        assert (await complete(model, HELLO, conversation="B")).content == "more"
    else:
        with pytest.raises(GenerationDeferred):
            await complete(model, HELLO, conversation="B")
        assert len(fake.turns) == 1
        assert limit_of(model).state()["next_try"] > time.time() + 80_000, "no billed probes"


async def test_the_retry_command_lifts_the_hold(tmp_path, capsys):
    model = ClaudeCodeModel(endpoint(tmp_path), runner=FakeClaude([], rate=None))
    limit_of(model).block(None, 900)
    assert claude_code_command(["retry", "--config-dir", str(model.accounts.root)]) == 0
    assert limit_of(model).state() is None and "lifted" in capsys.readouterr().out


async def test_a_waiting_run_is_flagged_and_resumed_by_a_manual_retry(config, tmp_path):
    fake = FakeClaude([("text", "lost"), ("text", "done")], rate=rejected())
    sdk, _ = sdk_with(config, tmp_path, fake)
    async with sdk:
        result = await sdk.as_owner("me").run("c", "go")
        assert result.status == "paused" and result.reason == "awaiting_usage_limit"
        listed = await sdk.as_system().list_runs(reason="awaiting_usage_limit")
        assert [row["conversation_id"] for row in listed] == ["c"]
        fake.rate = None
        assert await sdk.as_system().retry_usage_limited() == ["c"]

        async def completed():
            return (await sdk.as_owner("me").status("c"))["status"] == "completed"

        assert await until(completed)


async def test_resume_unfinished_picks_up_an_abandoned_run(config):
    async with make_sdk(config, ScriptedModel([Completion("recovered")])) as sdk:
        # What a killed process leaves: a running run whose lease has expired.
        await sdk.store.create_conversation("c", "system", owner_id="me")
        lease = await sdk.store.acquire("run:c", 30)
        await sdk.store.start_run(lease, "c", "go", "r1")
        await sdk.store.release(lease)
        report = await sdk.as_system().resume_unfinished()
        assert [(r["conversation_id"], r["reason"], r["action"]) for r in report] == [
            ("c", "runner_lost", "resuming")]

        async def completed():
            return (await sdk.as_owner("me").status("c"))["status"] == "completed"

        assert await until(completed)
