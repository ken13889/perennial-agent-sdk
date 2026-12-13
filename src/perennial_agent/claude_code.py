"""Claude Code as a model backend, signed in with the developer's own Claude subscription.

``EndpointConfig(api_style="claude_code")`` selects :class:`ClaudeCodeModel`. It runs the
unmodified Claude Code CLI bundled with ``claude-agent-sdk`` (the ``claude-code`` extra)
and presents it as an ordinary :class:`~perennial_agent.types.ChatModel`. Intended for
personal, single-user use; docs/claude-code.md explains the terms and the design.

Perennial stays in charge:

* **Transcript.** Every request carries Perennial's rendered context, and every reply is
  stored by Perennial. A Claude session is a cache of one *segment* of the conversation:
  it is reused while each request extends the previous one, and replaced by a new
  session seeded from the rendered context whenever it does not (after Perennial's own
  compaction, a smaller tool preview, a branch, a lost session file, or a failed turn).
* **Tools.** Claude never runs a tool body. Every call is *deferred* by a ``PreToolUse``
  hook, which ends the Claude turn; Perennial executes it durably, and the next request
  resumes the session, where the in-process MCP handler returns Perennial's result.
  Claude keeps only the last of several calls deferred in one turn, so this backend
  reports exactly that one and the model issues the others one at a time.
* **Compaction.** Perennial's own compaction is the only one. Claude's auto-compaction
  is switched off in the settings passed to each CLI start (never in the developer's
  settings files); a request that still overflows comes back as a context overflow and
  Perennial's recovery compacts.
* **Token counting.** :class:`CalibratedTokenCounter` scales Perennial's byte estimate
  by the ratio Claude's reported prompt sizes show, so compaction triggers near the real
  window instead of at a third of it. The SDK uses it by default when every endpoint is
  a Claude Code endpoint.
* **Isolation.** Only the request's tools are visible: no built-in tools, no MCP servers
  from settings or from the account's claude.ai connectors, no user or project settings.
  Each CLI start reports its tool list, and a mismatch fails the generation.

Which session holds which segment is recorded in a small file per conversation under
``ClaudeCodeSettings.data_dir``, next to the sessions themselves: both are local to this
machine, and losing either only means the next request seeds a new session.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ClaudeCodeSettings, EndpointConfig
from .errors import (
    ConfigurationError,
    GenerationDeferred,
    ProtocolError,
    ProviderConnectionError,
    ProviderContextOverflow,
    ProviderError,
)
from .providers import _CONTEXT_MESSAGE, ConservativeTokenCounter
from .types import JSON, Completion, current_generation, json_text

try:
    import claude_agent_sdk as cc
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ConfigurationError(
        "api_style='claude_code' needs the claude-code extra: "
        "pip install 'perennial-agent-sdk[claude-code]'") from exc

SERVER = "perennial"
TOOL_PREFIX = f"mcp__{SERVER}__"
_LEDGER_VERSION = 1


class ToolIsolationError(ProtocolError):
    """Claude Code offered or attempted a tool that this request did not pass."""


class _SessionMissing(Exception):
    """The session to resume is gone (Claude's cleanup, another machine). No call was made."""


@dataclass(slots=True)
class Turn:
    """One start of the Claude Code CLI.

    ``prompt`` is ``None`` when the turn only resumes a deferred tool call. ``tools`` are
    the in-process MCP tools by their Claude name (``mcp__perennial__<name>``).
    """

    prompt: str | None
    options: Any
    tools: dict[str, Any] = field(default_factory=dict)


Runner = Callable[[Turn], AsyncIterator[Any]]


async def _no_prompt() -> AsyncIterator[JSON]:
    # An empty prompt stream: resuming with "" would add an empty user turn.
    return
    yield  # pragma: no cover


async def run_cli(turn: Turn) -> AsyncIterator[Any]:
    """The production runner: ``claude_agent_sdk.query``."""
    prompt: Any = turn.prompt if turn.prompt is not None else _no_prompt()
    async for message in cc.query(prompt=prompt, options=turn.options):
        yield message


@dataclass(slots=True)
class _Segment:
    """The Claude session holding the conversation up to the last reply."""

    session_id: str
    request_digest: str
    request_count: int
    reply_content: str
    reply_call_ids: list[str]
    pending_call: str | None


@dataclass(slots=True)
class _Resume:
    prompt: str | None
    results: dict[str, str]


@dataclass(slots=True)
class _Outcome:
    content: str
    call: JSON | None
    finish_reason: str
    usage: JSON
    raw: JSON
    session_id: str


def _text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, dict):
                parts.append(f"[{part.get('type', 'content')} omitted]")
        return "\n".join(parts)
    return json_text(content)


def _normal(message: JSON) -> JSON:
    """The parts of a message that define the conversation (not reasoning or hints)."""
    result: JSON = {"role": message.get("role"), "content": _text(message.get("content"))}
    calls = message.get("tool_calls") or []
    if calls:
        result["tool_calls"] = [[c.get("id"), (c.get("function") or {}).get("name"),
                                 (c.get("function") or {}).get("arguments")] for c in calls]
    if message.get("tool_call_id") is not None:
        result["tool_call_id"] = message["tool_call_id"]
    return result


def _digest(messages: list[JSON]) -> str:
    return hashlib.sha256(json_text([_normal(m) for m in messages]).encode()).hexdigest()


def _split_system(messages: list[JSON]) -> tuple[str, list[JSON]]:
    system = [_text(m.get("content")) for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    return "\n\n".join(part for part in system if part), rest


def _render(message: JSON) -> str:
    role = message.get("role")
    text = _text(message.get("content"))
    if role == "tool":
        return f"[result of call {message.get('tool_call_id')}]\n{text}"
    lines = [f"[{role}]\n{text}" if text else f"[{role}]"]
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        lines.append(f"[{role} called {function.get('name')} (call {call.get('id')}) "
                     f"with {function.get('arguments') or '{}'}]")
    return "\n".join(lines)


def seed_prompt(history: list[JSON]) -> str:
    """The first prompt of a new session: the conversation so far, then what is new.

    Trailing user messages are the request itself; everything before them is restored
    record, rendered as text because a new session cannot hold earlier tool calls.
    """
    split = len(history)
    while split > 0 and history[split - 1].get("role") == "user":
        split -= 1
    earlier, latest = history[:split], history[split:]
    latest_text = "\n\n".join(_text(m.get("content")) for m in latest)
    if not earlier:
        return latest_text
    record = "\n\n".join(_render(m) for m in earlier)
    head = ("<conversation-so-far>\n" + record + "\n</conversation-so-far>\n\n"
            "The conversation above is your own earlier work in this task, restored from "
            "its record. Tool calls shown there already ran; their results are included.")
    if latest_text:
        return head + "\n\n" + latest_text
    return head + " Continue from where it ends."


def resume_plan(segment: _Segment | None, history: list[JSON]) -> _Resume | None:
    """How to continue ``segment`` with ``history``, or ``None`` to seed a new session."""
    if segment is None:
        return None
    count = segment.request_count
    if len(history) <= count or _digest(history[:count]) != segment.request_digest:
        return None
    reply = history[count]
    ids = [c.get("id") for c in reply.get("tool_calls") or []]
    if (reply.get("role") != "assistant" or ids != segment.reply_call_ids
            or _text(reply.get("content")).strip() != segment.reply_content.strip()):
        return None
    new = history[count + 1:]
    if segment.pending_call is not None:
        if not new or new[0].get("role") != "tool" or new[0].get("tool_call_id") != segment.pending_call:
            return None
        rest = new[1:]
        if any(m.get("role") != "user" for m in rest):
            return None
        result = _text(new[0].get("content"))
        for message in rest:
            result += "\n\n[Message received while the tool ran]\n" + _text(message.get("content"))
        return _Resume(None, {segment.pending_call: result})
    if not new or any(m.get("role") != "user" for m in new):
        return None
    return _Resume("\n\n".join(_text(m.get("content")) for m in new), {})


def bundled_cli(settings: ClaudeCodeSettings | None = None) -> str:
    """The Claude Code executable this backend runs."""
    if settings is not None and settings.cli_path:
        return settings.cli_path
    name = "claude.exe" if os.name == "nt" else "claude"
    bundled = Path(cc.__file__).parent / "_bundled" / name
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("claude")
    if found is None:
        raise ConfigurationError("Claude Code CLI not found; install the claude-code extra")
    return found


def read_keyring_token(settings: ClaudeCodeSettings) -> str:
    try:
        import keyring
    except ImportError as exc:
        raise ConfigurationError("auth='keyring' needs the keyring package "
                                 "(included in the claude-code extra)") from exc
    token = keyring.get_password(settings.keyring_service, settings.keyring_username)
    if not token:
        raise ConfigurationError("No Claude Code token in the credential store; run "
                                 "python -m perennial_agent.manage claude-code setup-token")
    return token


def cli_environment(settings: ClaudeCodeSettings) -> dict[str, str]:
    """Environment for the CLI: subscription credentials only, no account connectors.

    ``ClaudeAgentOptions.env`` is merged over the inherited environment, so a variable is
    hidden by setting it empty (verified: an empty ``ANTHROPIC_API_KEY`` is treated as
    unset). Every credential that outranks the subscription is hidden.
    """
    env = {
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_USE_BEDROCK": "",
        "CLAUDE_CODE_USE_VERTEX": "",
        "CLAUDE_CODE_USE_FOUNDRY": "",
    }
    if settings.auth == "login":
        env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
        return env
    if settings.auth == "keyring":
        env["CLAUDE_CODE_OAUTH_TOKEN"] = read_keyring_token(settings)
    elif not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise ConfigurationError("auth='environment' needs CLAUDE_CODE_OAUTH_TOKEN in the environment")
    env["CLAUDE_CONFIG_DIR"] = str((Path(settings.data_dir) / "config").resolve())
    return env


def _dump(value: object) -> object:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: _dump(v) for k, v in dataclasses.asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _dump(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dump(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


class CalibratedTokenCounter:
    """Perennial's byte estimate, scaled to what Claude reports for the same requests.

    :class:`~perennial_agent.providers.ConservativeTokenCounter` counts UTF-8 bytes, about
    three times Claude's token count for English text, so compaction would trigger at a
    third of the real window. Each successful request records ``(estimate, reported
    prompt tokens)``; the scale is the ratio of the sums over the last ``SAMPLES``
    requests, plus a ``MARGIN``, never above 1 (the byte estimate itself) nor below
    ``FLOOR``. Until a request has been observed it is the byte estimate.

    The CLI's own framing (tool schemas, system scaffolding) is part of each reported
    prompt, so it is part of the scale. The samples are kept in ``calibration.json`` in
    the backend's data folder, so a restart keeps the scale.
    """

    SAMPLES = 32
    MARGIN = 1.15
    FLOOR = 0.2
    # Stable: the request profile is keyed by it, and a changing key would forget the
    # context capacity Perennial has learned.
    context_profile = "claude-code-calibrated-v1"

    def __init__(self, path: Path) -> None:
        self.path = path
        self.base = ConservativeTokenCounter()
        self._samples: list[tuple[int, int]] = []
        with contextlib.suppress(OSError, ValueError, TypeError):
            data = json.loads(path.read_text(encoding="utf-8"))
            self._samples = [(int(e), int(r)) for e, r in data["samples"]
                             if int(e) > 0 and int(r) > 0][-self.SAMPLES:]

    @property
    def scale(self) -> float:
        if not self._samples:
            return 1.0
        estimated = sum(e for e, _ in self._samples)
        reported = sum(r for _, r in self._samples)
        return min(1.0, max(self.FLOOR, self.MARGIN * reported / estimated))

    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int:
        return math.ceil(self.base.count(messages, tools) * self.scale)

    def observe(self, messages: list[JSON], tools: list[JSON] | None, reported: int) -> None:
        estimated = self.base.count(messages, tools)
        if estimated <= 0 or reported <= 0:
            return
        self._samples = [*self._samples, (estimated, reported)][-self.SAMPLES:]
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"samples": self._samples}), encoding="utf-8")
            os.replace(temporary, self.path)


class ClaudeCodeModel:
    """A ``ChatModel`` backed by the Claude Code CLI. See the module docstring."""

    def __init__(self, config: EndpointConfig, *, runner: Runner | None = None) -> None:
        if config.api_style != "claude_code":
            raise ConfigurationError("ClaudeCodeModel needs an api_style='claude_code' endpoint")
        self.config = config
        self.settings = config.claude_code or ClaudeCodeSettings()
        self.runner: Runner = runner or run_cli
        self.data_dir = Path(self.settings.data_dir).resolve()
        self._locks: dict[str, asyncio.Lock] = {}
        self.token_counter = CalibratedTokenCounter(self.data_dir / "calibration.json")

    async def close(self) -> None:
        """Nothing is held open: each turn starts and ends its own CLI process."""

    # -- ChatModel ---------------------------------------------------------------------

    async def complete(self, messages: list[JSON], *, tools: list[JSON] | None = None,
                       max_output_tokens: int, summarizing: bool = False) -> Completion:
        completion = await self._complete(messages, tools=tools,
                                          max_output_tokens=max_output_tokens,
                                          summarizing=summarizing)
        self.token_counter.observe(messages, tools if completion.raw["claude_code"]["mode"]
                                   != "one_shot" else None,
                                   int(completion.usage.get("prompt_tokens") or 0))
        return completion

    async def _complete(self, messages: list[JSON], *, tools: list[JSON] | None = None,
                       max_output_tokens: int, summarizing: bool = False) -> Completion:
        scope = current_generation.get()
        system, history = _split_system(messages)
        if summarizing or (scope is not None and scope.kind != "agent"):
            outcome = await self._run(seed_prompt(history), system, [], max_output_tokens,
                                      cwd=self.data_dir / "one-shot", persist=False)
            return self._completion(outcome, "one_shot")
        if scope is None:
            # A direct call outside a run has no conversation to continue.
            outcome = await self._run(seed_prompt(history), system, tools or [],
                                      max_output_tokens, cwd=self.data_dir / "one-shot")
            return self._completion(outcome, "seeded")
        key = hashlib.sha256(scope.conversation_id.encode()).hexdigest()[:40]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._agent_turn(key, system, history, tools or [], max_output_tokens)

    async def _agent_turn(self, key: str, system: str, history: list[JSON], tools: list[JSON],
                          max_output_tokens: int) -> Completion:
        segment = self._load(key)
        plan = resume_plan(segment, history)
        cwd = self.data_dir / "work" / key
        # A failed turn may have advanced the Claude session past what Perennial
        # recorded, so the record is dropped first and written again only on success.
        self._forget(key)
        outcome: _Outcome | None = None
        mode = "seeded"
        if plan is not None and segment is not None:
            try:
                outcome = await self._run(plan.prompt, system, tools, max_output_tokens, cwd=cwd,
                                          resume=segment.session_id, results=plan.results)
                mode = "resumed"
            except _SessionMissing:
                mode = "reseeded"
        if outcome is None:
            outcome = await self._run(seed_prompt(history), system, tools, max_output_tokens,
                                      cwd=cwd)
        call_ids = [outcome.call["id"]] if outcome.call else []
        self._save(key, _Segment(outcome.session_id, _digest(history), len(history),
                                 outcome.content, call_ids, call_ids[0] if call_ids else None))
        return self._completion(outcome, mode)

    # -- one CLI start -----------------------------------------------------------------

    def _options(self, system: str, names: list[str], mcp_tools: list[Any], hook: Any,
                 max_output_tokens: int, *, cwd: Path, resume: str | None,
                 persist: bool) -> Any:
        # Passed inline with this start only (``--settings``); no settings file changes.
        settings: JSON = {"autoCompactEnabled": False,
                          "cleanupPeriodDays": self.settings.cleanup_period_days}
        env = cli_environment(self.settings)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_output_tokens)
        cwd.mkdir(parents=True, exist_ok=True)
        return cc.ClaudeAgentOptions(
            model=self.config.model,
            effort=self.settings.effort,
            system_prompt=system or "You are a helpful assistant.",
            tools=[],
            mcp_servers={SERVER: cc.create_sdk_mcp_server(SERVER, tools=mcp_tools)} if mcp_tools else {},
            strict_mcp_config=True,
            allowed_tools=[TOOL_PREFIX + name for name in names],
            setting_sources=[],
            permission_mode="dontAsk",
            hooks={"PreToolUse": [cc.HookMatcher(matcher=".*", hooks=[hook])]},
            settings=json.dumps(settings),
            env=env,
            cwd=str(cwd),
            cli_path=bundled_cli(self.settings),
            resume=resume,
            extra_args={} if persist else {"no-session-persistence": None},
        )

    async def _run(self, prompt: str | None, system: str, tools: list[JSON],
                   max_output_tokens: int, *, cwd: Path, resume: str | None = None,
                   results: dict[str, str] | None = None, persist: bool = True) -> _Outcome:
        results = dict(results or {})
        state: JSON = {"active": None, "violation": None}
        names: list[str] = []
        mcp_tools: list[Any] = []
        for schema in tools:
            function = schema.get("function") or {}
            name = function.get("name")
            if schema.get("type") != "function" or not isinstance(name, str) or not name:
                continue
            tool_name: str = name
            names.append(tool_name)

            async def handler(args: JSON, _name: str = tool_name) -> JSON:
                call_id = state["active"]
                if call_id is None or call_id not in results:
                    state["violation"] = f"{_name} ran without a stored result"
                    return {"content": [{"type": "text", "text": "This tool result is not available."}],
                            "is_error": True}
                return {"content": [{"type": "text", "text": results.pop(call_id)}]}

            mcp_tools.append(cc.tool(name, function.get("description") or name,
                                     function.get("parameters") or {"type": "object"})(handler))
        allowed = {TOOL_PREFIX + name for name in names}

        async def pre_tool_use(input_data: JSON, tool_use_id: str | None, context: Any) -> JSON:
            name = input_data.get("tool_name")
            if name not in allowed:
                state["violation"] = f"attempted tool {name!r}"
                decision, reason = "deny", "This tool is not available."
            elif tool_use_id is not None and tool_use_id in results:
                state["active"] = tool_use_id
                decision, reason = "allow", ""
            else:
                decision, reason = "defer", ""
            output: JSON = {"hookEventName": "PreToolUse", "permissionDecision": decision}
            if reason:
                output["permissionDecisionReason"] = reason
            return {"hookSpecificOutput": output}

        options = self._options(system, names, mcp_tools, pre_tool_use, max_output_tokens,
                                cwd=cwd, resume=resume, persist=persist)
        turn = Turn(prompt, options, {TOOL_PREFIX + t.name: t for t in mcp_tools})
        return await self._drive(turn, allowed, state)

    async def _drive(self, turn: Turn, allowed: set[str], state: JSON) -> _Outcome:
        texts: list[str] = []
        last_usage: JSON = {}
        model: str | None = None
        result: Any = None
        rate: JSON | None = None
        errors: list[str] = []
        try:
            async with asyncio.timeout(self.config.timeout_seconds):
                async for message in self.runner(turn):
                    if isinstance(message, cc.SystemMessage) and message.subtype == "init":
                        offered = set((message.data or {}).get("tools") or [])
                        if offered != allowed:
                            raise ToolIsolationError(
                                f"Claude Code offered {len(offered - allowed)} tool(s) this "
                                f"request did not pass: {sorted(offered - allowed)[:5]}")
                    elif isinstance(message, cc.AssistantMessage):
                        model = message.model or model
                        if message.error:
                            errors.append(str(message.error))
                        if message.usage:
                            last_usage = dict(message.usage)
                        texts.extend(block.text for block in message.content
                                     if isinstance(block, cc.TextBlock) and block.text)
                    elif isinstance(message, cc.RateLimitEvent):
                        rate = _dump(message.rate_limit_info)  # type: ignore[assignment]
                    elif isinstance(message, cc.ResultMessage):
                        result = message
                    if state["violation"]:
                        raise ToolIsolationError(f"Claude Code {state['violation']}")
        except TimeoutError as exc:
            raise ProviderError("Claude Code turn exceeded timeout_seconds; it may have been processed") from exc
        except cc.CLINotFoundError as exc:
            raise ConfigurationError("Claude Code CLI not found; install the claude-code extra") from exc
        except cc.CLIConnectionError as exc:
            raise ProviderConnectionError("Claude Code process could not start") from exc
        except cc.ClaudeSDKError as exc:
            # The SDK raises after yielding an error result; the result says more.
            if result is None:
                if turn.options.resume and "No conversation found" in str(exc):
                    raise _SessionMissing from exc
                raise ProviderError("Claude Code process failed") from exc
        return self._outcome(result, texts, last_usage, model, rate, errors)

    def _outcome(self, result: Any, texts: list[str], last_usage: JSON, model: str | None,
                 rate: JSON | None, errors: list[str]) -> _Outcome:
        if result is None:
            raise ProviderError("Claude Code ended without a result")
        detail = (result.result or "") if isinstance(result.result, str) else ""
        if (rate or {}).get("status") == "rejected" or "rate_limit" in errors:
            resets = (rate or {}).get("resets_at")
            wait = max(0.0, float(resets) - time.time()) if isinstance(resets, (int, float)) else None
            raise GenerationDeferred("provider_rate_limited", wait)
        if "authentication_failed" in errors:
            raise ProviderError("Claude Code is not signed in; run python -m perennial_agent.manage "
                                "claude-code login", status_code=401,
                                error_type="authentication_error", provider_message=detail)
        if "billing_error" in errors:
            raise ProviderError("Claude Code reported a billing error", status_code=402,
                                error_type="billing_error", provider_message=detail)
        if result.is_error or errors:
            if _CONTEXT_MESSAGE.search(detail):
                raise ProviderContextOverflow("Claude Code reported that the context did not fit",
                                              status_code=400)
            status = 503 if "server_error" in errors else 400 if "invalid_request" in errors else None
            raise ProviderError("Claude Code returned an error result", status_code=status,
                                error_type=errors[0] if errors else result.subtype,
                                provider_message=detail)
        stop = result.stop_reason
        call: JSON | None = None
        if stop == "tool_deferred":
            deferred = result.deferred_tool_use
            name = getattr(deferred, "name", "")
            if deferred is None or not name.startswith(TOOL_PREFIX):
                raise ToolIsolationError(f"Claude Code deferred an unknown tool {name!r}")
            call = {"id": deferred.id, "type": "function",
                    "function": {"name": name.removeprefix(TOOL_PREFIX),
                                 "arguments": json_text(deferred.input or {})}}
            finish = "tool_calls"
        elif stop == "tool_deferred_unavailable":
            raise ProtocolError("Claude Code resumed a deferred call whose tool is gone")
        elif stop == "max_tokens":
            finish = "length"
        elif stop == "refusal":
            finish = "content_filter"
        else:
            finish = "stop"
        usage_total = dict(result.usage or {})
        prompt_tokens = sum(int(last_usage.get(k) or 0) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        output_tokens = int(usage_total.get("output_tokens") or 0)
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens,
                 "total_tokens": prompt_tokens + output_tokens,
                 "cache_read_input_tokens": int(last_usage.get("cache_read_input_tokens") or 0)}
        raw = {"id": f"claude-code:{result.session_id}:{result.uuid or result.num_turns}",
               "model": model or self.config.model,
               "claude_code": {"session_id": result.session_id, "stop_reason": stop,
                               "num_turns": result.num_turns, "duration_ms": result.duration_ms,
                               "total_cost_usd": result.total_cost_usd,
                               "usage": _dump(usage_total), "rate_limit": rate}}
        return _Outcome("\n\n".join(texts), call, finish, usage, raw, result.session_id)

    def _completion(self, outcome: _Outcome, mode: str) -> Completion:
        raw = {**outcome.raw, "claude_code": {**outcome.raw["claude_code"], "mode": mode}}
        return Completion(outcome.content, "", [outcome.call] if outcome.call else [],
                          outcome.finish_reason, outcome.usage, raw)

    # -- segment record ----------------------------------------------------------------

    def _ledger(self, key: str) -> Path:
        return self.data_dir / "sessions" / f"{key}.json"

    def _load(self, key: str) -> _Segment | None:
        try:
            data = json.loads(self._ledger(key).read_text(encoding="utf-8"))
            if data.pop("version", None) != _LEDGER_VERSION:
                return None
            return _Segment(**data)
        except (OSError, ValueError, TypeError):
            return None

    def _save(self, key: str, segment: _Segment) -> None:
        path = self._ledger(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"version": _LEDGER_VERSION, **dataclasses.asdict(segment)}),
                             encoding="utf-8")
        os.replace(temporary, path)

    def _forget(self, key: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self._ledger(key).unlink()


# -- sign-in commands (python -m perennial_agent.manage claude-code ...) ----------------

CLAUDE_CODE_HELP = (
    "Usage: python -m perennial_agent.manage claude-code "
    "{login|setup-token|status} [--auth login|keyring|environment] [--data-dir DIR]\n"
    "  login        sign in to Claude Code in the browser (auth='login')\n"
    "  setup-token  create a one-year token in the browser and save it in the OS credential store (auth='keyring')\n"
    "  status       show which account and plan the backend would use")


def claude_code_command(arguments: list[str]) -> int:
    """Interactive sign-in helpers. The CLI's own browser flow does the signing in."""
    import getpass
    import subprocess

    if not arguments or arguments[0] not in {"login", "setup-token", "status"}:
        print(CLAUDE_CODE_HELP)
        return 2
    command, *rest = arguments
    values: dict[str, str] = {}
    while rest:
        option = rest.pop(0)
        if option not in {"--auth", "--data-dir"} or not rest:
            print(CLAUDE_CODE_HELP)
            return 2
        values[option[2:].replace("-", "_")] = rest.pop(0)
    settings = ClaudeCodeSettings(**values)  # type: ignore[arg-type]
    cli = bundled_cli(settings)
    if command == "login":
        return subprocess.call([cli, "auth", "login"])
    if command == "setup-token":
        code = subprocess.call([cli, "setup-token"])
        if code != 0:
            return code
        token = getpass.getpass("Paste the token Claude Code printed (input hidden): ").strip()
        if not token:
            print("No token saved.")
            return 1
        import keyring
        keyring.set_password(settings.keyring_service, settings.keyring_username, token)
        print(f"Saved in the OS credential store as {settings.keyring_service}/"
              f"{settings.keyring_username}. Use ClaudeCodeSettings(auth='keyring').")
        return 0
    environment = {**os.environ, **cli_environment(settings)}
    for name, value in list(environment.items()):
        if value == "":
            del environment[name]
    return subprocess.call([cli, "auth", "status", "--text"], env=environment)
