"""The shipped examples run and demonstrate what they claim (offline, deterministic)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "orchestration"


def load(name: str):
    sys.path.insert(0, str(EXAMPLES))
    try:
        spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(EXAMPLES))


async def test_example_a_responses_conversation():
    pytest.importorskip("openai")
    facts = await load("a_responses_conversation").main()
    assert facts["restored"] and facts["linked"]
    assert facts["second"] == "Split the worker into two queues."


async def test_example_b_async_docker_build():
    facts = await load("b_async_docker_build").main()
    assert facts["first"] == "waiting_tool" and facts["receipt"] == "accepted"
    assert facts["final"] == "The image was built: sha256:feed."
    assert facts["dispatches"] == 1


async def test_example_c_authorization_hook():
    facts = await load("c_authorization_hook").main()
    assert facts["blocked"] == "waiting_authorization"
    assert facts["decision"] == "applied"
    assert facts["final"] == "requests is installed."
    assert facts["executed"] == ["pip install requests"]


async def test_example_d_git_event_wakes_agent():
    facts = await load("d_git_event_wakes_agent").main()
    assert (facts["first"], facts["retry"]) == ("queued", "deduplicated")
    assert len(facts["handled"]) == 1 and facts["model_saw_signal"]
    assert facts["model_calls"] == 1


async def test_example_e_crash_recovery_across_real_processes():
    facts = await load("e_crash_recovery").main()
    assert facts["exit_1"] == 0 and facts["exit_2"] == 17
    assert facts["recovered_1"] == "Deployed successfully."
    assert facts["refused_to_rerun"] is True
    assert facts["recovered_2"] == "Understood: the deploy ran."
    # Each scenario's command ran exactly once in the outside world: never repeated.
    assert facts["executions"] == {"crash-after-accept": 1, "crash-in-flight": 1}


async def test_example_f_multiple_agents():
    facts = await load("f_multiple_agents").main()
    assert facts["identities"] == {f"agent-{n}": (f"agent-{n}", f"sbx-{n}") for n in range(1, 5)}
    assert facts["answers"] == {
        f"agent-{n}": f"[task {n}] finished with: agent-{n} output" for n in range(1, 5)}
    assert facts["pending_after"] == 0


async def test_example_g_credit_gate():
    facts = await load("g_credit_gate").main()
    assert facts["paused_reason"] == "awaiting_generation_gate"
    assert facts["final"] == "Credit approved; generation completed."


async def test_example_h_admission_queue():
    facts = await load("h_admission_queue").main()
    assert facts["positions"] == [1] and facts["final"] == "done"
    assert facts["queues"][0]["admitted_total"] == 1


async def test_example_i_profiles_and_queue():
    facts = await load("i_profiles_and_queue").main()
    assert facts["promoted"] and facts["queued"] == "queued_behind_run"
    assert facts["callers"] == ["worker-1"]
    assert facts["feed_conversations"] == ["planner", "worker"]
    assert facts["first"] == "task finished" and facts["second"] == "follow-up finished"
