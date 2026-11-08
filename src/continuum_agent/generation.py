"""Application hooks around each SDK chat-generation attempt."""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .async_utils import bounded
from .config import EndpointConfig
from .errors import GenerationHookError
from .types import JSON, ChatModel, Completion, TokenCounter

logger = logging.getLogger("continuum_agent")


@dataclass(frozen=True, slots=True)
class GenerationRequest:
    """Detached request snapshot. IDs correlate hooks; estimates are not billed usage."""

    generation_id: str
    conversation_id: str
    run_id: str
    request_id: str | None
    kind: Literal["agent", "summary"]
    started_at: datetime
    configured_model: str
    configured_endpoint: str
    adapter: str
    model_is_injected: bool
    messages: list[JSON]
    tools: list[JSON] | None
    max_output_tokens: int
    estimated_input_tokens: int
    step: int | None
    attempt: int
    provider_options: JSON = field(default_factory=dict)
    details: JSON = field(default_factory=dict)
    metadata: JSON = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GenerationSuccess:
    """A model returned a completion, before transcript/summary validation or commit."""

    request: GenerationRequest
    completion: Completion
    finished_at: datetime
    elapsed_seconds: float
    model_elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class GenerationFailure:
    """A rejected pre-hook, model exception, or cancellation; usage may be unknown."""

    request: GenerationRequest
    error: BaseException
    phase: Literal["before_generation", "model"]
    model_invoked: bool
    cancelled: bool
    finished_at: datetime
    elapsed_seconds: float
    model_elapsed_seconds: float | None


BeforeGeneration = Callable[[GenerationRequest], Awaitable[JSON | None]]
AfterGenerationSuccess = Callable[[GenerationSuccess], Awaitable[None]]
AfterGenerationFailure = Callable[[GenerationFailure], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class GenerationHooks:
    """Async hooks, with bounded waiting and application-owned delivery/deduplication.

    A pre-hook may reject by raising, or return metadata for its outcome hook. Post-hook
    failures are logged and never turn a received completion into a generation retry.
    """

    before_generation: BeforeGeneration | None = None
    after_generation_success: AfterGenerationSuccess | None = None
    after_generation_failure: AfterGenerationFailure | None = None
    timeout_seconds: float = 5.0
    metadata: JSON = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Generation hook timeout must be finite and positive")
        for hook in (self.before_generation, self.after_generation_success,
                     self.after_generation_failure):
            if hook is not None and not callable(hook):
                raise TypeError("Generation hooks must be async callables")


class GenerationLifecycle:
    """Shared by the agent and compactor; never owns or closes the model."""

    def __init__(self, model: ChatModel, counter: TokenCounter, endpoint: EndpointConfig,
                 hooks: GenerationHooks | None, *, model_is_injected: bool) -> None:
        self.model, self.counter, self.endpoint = model, counter, endpoint
        self.hooks, self.model_is_injected = hooks, model_is_injected

    async def complete(self, messages: list[JSON], *, tools: list[JSON] | None,
                       max_output_tokens: int, conversation_id: str, run_id: str,
                       request_id: str | None, kind: Literal["agent", "summary"],
                       generation_id: str | None = None, step: int | None = None,
                       attempt: int = 1, details: JSON | None = None) -> Completion:
        hooks = self.hooks
        if hooks is None:
            return await self.model.complete(messages, tools=tools,
                max_output_tokens=max_output_tokens, summarizing=kind == "summary")
        started = time.monotonic()
        endpoint = urlsplit(self.endpoint.base_url)
        request = GenerationRequest(
            generation_id or str(uuid4()), conversation_id, run_id, request_id, kind,
            datetime.now(UTC), self.endpoint.model,
            urlunsplit((endpoint.scheme, endpoint.netloc, endpoint.path, "", "")),
            f"{type(self.model).__module__}.{type(self.model).__qualname__}",
            self.model_is_injected, copy.deepcopy(messages), copy.deepcopy(tools),
            max_output_tokens, self.counter.count(messages, tools), step, attempt,
            {"extra_body": copy.deepcopy(self.endpoint.extra_body),
             "timeout_seconds": self.endpoint.timeout_seconds,
             "transport_retries": self.endpoint.retries},
            copy.deepcopy(details or {}), copy.deepcopy(hooks.metadata))
        phase: Literal["before_generation", "model"] = "before_generation"
        model_started: float | None = None
        try:
            if hooks.before_generation is not None:
                try:
                    metadata = await bounded(hooks.before_generation(copy.deepcopy(request)),
                                             hooks.timeout_seconds)
                    if metadata is not None:
                        if not isinstance(metadata, dict):
                            raise TypeError("Pre-generation hook must return a dict or None")
                        request = replace(request, metadata={**request.metadata,
                                                            **copy.deepcopy(metadata)})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    raise GenerationHookError(request.generation_id) from exc
            phase = "model"
            model_started = time.monotonic()
            response = await self.model.complete(messages, tools=tools,
                max_output_tokens=max_output_tokens, summarizing=kind == "summary")
        except BaseException as exc:
            finished = time.monotonic()
            failure_hook = hooks.after_generation_failure
            if failure_hook is not None:
                failure = GenerationFailure(copy.deepcopy(request), exc, phase,
                    model_started is not None, isinstance(exc, asyncio.CancelledError),
                    datetime.now(UTC), finished - started,
                    finished - model_started if model_started is not None else None)
                await self._notify(lambda: failure_hook(failure), request,
                                   "after_generation_failure")
            raise
        finished = time.monotonic()
        success_hook = hooks.after_generation_success
        if success_hook is not None:
            success = GenerationSuccess(copy.deepcopy(request), copy.deepcopy(response),
                datetime.now(UTC), finished - started, finished - model_started)
            await self._notify(lambda: success_hook(success), request,
                               "after_generation_success")
        return response

    async def _notify(self, factory: Callable[[], Awaitable[None]], request: GenerationRequest,
                      operation: str) -> None:
        assert self.hooks is not None
        # Shield the selected outcome delivery from caller cancellation, but preserve
        # that cancellation after bounded cleanup. No second outcome is emitted.
        async def deliver() -> None:
            assert self.hooks is not None
            await bounded(factory(), self.hooks.timeout_seconds)

        task = asyncio.create_task(deliver())
        task.add_done_callback(lambda future: future.cancelled() or future.exception())
        deferred: asyncio.CancelledError | None = None
        deadline = asyncio.get_running_loop().time() + self.hooks.timeout_seconds
        while not task.done():
            try:
                await asyncio.wait({task}, timeout=max(0.0,
                    deadline - asyncio.get_running_loop().time()))
            except asyncio.CancelledError as exc:
                deferred = exc
            if asyncio.get_running_loop().time() >= deadline:
                break
        if task.done() and not task.cancelled() and task.exception() is None:
            if deferred is not None:
                raise deferred
            return
        error_type = ("CancelledError" if task.cancelled() else
                      type(task.exception()).__name__ if task.done() else "HookTimeout")
        logger.warning("generation_hook_failed", extra={
            "operation": operation, "conversation_id": request.conversation_id,
            "run_id": request.run_id, "generation_id": request.generation_id,
            "error_type": error_type})
        if deferred is not None:
            raise deferred
