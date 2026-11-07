"""Regression checks for the gateway's progress guards.

Run with:  py -3.12 checks/progress_guards.py
Requires PYTHONPATH to include the lab root and ../src (see run below).
"""
from __future__ import annotations

from harness.model_gateway import (
    _with_pending_directive,
    blocked_command_completion,
    completion_directive,
    is_whole_file_rewrite,
    loop_break_completion,
    nudge_completion,
    pytest_failure_signature,
    pytest_passing_count,
    queue_directive,
    refusal_streak,
    regression_completion,
    spec_readonly_completion,
    unchanged_failures_completion,
    STATE,
)

FAIL = """[cwd=.]
[exit_code=1]
=========================== short test summary info ============================
FAILED shop/tests/test_shop.py::test_empty_cart_is_zero - assert 6.95 == 0
FAILED shop/tests/test_ui_contract.py::test_markup_provides_every_required_control
5 failed, 12 passed in 0.39s"""

PASS = """[cwd=.]
[exit_code=0]
23 passed in 0.41s"""

REFUSED = """REFUSED: `shop/tests/` is READ-ONLY and holds the task's grading specification."""


def tool(content: str) -> dict:
    return {"role": "tool", "content": content}


def call(arguments: str) -> dict:
    return {"function": {"name": "run_command", "arguments": arguments}}


cases = []

# --- failure signature ---------------------------------------------------
digest, names, count = pytest_failure_signature([tool(FAIL)])
cases.append(("digest found", bool(digest)))
cases.append(("names listed", len(names) == 2))
cases.append(("count is 2", count == 2))
cases.append(("passing suite has no signature", pytest_failure_signature([tool(PASS)])[0] == ""))

digest2, _, _ = pytest_failure_signature([tool(FAIL)])
cases.append(("signature is stable", digest == digest2))

reordered = FAIL.replace(
    "FAILED shop/tests/test_shop.py::test_empty_cart_is_zero - assert 6.95 == 0\n"
    "FAILED shop/tests/test_ui_contract.py::test_markup_provides_every_required_control",
    "FAILED shop/tests/test_ui_contract.py::test_markup_provides_every_required_control\n"
    "FAILED shop/tests/test_shop.py::test_empty_cart_is_zero - assert 6.95 == 0",
)
cases.append(("order does not change signature", pytest_failure_signature([tool(reordered)])[0] == digest))

extra = FAIL + "\nFAILED shop/tests/test_shop.py::test_brand_new_failure"
cases.append(("new failure changes signature", pytest_failure_signature([tool(extra)])[0] != digest))

# --- whole-file rewrite detection ---------------------------------------
heredoc = '{"command": "cat > /workspace/shop/pricing.py <<\'PYEOF\'\\ncode\\nPYEOF"}'
pytest_run = '{"command": "python -m pytest -q shop/tests 2>&1 | tail -30"}'
targeted_read = '{"command": "cat -n /workspace/shop/pricing.py | sed -n \'40,60p\'"}'
sed_edit = '{"command": "sed -i \'s/a/b/\' shop/pricing.py"}'

cases.append(("heredoc is a rewrite", is_whole_file_rewrite([call(heredoc)])))
cases.append(("pytest is not a rewrite", not is_whole_file_rewrite([call(pytest_run)])))
cases.append(("targeted read is not a rewrite", not is_whole_file_rewrite([call(targeted_read)])))
cases.append(("sed -i is a rewrite", is_whole_file_rewrite([call(sed_edit)])))
cases.append(("mixed calls are not a rewrite", not is_whole_file_rewrite([call(heredoc), call(pytest_run)])))
cases.append(("no calls is not a rewrite", not is_whole_file_rewrite([])))

# --- refusal streak ------------------------------------------------------
cases.append(("refusal counted", refusal_streak([tool(REFUSED)]) == 1))
cases.append((
    "refusals skipped past our redirect",
    refusal_streak([tool(REFUSED), {"role": "assistant", "content": ""}, tool(REFUSED)]) == 2,
))
cases.append(("unrelated tool stops the streak", refusal_streak([tool(REFUSED), tool(FAIL)]) == 0))

# --- directives must never become assistant content ----------------------
# A 2B model echoes assistant prose back verbatim. Directive text returned as the
# assistant message produced an infinite "nudge -> echo -> no tool call -> nudge"
# loop that ended at the stall limit. Every redirect must therefore return empty
# content and park its text for injection as an operator message.
REDIRECTS = {
    "nudge": lambda: nudge_completion("probe"),
    "loop_break": lambda: loop_break_completion(2, 'sig-{"a":1}'),
    "blocked": lambda: blocked_command_completion('{"command":"x"}', 1),
    "spec_readonly": spec_readonly_completion,
    "unchanged": lambda: unchanged_failures_completion(["t::a", "t::b"], 3),
    "regression": lambda: regression_completion(2, 5, ["t::a"]),
}
for label, build in REDIRECTS.items():
    STATE["pending_directive"] = ""
    reply = build()
    choice = reply["choices"][0]
    content = choice["message"]["content"]
    cases.append((f"{label} returns empty assistant content", content == ""))
    cases.append((f"{label} uses finish=length", choice["finish_reason"] == "length"))
    cases.append((f"{label} queues a directive", bool(STATE["pending_directive"])))

# The queued directive is injected exactly once, as a system message.
STATE["pending_directive"] = ""
queue_directive("fix the first failure")
base = [{"role": "user", "content": "task"}]
first = _with_pending_directive(list(base))
second = _with_pending_directive(list(base))
cases.append(("directive injected once", len(first) == 2 and first[-1]["role"] == "user"))
cases.append(("directive not repeated", len(second) == 1))

# --- green suite asks for the completion tool ----------------------------
GREEN = "[cwd=.]\n[exit_code=0]\n17 passed in 0.24s"
RED = "[cwd=.]\n[exit_code=1]\n" + FAIL
cases.append(("green run yields a pass count", pytest_passing_count([tool(GREEN)]) == 17))
cases.append(("red run yields zero", pytest_passing_count([tool(RED)]) == 0))
cases.append(("plain output yields zero", pytest_passing_count([tool("ls output")]) == 0))
STATE["pending_directive"] = ""
prompt = completion_directive(17)
cases.append(("completion prompt has empty content", prompt["choices"][0]["message"]["content"] == ""))
cases.append((
    "completion prompt names the tool",
    "task_complete" in (STATE.get("pending_directive") or ""),
))

# --- provider-specific request shaping -----------------------------------
# llama.cpp and hosted OpenAI-compatible providers disagree about the token-limit
# field name and about which extensions are acceptable. Getting this wrong produced
# two real 400s against gpt-6-luna, so it is pinned here for both directions.
from harness.model_gateway import SETTINGS, _normalise_upstream_payload  # noqa: E402

base_body = {
    "model": "m",
    "messages": [{"role": "user", "content": "hi"}],
    "max_completion_tokens": 1234,
    "tools": [{"type": "function", "function": {"name": "run_command", "parameters": {}}}],
}

SETTINGS.upstream_is_local = True
local_payload = _normalise_upstream_payload(dict(base_body), add_completion_tool=False)
cases.append(("local renames to max_tokens", local_payload.get("max_tokens") == 1234))
cases.append(("local drops max_completion_tokens", "max_completion_tokens" not in local_payload))
cases.append(("local sends chat_template_kwargs", "chat_template_kwargs" in local_payload))
cases.append(("local sends reasoning_effort none", local_payload.get("reasoning_effort") == "none"))

SETTINGS.upstream_is_local = False
hosted_payload = _normalise_upstream_payload(dict(base_body), add_completion_tool=False)
cases.append(("hosted keeps max_completion_tokens", hosted_payload.get("max_completion_tokens") == 1234))
cases.append(("hosted drops max_tokens", "max_tokens" not in hosted_payload))
cases.append(("hosted never sends chat_template_kwargs", "chat_template_kwargs" not in hosted_payload))
cases.append(("hosted sends reasoning_effort none", hosted_payload.get("reasoning_effort") == "none"))

# --- oversized writes escalate instead of looping -------------------------
# A model that re-emits a too-large heredoc must be pushed to smaller writes, then
# stopped; retrying the identical oversized call can never succeed.
from harness.model_gateway import truncated_tool_call_completion  # noqa: E402
from harness.model_gateway import HTTPException as _HTTPException  # noqa: E402
import harness.model_gateway as _gw  # noqa: E402

STATE["truncated"] = 0
STATE["pending_directive"] = ""
first = truncated_tool_call_completion("parse error")
cases.append(("first truncation is a continuation", first["choices"][0]["finish_reason"] == "length"))
cases.append(("first truncation has empty content", first["choices"][0]["message"]["content"] == ""))
cases.append(("first truncation explains splitting", "append" in STATE["pending_directive"]))

STATE["pending_directive"] = ""
truncated_tool_call_completion("parse error")
cases.append(("second truncation imposes 40 lines", "40 lines" in STATE["pending_directive"]))

STATE["truncated"] = _gw.SETTINGS.truncate_stall_limit - 1
stalled = False
try:
    truncated_tool_call_completion("parse error")
except _HTTPException:
    stalled = True
cases.append(("repeated truncation stalls the run", stalled))

failures = 0
for label, ok in cases:
    if not ok:
        failures += 1
    print(f"{'OK ' if ok else 'BAD'} {label}")
print(f"\n{failures} failure(s) of {len(cases)}")
raise SystemExit(1 if failures else 0)
