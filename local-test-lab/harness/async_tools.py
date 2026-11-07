"""Fake-delay tools used to exercise the SDK's asynchronous execution path.

Real background work in this lab is the executor's own commands, which finish in
milliseconds. To test the *supervisor* rather than the executor, these tools do real
work in phases with a configurable pause between them, so:

* the 30-second foreground threshold is genuinely crossed,
* progress reporting is observable,
* cancellation can be requested mid-phase,
* and the deliverable still contains real evidence (command output).

Nothing here is part of the SDK. It is application code, exactly like a real
application's own tools would be.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any

from continuum_agent import AsyncJobController, ToolResult
from continuum_agent.tools import Arguments
from pydantic import Field


class DeepCheckArgs(Arguments):
    """A verification sweep that takes long enough to be handed off."""

    label: str = Field(default="full", min_length=1, max_length=64)
    delay_seconds: float = Field(default=0.0, ge=0, le=600)
    phases: int = Field(default=3, ge=1, le=8)


PHASES: tuple[str, ...] = (
    "python -m compileall -q shop || true",
    "wc -l shop/*.py shop/*.js shop/*.html shop/*.css 2>/dev/null | tail -8",
    "python -m pytest -q -p no:cacheprovider shop/tests 2>&1 | tail -12",
    "python shop/server.py --self-test 2>&1 | tail -5",
    "ls -la shop shop/data | head -20",
    "grep -c . shop/pricing.py shop/server.py shop/app.js 2>/dev/null",
    "python -c \"import json,sys; rows=json.load(open('shop/data/products.json')); print(len(rows),'products')\"",
    "python -m pytest -q -p no:cacheprovider shop/tests 2>&1 | tail -3",
)


@dataclass
class FakeDelayExecutor:
    """Runs the deep check through the lab executor with pauses between phases."""

    executor: Any
    default_delay: float = 45.0
    clock: Any = field(default=time.monotonic)

    async def deep_check(self, arguments: dict[str, Any],
                         controller: AsyncJobController | None) -> ToolResult:
        delay = float(arguments.get("delay_seconds") or self.default_delay)
        phases = int(arguments.get("phases") or 3)
        transcript: list[str] = []
        total = min(phases, len(PHASES))
        for index in range(total):
            if controller is not None:
                # Cooperative cancellation: a backgrounded sweep must be stoppable.
                controller.raise_if_cancelled()
                await controller.report_progress(
                    message=f"phase {index + 1}/{total}: {PHASES[index][:60]}",
                    fraction=(index / total),
                )
            started = self.clock()
            try:
                # The fake delay is what makes this a long-running execution. It is
                # interruptible so cancellation is not blocked by it.
                await asyncio.sleep(delay / max(1, total))
            finally:
                elapsed = round(self.clock() - started, 2)
            if controller is not None:
                controller.raise_if_cancelled()
            result = await self.executor.run_command(
                {"command": PHASES[index], "timeout_seconds": 300},
                _synthetic_context(),
            )
            transcript.append(
                f"--- phase {index + 1} ({elapsed}s sleep): {PHASES[index]}\n{result.content}"
            )
        if controller is not None:
            await controller.report_progress(message="done", fraction=1.0)
        body = "\n".join(transcript)
        is_error = "FAILED" in body or "Traceback" in body
        return ToolResult(
            f"deep_check[{arguments.get('label', 'full')}]: {total} phases complete\n{body}",
            is_error,
        )


def _synthetic_context():
    from continuum_agent import ToolContext
    return ToolContext(
        conversation_id="lab",
        run_id="lab",
        message_id=0,
        call_id="lab-deep-check",
        idempotency_key=os.getenv("LAB_DEEP_CHECK_KEY", "lab-deep-check"),
    )


def build_tools(executor: Any) -> list[Any]:
    """Registered tool specs, or an empty list when the feature is disabled."""
    from continuum_agent import ToolSpec

    if os.getenv("LAB_ASYNC_TOOLS", "false").lower() not in {"1", "true", "yes", "on"}:
        return []
    delay = float(os.getenv("LAB_FAKE_DELAY_SECONDS", "45"))
    runner = FakeDelayExecutor(executor=executor, default_delay=delay)
    return [
        ToolSpec(
            name="deep_check",
            description=(
                "Run a multi-phase verification sweep of the project (compile, line counts, "
                "tests, self-test, file listing, product count) with a pause between phases. "
                "It is slow, so prefer execution_mode='background' and read the result later."
            ),
            arguments=DeepCheckArgs,
            handler=runner.deep_check,
            background_supported=True,
            execution_timeout_seconds=float(os.getenv("LAB_DEEP_CHECK_TIMEOUT", "900")),
        )
    ]


@dataclass
class DelayedExecutor:
    """Wraps the executor so some commands exceed the foreground wait on purpose.

    The shipped executor answers in milliseconds. A supervisor whose foreground
    threshold is never crossed is untested, so this deliberately slows the commands
    that matter (test runs) without changing what they do or what they return.
    """

    executor: Any
    delay_seconds: float = 0.0
    match: str = "pytest"

    async def run_command(self, arguments: dict[str, Any], context: Any):
        command = str(arguments.get("command") or "")
        if self.delay_seconds > 0 and self.match in command:
            await asyncio.sleep(self.delay_seconds)
        return await self.executor.run_command(arguments, context)

    async def execute_skill(self, arguments: dict[str, Any], context: Any):
        return await self.executor.execute_skill(arguments, context)


def wrap_executor(executor: Any) -> Any:
    """Apply the artificial delay only when the lab is exercising async execution."""
    if os.getenv("LAB_ASYNC_TOOLS", "false").lower() not in {"1", "true", "yes", "on"}:
        return executor
    delay = float(os.getenv("LAB_TOOL_DELAY_SECONDS", "0"))
    if delay <= 0:
        return executor
    return DelayedExecutor(
        executor=executor,
        delay_seconds=delay,
        match=os.getenv("LAB_TOOL_DELAY_MATCH", "pytest"),
    )


def build_skills() -> list[Any]:
    """An instructions-only skill: it must be rejected for background execution."""
    from continuum_agent import SkillSpec

    if os.getenv("LAB_ASYNC_TOOLS", "false").lower() not in {"1", "true", "yes", "on"}:
        return []
    return [
        SkillSpec(
            name="read-checklist",
            handler=None,
            background_supported=False,
            foreground_only_reason="instructions-only skills have no executable unit of work",
        )
    ]
