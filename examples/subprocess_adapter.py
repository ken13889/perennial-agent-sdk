"""Backend adapters for execution the SDK cannot interrupt in-process.

Two things the SDK deliberately does not do by itself:

* kill a Python thread (impossible), or
* guess how to stop an external process tree (platform-specific).

`SubprocessAdapter` is the supported answer for work that needs *hard* termination:
it owns the process tree, so `cancel()` can confirm a real termination instead of
reporting an uncertain outcome. It is application code — the SDK only defines the
`ExecutionAdapter` protocol it satisfies.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from continuum_agent.types import AdapterStatus, AsyncJobController, JSON, RemoteOperation


@dataclass(frozen=True, slots=True)
class _Running:
    process: asyncio.subprocess.Process
    command: tuple[str, ...]
    started_at: float
    stdout_tail: list[str] = field(default_factory=list)


class SubprocessAdapter:
    """Run a declared command and terminate its whole tree on cancellation.

    Safety properties this adapter takes responsibility for, because the SDK cannot:

    * It never runs a shell. The command is an explicit argv list, so no model- or
      user-supplied string is re-parsed by a shell.
    * It reaps the tree on every exit path (completion, cancellation, timeout), so a
      cancelled job cannot leave orphaned children writing to the same workspace.
    * It reports `uncertain` — not `cancelled` — when termination could not be
      confirmed, so the host is never told a side effect stopped when it did not.
    """

    name = "subprocess"

    def __init__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        max_output_chars: int = 20_000,
        poll_seconds: float = 0.1,
        terminate_grace_seconds: float = 5.0,
    ) -> None:
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ValueError("SubprocessAdapter requires a nonempty argv list of strings")
        self.command = tuple(command)
        self.cwd = cwd
        self.env = env
        self.max_output_chars = max_output_chars
        self.poll_seconds = poll_seconds
        self.terminate_grace_seconds = terminate_grace_seconds
        self._running: dict[str, _Running] = {}

    async def start(self, arguments: JSON, controller: AsyncJobController) -> RemoteOperation:
        process = await asyncio.create_subprocess_exec(
            *self.command,
            cwd=self.cwd,
            env={**os.environ, **(self.env or {})},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # A new process group makes the whole tree addressable for termination.
            start_new_session=os.name != "nt",
        )
        operation_id = f"{controller.job_id}:{process.pid}"
        self._running[operation_id] = _Running(process, self.command, time.monotonic())
        return RemoteOperation(
            operation_id=operation_id,
            state="running",
            detail={"pid": process.pid, "command": self.command[:8]},
        )

    async def status(self, operation: RemoteOperation) -> AdapterStatus:
        running = self._running.get(operation.operation_id)
        if running is None:
            return AdapterStatus(state="uncertain", is_error=True,
                                 content="Unknown subprocess operation", detail={})
        if running.process.returncode is None:
            return AdapterStatus(state="running")
        output = await self._collect(operation.operation_id, running)
        code = running.process.returncode
        return AdapterStatus(
            state="completed" if code == 0 else "failed",
            content=f"[exit_code={code}]\n{output}",
            is_error=code != 0,
            detail={"exit_code": code},
        )

    async def cancel(self, operation: RemoteOperation) -> AdapterStatus:
        running = self._running.get(operation.operation_id)
        if running is None:
            return AdapterStatus(state="uncertain", is_error=True,
                                 content="Unknown subprocess operation")
        if running.process.returncode is not None:
            return await self.status(operation)
        confirmed = await self._terminate(running.process)
        if not confirmed:
            # The process outlived the grace period: its side effects may continue.
            return AdapterStatus(
                state="uncertain", is_error=True,
                content="Termination could not be confirmed; side effects may continue.",
            )
        output = await self._collect(operation.operation_id, running)
        return AdapterStatus(state="cancelled", content=f"[cancelled]\n{output}", is_error=True)

    async def reconnect(self, operation: RemoteOperation) -> RemoteOperation | None:
        """A restarted process cannot be re-attached; only a live one is reconnectable."""
        running = self._running.get(operation.operation_id)
        if running is None or running.process.returncode is not None:
            return None
        return operation

    async def _terminate(self, process: asyncio.subprocess.Process) -> bool:
        if process.returncode is not None:
            return True
        try:
            if os.name == "nt":
                # Windows has no process groups for subprocess_exec; use taskkill /T so
                # the whole tree dies rather than only the immediate child.
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(process.pid),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=self.terminate_grace_seconds)
            return True
        except (asyncio.TimeoutError, TimeoutError):
            pass
        if os.name != "nt":
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            with contextlib.suppress(OSError):
                process.kill()
        try:
            await asyncio.wait_for(process.wait(), timeout=self.terminate_grace_seconds)
            return True
        except (asyncio.TimeoutError, TimeoutError):
            return False

    async def _collect(self, operation_id: str, running: _Running) -> str:
        """Drain remaining output once, bounded, then forget the process."""
        try:
            chunks: list[str] = []
            if running.process.stdout is not None:
                while True:
                    block = await running.process.stdout.read(8192)
                    if not block:
                        break
                    chunks.append(block.decode("utf-8", "replace"))
            with contextlib.suppress(Exception):
                await running.process.wait()
            text = "".join(chunks)
        finally:
            self._running.pop(operation_id, None)
        if len(text) > self.max_output_chars:
            half = self.max_output_chars // 2
            omitted = len(text) - self.max_output_chars
            text = (text[:half]
                    + f"\n...[{omitted} chars truncated by the adapter]...\n"
                    + text[-half:])
        return text

    async def close(self) -> None:
        """Reap anything still running; never leave an orphan behind."""
        for operation_id in list(self._running):
            running = self._running[operation_id]
            if running.process.returncode is None:
                await self._terminate(running.process)
            with contextlib.suppress(Exception):
                await self._collect(operation_id, running)


def python_adapter(script: str, *arguments: str, **kwargs: Any) -> SubprocessAdapter:
    """Convenience: run a Python script in its own terminable process."""
    return SubprocessAdapter([sys.executable, script, *arguments], **kwargs)
