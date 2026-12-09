"""OpenAI-compatible lab gateway.

Responsibilities:
- proxy chat completions to the host llama.cpp server (MiniCPM5-2B),
- provide deterministic embeddings so a chat-only server is enough,
- provide a deterministic handoff summary fallback for compaction,
- optionally drive a long scripted plan when the small local model does not emit
  a tool call (guided mode) or when no model is available (scripted mode).

This service is local test tooling only. It is not part of the SDK.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from collections import Counter, deque
from urllib.parse import urlsplit
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

try:
    from perennial_agent.compaction import extract_summary
except Exception:  # pragma: no cover - only used if the SDK is not importable
    extract_summary = None  # type: ignore[assignment]

from .protocol import COMPLETE_OK, COMPLETION_TOOL
from .scripted_plan import PlanStep, build_plan
from .settings import SCENARIO_DIR, _env, _float, _int

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("lab.gateway")

MODES = {"local", "guided", "scripted"}
SUMMARY_MODES = {"local", "local-fallback", "deterministic"}
TOOL_NAMES = {"run_command", "execute_skill", "search_history", "read_history"}
# Lab-only tool the model is told to call when the project is genuinely finished.
# It is mapped onto the SDK's existing `execute_skill` tool, so the SDK's model-facing
# tool surface stays exactly the documented four tools.
COMPLETION_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": COMPLETION_TOOL,
        "description": (
            "Declare the task finished. Call this ONLY after the project is fully implemented "
            "and you have run the tests and the offline self-test successfully. The lab runs a "
            "final verification and returns the result."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "notes": {
                    "type": "string",
                    "description": "One short paragraph: what was implemented and what you verified.",
                }
            },
            "required": ["notes"],
            "additionalProperties": False,
        },
    },
}



def _now() -> float:
    return time.time()


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status: int = 502, kind: str = "") -> None:
        super().__init__(message)
        self.status = status
        # "truncated_tool_call" means the model ran out of output budget while
        # emitting tool arguments; retrying the same call can never succeed.
        self.kind = kind


class PlanState:
    """Persistent plan cursor; survives a gateway restart within one lab run."""

    def __init__(self, path: Path, plan: list[PlanStep], run_id: str) -> None:
        self.path = path
        self.plan = plan
        self.run_id = run_id
        self._lock = asyncio.Lock()
        self.step = 0
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("run_id") == self.run_id and isinstance(data.get("step"), int):
            self.step = max(0, data["step"])

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"run_id": self.run_id, "step": self.step}), encoding="utf-8"
        )
        temporary.replace(self.path)

    async def take(self) -> tuple[int, PlanStep] | tuple[int, None]:
        async with self._lock:
            index = self.step
            step = self.plan[index] if index < len(self.plan) else None
            if step is not None:
                self.step += 1
                self._save()
            return index, step


class GatewaySettings:
    def __init__(self) -> None:
        self.model_mode = _env("LAB_MODEL_MODE", "guided").lower()
        self.summary_mode = _env("LAB_SUMMARY_MODE", "local-fallback").lower()
        if self.model_mode not in MODES:
            raise ValueError(f"invalid LAB_MODEL_MODE: {self.model_mode}")
        if self.summary_mode not in SUMMARY_MODES:
            raise ValueError(f"invalid LAB_SUMMARY_MODE: {self.summary_mode}")
        self.upstream_base_url = _env("MODEL_UPSTREAM_URL", "http://host.docker.internal:8080/v1").rstrip("/")
        self.upstream_model = _env("MODEL_UPSTREAM_NAME", "")
        self.upstream_api_key = os.getenv("MODEL_UPSTREAM_API_KEY", "")
        self.model_name = _env("MODEL_NAME", "minicpm5-2b-local")
        # llama.cpp accepts non-standard fields (`chat_template_kwargs`, `top_k`, ...)
        # that a hosted OpenAI-compatible provider rejects with HTTP 400. Detect it
        # instead of assuming, because the lab may point at either kind of endpoint.
        host = (urlsplit(self.upstream_base_url).hostname or "").lower()
        default_local = host in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
        override = _env("LAB_UPSTREAM_LOCAL", "").strip().lower()
        self.upstream_is_local = (
            override in {"1", "true", "yes", "on"} if override else default_local
        )
        self.timeout = _float("MODEL_UPSTREAM_TIMEOUT_SECONDS", 900)
        self.embedding_mode = _env("EMBEDDING_MODE", "upstream").lower()
        self.embedding_dimensions = _int("EMBEDDING_DIMENSIONS", 384)
        self.embedding_model = _env("EMBEDDING_MODEL", "all-minilm-l6-v2")
        # The embedding model is a separate llama-server. It must NOT share the chat
        # client: POSTing embeddings to the chat endpoint silently returns nonsense.
        self.embedding_upstream_url = _env(
            "EMBEDDING_UPSTREAM_URL", "http://host.docker.internal:8081/v1"
        ).rstrip("/")
        self.embedding_timeout = _float("EMBEDDING_UPSTREAM_TIMEOUT_SECONDS", 120)
        # MiniLM-L6-v2 has 512 position embeddings and llama.cpp's physical batch caps
        # near that. Measured ceiling for dense code is ~1200 chars; 1000 leaves margin.
        # (chunk_chars=800 means normal chunks never reach this cap.)
        self.embedding_max_tokens = _int("LAB_EMBEDDING_MAX_TOKENS", 500)
        self.embedding_max_chars = _int("LAB_EMBEDDING_MAX_CHARS", 1000)
        self.summary_max_chars = _int("LAB_SUMMARY_MAX_CHARS", 12000)
        self.completion_tool = _env("LAB_COMPLETION_TOOL", "true").lower() in {"1", "true", "yes", "on"}
        self.nudge_on_no_tool = _env("LAB_NUDGE_ON_NO_TOOL", "true").lower() in {"1", "true", "yes", "on"}
        # A nudge is cheap; the wall clock and max_steps bound the run. Keep this high
        # so a slow small model is never silently switched to the deterministic plan.
        self.max_nudges = _int("LAB_MAX_NUDGES", 200)
        # The SDK rejects a response with more calls than AgentConfig allows. Small
        # models sometimes fan out widely, so clamp instead of failing the whole run.
        self.max_tool_calls = _int("LAB_MAX_TOOL_CALLS", 8)
        # Off by default: injecting scripted writes into a live-model run produces a
        # confusing mixture of agent work and lab work.
        self.plan_fallback = _env("LAB_PLAN_FALLBACK", "false").lower() in {"1", "true", "yes", "on"}
        self.upstream_retries = _int("LAB_UPSTREAM_RETRIES", 2)
        # After this many consecutive responses without a tool call, the model is not
        # going to cooperate by itself. Fail honestly instead of nudging for an hour.
        self.stall_limit = _int("LAB_STALL_LIMIT", 6)
        # Number of identical consecutive tool rounds that counts as a loop.
        self.loop_threshold = _int("LAB_LOOP_THRESHOLD", 2)
        # Advertised loop budget, reported in /stats for transparency.
        self.loop_limit = _int("LAB_LOOP_LIMIT", 12)
        # Repeats of ONE exhausted signature before the run is declared stalled. This
        # replaced a global counter that deadlocked the whole run: once the total hit
        # `loop_limit`, every later turn raised 502 and the agent could never recover,
        # even when it started doing something new.
        self.loop_hard_limit = _int("LAB_LOOP_HARD_LIMIT", 3)
        # Consecutive refusals of a write to the graded tests before the run is
        # redirected. Content-varying rewrites defeat signature matching.
        self.refusal_limit = _int("LAB_REFUSAL_LIMIT", 3)
        # Consecutive test runs that produce an identical failure list before the run
        # is told that full-file rewrites are not working.
        self.failure_repeat_limit = _int("LAB_FAILURE_REPEAT_LIMIT", 3)
        # Consecutive green test runs before the model is told to call the completion
        # tool. Without this a small model keeps polishing a finished project.
        self.completion_prompt_turns = _int("LAB_COMPLETION_PROMPT_TURNS", 3)
        # Consecutive oversized tool calls before the run is declared stalled. A small
        # model re-emits the same too-large heredoc indefinitely otherwise.
        self.truncate_stall_limit = _int("LAB_TRUNCATE_STALL_LIMIT", 5)
        # Off = let the model think (MiniCPM5 burns the output budget on <think>).
        self.disable_thinking = _env("LAB_DISABLE_THINKING", "true").lower() in {"1", "true", "yes", "on"}
        self.run_id = _env("LAB_RUN_ID", "local")
        self.scenario_dir = Path(_env("LAB_SCENARIO_DIR", str(SCENARIO_DIR)))
        self.plan_state_file = Path(_env("LAB_PLAN_STATE", "/data/gateway/plan_state.json"))


SETTINGS = GatewaySettings()
PLAN = PlanState(SETTINGS.plan_state_file, build_plan(SETTINGS.scenario_dir / "solution"), SETTINGS.run_id)
STATS: Counter[str] = Counter()
STATE = {
    "nudges": 0,
    "task_complete_calls": 0,
    "last_summary_rejection": "",
    "last_nudge_reason": "",
    "consecutive_no_tool": 0,
    "max_consecutive_no_tool": 0,
    "no_tool_responses": 0,
    "last_no_tool_preview": "",
    "stalled": False,
    "loops_broken": 0,
    "max_identical_streak": 0,
    "last_loop_signature": "",
    "loop_hits": {},
    "refusals": 0,
    "refusal_broken_at": 0,
    "failure_signature": "",
    "failure_repeat": 0,
    "failure_announced_at": 0,
    "failure_count": None,
    "green_turns": 0,
    "truncated": 0,
}
# Rolling window of recent tool-call signatures, used to detect repetition loops.
_RECENT_CALLS: deque[str] = deque(maxlen=64)
# Per-signature break counters. A global counter was a deadlock: once the total hit the
# limit, EVERY later turn raised 502, so a run that merely alternated between two
# commands could never recover even after the model changed behaviour. Exhaustion is a
# property of one repeated command, not of the run.
_LOOP_HITS: dict[str, int] = {}
# Inspection signatures already redirected once. A read loop gets exactly one nudge: it is
# harmless to repeat, so refusing it again would manufacture the stall it prevents.
_INSPECTION_REDIRECTED: set[str] = set()
_UPSTREAM_HEALTH = {"checked": 0.0, "ok": False}

APP = FastAPI(title="Perennial Lab Model Gateway", version="1.0")
app = APP
CLIENT = httpx.AsyncClient(
    base_url=SETTINGS.upstream_base_url,
    timeout=httpx.Timeout(SETTINGS.timeout, connect=10),
    limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
    headers={"Authorization": f"Bearer {SETTINGS.upstream_api_key}"} if SETTINGS.upstream_api_key else None,
)
# Separate client for the embedding model, which is a different server and port.
EMBED_CLIENT = httpx.AsyncClient(
    base_url=SETTINGS.embedding_upstream_url,
    timeout=httpx.Timeout(SETTINGS.embedding_timeout, connect=10),
    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
)
_EMBED_HEALTH = {"checked": 0.0, "ok": False}


def bump(key: str, amount: int = 1) -> None:
    STATS[key] += amount


async def upstream_healthy(force: bool = False) -> bool:
    now = _now()
    if not force and now - _UPSTREAM_HEALTH["checked"] < 5:
        return bool(_UPSTREAM_HEALTH["ok"])
    _UPSTREAM_HEALTH["checked"] = now
    try:
        response = await CLIENT.get("/models", timeout=3)
        _UPSTREAM_HEALTH["ok"] = response.status_code < 500
    except Exception:
        _UPSTREAM_HEALTH["ok"] = False
    return bool(_UPSTREAM_HEALTH["ok"])


def _content(message: dict) -> str:
    value = message.get("content")
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def is_summary_request(body: dict) -> bool:
    if body.get("tool_choice") == "none":
        return True
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        text = _content(message)
        if "IMPORTANT: Do NOT call any tools" in text:
            return True
        if "create a comprehensive, detailed summary" in text:
            return True
    return False


def _usage(messages: list, completion: str = "") -> dict[str, int]:
    prompt = sum(len(_content(m).encode("utf-8")) for m in messages if isinstance(m, dict)) // 4
    done = max(1, len(completion.encode("utf-8")) // 4)
    return {"prompt_tokens": prompt, "completion_tokens": done, "total_tokens": prompt + done}


def queue_directive(text: str) -> None:
    """Park guidance to be injected as an operator message on the next model call.

    Directive prose must never be returned as assistant content. A 2B model imitates
    whatever it sees in its own previous turn: a nudge returned as assistant text came
    back verbatim as the model's next reply ("[lab-continuation] Continue: ..."), the
    gateway read that as "no tool call", nudged again with the same text, and the run
    died at the stall limit. Injecting it as an operator message breaks that cycle
    because the model has no assistant text to copy.
    """
    STATE["pending_directive"] = text


def _with_pending_directive(messages: list) -> list:
    directive = STATE.get("pending_directive")
    if not directive:
        return messages
    STATE["pending_directive"] = ""
    # A `user` message is accepted by every OpenAI-compatible server; a `system`
    # message in the middle of a conversation is rejected by some providers.
    return [
        *messages,
        {
            "role": "user",
            "content": (
                "OPERATOR DIRECTIVE (highest priority, from the build harness):\n"
                f"{directive}\n"
                "Answer with one tool call. Do not repeat this directive."
            ),
        },
    ]


def continuation(reasoning: str) -> dict:
    """End the turn so the SDK appends its own continuation prompt.

    `finish_reason="length"` makes the SDK add a user message and continue. The
    assistant content is deliberately empty: anything written here becomes an example
    the model copies on the following turn.
    """
    return make_completion("", reasoning=reasoning, finish="length")


def make_completion(content: str, *, reasoning: str = "", finish: str = "stop", usage: dict | None = None) -> dict:
    return {
        "id": "chatcmpl-lab-" + uuid4().hex[:16],
        "object": "chat.completion",
        "created": int(_now()),
        "model": SETTINGS.model_name,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": reasoning,
                },
                "finish_reason": finish,
            }
        ],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def step_completion(index: int, step: PlanStep, note: str = "") -> dict:
    reasoning = note or f"Lab plan step {index + 1}: {step.label}"
    return {
        "id": "chatcmpl-lab-" + uuid4().hex[:16],
        "object": "chat.completion",
        "created": int(_now()),
        "model": SETTINGS.model_name,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": reasoning,
                    "tool_calls": [
                        {
                            "id": f"call_lab_{index + 1}",
                            "type": "function",
                            "function": {
                                "name": step.tool,
                                "arguments": json.dumps(step.arguments, ensure_ascii=False),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def final_completion() -> dict:
    return make_completion(
        "Kiosk Shop implementation complete. The catalog, cart, pricing rules, checkout, "
        "responsive UI, and tests are in place. Verification commands were executed in the "
        "workspace; see the transcript for their exact output."
    )


SDK_TOOL_SENTENCE = "Only four tools are exposed: search_history, read_history, run_command, execute_skill."


def task_already_completed(messages: list) -> bool:
    """True when the transcript already contains an accepted completion result.

    After acceptance the agent should be allowed to write its final handoff and end.
    Nudging it again would produce repeated completion claims.
    """
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.startswith(COMPLETE_OK):
            return True
    return False


def _mention_completion_tool(messages: list) -> list:
    """Make the SDK's own tool description agree with the injected fifth tool.

    The SDK always appends 'Only four tools are exposed: ...' to the system prompt.
    A model that reads that will not call `task_complete`, so on the wire only, the
    sentence is extended to mention it. The persisted transcript is untouched.
    """
    patched: list = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            patched.append(message)
            continue
        content = message.get("content")
        if isinstance(content, str) and SDK_TOOL_SENTENCE in content:
            message = {
                **message,
                "content": content.replace(
                    SDK_TOOL_SENTENCE,
                    f"Five tools are exposed: search_history, read_history, run_command, "
                    f"execute_skill, {COMPLETION_TOOL}.",
                ),
            }
        patched.append(message)
    return patched


def _normalise_upstream_payload(body: dict, *, add_completion_tool: bool = True) -> dict:
    payload = dict(body)
    payload["messages"] = _with_pending_directive(list(payload.get("messages") or []))
    payload["stream"] = False
    if SETTINGS.upstream_is_local:
        # llama.cpp uses the legacy name.
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
    else:
        # Reasoning-capable hosted models reject `max_tokens` outright with HTTP 400
        # ("use max_completion_tokens instead"). Rename rather than send both, because
        # sending both is also rejected by some providers.
        if "max_tokens" in payload:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
    # MiniCPM spends its whole output budget inside <think>, which leaves empty content
    # and no tool call; the SDK then sees a finish_reason=length stop with nothing to
    # do. The reasoning budget is a server-side cap, not a switch, so it must be
    # disabled from the client per llama.cpp's own guidance.
    #
    # A hosted reasoning model needs the same flag for a different reason: it rejects
    # function tools together with reasoning ("set reasoning_effort to 'none'"), so the
    # directive is sent to both kinds of endpoint. `chat_template_kwargs` is a llama.cpp
    # extension and is only sent locally, where unknown fields are ignored.
    if SETTINGS.disable_thinking:
        payload["reasoning_effort"] = "none"
        if SETTINGS.upstream_is_local:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
    if SETTINGS.upstream_model:
        payload["model"] = SETTINGS.upstream_model
    tools = payload.get("tools")
    if add_completion_tool and SETTINGS.completion_tool and isinstance(tools, list) and tools:
        names = {
            tool.get("function", {}).get("name")
            for tool in tools
            if isinstance(tool, dict)
        }
        if COMPLETION_TOOL not in names:
            # The SDK still sees only its four tools; this one exists only on the wire
            # to the local model and is translated before the SDK ever validates it.
            payload["tools"] = [*tools, COMPLETION_TOOL_SCHEMA]
            payload["messages"] = _mention_completion_tool(payload.get("messages") or [])
    if not payload.get("tools"):
        payload.pop("tool_choice", None)
    payload.pop("stream_options", None)
    return payload


def _upstream_error_hint(response: httpx.Response) -> str:
    """Short server-generated error hint; never logs the prompt or full body."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:160].replace("\n", " ")
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("code") or error.get("type")
            if isinstance(message, str):
                return message[:160].replace("\n", " ")
        if isinstance(error, str):
            return error[:160].replace("\n", " ")
    return ""


# llama.cpp returns 500 when the model's tool-call arguments are not valid JSON,
# which in practice means the model ran out of output budget mid-argument. The
# generated heredoc was larger than the whole completion allowance.
TRUNCATED_CALL_HINT = re.compile(
    r"parse tool call arguments|invalid string|Unterminated string|parse_error",
    re.IGNORECASE,
)


def truncated_tool_call_completion(hint: str) -> dict:
    """Tell the model its file was too large for one response, and how to split it.

    Observed live: the model tried to emit a ~27k-character heredoc in a single tool
    call, was cut off at the output limit, and the server rejected the whole request
    with a JSON parse error. Retrying with the same shape of call can never succeed,
    so the only useful response is a directive to write the file in parts.

    The directive escalates. A small model will happily re-emit the same oversized
    command dozens of times; one gentle "split it up" note is not enough, and simply
    repeating it produced 131 consecutive rejected calls in one run.
    """
    count = int(STATE.get("truncated", 0)) + 1
    STATE["truncated"] = count
    if count >= SETTINGS.truncate_stall_limit:
        STATE["stalled"] = True
        bump("model_stalled")
        log.error("model_truncating_unrecoverable count=%s", count)
        raise HTTPException(
            502,
            f"model kept emitting tool calls too large to finish: {count} rejected "
            "write(s) in a row. Lower the file size per call or raise the output budget.",
        )
    if count == 1:
        guidance = (
            "Rewrite the whole file in ONE call if it is under ~120 lines.\n"
            "Only if it is larger, split it and finish it in this same turn:\n"
            "1. `cat > shop/app.js <<'EOF'` ... first part ... `EOF`\n"
            "2. `cat >> shop/app.js <<'EOF'` ... next part ... `EOF` (use `>>` to append)\n"
            "3. keep appending until the file is complete, then `wc -l shop/app.js` and run the tests."
        )
    else:
        guidance = (
            f"This is now {count} oversized calls in a row. Hard limit for every call from "
            "here: **40 lines of output**.\n"
            "Emit ONE command that writes or appends at most 40 lines, then stop the turn.\n"
            "Do not restate the plan, do not write the whole file, do not exceed 40 lines."
        )
    queue_directive(
        "Your last tool call was CUT OFF: the command was too large to finish inside one "
        f"response, so its arguments were truncated and the request was rejected.\n{guidance}"
    )
    bump("truncated_tool_calls")
    log.warning("truncated_tool_call count=%s hint=%r", count, hint[:120])
    return continuation(f"tool call arguments were truncated (#{count})")


async def forward_chat(body: dict) -> dict:
    payload = _normalise_upstream_payload(body)
    last_hint = ""
    for attempt in range(SETTINGS.upstream_retries + 1):
        try:
            response = await CLIENT.post("/chat/completions", json=payload)
        except httpx.HTTPError as exc:
            if attempt >= SETTINGS.upstream_retries:
                bump("upstream_transport_errors")
                raise UpstreamError("upstream transport failure") from exc
            bump("upstream_retries")
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        if response.status_code < 400:
            try:
                data = response.json()
            except ValueError as exc:
                raise UpstreamError("upstream returned invalid JSON") from exc
            if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
                raise UpstreamError("upstream returned an unsupported response")
            return data
        last_hint = _upstream_error_hint(response)
        retryable = response.status_code in {408, 425, 429, 500, 502, 503, 504}
        if retryable and attempt < SETTINGS.upstream_retries:
            bump("upstream_retries")
            log.warning(
                "upstream_status status=%s attempt=%s hint=%r",
                response.status_code,
                attempt + 1,
                last_hint,
            )
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        # Never log the prompt or the full upstream body (it may echo user content).
        log.warning("upstream_status status=%s hint=%r", response.status_code, last_hint)
        if TRUNCATED_CALL_HINT.search(last_hint):
            raise UpstreamError("tool call arguments were truncated", kind="truncated_tool_call")
        raise UpstreamError(f"upstream rejected the request ({last_hint})" if last_hint else "upstream rejected the request", status=502)
    raise UpstreamError("upstream retries exhausted")


def sanitise_chat(data: dict) -> tuple[dict, int]:
    """Normalize tool calls. Small local models sometimes omit ids or use objects."""
    tool_count = 0
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            message = {"role": "assistant", "content": ""}
        message["role"] = "assistant"
        content = message.get("content")
        message["content"] = content if isinstance(content, str) else ("" if content is None else json.dumps(content))
        reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
        message["reasoning_content"] = reasoning if isinstance(reasoning, str) else str(reasoning)
        calls = message.get("tool_calls")
        fixed: list[dict] = []
        seen: set[str] = set()
        if isinstance(calls, list):
            for position, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = function.get("name")
                if name not in TOOL_NAMES and name != COMPLETION_TOOL:
                    continue
                arguments = function.get("arguments")
                if isinstance(arguments, (dict, list)):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                if not isinstance(arguments, str):
                    arguments = "{}"
                identifier = call.get("id")
                if not isinstance(identifier, str) or not identifier or identifier in seen:
                    identifier = f"call_gw_{uuid4().hex[:10]}_{position}"
                seen.add(identifier)
                fixed.append(
                    {
                        "id": identifier,
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                )
        message.pop("function_call", None)
        if len(fixed) > SETTINGS.max_tool_calls:
            dropped = len(fixed) - SETTINGS.max_tool_calls
            bump("tool_calls_truncated", dropped)
            log.warning(
                "tool_calls_truncated kept=%s dropped=%s",
                SETTINGS.max_tool_calls,
                dropped,
            )
            fixed = fixed[: SETTINGS.max_tool_calls]
        if fixed:
            message["tool_calls"] = fixed
            choice["finish_reason"] = "tool_calls"
            tool_count += len(fixed)
        else:
            message.pop("tool_calls", None)
            if choice.get("finish_reason") == "tool_calls":
                choice["finish_reason"] = "stop"
        choice["message"] = message
    data["object"] = "chat.completion"
    return data, tool_count


def translate_completion_calls(data: dict) -> tuple[dict, int]:
    """Rewrite the lab-only `task_complete` call onto the SDK's `execute_skill`.

    The SDK validates tool arguments strictly against four schemas, so the extra
    tool never reaches it. The executor runs the real verification under the skill
    named `task_complete` and returns a TASK_COMPLETE_OK/FAIL marker.
    """
    translated = 0
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        rewritten: list[dict] = []
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else {}
            if not isinstance(function, dict) or function.get("name") != COMPLETION_TOOL:
                rewritten.append(call)
                continue
            raw = function.get("arguments")
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except ValueError:
                parsed = {}
            notes = parsed.get("notes") if isinstance(parsed, dict) else None
            rewritten.append(
                {
                    "id": call.get("id"),
                    "type": "function",
                    "function": {
                        "name": "execute_skill",
                        "arguments": json.dumps(
                            {
                                "skill": COMPLETION_TOOL,
                                "arguments": {"notes": notes if isinstance(notes, str) else ""},
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            )
            translated += 1
            STATE["task_complete_calls"] = int(STATE.get("task_complete_calls", 0)) + 1
            bump("task_complete_calls")
        message["tool_calls"] = rewritten
    return data, translated


REFUSAL_MARKER = "READ-ONLY and holds the task's grading specification"
_PYTEST_FAILED = re.compile(r"^FAILED\s+(\S+)", re.MULTILINE)


def refusal_streak(messages: list) -> int:
    """Count trailing tool results that refused a write to the protected tests.

    Call-signature matching is blind to this loop. In a live run the model rewrote
    `test_ui_contract.py` on every turn with a slightly different body, so each call
    had a unique signature and the guard never fired, while every single write was
    refused. Repeated denials are the progress-based signal that the model is stuck.
    """
    count = 0
    for message in reversed(messages):
        if not isinstance(message, dict):
            break
        role = message.get("role")
        if role == "assistant":
            # Our own redirect lives here; skip it instead of ending the scan.
            continue
        if role != "tool":
            break
        if REFUSAL_MARKER in str(message.get("content") or ""):
            count += 1
        else:
            break
    return count


def spec_readonly_completion() -> dict:
    """Break the "rewrite the graded tests" loop with an explicit alternative."""
    queue_directive(
        "You have tried to modify `shop/tests/` repeatedly. Those files are read-only and "
        "they are the grading specification, so no further attempt will be executed.\n"
        "Do exactly this next:\n"
        "1. run_command: `python -m pytest -q shop/tests 2>&1 | tail -30`\n"
        "2. Take the FIRST failing assertion and change the application file it names "
        "(`shop/pricing.py`, `shop/server.py`, `shop/app.js`, `shop/index.html`, `shop/styles.css`).\n"
        "3. Do not open or write anything under `shop/tests/` again."
    )
    log.warning("spec_write_loop_broken refusals=%s", STATE.get("refusals"))
    return continuation("protected tests rewritten repeatedly")


def pytest_failure_signature(messages: list) -> tuple[str, list[str], int]:
    """Signature, names, and count of the newest pytest failure list.

    A small model can fall into a "rewrite everything, re-run, see the same failures,
    rewrite everything again" cycle for hundreds of turns. Every file write is
    byte-different, so a tool-call signature sees nothing wrong, and the run makes no
    progress until the wall clock ends. The identity of the failing tests is the
    honest measure of progress: if it does not change, the work is not working.

    Only the *current* turn's tool results are considered. Scanning further back
    produced a stale signature: the model switched to ad-hoc `python -c` probes, no
    longer ran pytest at all, and the guard kept counting the same old failure list as
    "unchanged for 236 turns", which is not what the model was doing.
    """
    recent: list[dict] = []
    for message in reversed(messages):
        if not isinstance(message, dict):
            break
        if message.get("role") != "tool":
            break
        recent.append(message)
    for message in recent:
        content = str(message.get("content") or "")
        if "short test summary info" not in content:
            continue
        names = _PYTEST_FAILED.findall(content)
        if names:
            digest = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()[:16]
            return digest, names, len(names)
    return "", [], 0


_PYTEST_PASSED = re.compile(r"(\d+) passed")


def pytest_passing_count(messages: list) -> int:
    """Passed-test count from the newest pytest run in the current turn, else 0.

    A small model will keep polishing long after the suite is green: a live run sat
    at 17/17 for 150+ further turns and never called `task_complete`. Nothing in the
    tool output ever says "you are done", so the gateway says it once the evidence is
    actually there.
    """
    for message in reversed(messages):
        if not isinstance(message, dict):
            break
        if message.get("role") != "tool":
            break
        content = str(message.get("content") or "")
        if "FAILED" in content:
            return 0
        match = _PYTEST_PASSED.search(content)
        if match:
            return int(match.group(1))
    return 0


def completion_directive(passed: int) -> dict:
    """Tell the model to declare completion, because the suite is verifiably green."""
    queue_directive(
        f"VERIFICATION IS GREEN: the last `python -m pytest -q shop/tests` run reported "
        f"{passed} passed with zero failures.\n"
        f"The task is finished. Call the `{COMPLETION_TOOL}` tool NOW with notes listing the "
        "files you created and confirming that the tests pass. Do not edit any more files "
        "and do not re-run the suite again."
    )
    bump("completion_prompts")
    log.warning("completion_prompted passed=%s", passed)
    return continuation(f"suite is green ({passed} passed); asking for task_complete")


WHOLE_FILE_REWRITE = re.compile(
    r">>?\s*\S*\.(py|js|css|html|json)\b|<<\s*'?[A-Z]{2,}'?|\bsed\s+-i\b|\btruncate\b",
    re.IGNORECASE,
)


def is_whole_file_rewrite(calls: list) -> bool:
    """True when every outgoing call replaces or edits a source file wholesale."""
    if not calls:
        return False
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else {}
        if not isinstance(function, dict):
            return False
        arguments = str(function.get("arguments") or "")
        if not WHOLE_FILE_REWRITE.search(arguments):
            return False
    return True


def regression_completion(previous: int, current: int, names: list[str]) -> dict:
    """Tell the model that its own last change increased the number of failures.

    This is the fact a small model reliably misses. It reads the tail of pytest
    output, sees failures, and rewrites the file again - usually making it worse. It
    never compares the count with the previous run, so the run oscillates instead of
    converging.
    """
    log.warning("regression_detected previous=%s current=%s", previous, current)
    queue_directive(
        f"REGRESSION: failures went from {previous} to {current}. Your last change broke "
        "more than it fixed.\n"
        "Stop rewriting whole files. Do this, one step per turn:\n"
        "1. `python -m pytest -q shop/tests -x 2>&1 | head -40` and read the FIRST error.\n"
        "2. Restore the behaviour that broke with a small edit, not a full heredoc.\n"
        "3. Catalog entries may omit `image`, `description`, `rating`, `tags`, `featured` - "
        "read them with `.get()`.\n"
        f"Currently failing ({current}): {', '.join(n.split('::')[-1] for n in names[:6])}"
    )
    return continuation(f"failures increased {previous} -> {current}")


def unchanged_failures_completion(names: list[str], rounds: int) -> dict:
    """Tell the model exactly what is still broken, and forbid another rewrite.

    Observed live: the model overwrote all five project files on every turn, re-ran
    the tests, received the same five failures, and started over. Repeating the whole
    test output is not the missing information - the model already has it - so this
    turn names the failing tests, states that full rewrites are not working, and asks
    for one targeted change.
    """
    listed = "\n".join(f"- {name}" for name in names[:8])
    queue_directive(
        f"NO PROGRESS: the same {len(names)} tests have failed identically for {rounds} "
        f"consecutive runs:\n{listed}\n"
        "Rewriting whole files is not fixing them, so do not rewrite a file in full again.\n"
        "Do this instead, one step per turn:\n"
        "1. `python -m pytest -q shop/tests -x 2>&1 | head -40` and read the FIRST traceback.\n"
        "2. Open only the file the traceback names: `cat -n shop/pricing.py | sed -n '1,80p'`.\n"
        "3. Make ONE targeted edit that satisfies that one assertion, then re-run the tests.\n"
        "`shop/tests/` is read-only; the tests are correct and the code must match them."
    )
    log.warning("failure_stall_broken rounds=%s failures=%s", rounds, len(names))
    return continuation(f"{len(names)} failures unchanged for {rounds} runs")


def _normalise_for_loop(text: str) -> str:
    """Collapse the parts of a command that a looping model varies mechanically.

    Observed degenerate loop: the model repeated the same pytest invocation while
    incrementing a grep offset by 100 each turn (`grep -A 19000`, `19100`, ...).
    Every command was byte-different, so exact matching never fired. Replacing digit
    runs and collapsing whitespace makes those turns identical again.
    """
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _call_signature(calls: list) -> str:
    parts = []
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else {}
        if not isinstance(function, dict):
            continue
        name = str(function.get("name", ""))
        arguments = _normalise_for_loop(str(function.get("arguments", "")))
        parts.append([name, arguments])
    return json.dumps(parts, ensure_ascii=False, sort_keys=True)


def identical_streak() -> int:
    """Length of the trailing run of identical tool-call signatures."""
    if not _RECENT_CALLS:
        return 0
    newest = _RECENT_CALLS[-1]
    streak = 0
    for signature in reversed(_RECENT_CALLS):
        if signature != newest:
            break
        streak += 1
    return streak


# Commands that only read the workspace. Repeating one is cheap and is how a model
# re-checks what it just wrote, so the loop guard must not refuse them: the live variant
# run was blocked on its third `wc -l shop/*.py ...`, redirected into a directive it never
# followed, and then went silent — the guard caused the stall it was meant to prevent.
_INSPECTION_COMMANDS = frozenset({
    "wc", "ls", "find", "grep", "rg", "head", "tail", "cat", "stat", "du", "tree",
    "sed", "awk", "md5sum", "sha256sum", "diff", "file", "pwd", "which",
})


def is_read_only_inspection(calls: list) -> bool:
    """Whether every call in the round only inspects the workspace.

    A round is inspection only when *all* of its calls are `run_command` invocations of
    read-only utilities. One write, one test run, or an application tool makes the round
    a progress attempt, which the loop guard must keep judging normally.
    """
    if not calls:
        return False
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else {}
        if not isinstance(function, dict):
            return False
        if str(function.get("name", "")) != "run_command":
            return False
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            return False
        command = str((arguments or {}).get("command", "")).strip()
        if not command:
            return False
        head = command.split()[0]
        # `python -m pytest`/`node`/`npm` are not inspection: they can mutate and they
        # are the run's progress signal.
        if head not in _INSPECTION_COMMANDS:
            return False
        if ">" in command or ">>" in command:
            # A redirect writes, even when the base command only reads.
            return False
    return True


LOOP_REDIRECTS = (
    "STOP. You have repeated the same command {streak} times (looping by changing numbers "
    "does not count as progress). Do something different on this turn:\n"
    "0. If this call already returned a job envelope (a `job_id`), do NOT re-issue it: "
    "call `wait_for_background_job` or `get_background_job` for that id instead.\n"
    "1. Run the failing test plainly, without huge grep offsets: "
    "`python -m pytest -q shop/tests -x 2>&1 | tail -40`.\n"
    "2. Then fix the first failure with ONE heredoc write, e.g. "
    "`cat > shop/pricing.py <<'EOF' ... EOF`.\n"
    "3. Then re-run the tests. Do not re-read TASK.md or re-run the same grep.",
    "You are still repeating yourself ({streak} near-identical turns). Reading and grepping "
    "cannot fix this. If the tool handed off to a background job, wait for that job id "
    "instead of repeating the call. Otherwise pick the FIRST failing assertion from the "
    "test output and write the code change immediately with a heredoc. Only run tests after "
    "the write.",
    "Third loop warning ({streak} near-identical turns). Stop investigating. Open the file "
    "named in the failure traceback, overwrite it with a complete implementation via "
    "`cat > path <<'EOF' ... EOF`, then run `python -m pytest -q shop/tests`.",
)


def loop_break_completion(streak: int, signature: str = "") -> dict:
    """Refuse to forward a repeated identical tool round; redirect instead.

    Passing the loop through would burn the whole wall clock, because the SDK keeps
    executing the same command and the model keeps re-issuing it. Returning a
    continuation (`finish_reason=length`) means the duplicate calls are never
    executed, the SDK appends a real user instruction, and the model gets an
    explicit, different next step.
    """
    STATE["loops_broken"] = int(STATE.get("loops_broken", 0)) + 1
    broken = int(STATE["loops_broken"])
    STATE["last_loop_signature"] = _RECENT_CALLS[-1][:200] if _RECENT_CALLS else ""
    if signature:
        _LOOP_HITS[signature] = _LOOP_HITS.get(signature, 0) + 1
    STATE["loop_hits"] = {key[:160]: value for key, value in _LOOP_HITS.items()}
    bump("loops_broken")
    template = LOOP_REDIRECTS[min(broken - 1, len(LOOP_REDIRECTS) - 1)]
    queue_directive(template.format(streak=streak))
    log.warning("tool_loop_broken streak=%s count=%s signature=%r", streak, broken, STATE["last_loop_signature"])
    return continuation(f"loop guard #{broken}: {streak} identical tool turns")


def blocked_command_completion(signature: str, hits: int) -> dict:
    """Refuse a command that has already been blocked `hits` times.

    A plain redirect is not enough once the model keeps re-emitting the same blocked
    call. This returns a continuation that names the call, states it is now refused,
    and gives one concrete alternative. It stays a legal turn so the run can recover;
    only `loop_hard_limit` repeats of the same exhausted signature end the run.
    """
    preview = signature.replace("\\n", " ")
    preview = preview[:180] if preview else "(unprintable call)"
    queue_directive(
        f"BLOCKED: this exact tool call was already repeated {hits} times and is not "
        "helping. It will not be executed again.\n"
        f"Blocked call: {preview}\n"
        "Do one of these instead, right now:\n"
        "1. `python -m pytest -q shop/tests -x 2>&1 | tail -40` and read the FIRST failure.\n"
        "2. Fix the file named in that failure.\n"
        "3. Never touch `shop/tests/`; it is read-only and is the grading specification."
    )
    log.warning("tool_call_blocked hits=%s signature=%r", hits, preview)
    bump("calls_blocked")
    return continuation(f"blocked repeated call #{hits}")


def nudge_completion(reason: str) -> dict:
    """Keep the run going without teaching the model an imitable tool call.

    An earlier version delivered the nudge as `execute_skill(continue_task)`. The
    transcript then contained that call, so the model copied it forever: call
    continue_task -> receive the nudge -> call continue_task again.

    The SDK already has a native continuation path: an assistant message with
    `finish_reason="length"` makes it append an application-owned user message
    ("Continue from the preceding incomplete assistant response...") and keep going.
    Using that path means the instruction arrives as a real user prompt and no new
    tool ever appears in history for the model to imitate.

    The instruction stays short and names one concrete command, because a small model
    is far more likely to emit a tool call when given an exact next action.
    """
    STATE["nudges"] = int(STATE.get("nudges", 0)) + 1
    STATE["last_nudge_reason"] = reason
    bump("nudges")
    attempt = int(STATE.get("consecutive_no_tool", 0))
    steps = (
        "Run this now with run_command: `python -m pytest -q shop/tests 2>&1 | tail -20`",
        "Run this now with run_command: `python shop/server.py --self-test 2>&1 | tail -5`",
        "Write the missing code now with run_command (heredoc), then run the tests.",
    )
    queue_directive(steps[min(attempt, len(steps) - 1)])
    return continuation(f"continuation nudge #{STATE['nudges']}: {reason}")


SECTION_NAMES = (
    "Conversation Overview",
    "Technical Foundation",
    "Codebase Status",
    "Problem Resolution",
    "Progress Tracking",
    "Active Work State",
    "Recent Operations",
    "Continuation Plan",
)


def _strip_section_headings(text: str) -> str:
    """Excerpts must not smuggle in a second copy of the handoff headings."""
    kept = [
        line
        for line in text.splitlines()
        if not any(name.lower() in line.lower() for name in SECTION_NAMES)
    ]
    return "\n".join(kept).strip()


def _clean_excerpt(text: str) -> str:
    for marker in (
        "\n[message ",
        "\n<previous-summary>",
        "\nIMPORTANT: Do NOT call",
        "\n--- ",
        "\n## ",
    ):
        cut = text.find(marker)
        if cut > 0:
            text = text[:cut]
    text = re.sub(r"<analysis>.*?</analysis>", "", text, flags=re.DOTALL)
    text = re.sub(r"<summary>.*?</summary>", "", text, flags=re.DOTALL)
    text = re.sub(r"</?summary>", "", text, flags=re.IGNORECASE)
    text = _strip_section_headings(text)
    return text.strip()


def _task_excerpt(messages: list) -> str:
    joined = "\n".join(_content(m) for m in messages if isinstance(m, dict))
    patterns = [
        r"\[message\s+1(?:\s*;\s*user)?\]\s*(.*?)(?=\n\[message\s+\d|\n<previous-summary>|\Z)",
        r"Primary Objectives:\s*(.*?)(?=\n\s*-?\s*Session Context:|\n\d+\.\s|\Z)",
    ]
    for pattern in patterns:
        found = re.search(pattern, joined, re.DOTALL)
        if found and found.group(1).strip():
            cleaned = _clean_excerpt(found.group(1))
            if cleaned:
                return cleaned[:1200]
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = _content(message)
        if (
            not text
            or "IMPORTANT: Do NOT call any tools" in text
            or "compressed version" in text
            or "<conversation-summary>" in text
        ):
            continue
        cleaned = _clean_excerpt(text)
        if cleaned:
            return cleaned[:1200]
    return "Continue the Kiosk Shop implementation task in /workspace."


def _previous_summary(messages: list) -> str:
    joined = "\n".join(_content(m) for m in messages if isinstance(m, dict))
    found = re.search(r"<previous-summary>(.*?)</previous-summary>", joined, re.DOTALL)
    if found:
        return _strip_section_headings(found.group(1))[:700]
    found = re.search(r"\[previous conversation-summary\](.*?)(?=\n\[message|\Z)", joined, re.DOTALL)
    return _strip_section_headings(found.group(1))[:700] if found else ""


def _recent_operations(messages: list) -> tuple[list[str], Counter[str]]:
    operations: list[str] = []
    counts: Counter[str] = Counter()
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else {}
            name = str(function.get("name", "tool"))
            counts[name] += 1
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            operations.append(f"tool {name}: {arguments[:220]}")
        text = _content(message)
        if not text or "IMPORTANT: Do NOT call any tools" in text:
            continue
        if "create a comprehensive, detailed summary" in text:
            continue
        role = message.get("role", "?")
        operations.append(f"{role}: {text[:260].replace(chr(10), ' ')}")
    return operations[-10:], counts


def deterministic_summary(messages: list) -> str:
    task = _task_excerpt(messages)
    previous = _previous_summary(messages)
    recent, counts = _recent_operations(messages)
    tool_summary = ", ".join(f"{name} x{count}" for name, count in sorted(counts.items())) or "none yet"
    recent_text = "\n".join(f"- {_strip_section_headings(item)[:260]}" for item in recent) or "- No recent operations were captured."
    context = previous or "No earlier handoff exists; this is the first foreground compaction."
    return (
        "<analysis>\n"
        "Harness fallback summary. It is deterministic and preserves the original task, "
        "the previous handoff, and the most recent observed operations so the agent can continue.\n"
        "</analysis>\n"
        "<summary>\n"
        "1. Conversation Overview:\n"
        f"- Primary Objectives: {task}\n"
        f"- Session Context: {context}\n"
        "2. Technical Foundation:\n"
        "- Python 3.13 standard library, plain HTML/CSS/JavaScript, pytest, no external runtime dependencies.\n"
        "- The external executor runs commands inside a disposable container with /workspace as the project root.\n"
        "3. Codebase Status:\n"
        "- Project root: /workspace. Main files: shop/pricing.py, shop/server.py, shop/index.html, shop/styles.css, shop/app.js, and shop/tests/.\n"
        f"- Observed tool activity: {tool_summary}.\n"
        "4. Problem Resolution:\n"
        "- This fallback summary does not assert that an unresolved issue was fixed. Consult the permanent transcript for exact command results and failures.\n"
        "5. Progress Tracking:\n"
        f"- Tool calls observed across the summarized prefix: {sum(counts.values())}. Recent verified operations are listed in section 7.\n"
        "6. Active Work State:\n"
        "- The agent was mid-implementation when the context budget triggered compaction. The latest complete tool round is retained outside this summary.\n"
        "7. Recent Operations:\n"
        f"{recent_text}\n"
        "8. Continuation Plan:\n"
        "- Re-run `python -m pytest -q shop/tests`, fix any failure, run `python shop/server.py --self-test`, then print the final inventory and a concise handoff.\n"
        "</summary>"
    )


def summary_rejection_reason(data: dict) -> str | None:
    """Return None when the handoff is acceptable, else a precise reason.

    The reason is counted and surfaced in /stats and the run report, so a fallback
    is never an unexplained number.
    """
    if extract_summary is None:
        return "extract_unavailable"
    try:
        choice = data["choices"][0]
        content = choice["message"].get("content") or ""
        finish = choice.get("finish_reason") or "stop"
    except (KeyError, IndexError, TypeError):
        return "malformed_response"
    if finish != "stop":
        return f"finish_reason={finish}"
    if len(content) > SETTINGS.summary_max_chars:
        return f"too_long({len(content)}>{SETTINGS.summary_max_chars})"
    if "<summary>" not in content or "</summary>" not in content:
        return "missing_summary_block"
    try:
        extract_summary(content, finish)
    except Exception as exc:
        detail = str(exc)[:80]
        return f"sections:{detail}" if "section" in detail.lower() else f"invalid:{type(exc).__name__}"
    return None


def valid_summary(data: dict) -> bool:
    return summary_rejection_reason(data) is None


def safe_summary(messages: list) -> str:
    content = deterministic_summary(messages)
    if extract_summary is None:
        return content
    try:
        extract_summary(content, "stop")
        return content
    except Exception:
        # Last-resort handoff: fixed headings, no excerpts that can reorder them.
        return (
            "<analysis>\nDeterministic minimal handoff.\n</analysis>\n"
            "<summary>\n"
            "1. Conversation Overview:\n- Primary Objectives: Continue the Kiosk Shop implementation task in /workspace.\n"
            "2. Technical Foundation:\n- Python standard library, plain HTML/CSS/JS, pytest, and an external container executor.\n"
            "3. Codebase Status:\n- The project lives under /workspace/shop.\n"
            "4. Problem Resolution:\n- Consult the permanent transcript for exact command results.\n"
            "5. Progress Tracking:\n- Tool operations are preserved in the transcript and history index.\n"
            "6. Active Work State:\n- Continue the implementation from the retained latest round.\n"
            "7. Recent Operations:\n- See the retained latest round and read_history for exact output.\n"
            "8. Continuation Plan:\n- Re-run `python -m pytest -q shop/tests`, fix failures, run `python shop/server.py --self-test`, then summarize.\n"
            "</summary>"
        )


async def handle_summary(body: dict) -> dict:
    messages = body.get("messages") or []
    bump("summary_requests")
    if SETTINGS.summary_mode == "deterministic":
        bump("summary_deterministic")
        return make_completion(safe_summary(messages))
    try:
        data = await forward_chat(body)
    except UpstreamError:
        bump("summary_upstream_failed")
        if SETTINGS.summary_mode == "local":
            raise HTTPException(502, "summarizer upstream unavailable")
        bump("summary_fallback")
        return make_completion(safe_summary(messages))
    rejection = summary_rejection_reason(data)
    if rejection is None:
        bump("summary_local_ok")
        choice = data["choices"][0]
        choice.get("message", {}).pop("tool_calls", None)
        choice["finish_reason"] = "stop"
        return data
    bump("summary_invalid")
    STATE["last_summary_rejection"] = rejection
    if rejection.startswith("too_long"):
        bump("summary_rejected_too_long")
    elif rejection.startswith("sections"):
        bump("summary_rejected_sections")
    elif rejection.startswith("missing_summary_block"):
        bump("summary_rejected_missing_block")
    else:
        bump("summary_rejected_other")
    log.warning("summary_rejected reason=%s", rejection)
    if SETTINGS.summary_mode == "local":
        raise HTTPException(502, f"local model returned an invalid handoff summary ({rejection})")
    bump("summary_fallback")
    return make_completion(safe_summary(messages))


async def handle_agent(body: dict) -> dict:
    bump("chat_requests")

    if SETTINGS.model_mode == "scripted":
        index, step = await PLAN.take()
        if step is not None:
            bump("plan_steps")
            return step_completion(index, step, note=f"Scripted lab plan step {index + 1}: {step.label}")
        bump("plan_exhausted")
        return final_completion()

    try:
        data = await forward_chat(body)
        sane, tool_count = sanitise_chat(data)
    except UpstreamError as exc:
        bump("upstream_errors")
        if SETTINGS.model_mode == "local":
            raise HTTPException(502, "local model upstream unavailable") from exc
        if task_already_completed(body.get("messages") or []):
            raise HTTPException(502, "completion already accepted") from exc
        if getattr(exc, "kind", "") == "truncated_tool_call":
            # A too-large write can never succeed by retrying, so the generic nudge
            # (which says "try again") only burns turns. Give the chunking directive
            # instead, and count it as a truncation rather than a nudge.
            return truncated_tool_call_completion(str(exc))
        # Ask the model to try again through a legal tool round. Do not inject scripted
        # file writes into a live-model run unless explicitly configured.
        if SETTINGS.nudge_on_no_tool and int(STATE.get("nudges", 0)) < SETTINGS.max_nudges:
            return nudge_completion(f"upstream error: {str(exc)[:120]}")
        if SETTINGS.plan_fallback:
            index, step = await PLAN.take()
            if step is not None:
                bump("guided_fallbacks")
                return step_completion(index, step, note=f"Guided fallback step {index + 1}: upstream unavailable")
        bump("plan_exhausted")
        return final_completion()

    bump("upstream_ok")
    # A successful round means the model is producing parseable calls again.
    STATE["truncated"] = 0
    messages = body.get("messages") or []
    refusals = refusal_streak(messages)
    STATE["refusals"] = refusals
    if refusals >= SETTINGS.refusal_limit and refusals > int(STATE.get("refusal_broken_at", 0)):
        # Signature matching cannot catch this loop: the model rewrites the same
        # read-only test file with different bodies every turn, so every call looks
        # new. Repeated denials are the reliable progress signal.
        STATE["refusal_broken_at"] = refusals
        bump("refusal_loops_broken")
        return spec_readonly_completion()

    # Collect the outgoing tool calls first. The progress guards below must judge what
    # the model is about to do, not merely refuse the turn: an earlier version returned
    # a redirect before reading the calls, so a perfectly good targeted fix was thrown
    # away simply because the failure list had not changed yet.
    calls = []
    for choice in sane.get("choices") or []:
        calls.extend((choice.get("message") or {}).get("tool_calls") or [])

    # Progress guard: the same pytest failures, unchanged, after repeated attempts.
    failure_digest, failure_names, failure_count = pytest_failure_signature(messages)
    passing = pytest_passing_count(messages)
    if passing:
        # The suite is green. Keep nudging toward `task_complete` rather than letting
        # the model polish a finished project until the wall clock runs out.
        STATE["green_turns"] = int(STATE.get("green_turns", 0)) + 1
        STATE["failure_signature"] = ""
        STATE["failure_repeat"] = 0
        STATE["failure_count"] = 0
        if (
            STATE["green_turns"] >= SETTINGS.completion_prompt_turns
            and not task_already_completed(messages)
            and STATE["green_turns"] % SETTINGS.completion_prompt_turns == 0
        ):
            return completion_directive(passing)
    else:
        STATE["green_turns"] = 0

    if failure_digest:
        previous_count = STATE.get("failure_count")
        if failure_digest == STATE.get("failure_signature"):
            STATE["failure_repeat"] = int(STATE.get("failure_repeat", 0)) + 1
        else:
            STATE["failure_signature"] = failure_digest
            STATE["failure_repeat"] = 1
            STATE["failure_announced_at"] = 0
        if previous_count is not None and failure_count > previous_count:
            # A change made things worse. Say so explicitly: a small model will happily
            # keep rewriting a file it has just broken, because it only reads the tail
            # of the output and never compares the failure count with the previous run.
            STATE["failure_count"] = failure_count
            bump("regressions_detected")
            return regression_completion(previous_count, failure_count, failure_names)
        STATE["failure_count"] = failure_count
        repeat = int(STATE["failure_repeat"])
        whole_file = is_whole_file_rewrite(calls)
        if (
            repeat >= SETTINGS.failure_repeat_limit
            and repeat > int(STATE.get("failure_announced_at", 0))
            and whole_file
        ):
            # Only intervene when the model is about to repeat the exact behaviour that
            # is not working (rewriting whole files). Reads, greps and single-assertion
            # commands are how it gathers evidence; blocking those wastes the run.
            STATE["failure_announced_at"] = repeat
            bump("failure_stalls_broken")
            return unchanged_failures_completion(failure_names, repeat)
    else:
        STATE["failure_signature"] = ""
        STATE["failure_repeat"] = 0
        STATE["failure_count"] = None

    if tool_count:
        bump("upstream_tool_calls", tool_count)
        STATE["consecutive_no_tool"] = 0
        sane, translated = translate_completion_calls(sane)
        if translated:
            bump("completion_tool_calls", translated)

        # Repetition guard. A 2B model can emit the same command indefinitely
        # (sometimes varying numbers, which is why the signature is normalised).
        signature = _call_signature(calls)
        if signature:
            inspection = is_read_only_inspection(calls)
            _RECENT_CALLS.append(signature)
            streak = identical_streak()
            STATE["max_identical_streak"] = max(int(STATE.get("max_identical_streak", 0)), streak)
            hits = _LOOP_HITS.get(signature, 0)
            if inspection:
                # Reads are never refused and never redirected twice. A long inspection
                # streak is still worth one redirect, because it burns the wall clock.
                if streak >= SETTINGS.loop_threshold + 3 and signature not in _INSPECTION_REDIRECTED:
                    _INSPECTION_REDIRECTED.add(signature)
                    _RECENT_CALLS.clear()
                    bump("inspection_loops_broken")
                    log.info("inspection_loop_redirected streak=%s", streak)
                    return loop_break_completion(streak, signature)
                return sane
            if hits > SETTINGS.loop_hard_limit:
                # The same call has survived every redirect. Stop the run rather than
                # replay it until the wall clock runs out.
                STATE["stalled"] = True
                bump("model_stalled")
                log.error(
                    "model_looping_unrecoverable signature_hits=%s hard_limit=%s",
                    hits,
                    SETTINGS.loop_hard_limit,
                )
                raise HTTPException(
                    502,
                    f"model stuck in a repetition loop: the same tool call was blocked {hits} times "
                    f"(hard limit {SETTINGS.loop_hard_limit}); "
                    f"last signature: {STATE.get('last_loop_signature', '')[:120]!r}",
                )
            if hits:
                # Already broken twice for this exact call: refuse it outright.
                _RECENT_CALLS.clear()
                return blocked_command_completion(signature, hits)
            if streak >= SETTINGS.loop_threshold:
                # Reset the window so the next identical turn is judged afresh.
                _RECENT_CALLS.clear()
                return loop_break_completion(streak, signature)
        return sane
    if SETTINGS.model_mode == "local":
        # Strict mode: surface the model's real behaviour, including premature stops.
        return sane
    if task_already_completed(body.get("messages") or []):
        # Completion was already verified; let the agent deliver its final handoff.
        bump("post_completion_stops")
        return sane

    # No tool call. Record what the model actually said, then decide.
    choice = (sane.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    preview = (message.get("content") or "").strip().replace("\n", " ")[:240]
    reasoning = (message.get("reasoning_content") or "").strip().replace("\n", " ")[:160]
    consecutive = int(STATE.get("consecutive_no_tool", 0)) + 1
    STATE["consecutive_no_tool"] = consecutive
    STATE["no_tool_responses"] = int(STATE.get("no_tool_responses", 0)) + 1
    STATE["max_consecutive_no_tool"] = max(int(STATE.get("max_consecutive_no_tool", 0)), consecutive)
    STATE["last_no_tool_preview"] = preview or f"(empty content; reasoning={reasoning})"
    bump("no_tool_responses")
    log.warning(
        "no_tool_response consecutive=%s finish=%s completion_tokens=%s preview=%r",
        consecutive,
        choice.get("finish_reason"),
        (data.get("usage") or {}).get("completion_tokens"),
        STATE["last_no_tool_preview"],
    )

    if consecutive >= SETTINGS.stall_limit:
        STATE["stalled"] = True
        bump("model_stalled")
        log.error(
            "model_stalled consecutive=%s limit=%s last=%r",
            consecutive,
            SETTINGS.stall_limit,
            STATE["last_no_tool_preview"],
        )
        raise HTTPException(
            502,
            f"model stalled: {consecutive} consecutive responses without a tool call "
            f"(limit {SETTINGS.stall_limit}); last content: {STATE['last_no_tool_preview'][:120]!r}",
        )

    if SETTINGS.nudge_on_no_tool and int(STATE.get("nudges", 0)) < SETTINGS.max_nudges:
        passing = pytest_passing_count(messages)
        green_nudges = int(STATE.get("green_nudges", 0))
        if passing and green_nudges < SETTINGS.completion_prompt_turns:
            # The suite is verifiably green and the model is narrating instead of acting.
            # A generic "run the tests" nudge keeps it in the loop — a live variant run
            # answered "I still need to complete the required deep_check" forty times
            # while every test passed, without ever calling a tool. Say it is done, but
            # only a bounded number of times: this path does not consume `nudges`, so an
            # unbounded version would remove the loop's only stop.
            STATE["green_nudges"] = green_nudges + 1
            return completion_directive(passing)
        return nudge_completion("upstream returned no tool call")

    # Optional deterministic fallback, disabled by default in live-model runs.
    if SETTINGS.plan_fallback:
        index, step = await PLAN.take()
        if step is not None:
            bump("guided_fallbacks")
            return step_completion(
                index,
                step,
                note=f"Guided fallback step {index + 1}: the upstream model did not emit a tool call",
            )
    bump("upstream_final")
    return sane


def embed_text(text: str, dimensions: int) -> list[float]:
    vector = [0.0] * dimensions
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] % 2 else -1.0
        vector[index] += sign * (1.0 + min(len(token), 12) / 12)
        # Character trigrams add a small amount of fuzzy lexical signal.
        padded = f" {token} "
        for offset in range(len(padded) - 2):
            gram = padded[offset : offset + 3]
            gram_digest = hashlib.blake2s(gram.encode("utf-8"), digest_size=8).digest()
            gram_index = int.from_bytes(gram_digest[:4], "big") % dimensions
            gram_sign = 1.0 if gram_digest[4] % 2 else -1.0
            vector[gram_index] += gram_sign * 0.08
    vector[0] += 1e-6
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


async def embedding_upstream_healthy(force: bool = False) -> bool:
    if SETTINGS.embedding_mode != "upstream":
        return True
    now = _now()
    if not force and now - _EMBED_HEALTH["checked"] < 5:
        return bool(_EMBED_HEALTH["ok"])
    _EMBED_HEALTH["checked"] = now
    try:
        response = await EMBED_CLIENT.post(
            "/embeddings", json={"model": SETTINGS.embedding_model, "input": ["health probe"]}
        )
        ok = response.status_code < 400
        if ok:
            data = response.json()
            vector = data["data"][0]["embedding"]
            ok = len(vector) == SETTINGS.embedding_dimensions
            if not ok:
                log.error(
                    "embedding_dimension_mismatch configured=%s actual=%s",
                    SETTINGS.embedding_dimensions,
                    len(vector),
                )
    except Exception:
        ok = False
    _EMBED_HEALTH["ok"] = ok
    return ok


async def _token_count(text: str) -> int | None:
    """Ask the embedding server's own tokenizer; None when unavailable."""
    try:
        response = await EMBED_CLIENT.post("/tokenize", json={"content": text})
        if response.status_code >= 400:
            return None
        tokens = response.json().get("tokens")
        return len(tokens) if isinstance(tokens, list) else None
    except Exception:
        return None


async def _fit_token_budget(text: str) -> str:
    """Clip text so its real token count fits the model's 512-position window.

    Character clipping is unreliable: 1200 chars of code can be ~540 tokens while
    2400 chars of prose can be ~400. The server's tokenizer gives the truth, so
    oversized inputs are trimmed by measurement instead of guesswork.
    """
    limit = SETTINGS.embedding_max_tokens
    count = await _token_count(text)
    if count is None:
        # Tokenizer unavailable: fall back to the conservative character cap.
        return text[: SETTINGS.embedding_max_chars]
    if count <= limit:
        return text
    best = text[: SETTINGS.embedding_max_chars]
    candidate = text[: max(64, int(len(text) * limit / count))]
    for _ in range(6):
        current = await _token_count(candidate)
        if current is None:
            break
        if current <= limit:
            best = candidate
            break
        candidate = candidate[: max(64, int(len(candidate) * limit / current * 0.95))]
    bump("embedding_texts_token_trimmed")
    return best


async def embed_real(texts: list[str]) -> list[list[float]]:
    """Embed through the real model, degrading per item instead of per batch.

    A single oversized chunk used to fail the whole 16-item batch, which then
    dead-lettered every good chunk beside it. Here a failed batch is retried item by
    item, and only the offending item is trimmed.
    """
    if not texts:
        return []
    prepared = []
    trimmed = 0
    for text in texts:
        fitted = await _fit_token_budget(text)
        if len(fitted) < len(text):
            trimmed += 1
        prepared.append(fitted)
    if trimmed:
        log.warning(
            "embedding_texts_trimmed count=%s token_limit=%s",
            trimmed,
            SETTINGS.embedding_max_tokens,
        )

    async def request(batch: list[str]) -> list[list[float]]:
        response = await EMBED_CLIENT.post(
            "/embeddings", json={"model": SETTINGS.embedding_model, "input": batch}
        )
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")
        data = response.json()
        entries = data["data"]
        if len(entries) != len(batch):
            raise RuntimeError("batch length mismatch")
        by_index = {entry["index"]: entry["embedding"] for entry in entries}
        return [[float(v) for v in by_index[i]] for i in range(len(batch))]

    try:
        vectors = await request(prepared)
        bump("embedding_batches_ok")
        return vectors
    except Exception as exc:
        bump("embedding_batch_failed")
        log.warning("embedding_batch_failed error=%s count=%s", type(exc).__name__, len(prepared))

    vectors: list[list[float]] = []
    for text in prepared:
        for attempt, cap in enumerate((len(text), len(text) // 2, 512)):
            candidate = text[:cap]
            if not candidate.strip():
                candidate = "empty"
            try:
                result = await request([candidate])
                vectors.extend(result)
                bump("embedding_item_recovered" if attempt else "embedding_items_ok")
                break
            except Exception:
                continue
        else:
            bump("embedding_items_failed")
            raise RuntimeError("embedding failed for an item even after truncation")
    return vectors


async def handle_embeddings(body: dict) -> dict:
    raw = body.get("input")
    if isinstance(raw, str):
        texts = [raw]
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        texts = raw
    else:
        raise HTTPException(400, "input must be a string or an array of strings")
    bump("embedding_requests")
    bump("embedding_texts", len(texts))
    if SETTINGS.embedding_mode == "upstream":
        try:
            vectors = await embed_real(texts)
        except Exception as exc:
            raise HTTPException(502, f"embedding upstream failed ({type(exc).__name__})") from exc
        for vector in vectors:
            if len(vector) != SETTINGS.embedding_dimensions:
                raise HTTPException(
                    502,
                    f"embedding dimension mismatch: configured {SETTINGS.embedding_dimensions}, "
                    f"model returned {len(vector)}",
                )
        return {
            "object": "list",
            "data": [
                {"object": "embedding", "index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ],
            "model": SETTINGS.embedding_model,
            "usage": {"prompt_tokens": 0, "total_tokens": 0},
        }
    vectors = [embed_text(text, SETTINGS.embedding_dimensions) for text in texts]
    return {
        "object": "list",
        "data": [
            {"object": "embedding", "index": index, "embedding": vector}
            for index, vector in enumerate(vectors)
        ],
        "model": SETTINGS.embedding_model,
        "usage": {"prompt_tokens": sum(len(t.encode("utf-8")) // 4 for t in texts), "total_tokens": 0},
    }


@APP.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "model_mode": SETTINGS.model_mode,
        "summary_mode": SETTINGS.summary_mode,
        "embedding_mode": SETTINGS.embedding_mode,
        "embedding_model": SETTINGS.embedding_model,
        "embedding_dimensions": SETTINGS.embedding_dimensions,
        "embedding_upstream": SETTINGS.embedding_upstream_url,
        "embedding_reachable": await embedding_upstream_healthy(),
        "plan_steps_total": len(PLAN.plan),
        "plan_step": PLAN.step,
        "upstream": await upstream_healthy(),
    }


@APP.get("/stats")
async def stats() -> dict:
    return {
        "model_mode": SETTINGS.model_mode,
        "summary_mode": SETTINGS.summary_mode,
        "completion_tool": SETTINGS.completion_tool,
        "nudge_on_no_tool": SETTINGS.nudge_on_no_tool,
        "max_nudges": SETTINGS.max_nudges,
        "stall_limit": SETTINGS.stall_limit,
        "loop_threshold": SETTINGS.loop_threshold,
        "loop_limit": SETTINGS.loop_limit,
        "loop_hard_limit": SETTINGS.loop_hard_limit,
        "refusal_limit": SETTINGS.refusal_limit,
        "failure_repeat_limit": SETTINGS.failure_repeat_limit,
        "completion_prompt_turns": SETTINGS.completion_prompt_turns,
        "upstream_url": SETTINGS.upstream_base_url,
        "upstream_is_local": SETTINGS.upstream_is_local,
        "upstream_model": SETTINGS.upstream_model or SETTINGS.model_name,
        "upstream_reachable": await upstream_healthy(force=True),
        "embedding_mode": SETTINGS.embedding_mode,
        "embedding_model": SETTINGS.embedding_model,
        "embedding_dimensions": SETTINGS.embedding_dimensions,
        "embedding_upstream_url": SETTINGS.embedding_upstream_url,
        "embedding_reachable": await embedding_upstream_healthy(force=True),
        "embedding_max_chars": SETTINGS.embedding_max_chars,
        "plan_step": PLAN.step,
        "plan_steps_total": len(PLAN.plan),
        "state": dict(STATE),
        "counters": dict(STATS),
    }


@APP.post("/v1/chat/completions")
async def chat_completions(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "request body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be an object")
    try:
        data = await handle_summary(body) if is_summary_request(body) else await handle_agent(body)
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("gateway_failure type=%s", type(exc).__name__)
        raise HTTPException(500, "gateway failure") from exc
    return JSONResponse(data)


@APP.post("/v1/embeddings")
async def embeddings(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "request body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be an object")
    return JSONResponse(await handle_embeddings(body))


@APP.get("/v1/models")
async def models() -> dict:
    return {
        "object": "list",
        "data": [{"id": SETTINGS.model_name, "object": "model", "created": int(_now()), "owned_by": "lab"}],
    }
