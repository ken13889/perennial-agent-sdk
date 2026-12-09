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
import codecs
import contextlib
import os
import signal
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from perennial_agent.types import (
    JSON,
    AdapterStatus,
    AsyncJobController,
    JobLogPage,
    RemoteOperation,
)


@dataclass(slots=True)
class _Running:
    process: asyncio.subprocess.Process
    command: tuple[str, ...]
    started_at: float
    # A bounded head/tail buffer filled by a live drain task. Reading only after exit
    # deadlocks as soon as the child writes more than the OS pipe buffer.
    head: list[str] = field(default_factory=list)
    tail: list[str] = field(default_factory=list)
    head_chars: int = 0
    tail_chars: int = 0
    total_chars: int = 0
    drain: asyncio.Task[None] | None = None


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
        self._terminal: OrderedDict[str, AdapterStatus] = OrderedDict()
        self._terminal_logs: dict[str, tuple[int, str]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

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
        running = _Running(process, self.command, time.monotonic())
        self._running[operation_id] = running
        # Start draining immediately: the child may print far more than the pipe buffer
        # holds before it exits, and a full pipe blocks it forever.
        running.drain = asyncio.create_task(
            self._drain(operation_id, running), name=f"drain-{process.pid}")
        return RemoteOperation(
            operation_id=operation_id,
            state="running",
            detail={"pid": process.pid, "command": self.command[:8]},
        )

    async def status(self, operation: RemoteOperation) -> AdapterStatus:
        return await self._observe(operation, cancel=False)

    async def cancel(self, operation: RemoteOperation) -> AdapterStatus:
        return await self._observe(operation, cancel=True)

    @staticmethod
    def _log_window(running: _Running) -> tuple[int, str]:
        offset = running.total_chars - running.tail_chars - running.head_chars
        if offset > 0:
            return running.total_chars - running.tail_chars, "".join(running.tail)
        return 0, "".join(running.head) + "".join(running.tail)

    async def read_logs(self, operation: RemoteOperation | None, *, job_id: str, cursor: str | None,
                        tail_lines: int, max_chars: int) -> JobLogPage | None:
        """Read the same bounded output buffer that drains the child process pipe."""
        if operation is None:
            return None
        running = self._running.get(operation.operation_id)
        if running is not None:
            start, text = self._log_window(running)
            closed = running.drain is not None and running.drain.done()
        else:
            retained = self._terminal_logs.get(operation.operation_id)
            if retained is None:
                return None
            start, text = retained
            closed = True

        end = start + len(text)
        if cursor is None:
            tail = "".join(text.splitlines(keepends=True)[-tail_lines:])[-max_chars:]
            return JobLogPage(tail, str(end), stream_closed=closed, truncated=start > 0)
        offset = int(cursor)
        if offset < 0 or offset > end:
            raise ValueError("Log offset is outside this execution")
        page_start = max(start, offset)
        page = text[page_start - start:page_start - start + max_chars]
        return JobLogPage(page, str(page_start + len(page)), stream_closed=closed,
                          truncated=offset < start)

    async def _observe(self, operation: RemoteOperation, *, cancel: bool) -> AdapterStatus:
        lock = self._locks.setdefault(operation.operation_id, asyncio.Lock())
        async with lock:
            cached = self._terminal.get(operation.operation_id)
            if cached is not None:
                return cached
            status = await (self._cancel(operation) if cancel else self._status(operation))
            if status.state in {"completed", "failed", "cancelled"}:
                self._terminal[operation.operation_id] = status
                self._terminal.move_to_end(operation.operation_id)
                while len(self._terminal) > 512:
                    expired, _ = self._terminal.popitem(last=False)
                    self._locks.pop(expired, None)
                    self._terminal_logs.pop(expired, None)
            elif operation.operation_id not in self._running:
                self._locks.pop(operation.operation_id, None)
            return status

    async def _status(self, operation: RemoteOperation) -> AdapterStatus:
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

    async def _cancel(self, operation: RemoteOperation) -> AdapterStatus:
        running = self._running.get(operation.operation_id)
        if running is None:
            return AdapterStatus(state="uncertain", is_error=True,
                                 content="Unknown subprocess operation")
        if running.process.returncode is not None:
            return await self._status(operation)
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
        except TimeoutError:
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
        except TimeoutError:
            return False

    async def _drain(self, operation_id: str, running: _Running) -> None:
        """Read output continuously into a bounded buffer."""
        stream = running.process.stdout
        if stream is None:
            return
        budget = max(1024, self.max_output_chars)
        head_budget = budget // 2
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            finished = False
            while not finished:
                block = await stream.read(8192)
                finished = not block
                text = decoder.decode(block, final=finished)
                if not text:
                    continue
                running.total_chars += len(text)
                if running.head_chars < head_budget:
                    room = head_budget - running.head_chars
                    running.head.append(text[:room])
                    running.head_chars += min(room, len(text))
                    text = text[room:]
                    if not text:
                        continue
                running.tail.append(text)
                running.tail_chars += len(text)
                # Keep only the newest half-window of the tail.
                while running.tail_chars > head_budget:
                    excess = running.tail_chars - head_budget
                    first = running.tail[0]
                    if len(first) <= excess:
                        running.tail.pop(0)
                        running.tail_chars -= len(first)
                    else:
                        running.tail[0] = first[excess:]
                        running.tail_chars -= excess
        except (asyncio.CancelledError, Exception):
            # A cancelled or broken pipe ends draining; status still reports the exit code.
            return

    async def _collect(self, operation_id: str, running: _Running) -> str:
        """Join the drainer and render the bounded buffer once."""
        try:
            if running.drain is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(running.drain),
                                           timeout=self.terminate_grace_seconds)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(running.process.wait(),
                                       timeout=self.terminate_grace_seconds)
            self._terminal_logs[operation_id] = self._log_window(running)
            text = "".join(running.head) + "".join(running.tail)
            omitted = running.total_chars - len(text)
            if omitted > 0:
                text = ("".join(running.head)
                        + f"\n...[{omitted} chars truncated by the adapter]...\n"
                        + "".join(running.tail))
        finally:
            self._running.pop(operation_id, None)
        return text

    async def close(self) -> None:
        """Reap anything still running; never leave an orphan behind."""
        for operation_id in list(self._running):
            running = self._running[operation_id]
            if running.process.returncode is None:
                await self._terminate(running.process)
            if running.drain is not None and not running.drain.done():
                running.drain.cancel()
            with contextlib.suppress(Exception):
                await self._collect(operation_id, running)


def python_adapter(script: str, *arguments: str, **kwargs: Any) -> SubprocessAdapter:
    """Convenience: run a Python script in its own terminable process."""
    return SubprocessAdapter([sys.executable, script, *arguments], **kwargs)
