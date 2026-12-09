"""Effective request budgets and bounded context-overflow recovery.

The configured ``context_window`` is a *claim*, not a measurement. It is validated only
for internal arithmetic consistency, so a deployment can legitimately configure more
capacity than the endpoint it points at actually enforces. Nothing in the previous design
learned from that mismatch: an overflow was answered by summarizing with the same
overstated budget, so the recovery request overflowed too, and every later boundary
repeated the same failure.

This module separates the two ideas:

* ``RequestProfile`` identifies *whose* capacity is being learned — endpoint, model,
  tokenizer and chat template. Observations are keyed by it so one model's rejection
  cannot shrink another model's requests.
* ``ContextBudgetPolicy`` holds, per request *kind* (agent or summary), an effective
  window that starts at the configured value and only ever moves on evidence: a
  recognised overflow decreases it geometrically. Learned targets and previews remain
  stable across successful requests and expire after the configured memory interval.

Two deliberate constraints keep the decrease safe:

* A rejection is not a measurement of capacity, so the decrease is geometric and bounded
  by ``context_recovery_attempts``. It never claims to know the server's exact window.
* A success is a lower bound, not permission to exceed a ceiling that has already
  failed. Only expiry or explicit reconfiguration forgets that observation.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from typing import Literal

from .config import AgentConfig
from .types import JSON, json_text

RequestKind = Literal["agent", "summary", "tool_result_summary"]
KINDS: tuple[RequestKind, ...] = ("agent", "summary", "tool_result_summary")


@dataclass(frozen=True, slots=True)
class RequestProfile:
    """The identity a learned capacity belongs to.

    Capacity depends on the endpoint, the model, the tokenizer that produced the estimate
    and the chat template that framed it. Sharing one learned limit across any of those
    differences would apply one deployment's rejection to an unrelated request shape.
    """

    endpoint: str
    model: str
    tokenizer: str = "conservative"
    template: str = "chat"

    @property
    def key(self) -> str:
        identity = json_text([self.endpoint, self.model, self.tokenizer, self.template])
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Projection:
    """One concrete request shape: a capacity target plus that request's reservations.

    ``attempt`` is the recovery attempt that produced it, and is recorded with the
    request so an operator can tell a first-pass request from the third smaller retry.
    """

    window: int
    max_output_tokens: int
    max_tool_context_chars: int
    attempt: int = 0

    def input_budget(self, safety_tokens: int) -> int:
        return self.window - self.max_output_tokens - safety_tokens

    def as_event(self) -> JSON:
        return {"window": self.window, "max_output_tokens": self.max_output_tokens,
                "max_tool_context_chars": self.max_tool_context_chars,
                "attempt": self.attempt}


class ContextBudgetPolicy:
    """Per-profile, per-kind effective capacity with bounded geometric recovery."""

    def __init__(self, config: AgentConfig, profile: RequestProfile) -> None:
        self.config = config
        self.profile = profile
        self._windows: dict[str, int] = {kind: config.context_window for kind in KINDS}
        self._attempts: dict[str, int] = {kind: 0 for kind in KINDS}
        self._observations: dict[str, int] = {kind: 0 for kind in KINDS}
        self._overflowed: dict[str, bool] = {kind: False for kind in KINDS}
        self._last_usage: dict[str, JSON] = {kind: {} for kind in KINDS}
        self._preview_chars: dict[str, int] = {kind: config.max_tool_context_chars for kind in KINDS}
        self._learned_at: dict[str, float] = {kind: 0 for kind in KINDS}

    # -- capacity ---------------------------------------------------------- #
    @property
    def floor(self) -> int:
        """The smallest window that still permits a viable request.

        Below this a request would consist of the output reservation and the safety
        margin with no room for instructions, so "recover" would mean "send an empty
        prompt". The floor is a hard stop that becomes an actionable pause instead.
        """
        minimum = (self.config.context_recovery_min_output_tokens + self.config.safety_tokens
                   + self.config.context_recovery_min_input_tokens)
        return min(self.config.context_window, max(self.config.context_recovery_floor_tokens, minimum))

    def window(self, kind: RequestKind) -> int:
        return self._windows[kind]

    def attempts(self, kind: RequestKind) -> int:
        return self._attempts[kind]

    def exhausted(self, kind: RequestKind) -> bool:
        return self._attempts[kind] >= self.config.context_recovery_attempts

    def projection(self, kind: RequestKind) -> Projection:
        """The request shape to use now, derived from the current effective window."""
        learned_at = self._learned_at[kind]
        if learned_at and time.time() - learned_at >= self.config.context_recovery_memory_seconds:
            self._windows[kind] = self.config.context_window
            self._preview_chars[kind] = self.config.max_tool_context_chars
            self._attempts[kind] = 0
            self._overflowed[kind] = False
            self._learned_at[kind] = 0
        window = self._windows[kind]
        configured = (self.config.max_output_tokens if kind == "agent"
                      else self.config.summary_output_tokens)
        # Never reserve more than half of the target: a shrunk window must still leave
        # room for framing plus at least one bounded unit of content, or the retry is
        # guaranteed to fail for a different reason than the one being recovered from.
        ceiling = max(self.config.context_recovery_min_output_tokens,
                      window // 2 - self.config.safety_tokens)
        output = (max(1, min(configured, ceiling)) if self._overflowed[kind] else configured)
        chars = self._preview_chars[kind]
        return Projection(window=window, max_output_tokens=output,
                          max_tool_context_chars=chars, attempt=self._attempts[kind])

    # -- learning ---------------------------------------------------------- #
    def seed(self, kind: RequestKind | str, *, window: int, overflowed: bool,
             observations: int, usage: JSON | None = None) -> bool:
        """Adopt a persisted checkpoint. Returns True when it changed the target.

        Only a *lower* window is adopted. A checkpoint that records a larger value than
        the configuration cannot be trusted (the configuration may have been corrected
        deliberately), so it is ignored rather than obeyed.
        """
        if kind not in KINDS or window <= 0:
            return False
        recovery = (usage or {}).get("recovery", {})
        if not isinstance(recovery, dict):
            recovery = {}
        learned_at = recovery.get("learned_at", time.time())
        if not isinstance(learned_at, (int, float)) or isinstance(learned_at, bool):
            return False
        if (not math.isfinite(learned_at) or learned_at > time.time()
                or time.time() - learned_at >= self.config.context_recovery_memory_seconds):
            return False
        adopted = False
        if 0 < window < self._windows[kind]:
            self._windows[kind] = window
            adopted = True
        if overflowed:
            self._overflowed[kind] = True
            self._learned_at[kind] = float(learned_at)
            chars = recovery.get("preview_chars", self.config.max_tool_context_chars)
            if isinstance(chars, int) and not isinstance(chars, bool) and chars > 0:
                self._preview_chars[kind] = min(chars, self.config.max_tool_context_chars)
        self._observations[kind] = max(self._observations[kind], observations)
        return adopted

    def on_overflow(self, kind: RequestKind, *, limit_tokens: int | None = None,
                    requested_tokens: int | None = None) -> Projection | None:
        """Shrink the target after a recognised rejection; ``None`` means give up.

        The provider's statement (``limit_tokens``) is used as an upper bound, never as
        the new target: it may describe the whole window, the input only, or a value the
        provider does not actually enforce. The geometric decrease still applies, so the
        first retry is always materially smaller than the request that failed.
        """
        if self._attempts[kind] >= self.config.context_recovery_attempts:
            return None
        before = self.projection(kind)
        self._attempts[kind] += 1
        self._overflowed[kind] = True
        self._learned_at[kind] = time.time()
        current = self._windows[kind]
        proposed = int(current * self.config.context_recovery_ratio)
        if limit_tokens is not None and 0 < limit_tokens < proposed:
            proposed = limit_tokens
        self._windows[kind] = min(current, max(min(current, self.floor), proposed))
        self._preview_chars[kind] = min(
            self._preview_chars[kind],
            max(min(self.config.context_recovery_min_tool_chars,
                    self.config.max_tool_context_chars), self._preview_chars[kind] // 2))
        if requested_tokens is not None:
            self._last_usage[kind] = {"rejected_input_estimate": int(requested_tokens)}
        after = self.projection(kind)
        if (after.window, after.max_output_tokens, after.max_tool_context_chars) == (
                before.window, before.max_output_tokens, before.max_tool_context_chars):
            return None
        return after

    def on_success(self, kind: RequestKind, *, input_tokens: int,
                   output_tokens: int | None = None, provider_usage: JSON | None = None) -> None:
        """Record a successful request without forgetting its learned projection."""
        self._observations[kind] += 1
        self._attempts[kind] = 0
        usage: JSON = {"estimated_input_tokens": int(input_tokens)}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = (provider_usage or {}).get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                usage[key] = value
        if output_tokens is not None:
            usage["completion_tokens"] = int(output_tokens)
        self._last_usage[kind] = usage
        # Success below a learned ceiling does not prove that a larger request fits.
        # Keep both the ceiling and preview until expiry or explicit reconfiguration.

    # -- persistence ------------------------------------------------------- #
    def snapshot(self, kind: RequestKind | str, *, estimated_input: int = 0,
                 requested_output: int = 0, summary_id: str | None = None,
                 summary_through: int = 0) -> JSON:
        return {
            "profile_key": self.profile.key,
            "kind": kind,
            "window": self._windows[kind],
            "overflowed": self._overflowed[kind],
            "observations": self._observations[kind],
            "estimated_input": int(estimated_input),
            "requested_output": int(requested_output),
            "summary_id": summary_id,
            "summary_through": int(summary_through),
            "usage": {**self._last_usage[kind], "recovery": {
                "preview_chars": self._preview_chars[kind],
                "learned_at": self._learned_at[kind]}},
        }

    def describe(self) -> JSON:
        return {kind: {"window": self._windows[kind], "attempts": self._attempts[kind],
                       "overflowed": self._overflowed[kind],
                       "observations": self._observations[kind]} for kind in KINDS}
