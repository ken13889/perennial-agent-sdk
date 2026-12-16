"""Several accounts of the owner: where each conversation goes and when it moves."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

cc = pytest.importorskip("claude_agent_sdk")

from perennial_agent import ConfigurationError, GenerationDeferred  # noqa: E402
from perennial_agent.claude_accounts import ClaudeAccounts  # noqa: E402
from perennial_agent.claude_code import ClaudeCodeModel, claude_code_command  # noqa: E402
from tests.test_claude_code import FakeClaude, complete, endpoint  # noqa: E402


class PerAccount(FakeClaude):
    """A fake whose limit reports and sign-in depend on the account's config folder."""

    def __init__(self, script):
        super().__init__(script)
        self.rates, self.errors, self.used = {}, {}, []

    async def __call__(self, turn):
        folder = Path(turn.options.env["CLAUDE_CONFIG_DIR"]).name
        account = "default" if folder == "signin" else folder
        self.used.append(account)
        self.rate, self.error = self.rates.get(account), self.errors.get(account)
        async for message in super().__call__(turn):
            yield message


def rate(status="allowed", used=None, window="five_hour", resets_in=3600):
    return cc.RateLimitInfo(status, resets_at=int(time.time()) + resets_in,
                            rate_limit_type=window, utilization=used)


def two_accounts(tmp_path, texts=12):
    fake = PerAccount([("text", f"reply {n}") for n in range(texts)])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    model.accounts.add("Second")
    return model, fake


def history(*turns):
    messages = []
    for index, text in enumerate(turns):
        messages.append({"role": "assistant" if index % 2 else "user", "content": text})
    return messages


async def test_conversations_spread_and_stay_on_their_account(tmp_path):
    model, fake = two_accounts(tmp_path)
    first = await complete(model, history("a"), conversation="A")
    await complete(model, history("b"), conversation="B")
    await complete(model, history("a", first.content, "more"), conversation="A")
    assert fake.used == ["default", "second", "default"]
    assert fake.turns[2]["resume"] == "session-1", "the session continues on its account"


async def test_a_reached_limit_moves_the_conversation_to_another_account(tmp_path):
    model, fake = two_accounts(tmp_path)
    first = await complete(model, history("a"), conversation="A")
    fake.rates["default"] = rate("rejected")
    second = await complete(model, history("a", first.content, "more"), conversation="A")
    assert fake.used == ["default", "default", "second"]
    assert second.raw["claude_code"]["mode"] == "seeded"
    assert "conversation-so-far" in fake.turns[-1]["prompt"]
    assert model.accounts.get("default").limit.state() is not None
    fake.rates["second"] = rate("rejected")
    with pytest.raises(GenerationDeferred) as deferred:
        await complete(model, history("c"), conversation="C")
    assert deferred.value.reason == "provider_usage_limit"
    assert 30 <= deferred.value.retry_after_seconds <= 900


async def test_a_nearly_full_account_is_left_when_another_has_room(tmp_path):
    model, fake = two_accounts(tmp_path)
    fake.rates["default"] = rate(used=0.97)
    first = await complete(model, history("a"), conversation="A")
    await complete(model, history("a", first.content, "more"), conversation="A")
    assert fake.used == ["default", "second"]
    assert model.accounts.get("default").usage()["five_hour"]["utilization"] == 0.97


def test_new_work_goes_to_the_weekly_limit_that_resets_soonest(tmp_path):
    accounts = ClaudeAccounts(endpoint(tmp_path).claude_code)
    accounts.add("Second")
    accounts.get("default").record_usage({"rate_limit_type": "seven_day", "utilization": 0.1,
                                          "resets_at": time.time() + 500_000})
    accounts.get("second").record_usage({"rate_limit_type": "seven_day", "utilization": 0.1,
                                         "resets_at": time.time() + 5_000})
    assert accounts.choose(current=None, load={}, last_used={}).id == "second"
    assert accounts.choose(current=None, load={"second": 1}, last_used={}).id == "default"
    assert accounts.choose(current="default", load={}, last_used={}).id == "default"


async def test_a_signed_out_account_is_skipped(tmp_path):
    model, fake = two_accounts(tmp_path)
    fake.errors["default"] = "authentication_failed"
    await complete(model, history("a"), conversation="A")
    await complete(model, history("b"), conversation="B")
    assert fake.used == ["default", "second", "second"]


async def test_disabled_accounts_are_not_used(tmp_path):
    model, fake = two_accounts(tmp_path)
    model.accounts.update("default", enabled=False)
    await complete(model, history("a"), conversation="A")
    assert fake.used == ["second"]
    model.accounts.update("second", enabled=False)
    with pytest.raises(ConfigurationError, match="No Claude account"):
        await complete(model, history("b"), conversation="B")


def test_the_sign_in_folder_is_never_committed(tmp_path):
    accounts = ClaudeAccounts(endpoint(tmp_path).claude_code)
    accounts.add("Second")
    assert (accounts.root / ".gitignore").read_text(encoding="utf-8").endswith("*\n")


def test_the_account_commands(tmp_path, capsys):
    root = ["--config-dir", str(tmp_path / "signin")]
    accounts = ClaudeAccounts(endpoint(tmp_path).claude_code)
    assert claude_code_command(["add", "Work sub", *root]) == 0
    added = accounts.get("work-sub")
    assert added.config_dir == accounts.root / "accounts" / "work-sub"
    added.config_dir.mkdir(parents=True)
    added.limit.block(None, 900)
    assert claude_code_command(["accounts", *root]) == 0
    assert "limit reached" in capsys.readouterr().out
    assert claude_code_command(["retry", "--account", "work-sub", *root]) == 0
    assert claude_code_command(["disable", "work-sub", *root]) == 0
    assert not accounts.get("work-sub").enabled
    assert claude_code_command(["remove", "work-sub", *root]) == 0
    assert [a.id for a in accounts.list()] == ["default"] and not added.config_dir.exists()
    assert claude_code_command(["remove", "default", *root]) == 1
