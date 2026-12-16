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
  compaction, a smaller tool preview, a branch, a lost session file, a failed turn, or
  tool results for a process that is gone).
* **Tools.** Claude never runs a tool body. Each request reads one model reply; a reply
  that calls tools is returned with *all* its calls while the CLI process stays open,
  each call waiting in its in-process MCP handler. Perennial runs the calls (in parallel
  batches, handing slow ones off to background jobs) and the next request delivers the
  results to the waiting handlers and reads the next reply from the same process. If
  the process is gone by then (a restart, or ``hold_seconds`` without results), the
  next request seeds a new session from Perennial's transcript.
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
import re
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .attachments import counting_view
from .claude_accounts import DEFAULT_ACCOUNT, Account, ClaudeAccounts, private_folder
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
_LEDGER_VERSION = 3
_LIMIT_MESSAGE = re.compile(r"usage limit|hit your .{0,40}limit|limit reached", re.IGNORECASE)
_OVERAGE_ALLOWED = frozenset({"allowed", "allowed_warning"})


class _LimitReached(Exception):
    def __init__(self, resets_at: float | None, rates: list[JSON]) -> None:
        self.resets_at, self.rates = resets_at, rates


class ToolIsolationError(ProtocolError):
    """Claude Code offered or attempted a tool that this request did not pass."""


class _SessionMissing(Exception):
    """The session to resume is gone (Claude's cleanup, another machine). No call was made."""


class _Ended:
    """End of a CLI process's message stream."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error


class _Process:
    """One CLI start, read one model reply at a time.

    The stream is pumped into a queue by its own task, so the SDK keeps serving the
    CLI's hook and tool requests between reads. A tool call's handler waits on a future
    until :meth:`deliver` gives it Perennial's result. Claude runs the handlers of one
    reply one after another, each right after its ``PreToolUse`` hook, so the hook's
    call ID is queued per tool and the handler takes the oldest.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.results: dict[str, asyncio.Future[list[JSON]]] = {}
        self.calls: dict[str, list[str]] = {}
        self.violation: str | None = None
        self.session_id: str | None = None
        self.task: asyncio.Task[None] | None = None
        self.idle: asyncio.TimerHandle | None = None

    def start(self, stream: AsyncIterator[Any]) -> None:
        async def pump() -> None:
            try:
                async for message in stream:
                    self.queue.put_nowait(message)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # handed to the reader
                self.queue.put_nowait(_Ended(exc))
                return
            self.queue.put_nowait(_Ended())
        self.task = asyncio.create_task(pump())

    def future(self, call_id: str) -> asyncio.Future[list[JSON]]:
        if call_id not in self.results:
            self.results[call_id] = asyncio.get_running_loop().create_future()
        return self.results[call_id]

    def deliver(self, results: dict[str, list[JSON]]) -> None:
        for call_id, content in results.items():
            future = self.future(call_id)
            if not future.done():
                future.set_result(content)

    @property
    def alive(self) -> bool:
        return self.task is not None and not self.task.done()

    async def close(self) -> None:
        if self.idle is not None:
            self.idle.cancel()
        for future in self.results.values():
            future.cancel()
        if self.task is not None and not self.task.done():
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task


@dataclass(slots=True)
class Turn:
    """One start of the Claude Code CLI.

    ``prompt`` is the user message's content blocks (text, image, document). ``tools``
    are the in-process MCP tools by their Claude name (``mcp__perennial__<name>``).
    """

    prompt: list[JSON]
    options: Any
    tools: dict[str, Any] = field(default_factory=dict)


Runner = Callable[[Turn], AsyncIterator[Any]]


async def _user_message(blocks: list[JSON]) -> AsyncIterator[JSON]:
    # Streaming input: the only form that carries images and documents.
    yield {"type": "user", "message": {"role": "user", "content": blocks},
           "parent_tool_use_id": None, "session_id": "default"}


async def run_cli(turn: Turn) -> AsyncIterator[Any]:
    """The production runner: ``claude_agent_sdk.query``."""
    async for message in cc.query(prompt=_user_message(turn.prompt), options=turn.options):
        yield message


@dataclass(slots=True)
class _Segment:
    """The Claude session holding the conversation up to the last reply."""

    session_id: str
    request_digest: str
    request_count: int
    reply_content: str
    # The reply's calls, waiting for their results in the open process (if any).
    reply_call_ids: list[str]
    # Whose config folder holds the session.
    account: str


@dataclass(slots=True)
class _Resume:
    """Either new user content for a finished session, or the results for the calls
    waiting in its open process."""

    prompt: list[JSON] | None
    results: dict[str, list[JSON]]


@dataclass(slots=True)
class _Outcome:
    content: str
    calls: list[JSON]
    finish_reason: str
    usage: JSON
    raw: JSON
    session_id: str
    # Served from pay-as-you-go usage, beyond the plan's limit.
    overage: bool = False
    resets_at: float | None = None
    rates: list[JSON] = field(default_factory=list)


IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


def _text(content: object) -> str:
    """A message's text, with a marker where an image or document was."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, dict) and part.get("type") == "image_url":
                parts.append("[image]")
            elif isinstance(part, dict) and part.get("type") == "file":
                parts.append(f"[document {(part.get('file') or {}).get('filename') or ''}]".replace(" ]", "]"))
            elif isinstance(part, dict):
                parts.append(f"[{part.get('type', 'content')} omitted]")
        return "\n".join(parts)
    return json_text(content)


def _data_url(url: str) -> tuple[str, str] | None:
    """``(media type, base64 data)`` of a ``data:`` URL, or None."""
    head, _, data = url.partition(",")
    if not head.startswith("data:") or not head.endswith(";base64") or not data:
        return None
    return head[5:-7].lower(), data


def _blocks(content: object) -> list[JSON]:
    """Claude content blocks for a message's content (OpenAI-style parts).

    Images become ``image`` blocks, PDFs ``document`` blocks; anything Claude cannot
    take stays a text marker, so the model knows something was there.
    """
    if not isinstance(content, list):
        text = _text(content)
        return [{"type": "text", "text": text}] if text else []
    blocks: list[JSON] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            data = _data_url(url)
            if data is not None and data[0] in IMAGE_TYPES:
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": data[0], "data": data[1]}})
                continue
            if url.startswith(("https://", "http://")):
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
                continue
        if kind == "file":
            file = part.get("file") or {}
            data = _data_url(str(file.get("file_data") or ""))
            if data is not None and data[0] == "application/pdf":
                block: JSON = {"type": "document", "source": {
                    "type": "base64", "media_type": "application/pdf", "data": data[1]}}
                if file.get("filename"):
                    block["title"] = str(file["filename"])
                blocks.append(block)
                continue
        text = _text([part])
        if text:
            blocks.append({"type": "text", "text": text})
    return blocks


def _merged(blocks: list[JSON]) -> list[JSON]:
    """Adjacent text blocks joined, empty ones dropped."""
    merged: list[JSON] = []
    for block in blocks:
        if block.get("type") == "text":
            if not block.get("text"):
                continue
            if merged and merged[-1].get("type") == "text":
                merged[-1] = {"type": "text", "text": merged[-1]["text"] + "\n\n" + block["text"]}
                continue
        merged.append(block)
    return merged


def _tool_content(blocks: list[JSON]) -> list[JSON]:
    """MCP tool-result content for Claude blocks: text and images; a PDF stays a marker."""
    content: list[JSON] = []
    for block in _merged(blocks):
        source = block.get("source") or {}
        if block.get("type") == "image" and source.get("type") == "base64":
            content.append({"type": "image", "data": source["data"], "mimeType": source["media_type"]})
        elif block.get("type") == "text":
            content.append({"type": "text", "text": block["text"]})
        else:
            content.append({"type": "text", "text": f"[{block.get('type')} omitted]"})
    return content or [{"type": "text", "text": ""}]


def _normal(message: JSON) -> JSON:
    """The parts of a message that define the conversation (not reasoning or hints)."""
    content = message.get("content")
    # Media parts are part of the conversation: a different image is a different request.
    normal = (hashlib.sha256(json_text(content).encode()).hexdigest()
              if isinstance(content, list) else _text(content))
    result: JSON = {"role": message.get("role"), "content": normal}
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


def _render(message: JSON) -> list[JSON]:
    """One restored message as content blocks: a labelled text, its images and documents
    in place."""
    role = message.get("role")
    body = _blocks(message.get("content"))
    if role == "tool":
        label = f"[result of call {message.get('tool_call_id')}]"
    else:
        label = f"[{role}]"
    blocks: list[JSON] = [{"type": "text", "text": label}, *body]
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        blocks.append({"type": "text", "text": (
            f"[{role} called {function.get('name')} (call {call.get('id')}) "
            f"with {function.get('arguments') or '{}'}]")})
    # Within one message, the label and its text are one line apart, not a paragraph.
    if len(blocks) > 1 and blocks[1].get("type") == "text":
        blocks[:2] = [{"type": "text", "text": label + "\n" + blocks[1]["text"]}]
    return blocks


def _user_blocks(messages: list[JSON]) -> list[JSON]:
    return _merged([block for message in messages for block in _blocks(message.get("content"))])


def seed_prompt(history: list[JSON]) -> list[JSON]:
    """The first prompt of a new session: the conversation so far, then what is new.

    Trailing user messages are the request itself; everything before them is restored
    record, rendered as text (with its images and documents in place) because a new
    session cannot hold earlier tool calls.
    """
    split = len(history)
    while split > 0 and history[split - 1].get("role") == "user":
        split -= 1
    earlier, latest = history[:split], history[split:]
    request = _user_blocks(latest)
    if not earlier:
        return request
    record = _merged([block for message in earlier for block in _render(message)])
    _attach(record, 0, "<conversation-so-far>\n", "")
    _attach(record, -1, "", "\n</conversation-so-far>")
    note = ("The conversation above is your own earlier work in this task, restored from "
            "its record. Tool calls shown there already ran; their results are included."
            + ("" if request else " Continue from where it ends."))
    return _merged([*record, {"type": "text", "text": note}, *request])


def _attach(blocks: list[JSON], index: int, before: str, after: str) -> None:
    """Wrap the text block at ``index`` (a new text block if it is media)."""
    if blocks[index].get("type") == "text":
        blocks[index] = {"type": "text", "text": before + blocks[index]["text"] + after}
    elif index == 0:
        blocks.insert(0, {"type": "text", "text": before.rstrip("\n")})
    else:
        blocks.append({"type": "text", "text": after.lstrip("\n")})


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
    if ids:
        answers = new[:len(ids)]
        if sorted(str(m.get("tool_call_id")) for m in answers if m.get("role") == "tool") != sorted(ids):
            return None
        rest = new[len(ids):]
        if any(m.get("role") != "user" for m in rest):
            return None
        results = {str(m["tool_call_id"]): _blocks(m.get("content")) for m in answers}
        last = str(answers[-1]["tool_call_id"])
        for message in rest:
            results[last] += [{"type": "text", "text": "[Message received while the tool ran]"},
                              *_blocks(message.get("content"))]
        return _Resume(None, {call: _tool_content(blocks) for call, blocks in results.items()})
    if not new or any(m.get("role") != "user" for m in new):
        return None
    return _Resume(_user_blocks(new), {})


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


def config_folder(settings: ClaudeCodeSettings) -> Path:
    """The CLI's config folder for this backend: never the developer's ``~/.claude``."""
    return private_folder(Path(settings.config_dir).expanduser().resolve())


def cli_environment(settings: ClaudeCodeSettings, *, credential: bool = True,
                    account: Account | None = None) -> dict[str, str]:
    """Environment for the CLI: the backend's own config folder and subscription
    credential, no account connectors.

    ``ClaudeAgentOptions.env`` is merged over the inherited environment, so a variable is
    hidden by setting it empty (verified: an empty ``ANTHROPIC_API_KEY`` is treated as
    unset). Every credential that outranks the subscription is hidden. ``credential=False``
    leaves the token out, for the sign-in commands that create it.
    """
    env = {
        "CLAUDE_CONFIG_DIR": str(config_folder(settings) if account is None
                                 or account.id == DEFAULT_ACCOUNT
                                 else private_folder(account.config_dir)),
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_USE_BEDROCK": "",
        "CLAUDE_CODE_USE_VERTEX": "",
        "CLAUDE_CODE_USE_FOUNDRY": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
    }
    if not credential or settings.auth == "login":
        return env
    if settings.auth == "keyring":
        env["CLAUDE_CODE_OAUTH_TOKEN"] = read_keyring_token(settings)
    elif os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        del env["CLAUDE_CODE_OAUTH_TOKEN"]
    else:
        raise ConfigurationError("auth='environment' needs CLAUDE_CODE_OAUTH_TOKEN in the environment")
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


@dataclass(slots=True)
class _Reply:
    """What one model reply produced, gathered from the CLI's messages."""

    texts: list[str] = field(default_factory=list)
    calls: list[Any] = field(default_factory=list)
    usage: JSON = field(default_factory=dict)
    output_tokens: int | None = None
    stop: str | None = None
    message_id: str | None = None
    model: str | None = None
    rate: JSON | None = None
    # The latest report of each limit window; ``rate`` is the one that decides.
    rates: dict[str, JSON] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    result: Any = None

    def add(self, message: Any) -> bool:
        """Take one message; True once the reply is complete."""
        if isinstance(message, cc.StreamEvent):
            event = message.event or {}
            kind = event.get("type")
            if kind == "message_start":
                start = event.get("message") or {}
                self.message_id = start.get("id") or self.message_id
                self.usage = dict(start.get("usage") or self.usage)
            elif kind == "message_delta":
                self.stop = (event.get("delta") or {}).get("stop_reason") or self.stop
                output = (event.get("usage") or {}).get("output_tokens")
                if isinstance(output, int):
                    self.output_tokens = output
            # The calls of a reply are all known at its end; Claude is now running
            # the first one, which waits for Perennial's result.
            return kind == "message_stop" and self.stop == "tool_use" and bool(self.calls)
        if isinstance(message, cc.AssistantMessage):
            self.model = message.model or self.model
            if message.error:
                self.errors.append(str(message.error))
            if message.usage and not self.usage:
                self.usage = dict(message.usage)
            for block in message.content:
                if isinstance(block, cc.TextBlock) and block.text:
                    self.texts.append(block.text)
                elif isinstance(block, cc.ToolUseBlock):
                    self.calls.append(block)
        elif isinstance(message, cc.RateLimitEvent):
            info: JSON = _dump(message.rate_limit_info)  # type: ignore[assignment]
            self.rates[str(info.get("rate_limit_type") or "unknown")] = info
            # One window's rejection is not undone by another window's report.
            self.rate = next((r for r in self.rates.values() if r.get("status") == "rejected"), info)
        elif isinstance(message, cc.ResultMessage):
            self.result = message
        return False


class ClaudeCodeModel:
    """A ``ChatModel`` backed by the Claude Code CLI. See the module docstring."""

    def __init__(self, config: EndpointConfig, *, runner: Runner | None = None) -> None:
        if config.api_style != "claude_code":
            raise ConfigurationError("ClaudeCodeModel needs an api_style='claude_code' endpoint")
        self.config = config
        self.settings = config.claude_code or ClaudeCodeSettings()
        self.runner: Runner = runner or run_cli
        self.data_dir = private_folder(Path(self.settings.data_dir).resolve())
        self._locks: dict[str, asyncio.Lock] = {}
        self._live: dict[str, _Process] = {}
        self.accounts = ClaudeAccounts(self.settings)
        # For spreading parallel conversations: requests running, last use, and accounts
        # found signed out (skipped until the time given).
        self._load_by_account: dict[str, int] = {}
        self._last_used: dict[str, float] = {}
        self._signed_out: dict[str, float] = {}
        # Set by the SDK: wakes the runs waiting for the limit once a probe succeeds.
        self.on_limit_cleared: Callable[[], Awaitable[object]] | None = None
        self.token_counter = CalibratedTokenCounter(self.data_dir / "calibration.json")

    async def close(self) -> None:
        """Stop every CLI process still holding tool calls open."""
        live, self._live = self._live, {}
        for process in live.values():
            await process.close()

    # -- ChatModel ---------------------------------------------------------------------

    async def complete(self, messages: list[JSON], *, tools: list[JSON] | None = None,
                       max_output_tokens: int, summarizing: bool = False) -> Completion:
        completion = await self._complete_on_an_account(
            messages, tools=tools, max_output_tokens=max_output_tokens, summarizing=summarizing)
        # The SDK counts the text view and estimates media separately; calibrate the same
        # view. Media tokens in the reported size only make the scale more cautious.
        self.token_counter.observe(counting_view(messages), tools if completion.raw["claude_code"]["mode"]
                                   != "one_shot" else None,
                                   int(completion.usage.get("prompt_tokens") or 0))
        return completion

    async def _complete_on_an_account(self, messages: list[JSON], *, tools: list[JSON] | None,
                                      max_output_tokens: int, summarizing: bool) -> Completion:
        """Send the request to one account, moving to another when that one cannot take it."""
        probe = self.settings.limit_probe_seconds
        scope = current_generation.get()
        key = (hashlib.sha256(scope.conversation_id.encode()).hexdigest()[:40]
               if scope is not None else None)
        excluded: set[str] = set()
        signed_out: ProviderError | None = None
        while True:
            segment = self._load(key) if key is not None else None
            now = time.time()
            account = self.accounts.choose(
                current=segment.account if segment else None, load=self._load_by_account,
                last_used=self._last_used,
                exclude=excluded | {a for a, until in self._signed_out.items() if until > now})
            if account is None:
                if signed_out is not None:
                    raise signed_out
                raise GenerationDeferred("provider_usage_limit", self.accounts.next_wait(probe))
            held = account.limit.state() is not None
            account.limit.admit(probe)
            self._last_used[account.id] = time.monotonic()
            self._load_by_account[account.id] = self._load_by_account.get(account.id, 0) + 1
            try:
                completion, outcome = await self._complete(
                    messages, account=account, tools=tools,
                    max_output_tokens=max_output_tokens, summarizing=summarizing)
            except _LimitReached as exc:
                for rate in exc.rates:
                    account.record_usage(rate)
                account.limit.block(exc.resets_at, probe)
                excluded.add(account.id)
                continue
            except ProviderError as exc:
                if exc.status_code != 401 or not self.accounts.several_allowed:
                    raise
                self._signed_out[account.id] = now + probe
                account.mark_signed_out(True)
                excluded.add(account.id)
                signed_out = exc
                continue
            finally:
                self._load_by_account[account.id] -= 1
            self._signed_out.pop(account.id, None)
            account.mark_signed_out(False)
            for rate in outcome.rates:
                account.record_usage(rate)
            if outcome.overage and not self.settings.allow_overage:
                # Already paid for, so the reply is kept; nothing further is sent.
                account.limit.block(outcome.resets_at, probe, overage=True)
            elif held and account.limit.clear() and self.on_limit_cleared is not None:
                await self.on_limit_cleared()
            return dataclasses.replace(completion, key=account.label)

    async def _complete(self, messages: list[JSON], account: Account, *, tools: list[JSON] | None = None,
                        max_output_tokens: int,
                        summarizing: bool = False) -> tuple[Completion, _Outcome]:
        scope = current_generation.get()
        system, history = _split_system(messages)
        if summarizing or (scope is not None and scope.kind != "agent"):
            process, outcome = await self._start(seed_prompt(history), system, [], max_output_tokens,
                                                 cwd=self.data_dir / "one-shot", persist=False,
                                                 account=account)
            await process.close()
            return self._completion(outcome, "one_shot")
        if scope is None:
            # A direct call outside a run has no conversation to continue.
            process, outcome = await self._start(seed_prompt(history), system, tools or [],
                                                 max_output_tokens, cwd=self.data_dir / "one-shot",
                                                 account=account)
            await process.close()
            return self._completion(outcome, "seeded")
        key = hashlib.sha256(scope.conversation_id.encode()).hexdigest()[:40]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._agent_turn(key, system, history, tools or [], max_output_tokens,
                                          account)

    async def _agent_turn(self, key: str, system: str, history: list[JSON], tools: list[JSON],
                          max_output_tokens: int, account: Account) -> tuple[Completion, _Outcome]:
        segment = self._load(key)
        # Another account cannot continue this session: it is seeded from the transcript.
        moved = segment is not None and segment.account != account.id
        plan = None if moved else resume_plan(segment, history)
        cwd = self.data_dir / "work" / key
        held = self._live.pop(key, None)
        if held is not None and held.idle is not None:
            held.idle.cancel()
        # A failed turn may have advanced the Claude session past what Perennial
        # recorded, so the record is dropped first and written again only on success.
        self._forget(key)
        process: _Process | None = None
        outcome: _Outcome | None = None
        mode = "reseeded" if moved else "seeded"
        try:
            if plan is not None and segment is not None and plan.results:
                if held is not None and held.alive and held.session_id == segment.session_id:
                    process, held = held, None
                    process.deliver(plan.results)
                    outcome, mode = await self._read(process), "continued"
                else:
                    # The calls waited in a process that is gone; its session ends in
                    # calls without results, so the conversation moves to a new one.
                    mode = "reseeded"
            elif plan is not None and segment is not None and plan.prompt:
                try:
                    process, outcome = await self._start(
                        plan.prompt, system, tools, max_output_tokens, cwd=cwd,
                        resume=segment.session_id, account=account)
                    mode = "resumed"
                except _SessionMissing:
                    mode = "reseeded"
            if held is not None:
                await held.close()
            if outcome is None:
                process, outcome = await self._start(seed_prompt(history), system, tools,
                                                     max_output_tokens, cwd=cwd,
                                                     account=account)
        except BaseException:
            for leftover in (held, process):
                if leftover is not None:
                    await leftover.close()
            raise
        assert process is not None
        call_ids = [str(call["id"]) for call in outcome.calls]
        if call_ids:
            self._hold(key, process)
        else:
            await process.close()
        self._save(key, _Segment(outcome.session_id, _digest(history), len(history),
                                 outcome.content, call_ids, account.id))
        return self._completion(outcome, mode)

    def _hold(self, key: str, process: _Process) -> None:
        """Keep a process whose calls wait for Perennial's results, for hold_seconds."""
        def expire() -> None:
            if self._live.get(key) is process:
                del self._live[key]
                asyncio.ensure_future(process.close())
        process.idle = asyncio.get_running_loop().call_later(self.settings.hold_seconds, expire)
        self._live[key] = process

    # -- one CLI process ---------------------------------------------------------------

    def _options(self, system: str, names: list[str], mcp_tools: list[Any], hook: Any,
                 max_output_tokens: int, *, cwd: Path, resume: str | None,
                 persist: bool, account: Account) -> Any:
        # Passed inline with this start only (``--settings``); no settings file changes.
        settings: JSON = {"autoCompactEnabled": False,
                          "cleanupPeriodDays": self.settings.cleanup_period_days}
        env = cli_environment(self.settings, account=account)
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
            # Stream events mark where one model reply ends: the reply's calls are known
            # at its message_stop, before Claude would run the next one.
            include_partial_messages=True,
            settings=json.dumps(settings),
            env=env,
            cwd=str(cwd),
            cli_path=bundled_cli(self.settings),
            resume=resume,
            extra_args={} if persist else {"no-session-persistence": None},
        )

    async def _start(self, prompt: list[JSON], system: str, tools: list[JSON],
                     max_output_tokens: int, *, cwd: Path, account: Account,
                     resume: str | None = None, persist: bool = True) -> tuple[_Process, _Outcome]:
        """Start a CLI process and read its first reply."""
        process = _Process()
        names: list[str] = []
        mcp_tools: list[Any] = []
        for schema in tools:
            function = schema.get("function") or {}
            name = function.get("name")
            if schema.get("type") != "function" or not isinstance(name, str) or not name:
                continue
            tool_name: str = TOOL_PREFIX + name
            names.append(name)

            async def handler(args: JSON, _name: str = tool_name) -> JSON:
                queued = process.calls.get(_name) or []
                if not queued:
                    process.violation = f"ran {_name} without a PreToolUse decision"
                    return {"content": [{"type": "text", "text": "This tool is not available."}],
                            "is_error": True}
                return {"content": await process.future(queued.pop(0))}

            mcp_tools.append(cc.tool(name, function.get("description") or name,
                                     function.get("parameters") or {"type": "object"})(handler))
        allowed = {TOOL_PREFIX + name for name in names}

        async def pre_tool_use(input_data: JSON, tool_use_id: str | None, context: Any) -> JSON:
            name = input_data.get("tool_name")
            if name not in allowed or tool_use_id is None:
                process.violation = f"attempted tool {name!r}"
                decision, reason = "deny", "This tool is not available."
            else:
                process.calls.setdefault(str(name), []).append(tool_use_id)
                decision, reason = "allow", ""
            output: JSON = {"hookEventName": "PreToolUse", "permissionDecision": decision}
            if reason:
                output["permissionDecisionReason"] = reason
            return {"hookSpecificOutput": output}

        options = self._options(system, names, mcp_tools, pre_tool_use, max_output_tokens,
                                cwd=cwd, resume=resume, persist=persist, account=account)
        process.start(self.runner(Turn(prompt, options, {TOOL_PREFIX + t.name: t for t in mcp_tools})))
        try:
            return process, await self._read(process, allowed=allowed, resume=resume)
        except BaseException:
            await process.close()
            raise

    async def _read(self, process: _Process, *, allowed: set[str] | None = None,
                    resume: str | None = None) -> _Outcome:
        """Read one model reply: up to the end of a reply that calls tools, or the result."""
        reply = _Reply()
        try:
            async with asyncio.timeout(self.config.timeout_seconds):
                while True:
                    message = await process.queue.get()
                    if isinstance(message, _Ended):
                        if message.error is not None:
                            raise message.error
                        break
                    if isinstance(message, cc.SystemMessage) and message.subtype == "init":
                        process.session_id = (message.data or {}).get("session_id")
                        offered = set((message.data or {}).get("tools") or [])
                        if allowed is not None and offered != allowed:
                            raise ToolIsolationError(
                                f"Claude Code offered {len(offered - allowed)} tool(s) this "
                                f"request did not pass: {sorted(offered - allowed)[:5]}")
                    elif reply.add(message):
                        break
                    if process.violation:
                        raise ToolIsolationError(f"Claude Code {process.violation}")
        except TimeoutError as exc:
            raise ProviderError("Claude Code turn exceeded timeout_seconds; it may have been processed") from exc
        except cc.CLINotFoundError as exc:
            raise ConfigurationError("Claude Code CLI not found; install the claude-code extra") from exc
        except cc.CLIConnectionError as exc:
            raise ProviderConnectionError("Claude Code process could not start") from exc
        except cc.ClaudeSDKError as exc:
            # The SDK raises after yielding an error result; the result says more.
            if reply.result is None:
                if resume and "No conversation found" in str(exc):
                    raise _SessionMissing from exc
                raise ProviderError("Claude Code process failed") from exc
        return self._outcome(reply, process.session_id)

    def _outcome(self, reply: _Reply, session_id: str | None) -> _Outcome:
        result = reply.result
        rate, errors = reply.rate, reply.errors
        if result is None and not reply.calls:
            raise ProviderError("Claude Code ended without a result")
        detail = (result.result or "") if result is not None and isinstance(result.result, str) else ""
        limit = rate or {}
        rejected = limit.get("status") == "rejected"
        overage = (bool((limit.get("raw") or {}).get("isUsingOverage"))
                   or rejected and limit.get("overage_status") in _OVERAGE_ALLOWED)
        failed = bool(errors) or (result is not None and result.is_error)
        reset = limit.get("resets_at")
        resets_at = float(reset) if isinstance(reset, (int, float)) else None
        # "rejected" with a successful reply means extra usage served it.
        if (rejected and not (overage and not failed)) or (failed and _LIMIT_MESSAGE.search(detail)):
            raise _LimitReached(resets_at, list(reply.rates.values()))
        if "rate_limit" in errors:
            raise GenerationDeferred("provider_rate_limited")
        if "authentication_failed" in errors:
            raise ProviderError("Claude Code is not signed in; run python -m perennial_agent.manage "
                                "claude-code login", status_code=401,
                                error_type="authentication_error", provider_message=detail)
        if "billing_error" in errors:
            raise ProviderError("Claude Code reported a billing error", status_code=402,
                                error_type="billing_error", provider_message=detail)
        if (result is not None and result.is_error) or errors:
            if _CONTEXT_MESSAGE.search(detail):
                raise ProviderContextOverflow("Claude Code reported that the context did not fit",
                                              status_code=400)
            status = 503 if "server_error" in errors else 400 if "invalid_request" in errors else None
            raise ProviderError("Claude Code returned an error result", status_code=status,
                                error_type=errors[0] if errors else result.subtype if result else None,
                                provider_message=detail)
        stop = reply.stop or (result.stop_reason if result is not None else None)
        calls: list[JSON] = []
        for block in reply.calls:
            if not block.name.startswith(TOOL_PREFIX):
                raise ToolIsolationError(f"Claude Code called an unknown tool {block.name!r}")
            calls.append({"id": block.id, "type": "function",
                          "function": {"name": block.name.removeprefix(TOOL_PREFIX),
                                       "arguments": json_text(block.input or {})}})
        finish = ("tool_calls" if calls else "length" if stop == "max_tokens"
                  else "content_filter" if stop == "refusal" else "stop")
        usage_in = reply.usage
        prompt_tokens = sum(int(usage_in.get(k) or 0) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        output_tokens = reply.output_tokens
        if output_tokens is None:
            output_tokens = int(((result.usage if result is not None else None) or {}).get("output_tokens") or 0)
        usage: JSON = {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens,
                 "total_tokens": prompt_tokens + output_tokens,
                 "cache_read_input_tokens": int(usage_in.get("cache_read_input_tokens") or 0),
                 "cache_creation_input_tokens": int(usage_in.get("cache_creation_input_tokens") or 0)}
        if usage_in.get("cache_creation"):
            usage["cache_creation"] = dict(usage_in["cache_creation"])
        session = session_id or (result.session_id if result is not None else "")
        details: JSON = {"session_id": session, "stop_reason": stop, "message_id": reply.message_id,
                         "rate_limit": rate}
        if result is not None:
            details.update({"num_turns": result.num_turns, "duration_ms": result.duration_ms,
                            "total_cost_usd": result.total_cost_usd, "usage": _dump(result.usage or {})})
        raw = {"id": f"claude-code:{session}:{reply.message_id or (result.uuid if result else '')}",
               "model": reply.model or self.config.model, "claude_code": details}
        return _Outcome("\n\n".join(reply.texts), calls, finish, usage, raw, session,
                        overage, resets_at, list(reply.rates.values()))

    def _completion(self, outcome: _Outcome, mode: str) -> tuple[Completion, _Outcome]:
        raw = {**outcome.raw, "claude_code": {**outcome.raw["claude_code"], "mode": mode}}
        return (Completion(outcome.content, "", outcome.calls, outcome.finish_reason,
                           outcome.usage, raw), outcome)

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
    "Usage: python -m perennial_agent.manage claude-code COMMAND [--account ID] "
    "[--auth login|keyring|environment] [--config-dir DIR]\n"
    "  login           sign an account in, in the browser, for this backend only\n"
    "  setup-token     create a one-year token and save it in the OS credential store (auth='keyring')\n"
    "  status          show which account and plan the backend would use\n"
    "  accounts        list the accounts, their limits and reported usage\n"
    "  add LABEL       register another account (then: login --account ID)\n"
    "  remove ID       delete an added account and its sign-in\n"
    "  enable ID       use the account again\n"
    "  disable ID      stop using the account\n"
    "  retry           lift the usage-limit hold after a manual reset (all accounts, or --account)\n"
    "  serve           the accounts page and API on 127.0.0.1 ([--port N]; needs uvicorn)")


def _print_accounts(accounts: ClaudeAccounts) -> None:
    for account in accounts.list():
        state = account.limit.state()
        held = (f"limit reached, next try in {max(0, state['next_try'] - time.time()) / 60:.0f} min"
                if state else "available")
        print(f"{account.id}  {account.label}  {'enabled' if account.enabled else 'disabled'}  {held}")
        for window, entry in account.usage().items():
            used = entry.get("utilization")
            print(f"    {window}: {entry.get('status')}"
                  + (f", {used:.0%} used" if isinstance(used, (int, float)) else ""))


def _serve(settings: ClaudeCodeSettings, port: int) -> int:
    try:
        import uvicorn
    except ImportError:
        print("serve needs uvicorn: pip install 'perennial-agent-sdk[responses]'")
        return 1
    from .claude_http import ClaudeAccountsApp
    from .claude_service import ClaudeAccountsService

    app = ClaudeAccountsApp(ClaudeAccountsService(settings))
    print(f"Open http://127.0.0.1:{port}/#token={app.token}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0


def claude_code_command(arguments: list[str]) -> int:
    """Account and sign-in helpers. The CLI's own browser flow does the signing in."""
    import getpass
    import subprocess

    takes_value = {"add", "remove", "enable", "disable"}
    plain = {"login", "setup-token", "status", "accounts", "retry", "serve"}
    if not arguments or arguments[0] not in plain | takes_value:
        print(CLAUDE_CODE_HELP)
        return 2
    command, *rest = arguments
    target = rest.pop(0) if command in takes_value and rest else None
    values: dict[str, str] = {}
    while rest:
        option = rest.pop(0)
        if option not in {"--auth", "--config-dir", "--account", "--port"} or not rest:
            print(CLAUDE_CODE_HELP)
            return 2
        values[option[2:].replace("-", "_")] = rest.pop(0)
    chosen = values.pop("account", None)
    port = values.pop("port", "8765")
    if not port.isdigit():
        print(CLAUDE_CODE_HELP)
        return 2
    if command in takes_value and target is None:
        print(CLAUDE_CODE_HELP)
        return 2
    settings = ClaudeCodeSettings(**values)  # type: ignore[arg-type]
    accounts = ClaudeAccounts(settings)
    if command == "serve":
        return _serve(settings, int(port))
    try:
        if command == "accounts":
            _print_accounts(accounts)
            return 0
        if command == "add":
            assert target is not None
            added = accounts.add(target)
            print(f"Added {added.id}. Sign it in: python -m perennial_agent.manage claude-code "
                  f"login --account {added.id}")
            return 0
        if command in {"remove", "enable", "disable"}:
            assert target is not None
            if command == "remove":
                accounts.remove(target)
            else:
                accounts.update(target, enabled=command == "enable")
            print({"remove": "Removed", "enable": "Enabled", "disable": "Disabled"}[command] + f" {target}.")
            return 0
        if command == "retry":
            cleared = accounts.clear_limits(chosen)
            print("Usage-limit hold lifted; waiting runs try again within "
                  f"{settings.limit_probe_seconds / 60:.0f} minutes." if cleared
                  else "No usage-limit hold.")
            return 0
        account = accounts.get(chosen or DEFAULT_ACCOUNT)
    except (KeyError, ValueError, ConfigurationError) as exc:
        print(exc.args[0])
        return 1
    cli = bundled_cli(settings)
    # Hidden variables are removed outright: a subprocess is not merged like the SDK's env.
    environment = {name: value for name, value in {
        **os.environ, **cli_environment(settings, credential=command == "status",
                                        account=account)}.items()
        if value != ""}
    if command == "login":
        print(f"Signing in {account.id} for this backend only (config folder {account.config_dir}).")
        return subprocess.call([cli, "auth", "login"], env=environment)
    if command == "setup-token":
        code = subprocess.call([cli, "setup-token"], env=environment)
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
    return subprocess.call([cli, "auth", "status", "--text"], env=environment)
