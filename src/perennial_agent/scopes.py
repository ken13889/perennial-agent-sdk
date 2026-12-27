"""Explicit authorization boundaries for conversation operations."""

from __future__ import annotations

import asyncio
import hmac
import unicodedata
from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Literal

from .errors import UnknownConversation
from .isolation import ALL_PARTITIONS, scoped
from .lifecycle import (
    AuthorizationReceipt,
    CancelReceipt,
    EventPage,
    EventPublicationStatus,
    GlobalEventPage,
    PendingAuthorization,
    PendingToolPage,
    PendingWork,
    QueueCancellationReceipt,
    QueuedRequestPage,
    QueuedRequestReceipt,
    RunnableConversation,
    SuspendReceipt,
    ToolResultReceipt,
)
from .signals import ExternalSignal, SignalReceipt
from .types import (
    JSON,
    Attachment,
    Event,
    ExecutionIdentity,
    FileRef,
    PendingToolRecord,
    RunResult,
    ToolResult,
)

if TYPE_CHECKING:
    from .sdk import AgentSDK


def validate_owner_id(owner_id: str) -> str:
    if (
        not isinstance(owner_id, str)
        or not 1 <= len(owner_id) <= 128
        or any(unicodedata.category(c).startswith("C") for c in owner_id)
    ):
        raise ValueError("owner_id must contain 1..128 characters without control characters")
    return owner_id


class _Scope:
    def __init__(self, sdk: AgentSDK, owner_id: str | None) -> None:
        self._sdk = sdk
        self._owner_id = owner_id

    async def _authorize(self, conversation_id: str, *, creating: bool = False) -> str | None:
        self._sdk._require_started()
        try:
            from sqlalchemy import select

            from . import schema as s
            row = await self._sdk.store.call(lambda conn: conn.execute(select(s.conversations).where(
                s.conversations.c.id == conversation_id)).mappings().first(), write=False)
            if row is None:
                raise KeyError(conversation_id)
        except UnknownConversation:
            raise
        except KeyError:
            if creating:
                return self._owner_id
            raise UnknownConversation(conversation_id) from None
        if self._owner_id is not None and not hmac.compare_digest(
            row["owner_id"].encode(), self._owner_id.encode()
        ):
            raise UnknownConversation(conversation_id)
        # Check the owner before revealing a partition mismatch, preserving nonenumeration.
        await self._sdk.store.conversation(conversation_id)
        return str(row["owner_id"])

    @scoped
    async def delete_conversation(self, conversation_id: str) -> JSON:
        await self._authorize(conversation_id)
        return await self._sdk.conversations.delete(conversation_id, self._owner_id)

    @scoped
    async def fork_conversation(self, source_id: str, new_id: str, *, through_message_id: int | None = None,
                                identity: ExecutionIdentity | None = None) -> JSON:
        owner_id = await self._authorize(source_id)
        assert owner_id is not None
        return await self._sdk.conversations.fork(
            source_id, new_id, through_message_id, expected_owner=self._owner_id, identity=identity)

    @scoped
    async def reconfigure_identity(
        self, conversation_id: str, identity: ExecutionIdentity | None
    ) -> JSON:
        """Explicitly replace the identity of a conversation that has no unfinished run."""
        await self._authorize(conversation_id)
        return await self._sdk._reconfigure_identity(conversation_id, identity)

    @scoped
    async def run(
        self,
        conversation_id: str,
        user_message: str,
        *,
        request_id: str | None = None,
        history_search: bool | None = None,
        correlation_id: str | None = None,
        identity: ExecutionIdentity | None = None,
        attachments: Sequence[Attachment | FileRef] = (),
        project: str | None = None,
    ) -> RunResult:
        """Start a run and drive it until it completes or must wait.

        The result's ``status`` is ``completed`` or says what the run is waiting for
        (``waiting_tool``, ``waiting_authorization``, ``suspended``, ``paused``...). A run
        that waits is durable: any worker can continue it with :meth:`resume`.

        ``history_search`` controls whether this conversation indexes its history and is
        offered the history tools. ``None`` uses ``config.memory.history_search`` for a
        new conversation and the persisted value for an existing one. Passing a value
        that differs from a persisted setting on an existing conversation raises: a
        silent change would leave the stored prompt describing tools the model no longer
        has. Call :meth:`reconfigure_history_search` to change it deliberately.

        ``identity`` is the trusted execution context (agent, project, sandbox). It is
        stored with the conversation; pass it from authenticated application state.

        ``attachments`` are user-turn images, text documents and PDFs. The SDK never
        fetches a URL: download the bytes in the host and pass them here. The model sees
        an attachment only when the selected endpoint declares the matching
        ``input_modalities``; otherwise a text placeholder is sent.
        """
        owner_id = await self._authorize(conversation_id, creating=True)
        if owner_id is None:
            raise ValueError("Create the conversation with an explicit owner_id first")
        return await self._sdk._run(
            conversation_id,
            user_message,
            request_id=request_id,
            history_search=history_search,
            correlation_id=correlation_id,
            identity=identity,
            owner_id=owner_id,
            attachments=list(attachments),
            project=project,
        )

    @scoped
    async def answer(
        self,
        conversation_id: str,
        position: int,
        *,
        request_id: str | None = None,
        correlation_id: str | None = None,
        identity: ExecutionIdentity | None = None,
        project: str | None = None,
    ) -> RunResult:
        """Answer a user turn the host wrote on the conversation's timeline itself.

        ``position`` is the seq of that ``user`` beat on the conversation's own timeline
        (``Timelines.append``). The run does not append the turn again: the beat is its
        input, and the model reads it, with its files, transcripts and descriptions, like
        any host beat. Otherwise this is :meth:`run`: it drives the run until it
        completes or must wait, and the same ``request_id`` returns the same run.

        A host that keeps its own record (its message ids, a request's pending/complete
        state, voice notes, calls) uses this instead of ``run()``. A timeline the host
        created for the conversation (``conversation_id=`` on ``Timelines.create``) is
        adopted by the conversation.
        """
        owner_id = await self._authorize(conversation_id, creating=True)
        if owner_id is None:
            raise ValueError("Create the conversation with an explicit owner_id first")
        return await self._sdk._answer(conversation_id, position, request_id=request_id,
                                       correlation_id=correlation_id, identity=identity,
                                       owner_id=owner_id, project=project)

    @scoped
    async def enqueue(
        self,
        conversation_id: str,
        user_message: str,
        *,
        request_id: str | None = None,
        when_busy: Literal["raise", "queue"] = "raise",
        history_search: bool | None = None,
        correlation_id: str | None = None,
        identity: ExecutionIdentity | None = None,
        attachments: Sequence[Attachment | FileRef] = (),
        project: str | None = None,
    ) -> RunResult | QueuedRequestReceipt:
        """Durably accept a run without executing it (``status == "queued"``).

        A scheduler uses this to separate *accepting* work from *running* it: the run is
        visible in :meth:`list_runnable` and any worker starts it with :meth:`resume`.
        Repeating the call with the same ``request_id`` returns the same run.
        """
        owner_id = await self._authorize(conversation_id, creating=True)
        if owner_id is None:
            raise ValueError("Create the conversation with an explicit owner_id first")
        return await self._sdk._enqueue(
            conversation_id,
            user_message,
            request_id=request_id, when_busy=when_busy,
            history_search=history_search,
            correlation_id=correlation_id,
            identity=identity,
            owner_id=owner_id,
            attachments=list(attachments),
            project=project,
        )

    @scoped
    async def get_queued_request(self, conversation_id: str, request_id: str) -> JSON:
        await self._authorize(conversation_id)
        return await self._sdk.store.requests.get(conversation_id, request_id)

    @scoped
    async def list_queued_requests(self, conversation_id: str, *, after: str | None = None,
                                   limit: int = 100) -> QueuedRequestPage:
        await self._authorize(conversation_id)
        return await self._sdk.store.requests.page(conversation_id, after=after, limit=limit)

    @scoped
    async def cancel_queued_request(self, conversation_id: str, request_id: str) -> QueueCancellationReceipt:
        await self._authorize(conversation_id)
        receipt, events = await self._sdk.store.requests.cancel(conversation_id, request_id)
        await self._sdk.events_bus.publish(events)
        return receipt

    @scoped
    async def reconfigure_history_search(self, conversation_id: str, enabled: bool) -> JSON:
        """Turn history search on or off for an existing conversation.

        The persisted system prompt is rewritten with the flag, because the prompt and
        the exposed tool list must always agree. Existing indexed chunks are left alone;
        they simply stop being written when the flag is off.
        """
        await self._authorize(conversation_id)
        return await self._sdk._reconfigure_history_search(conversation_id, enabled)

    @scoped
    async def resume(self, conversation_id: str, *,
                     expected_run_id: str | None = None) -> RunResult:
        """Continue the conversation's unfinished run from its exact stored position.

        Nothing already committed is repeated: a committed tool call is not regenerated,
        a tool with an uncertain outcome is not redispatched, a recorded model response
        is not requested again and an applied tool result is not applied twice. A run
        that is still waiting (for a tool result or an authorization) returns its
        waiting status without calling the model.

        ``expected_run_id`` pins the resume to one exact run under the acquired lease.
        A newer active run is never executed in its place; if the requested run already
        finished its recorded result is returned. Orchestrators always use an exact
        target.
        """
        await self._authorize(conversation_id)
        return await self._sdk._resume(conversation_id, expected_run_id=expected_run_id)

    @scoped
    async def resolve_tool(
        self, conversation_id: str, execution_key: str, result: ToolResult | str | JSON
    ) -> int:
        """Supply the known outcome of an uncertain action; never silently retries it."""
        await self._authorize(conversation_id)
        return await self._sdk._resolve_tool(conversation_id, execution_key, result)

    @scoped
    async def suspend(self, conversation_id: str, *, reason: str | None = None,
                      run_id: str | None = None) -> SuspendReceipt:
        """Ask the active run to pause at its next safe boundary, durably.

        The request is persisted first. A run that is not executing (queued, waiting,
        recovering, or abandoned by a dead worker) suspends immediately; a live runner
        finishes its current model response or tool call first and then releases the
        lease. Nothing in flight is discarded. ``resume()`` continues from the stored
        position.
        """
        await self._authorize(conversation_id)
        return await self._sdk._suspend(conversation_id, reason=reason, run_id=run_id)

    @scoped
    async def cancel(self, conversation_id: str, *, reason: str | None = None,
                      run_id: str | None = None) -> CancelReceipt:
        """Cooperatively cancel the active run.

        Cancellation has three durable stages: *requested* (recorded), *acknowledged* (a
        runner saw it and is winding down) and *cancelled* (terminal; the conversation can
        start a new run). With no live runner the call finishes all three. It stops new
        work and asks running executions to stop; it never claims that effects an executor
        already produced were rolled back, and a result delivered afterwards is recorded as
        late and never applied.
        """
        await self._authorize(conversation_id)
        return await self._sdk._cancel(conversation_id, reason=reason, run_id=run_id)

    @scoped
    async def submit_tool_result(
        self,
        conversation_id: str,
        *,
        execution_key: str,
        result: ToolResult | str | JSON,
        executor_ref: str | None = None,
        external_job_id: str | None = None,
        completed_by: str | None = None,
    ) -> ToolResultReceipt:
        """Deliver the final result of a tool the executor accepted as pending.

        Idempotent and safe to call from any process, including while no worker is
        running: the result is stored durably, the run becomes ``queued`` (resumable), and
        a later ``resume()`` applies it to the transcript exactly once. An identical
        resubmission is a no-op; a different one is rejected (``ToolResultConflict``) and
        audited. A result for a cancelled run or an expired wait is kept for audit and
        never applied (``late_ignored``). ``resolve_tool()`` stays the way to supply the
        outcome of an *uncertain* execution; it is a different contract.

        The caller is authorized by presenting the ``executor_ref`` the executor returned
        when it accepted the work (checked in constant time), and optionally by
        the ``authorize_completion`` hook. Authenticate the caller in your own transport
        as well: this is not a replacement for that.
        """
        await self._authorize(conversation_id)
        return await self._sdk._submit_tool_result(
            conversation_id,
            execution_key=execution_key,
            result=result,
            executor_ref=executor_ref,
            external_job_id=external_job_id,
            completed_by=completed_by,
        )

    @scoped
    async def resolve_authorization(
        self,
        conversation_id: str,
        authorization_request_id: str,
        decision: Literal["allow", "deny"],
        *,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> AuthorizationReceipt:
        """Settle a deferred ``ToolHook.before`` decision, exactly once.

        The SDK only manages the waiting lifecycle; the policy and the decision are the
        application's. ``allow`` lets the next ``resume()`` dispatch the call; ``deny``
        gives the model a structured denial and no dispatch ever happens. Repeating the
        same decision is a no-op; the opposite decision is rejected and audited.
        """
        await self._authorize(conversation_id)
        return await self._sdk._resolve_authorization(
            conversation_id,
            authorization_request_id,
            decision,
            decided_by=decided_by,
            reason=reason,
        )

    @scoped
    async def submit_signal(self, conversation_id: str, signal: ExternalSignal) -> SignalReceipt:
        """Persist an external event for the conversation. Never starts or interrupts a run.

        Duplicates (same ``event_id`` and content) are recognised; a reused ``event_id``
        with different content raises :class:`SignalConflict` after being audited. The
        signal is shown to the model before the run's next model request, or at the start
        of the next run; see ``docs/events.md`` for the rule per conversation state.
        """
        await self._authorize(conversation_id)
        return await self._sdk._submit_signal(conversation_id, signal)

    @scoped
    async def pending_signals(self, conversation_id: str, *, limit: int = 100) -> list[JSON]:
        """Signals persisted for this conversation that the agent has not seen yet."""
        await self._authorize(conversation_id)
        return await self._sdk._pending_signals(conversation_id, limit=limit)

    @scoped
    async def pending_work(self, conversation_id: str) -> PendingWork:
        """What an external scheduler needs to know: runnable? waiting on what? signals?"""
        await self._authorize(conversation_id)
        return await self._sdk._pending_work(conversation_id)

    @scoped
    async def list_pending_tools(
        self, conversation_id: str | None = None, *, limit: int = 100,
        external_job_id: str | None = None, metadata_equals: dict[str, str] | None = None
    ) -> list[PendingToolRecord]:
        """Executions an external executor accepted and has not completed."""
        if conversation_id is not None:
            await self._authorize(conversation_id)
        return await self._sdk._list_pending_tools(
            conversation_id, limit=limit, owner_id=self._owner_id,
            external_job_id=external_job_id, metadata_equals=metadata_equals
        )

    @scoped
    async def page_pending_tools(self, conversation_id: str | None = None, *,
                                  external_job_id: str | None = None,
                                  metadata_equals: dict[str, str] | None = None,
                                  after: str | None = None, limit: int = 100) -> PendingToolPage:
        from . import cursors, isolation
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        self._sdk._require_started()
        if conversation_id is not None:
            await self._authorize(conversation_id)
        scope = isolation.digest(["pending", self._owner_id, self._sdk.partition,
                                  conversation_id, external_job_id, metadata_equals])
        key = cursors.decode(after, scope) if after else None
        if key is not None and (len(key) != 2 or not isinstance(key[0], (int, float))
                                or not isinstance(key[1], str)):
            raise ValueError("Invalid pending-tool cursor")
        records = await self._sdk.store.control.list_continuations(owner_id=self._owner_id,
            conversation_id=conversation_id, external_job_id=external_job_id,
            metadata_equals=metadata_equals, after=tuple(key) if key else None, limit=limit)
        return PendingToolPage(records, cursors.encode(scope, [records[-1].dispatched_at,
            records[-1].execution_key]) if records else after)

    @scoped
    async def list_pending_authorizations(
        self, conversation_id: str | None = None, *, limit: int = 100
    ) -> list[PendingAuthorization]:
        """Tool calls deliberately blocked until a decision is supplied."""
        if conversation_id is not None:
            await self._authorize(conversation_id)
        return await self._sdk._list_pending_authorizations(
            conversation_id, limit=limit, owner_id=self._owner_id
        )

    @scoped
    async def get_run_result(self, conversation_id: str, run_id: str) -> RunResult:
        """The stored result of any run of this conversation (completed answer included)."""
        await self._authorize(conversation_id)
        return await self._sdk._get_run_result(conversation_id, run_id)

    @scoped
    async def read_events(
        self, conversation_id: str, after: int = 0, *, limit: int = 200
    ) -> EventPage:
        """One page of the durable event log; resume from ``next_cursor`` after a restart.

        Events are ordered per conversation, immutable, and safe to re-read. Delivery to an
        external system is at-least-once: deduplicate on ``event.uid``.
        """
        await self._authorize(conversation_id)
        return await self._sdk._read_events(conversation_id, after, limit=limit)

    @scoped
    async def event_publication_status(
        self, conversation_id: str
    ) -> EventPublicationStatus:
        """Read-only durable publication status for this conversation.

        Publishes nothing and executes no work. A host that needs a complete terminal
        trace should first quiesce its producers, then call :meth:`flush_events`, and
        finally read the committed event log through ``event_cursor``.
        """
        await self._authorize(conversation_id)
        return await self._sdk._event_publication_status(conversation_id)

    @scoped
    async def flush_events(
        self, conversation_id: str, *, timeout_seconds: float = 5.0,
        max_batches: int = 10,
    ) -> EventPublicationStatus:
        """Publish durable event intents for one conversation within a hard bound.

        This is ordinary eventual publication made explicitly observable. It resumes no
        run, executes no tool or model, and waits for no active job; it only moves rows
        already committed to the outbox into the committed event log. The result is a
        point-in-time observation: a producer may append afterwards. Listener callbacks
        and downstream export are separate from durable publication and are not implied
        by ``drained``.

        The bound covers authorization, publication and the final consistent observation.
        If it expires before the final observation completes, the result has
        ``confirmed=False`` and must not be read as a current backlog.
        """
        import math

        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be a finite positive number")
        if (isinstance(max_batches, bool) or not isinstance(max_batches, int)
                or not 1 <= max_batches <= 100):
            raise ValueError("max_batches must be an integer between 1 and 100")
        self._sdk._require_started()
        deadline = asyncio.get_running_loop().time() + float(timeout_seconds)
        try:
            async with asyncio.timeout_at(deadline):
                # Owner/partition/completion authorization shares the same deadline:
                # the public operation, not just one loop inside it, is bounded.
                await self._authorize(conversation_id)
        except TimeoutError:
            return self._sdk._unconfirmed_publication(conversation_id, [])
        return await self._sdk._flush_events(
            conversation_id, deadline=deadline, max_batches=max_batches)

    @scoped
    async def status(self, conversation_id: str) -> JSON:
        await self._authorize(conversation_id)
        return await self._sdk._status(conversation_id)

    @scoped
    async def jobs(
        self,
        conversation_id: str,
        *,
        view: str = "active",
        cursor: str | None = None,
        limit: int = 50,
    ) -> JSON:
        """Operational job list. A job ID alone is never an access capability."""
        await self._authorize(conversation_id)
        return await self._sdk._jobs(conversation_id, view=view, cursor=cursor, limit=limit)

    @scoped
    async def get_job(
        self,
        conversation_id: str,
        job_id: str,
        *,
        preview_chars: int | None = None,
        cursor: str | None = None,
        max_chars: int | None = None,
    ) -> JSON | None:
        """Operational job view, with bounded pages of the authoritative result.

        A host must be able to read the complete result without private store access:
        returning only a prefix made a large payload unreachable through the public API.
        """
        await self._authorize(conversation_id)
        return await self._sdk._get_job(
            conversation_id, job_id, preview_chars=preview_chars, cursor=cursor, max_chars=max_chars
        )

    @scoped
    async def wait_for_job(
        self, conversation_id: str, job_id: str, timeout_seconds: float | None = None
    ) -> JSON | None:
        await self._authorize(conversation_id)
        return await self._sdk._wait_for_job(conversation_id, job_id, timeout_seconds)

    @scoped
    async def cancel_job(
        self, conversation_id: str, job_id: str, reason: str | None = None
    ) -> JSON | None:
        await self._authorize(conversation_id)
        return await self._sdk._cancel_job(conversation_id, job_id, reason)

    @scoped
    async def cleanup_jobs(
        self,
        conversation_id: str,
        job_ids: list[str] | None = None,
        *,
        older_than_seconds: float | None = None,
    ) -> JSON:
        await self._authorize(conversation_id)
        return await self._sdk._cleanup_jobs(
            conversation_id, job_ids, older_than_seconds=older_than_seconds
        )

    @scoped
    async def acknowledge_job_result(self, conversation_id: str, job_id: str) -> JSON | None:
        """Explicit host-consumer acknowledgement; preserve permanent history first."""
        await self._authorize(conversation_id)
        return await self._sdk._acknowledge_job_result(conversation_id, job_id)

    @scoped
    async def resolve_async_job(
        self, conversation_id: str, job_id: str, result: ToolResult | str | JSON
    ) -> JSON | None:
        """Resolve an uncertain outcome from authoritative backend knowledge."""
        await self._authorize(conversation_id)
        return await self._sdk._resolve_async_job(conversation_id, job_id, result)

    @scoped
    async def events(
        self, conversation_id: str, after: int = 0, *, follow: bool = True
    ) -> AsyncIterator[Event]:
        async def authorize() -> None:
            # Once per fetched batch, not once per event: a busy conversation costs one
            # ownership read per page while a deleted conversation still stops the
            # stream at the next page.
            await self._authorize(conversation_id)

        async for event in self._sdk._events(
            conversation_id, after, follow=follow, authorize=authorize
        ):
            yield event


class OwnerScope(_Scope):
    """Operations authorized against an immutable authenticated owner."""

    def __init__(self, sdk: AgentSDK, owner_id: str) -> None:
        super().__init__(sdk, validate_owner_id(owner_id))

    @scoped
    async def create_conversation(
        self,
        conversation_id: str,
        *,
        identity: ExecutionIdentity | None = None,
        history_search: bool | None = None,
    ) -> JSON:
        """Create a conversation (idempotent) and persist its trusted execution identity.

        Optional: ``run()`` creates the conversation implicitly. Use this when the
        orchestrator creates conversations before any prompt exists, or to attach an
        identity (agent, project, sandbox) that every later worker will inherit.
        """
        owner_id = await self._authorize(conversation_id, creating=True)
        assert owner_id is not None
        return await self._sdk._create_conversation(
            conversation_id, identity=identity, history_search=history_search, owner_id=owner_id)

    async def list_notes(
        self,
        *,
        project_id: str | None = None,
        conversation_id: str | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[JSON]:
        """The active notes of one project, or of one conversation without a project."""
        if (project_id is None) == (conversation_id is None):
            raise ValueError("Pass exactly one of project_id and conversation_id")
        assert self._owner_id is not None
        if conversation_id is not None:
            await self._authorize(conversation_id)
        self._sdk._require_started()
        scope = (f"project:{project_id}" if project_id is not None
                 else f"conversation:{conversation_id}")
        return await self._sdk.notebook.list_notes(
            self._owner_id, scope, category=category, limit=limit)

    async def read_note(self, note_id: str) -> JSON:
        """One note with its versions and citations. Raises ``UnknownNote``."""
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk.notebook.read_note(self._owner_id, note_id)

    async def delete_note(self, note_id: str) -> JSON:
        """Delete a note, protected categories included. Every version is kept."""
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk.notebook.delete_note(self._owner_id, note_id)

    async def list_tool_suggestions(
        self,
        *,
        kind: Literal["tool", "skill"] | None = None,
        agent_id: str | None = None,
        project_id: str | None = None,
        conversation_id: str | None = None,
        run_id: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[JSON]:
        """The tools and skills this owner's agents asked for, newest first.

        Covers every agent profile (partition) of the owner. ``after`` is the ID of the last
        row of the previous page. Rows leave out the schema, implementation and code:
        :meth:`read_tool_suggestion` returns them. The text is untrusted model output.
        """
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk.suggestions.page(self._owner_id, filters={
            "kind": kind, "agent_id": agent_id, "project_id": project_id,
            "conversation_id": conversation_id, "run_id": run_id}, after=after, limit=limit)

    async def read_tool_suggestion(self, suggestion_id: str) -> JSON:
        """One whole suggestion. Raises ``UnknownSuggestion``."""
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk.suggestions.read(self._owner_id, suggestion_id)

    async def upload_file(
        self,
        content: bytes | str,
        *,
        filename: str | None,
        media_type: str,
        purpose: str = "user_data",
    ) -> JSON:
        """Upload bytes or a local path. Returns the file object."""
        self._sdk._require_started()
        assert self._owner_id is not None
        if isinstance(content, (bytes, bytearray)):
            return await self._sdk._upload_file(
                self._owner_id, bytes(content), None, filename=filename,
                media_type=media_type, purpose=purpose)
        return await self._sdk._upload_file(
            self._owner_id, None, str(content), filename=filename,
            media_type=media_type, purpose=purpose)

    async def get_file(self, file_id: str) -> JSON:
        """One of this owner's files, or ``ValueError`` for unknown/foreign IDs."""
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk._get_file(self._owner_id, file_id)

    async def list_files(self, *, limit: int = 20, after: str | None = None,
                         order: str = "desc") -> list[JSON]:
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk._list_files(self._owner_id, limit=limit, after=after, order=order)

    async def read_file(self, file_id: str) -> bytes:
        """The uploaded bytes. Streamed by the HTTP layer; bounded here by the file size."""
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk._read_file(self._owner_id, file_id)

    async def list_conversations(self, limit: int = 100, after: str | None = None) -> list[JSON]:
        self._sdk._require_started()
        assert self._owner_id is not None
        return await self._sdk.store.list_conversations(self._owner_id, limit, after)


class SystemScope(_Scope):
    """Unchecked conversation access for trusted infrastructure."""

    def __init__(self, sdk: AgentSDK) -> None:
        super().__init__(sdk, None)

    @scoped
    async def create_conversation(
        self,
        conversation_id: str,
        *,
        owner_id: str,
        identity: ExecutionIdentity | None = None,
        history_search: bool | None = None,
    ) -> JSON:
        validate_owner_id(owner_id)
        await self._authorize(conversation_id, creating=True)
        return await self._sdk._create_conversation(
            conversation_id, owner_id=owner_id, identity=identity, history_search=history_search
        )

    @scoped
    async def fork_conversation(self, source_id: str, new_id: str, *,
                                through_message_id: int | None = None,
                                identity: ExecutionIdentity | None = None) -> JSON:
        """Create a branch. It always belongs to the parent's owner."""
        await self._authorize(source_id)
        return await self._sdk.conversations.fork(source_id, new_id, through_message_id, identity=identity)

    async def reconfigure_partition(self, conversation_id: str, *, expected_partition: str | None,
                                     expected_fingerprint: str) -> JSON:
        """Move idle work to this instance's target partition/profile atomically."""
        self._sdk._require_started()
        from .profiles import reconfigure
        return await reconfigure(self._sdk, conversation_id, expected_partition=expected_partition,
                                 expected_fingerprint=expected_fingerprint)

    async def reconfigure_partitions(self, *, expected_partition: str | None,
                                     expected_fingerprint: str, limit: int = 100) -> JSON:
        """Move up to ``limit`` idle conversations of a profile to this instance's profile.

        Returns ``{"moved": [ids], "busy": [ids], "remaining": n}``. A busy conversation
        (an unfinished run, job, queued request or staged response) is left as it is; call
        again later. ``remaining`` counts the conversations still on the source profile.
        """
        self._sdk._require_started()
        if not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        from sqlalchemy import func, select

        from . import schema as s
        from .errors import ConfigurationError, PendingRun
        from .profiles import reconfigure

        def matches(query):
            partition = s.conversations.c.partition
            return query.where(
                partition.is_(None) if expected_partition is None else partition == expected_partition,
                s.conversations.c.profile_fingerprint == expected_fingerprint)

        def candidates(conn):
            # Conversations without a live run first, so busy ones cannot starve the rest.
            return list(conn.scalars(matches(select(s.conversations.c.id)).order_by(
                s.conversations.c.active_run_id.is_not(None), s.conversations.c.created_at,
                s.conversations.c.id).limit(limit)))
        moved: list[str] = []
        busy: list[str] = []
        for conversation_id in await self._sdk.store.call(candidates, write=False):
            try:
                await reconfigure(self._sdk, conversation_id, expected_partition=expected_partition,
                                  expected_fingerprint=expected_fingerprint)
            except (PendingRun, ConfigurationError, UnknownConversation):
                # Not idle, or its source profile changed under us: leave it for later.
                busy.append(conversation_id)
            else:
                moved.append(conversation_id)
        remaining = await self._sdk.store.call(lambda conn: int(conn.scalar(matches(
            select(func.count()).select_from(s.conversations))) or 0), write=False)
        return {"moved": moved, "busy": busy, "remaining": remaining}

    async def adopt_conversation(self, conversation_id: str, *, expected_partition: str | None = None) -> JSON:
        """Attest, after a schema upgrade, that this instance carries the conversation's
        original registration. Until then the conversation is never scheduled."""
        self._sdk._require_started()
        from .profiles import reconfigure
        return await reconfigure(self._sdk, conversation_id, expected_partition=expected_partition,
                                 expected_fingerprint=None, adopt=True)

    async def read_all_events(self, *, after: str | None = None,
                              kinds: Sequence[str] | None = None, limit: int = 500,
                              partition=None) -> GlobalEventPage:
        """Instance partition by default; ALL_PARTITIONS is trusted operator access."""
        self._sdk._require_started()
        if partition is not None and partition is not ALL_PARTITIONS:
            raise ValueError("Only ALL_PARTITIONS can widen an operator feed read")
        return await self._sdk.store.feed.read(after=after, kinds=kinds, limit=limit,
                                               all_partitions=partition is ALL_PARTITIONS)

    async def list_runs(self, *, state: str | None = None, reason: str | None = None,
                        older_than_seconds: float | None = None, owner_id: str | None = None,
                        limit: int = 100, partition=None) -> list[JSON]:
        self._sdk._require_started()
        if partition is not None and partition is not ALL_PARTITIONS:
            raise ValueError("Only ALL_PARTITIONS can widen an operator listing")
        return await self._sdk.store.operations.runs(state=state, reason=reason,
            older_than_seconds=older_than_seconds, owner_id=owner_id, limit=limit,
            all_partitions=partition is ALL_PARTITIONS)

    @scoped
    async def archive(self, conversation_id: str | None = None, *, dry_run: bool = False) -> list[JSON]:
        self._sdk._require_started()
        if conversation_id is not None:
            await self._authorize(conversation_id)
        return await self._sdk.archive.sweep(conversation_id, dry_run=dry_run)

    async def list_runnable(self, limit: int = 50) -> list[RunnableConversation]:
        """Conversations a worker can pick up right now, oldest first.

        Includes queued runs, runs whose worker died, and idle conversations holding
        undelivered signals. Excludes anything intentionally parked: suspended runs, runs
        waiting for a tool result or an authorization, and runs needing recovery.
        """
        return await self._sdk._list_runnable(limit)

    async def list_recovery_work(self, *, agent_id: str | None = None,
                                 limit: int = 50,
                                 after: str | None = None):
        """Advisory, deterministic page of work discoverable by a host scheduler.

        Read-only and routed through the existing partition and owner rules. The host
        must still present current persisted identity when executing an item; listing
        data never authorizes execution.
        """
        self._sdk._require_started()
        if agent_id is not None and (not isinstance(agent_id, str) or not agent_id
                                     or len(agent_id) > 256):
            raise ValueError("agent_id must be 1..256 characters")
        if not 1 <= int(limit) <= 500:
            raise ValueError("limit must be between 1 and 500")
        return await self._sdk._list_recovery_work(
            agent_id=agent_id, limit=int(limit), after=after)

    async def execute_recovery_work(self, item):
        """Re-read and claim one exact listed item, then handle it."""
        return await self._sdk._execute_recovery_work(item)

    async def retry_usage_limited(self) -> list[str]:
        """After the plan's limit was reset by hand: lift the hold and resume every run
        waiting for it now. Returns their conversation IDs."""
        return await self._sdk._retry_usage_limited()

    async def resume_unfinished(self, limit: int = 500) -> list[JSON]:
        """Call after a restart: resumes queued, interrupted, abandoned and
        limit-waiting runs in the background, and reports the ones that need a person
        (``needs_recovery``, ``failed``). One entry per conversation."""
        return await self._sdk._resume_unfinished(limit)

    async def reconcile_pending_tools(self) -> int:
        """Mark waits whose deadline passed as uncertain (never as failed or retried).

        Runs automatically with the SDK's maintenance cycle; call it directly from a
        worker that does not keep an SDK open for long.
        """
        return await self._sdk._reconcile_pending_tools()

    async def prune_orchestration_records(
        self, *, older_than_seconds: float, dry_run: bool = False
    ) -> JSON:
        """Remove closed bookkeeping older than the cutoff (see ``ControlRepository.prune``)."""
        return await self._sdk._prune_orchestration_records(
            older_than_seconds=older_than_seconds, dry_run=dry_run
        )
