"""Changing an agent's tools: a new profile, then idle conversations move to it."""
from __future__ import annotations

import pytest
from pydantic import BaseModel

from perennial_agent import Completion, Perennial, SecretBox, ToolResult, ToolSpec
from perennial_agent.blobcrypt import Keyring
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, make_sdk


class Echo(BaseModel):
    text: str


async def echo(arguments, controller):
    return ToolResult(arguments["text"])


def with_echo() -> list[ToolSpec]:
    return [ToolSpec("echo", "Echo text.", Echo, echo)]


@pytest.fixture
def platform_box():
    return SecretBox(Keyring({"a": b"a" * 32}, "a"))


async def test_idle_conversations_move_busy_ones_stay_and_remaining_counts_down(config, platform_box):
    run_command = PendingExecutor()
    old_model = ScriptedModel([Completion("one"), Completion("two"), Completion("three"),
                               tool_completion("run_command", {"command": "build"}, "b")])
    async with make_sdk(config, old_model, partition="agent-v1", profile_revision="1",
                        run_command=run_command) as old:
        owner = old.as_owner("owner")
        for name in ("idle-1", "idle-2", "idle-3"):
            assert (await owner.run(name, "hi")).status == "completed"
        assert (await owner.run("busy", "build it")).status == "waiting_tool"
        new_model = ScriptedModel([Completion("now with echo")])
        async with make_sdk(config, new_model, partition="agent-v2", profile_revision="2",
                            run_command=run_command, tools=with_echo()) as new, \
                Perennial(config, secrets=platform_box) as platform:
            assert old.profile_fingerprint != new.profile_fingerprint
            first = await platform.move_all(old, new, limit=2)
            assert len(first["moved"]) == 2 and first["busy"] == [] and first["remaining"] == 2
            second = await platform.move_all(old, new, limit=2)
            assert len(second["moved"]) == 1 and second["busy"] == ["busy"]
            assert second["remaining"] == 1
            third = await platform.move_all(old, new, limit=2)
            assert third == {"moved": [], "busy": ["busy"], "remaining": 1}
            moved = (first["moved"] + second["moved"])
            assert sorted(moved) == ["idle-1", "idle-2", "idle-3"]
            # A moved conversation runs with the new tool list.
            assert (await new.as_owner("owner").run(moved[0], "again")).status == "completed"
            assert "echo" in {t["function"]["name"] for t in new_model.calls[-1]["tools"]}
            assert (await old.store.conversation("busy"))["partition"] == "agent-v1"
            assert (await new.store.conversation(moved[0]))["partition"] == "agent-v2"


async def test_a_conversation_without_a_partition_can_be_the_source(config):
    async with make_sdk(config, ScriptedModel([Completion("hi")])) as old:
        await old.as_owner("owner").run("c", "hi")
        async with make_sdk(config, ScriptedModel([]), partition="next", tools=with_echo()) as new:
            result = await new.as_system().reconfigure_partitions(
                expected_partition=None, expected_fingerprint=old.profile_fingerprint)
            assert result == {"moved": ["c"], "busy": [], "remaining": 0}


async def test_a_stale_fingerprint_moves_nothing(config):
    async with make_sdk(config, ScriptedModel([Completion("hi")]), partition="a") as old:
        await old.as_owner("owner").run("c", "hi")
        async with make_sdk(config, ScriptedModel([]), partition="b") as new:
            result = await new.as_system().reconfigure_partitions(
                expected_partition="a", expected_fingerprint="0" * 64)
            assert result == {"moved": [], "busy": [], "remaining": 0}
            with pytest.raises(ValueError, match="limit"):
                await new.as_system().reconfigure_partitions(
                    expected_partition="a", expected_fingerprint="x", limit=0)
