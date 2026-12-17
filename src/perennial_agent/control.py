"""Durable run control, external tool continuations and deferred authorizations.

Every method here is one short transaction that changes state **and** appends the events
describing the change, so a consumer reading the event log can never observe a state the
log does not explain (and the reverse). There are two kinds of caller:

* the **runner** (lease holder) — fenced by the conversation lease like every other
  transcript write;
* an **external actor** (a tool executor delivering a result, an operator resolving an
  authorization, a scheduler requesting suspension) — which holds no lease. These writes
  are compare-and-set on the row they change and lock it first, so two of them cannot
  both win, and none can change a run that a live runner is mid-way through except by
  recording intent the runner applies at its next safe boundary.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import Connection

from . import isolation
from . import schema as s
from .errors import ProtocolError
from .lifecycle import check_transition
from .types import JSON, Event, Lease, PendingToolRecord, ToolPending

if TYPE_CHECKING:
    from .store import Store

# Terminal run states release the conversation's active-run slot.
RUN_TERMINAL = frozenset({"completed", "cancelled"})
# States in which the run holds no runner and is waiting on something external.
RESTING_STATES = frozenset({"queued", "waiting_tool", "waiting_authorization", "suspended",
                            "paused", "needs_recovery", "failed", "interrupted"})


def authorization_request_id(execution_key: str) -> str:
    """Deterministic, so a re-ask after a crash names the same request."""
    return "authz_" + hashlib.sha256(f"{execution_key}:authorization".encode()).hexdigest()[:32]


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def continuation_record(row: JSON) -> PendingToolRecord:
    return PendingToolRecord(
        execution_key=row["execution_key"], external_job_id=row["external_job_id"],
        conversation_id=row["conversation_id"], run_id=row["run_id"],
        tool_call_id=row["tool_call_id"], tool_name=row["tool_name"],
        dispatched_at=float(row["dispatched_at"]),
        deadline_at=float(row["deadline_at"]) if row["deadline_at"] is not None else None,
        executor_ref=row["executor_ref"], metadata=dict(row["metadata"] or {}),
        state=row["state"], blocking=bool(row["blocking"]))


class ControlRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    # ------------------------------------------------------------------ #
    # helpers (run inside a caller's transaction)
    # ------------------------------------------------------------------ #
    def _ev(self, conn: Connection, conversation_id: str, run_id: str | None, kind: str,
            data: JSON, causation_id: str | None = None) -> Event:
        return self.store._event(conn, conversation_id, kind, data, run_id,
                                 causation_id=causation_id)

    def _set_run(self, conn: Connection, run: JSON, status: str, *, reason: str | None = None,
                 now: float) -> None:
        check_transition(run["status"], status)
        conn.execute(update(s.runs).where(s.runs.c.id == run["id"]).values(
            status=status, reason=reason, updated_at=now))
        conn.execute(update(s.conversations).where(
            s.conversations.c.id == run["conversation_id"]).values(status=status))

    def _rest(self, conn: Connection, run: JSON, wanted: str, *, reason: str | None,
              now: float, keys: list[str]) -> tuple[str, list[Event]]:
        """Park a run in ``wanted``, or in ``suspended`` when suspension was requested.

        A suspension request that arrived while the run was still working is honoured at
        the first resting point, so ``suspend()`` always converges.
        """
        status = "suspended" if run["suspend_requested_at"] is not None else wanted
        self._set_run(conn, run, status, reason=reason, now=now)
        events = [self._ev(conn, run["conversation_id"], run["id"], f"agent.run.{status}",
                           {"reason": reason, "waiting_on": keys,
                            "interrupted_wait": wanted if status != wanted else None})]
        return status, events

    # ------------------------------------------------------------------ #
    # suspension and cancellation intent
    # ------------------------------------------------------------------ #
    async def request_control(self, run_id: str, kind: str, reason: str | None) -> JSON:
        """Record a suspend/cancel request. Idempotent; the first reason wins."""
        if kind not in {"suspend", "cancel"}:
            raise ValueError(kind)

        def operation(conn: Connection) -> JSON:
            cid = conn.scalar(select(s.runs.c.conversation_id).where(s.runs.c.id == run_id))
            if cid is not None:
                isolation.require(self.store, conn, cid)
            run = conn.execute(select(s.runs).where(
                s.runs.c.id == run_id).with_for_update()).mappings().first()
            if run is None:
                raise KeyError("Unknown run")
            run_row = dict(run)
            if run_row["status"] in RUN_TERMINAL or run_row[f"{kind}_requested_at"] is not None:
                return {"changed": False, "run": run_row, "events": []}
            now = self.store._now(conn)
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(**{
                f"{kind}_requested_at": now, f"{kind}_reason": (reason or "requested")[:200],
                "updated_at": now}))
            event = self._ev(conn, run_row["conversation_id"], run_id,
                             f"agent.run.{kind}_requested",
                             {"reason": reason, "from_state": run_row["status"]})
            return {"changed": True, "events": [event],
                    "run": {**run_row, f"{kind}_requested_at": now}}
        return await self.store.call(operation)

    async def run_control(self, run_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            row = conn.execute(select(
                s.runs.c.status, s.runs.c.suspend_requested_at, s.runs.c.suspend_reason,
                s.runs.c.cancel_requested_at, s.runs.c.cancel_reason,
                s.runs.c.cancel_acknowledged_at,
            ).where(s.runs.c.id == run_id)).mappings().first()
            if row is None:
                raise KeyError("Unknown run")
            return dict(row)
        return await self.store.call(operation, write=False)

    async def acknowledge_cancel(self, lease: Lease, run_id: str) -> list[Event]:
        """The runner observed the request at a safe boundary."""
        def operation(conn: Connection) -> list[Event]:
            self.store._assert_lease(conn, lease)
            run = conn.execute(select(s.runs).where(
                s.runs.c.id == run_id).with_for_update()).mappings().one()
            self.store._assert_scope(conn, lease, run["conversation_id"])
            if run["cancel_acknowledged_at"] is not None:
                return []
            now = self.store._now(conn)
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(
                cancel_acknowledged_at=now, updated_at=now))
            return [self._ev(conn, run["conversation_id"], run_id,
                             "agent.run.cancel_acknowledged", {"reason": run["cancel_reason"]})]
        return await self.store.call(operation)

    # ------------------------------------------------------------------ #
    # external tool continuations
    # ------------------------------------------------------------------ #
    async def park_pending(self, job_id: str, owner: str, generation: int,
                           pending: ToolPending, *,
                           expected_launch: int | None = None) -> JSON | None:
        """Persist the executor's job reference, then park the job without an owner.

        One transaction: the continuation row, the job's ``pending`` state, the tool
        journal's ``waiting`` state and the ``tool.awaiting_completion`` event. The run
        only waits *after* this commits, so a waiting run always has its reference.
        Returns ``None`` when the caller no longer owns the job.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self.store._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            existing = conn.execute(select(s.tool_continuations).where(
                s.tool_continuations.c.execution_key == job["execution_key"],
            ).with_for_update()).mappings().first()
            # An executor declared idempotent may be re-dispatched after its wait expired;
            # the old, closed wait is replaced. Any other existing row is the answer.
            reopened = (existing is not None and existing["state"] == "expired"
                        and job["state"] == "running")
            if existing is not None and not reopened:
                return {"job": dict(job), "record": continuation_record(dict(existing)), "events": []}
            if (job["state"] != "running" or job["owner"] != owner
                    or float(job["lease_until"] or 0) <= now
                    or int(job["claim_generation"] or 0) != generation
                    or (expected_launch is not None
                        and int(job["launch_number"] or 0) != expected_launch)):
                return None
            tool = conn.execute(select(s.tool_executions).where(
                s.tool_executions.c.key == job["execution_key"])).mappings().one()
            blocking = tool["status"] != "completed"
            deadline = now + float(pending.deadline_seconds) if pending.deadline_seconds else None
            row: JSON = dict(
                execution_key=job["execution_key"], conversation_id=job["conversation_id"],
                run_id=job["run_id"], tool_call_id=tool["call_id"], tool_name=tool["name"],
                external_job_id=pending.external_job_id, executor_ref=pending.executor_ref,
                metadata=dict(pending.metadata), dispatched_at=now, deadline_at=deadline,
                state="waiting", blocking=blocking, result_is_error=False,
                duplicate_count=0, updated_at=now)
            if reopened:
                conn.execute(update(s.tool_continuations).where(
                    s.tool_continuations.c.execution_key == job["execution_key"],
                ).values(**{k: v for k, v in row.items() if k != "execution_key"},
                         result=None, result_digest=None, result_usage=None, completed_by=None,
                         submitted_at=None, applied_at=None, late_at=None))
            else:
                conn.execute(s.tool_continuations.insert().values(**row))
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                state="pending", owner=None, lease_until=0,
                remote_operation_id=job["remote_operation_id"] or pending.external_job_id,
                state_revision=s.async_jobs.c.state_revision + 1))
            if blocking:
                conn.execute(update(s.tool_executions).where(
                    s.tool_executions.c.key == job["execution_key"],
                    s.tool_executions.c.status != "completed").values(status="waiting"))
            event = self._ev(conn, job["conversation_id"], job["run_id"],
                             "tool.awaiting_completion", {
                                 "execution_key": job["execution_key"],
                                 "tool_call_id": tool["call_id"], "name": tool["name"],
                                 "external_job_id": pending.external_job_id,
                                 # `executor_ref` is deliberately absent: it authorizes
                                 # completion, and events are readable by many consumers.
                                 "deadline_at": deadline, "blocking": blocking,
                                 "metadata": dict(pending.metadata)})
            parked = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
            return {"job": parked, "record": continuation_record(row), "events": [event]}
        return await self.store.call(operation)

    async def get_continuation(self, execution_key: str, *, conversation_id: str | None = None) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.tool_continuations).where(
                s.tool_continuations.c.execution_key == execution_key,
                *([s.tool_continuations.c.conversation_id == conversation_id]
                  if conversation_id is not None else []))).mappings().first()
            return dict(row) if row else None
        return await self.store.call(operation, write=False)

    async def list_continuations(self, *, owner_id: str | None = None, conversation_id: str | None = None,
                                 run_id: str | None = None,
                                 states: tuple[str, ...] = ("waiting",),
                                 limit: int = 100, external_job_id: str | None = None,
                                 metadata_equals: dict[str, str] | None = None,
                                 after: tuple[float, str] | None = None) -> list[PendingToolRecord]:
        if metadata_equals is not None and (not isinstance(metadata_equals, dict) or len(metadata_equals) > 16
                or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 128 or len(v) > 1024
                       for k, v in metadata_equals.items())):
            raise ValueError("metadata_equals must contain at most 16 bounded string pairs")
        def operation(conn: Connection) -> list[PendingToolRecord]:
            query = select(s.tool_continuations).where(
                s.tool_continuations.c.state.in_(states),
                isolation.clause(self.store, column=s.tool_continuations.c.conversation_id))
            if owner_id is not None:
                query = query.where(s.tool_continuations.c.conversation_id.in_(
                    select(s.conversations.c.id).where(s.conversations.c.owner_id == owner_id)))
            if conversation_id:
                query = query.where(s.tool_continuations.c.conversation_id == conversation_id)
            if run_id:
                query = query.where(s.tool_continuations.c.run_id == run_id)
            if external_job_id is not None:
                query = query.where(s.tool_continuations.c.external_job_id == external_job_id)
            if after is not None:
                from sqlalchemy import literal, tuple_
                query = query.where(tuple_(s.tool_continuations.c.dispatched_at,
                    s.tool_continuations.c.execution_key) > tuple_(literal(after[0]), literal(after[1])))
            for key, value in (metadata_equals or {}).items():
                if self.store.sqlite:
                    entries = func.json_each(s.tool_continuations.c.metadata).table_valued("key", "value", "type")
                    query = query.where(select(entries.c.key).where(entries.c.key == key,
                        entries.c.value == value, entries.c.type == "text").exists())
                else:
                    from sqlalchemy import cast
                    from sqlalchemy.dialects.postgresql import JSONB
                    item = cast(s.tool_continuations.c.metadata, JSONB)[key]
                    query = query.where(func.jsonb_typeof(item) == "string", item.astext == value)
            rows = conn.execute(query.order_by(s.tool_continuations.c.dispatched_at,
                                               s.tool_continuations.c.execution_key)
                                .limit(limit)).mappings()
            return [continuation_record(dict(row)) for row in rows]
        return await self.store.call(operation, write=False)

    async def enter_waiting_tool(self, lease: Lease, run_id: str, execution_key: str) -> JSON:
        """Release the run into ``waiting_tool`` — unless the answer already arrived.

        The continuation row is locked first, exactly as ``submit_result`` does, so the
        two serialize: either the result is already stored (the runner just keeps going)
        or the run is parked and the later submission is what wakes it.
        """
        def operation(conn: Connection) -> JSON:
            self.store._assert_lease(conn, lease)
            cont = conn.execute(select(s.tool_continuations).where(
                s.tool_continuations.c.execution_key == execution_key,
            ).with_for_update()).mappings().first()
            if cont is None:
                raise ProtocolError("A waiting tool has no continuation record")
            run = dict(conn.execute(select(s.runs).where(
                s.runs.c.id == run_id).with_for_update()).mappings().one())
            self.store._assert_scope(conn, lease, run["conversation_id"])
            if run["cancel_requested_at"] is not None:
                return {"outcome": "cancel_requested", "events": []}
            if cont["state"] in {"submitted", "applied"}:
                return {"outcome": "ready", "events": []}
            if cont["state"] in {"cancelled", "expired"}:
                return {"outcome": cont["state"], "events": []}
            status, events = self._rest(
                conn, run, "waiting_tool", reason="awaiting_tool_result",
                now=self.store._now(conn), keys=[execution_key])
            return {"outcome": status, "events": events, "waiting_on": [execution_key]}
        return await self.store.call(operation)

    async def submit_result(self, conversation_id: str, execution_key: str, *, content: str,
                            is_error: bool, usage: JSON, completed_by: str | None,
                            executor_ref: str | None,
                            external_job_id: str | None, original_digest: str | None = None) -> JSON:
        """Record the final result of a pending tool, at most once.

        Returns an ``outcome``: ``accepted``, ``duplicate``, ``late``, or one of the
        rejections ``unknown`` / ``conflict`` / ``rejected``. A rejection that needs an
        audit trail commits its event before the caller raises, so the rollback of the
        exception can never erase the evidence.
        """
        # Continuation idempotency compares the submitted text, including any tail
        # dropped by storage limits. The job digest still describes its stored copy.
        digest = original_digest if original_digest is not None else _digest(content)

        def operation(conn: Connection) -> JSON:
            isolation.require(self.store, conn, conversation_id)
            cont = conn.execute(select(s.tool_continuations).where(
                s.tool_continuations.c.execution_key == execution_key,
            ).with_for_update()).mappings().first()
            if cont is None or cont["conversation_id"] != conversation_id:
                return {"outcome": "unknown", "events": []}
            cont_row = dict(cont)
            run = dict(conn.execute(select(s.runs).where(
                s.runs.c.id == cont_row["run_id"]).with_for_update()).mappings().one())
            now = self.store._now(conn)
            run_id = cont_row["run_id"]

            def audit(kind: str, data: JSON) -> Event:
                return self._ev(conn, conversation_id, run_id, kind,
                                {"execution_key": execution_key, **data})

            stored_ref = cont_row["executor_ref"]
            if stored_ref is not None and not hmac.compare_digest(
                    (executor_ref or "").encode(), stored_ref.encode()):
                return {"outcome": "rejected", "reason": "executor_ref_mismatch",
                        "events": [audit("tool.result_rejected", {
                            "reason": "executor_ref_mismatch", "completed_by": completed_by})]}
            if external_job_id is not None and external_job_id != cont_row["external_job_id"]:
                return {"outcome": "rejected", "reason": "job_id_mismatch",
                        "events": [audit("tool.result_rejected", {
                            "reason": "job_id_mismatch", "completed_by": completed_by})]}

            state = cont_row["state"]
            if state in {"submitted", "applied"}:
                if (cont_row["result_digest"] == digest
                        and bool(cont_row["result_is_error"]) == is_error):
                    conn.execute(update(s.tool_continuations).where(
                        s.tool_continuations.c.execution_key == execution_key,
                    ).values(duplicate_count=s.tool_continuations.c.duplicate_count + 1))
                    return {"outcome": "duplicate", "state": state, "run_state": run["status"],
                            "events": []}
                return {"outcome": "conflict", "events": [audit("tool.result_conflict", {
                    "existing_digest": cont_row["result_digest"], "submitted_digest": digest,
                    "existing_is_error": bool(cont_row["result_is_error"]),
                    "submitted_is_error": is_error, "completed_by": completed_by})]}
            if state in {"cancelled", "expired"}:
                if cont_row["late_at"] is not None:
                    conn.execute(update(s.tool_continuations).where(
                        s.tool_continuations.c.execution_key == execution_key,
                    ).values(duplicate_count=s.tool_continuations.c.duplicate_count + 1))
                    return {"outcome": "late", "reason": state, "run_state": run["status"],
                            "events": []}
                # The late answer is kept for reconciliation but never applied: a
                # cancelled or superseded run must not be revived by it.
                conn.execute(update(s.tool_continuations).where(
                    s.tool_continuations.c.execution_key == execution_key,
                ).values(result=content, result_is_error=is_error, result_digest=digest,
                         result_usage=usage or None, completed_by=completed_by,
                         late_at=now, updated_at=now))
                return {"outcome": "late", "reason": state, "run_state": run["status"],
                        "events": [audit("tool.result_late", {
                            "reason": state, "digest": digest, "is_error": is_error,
                            "completed_by": completed_by})]}

            blocking = bool(cont_row["blocking"])
            conn.execute(update(s.tool_continuations).where(
                s.tool_continuations.c.execution_key == execution_key,
            ).values(state="submitted" if blocking else "applied", result=content,
                     result_is_error=is_error, result_digest=digest,
                     result_usage=usage or None, completed_by=completed_by,
                     submitted_at=now, applied_at=None if blocking else now, updated_at=now))
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.execution_key == execution_key,
            ).with_for_update()).mappings().first()
            if job is not None and job["state"] == "pending":
                revision = int(job["result_revision"]) + 1
                job_state = "failed" if is_error else "completed"
                result_bytes = self.store._result_size(conn, content, conversation_id, execution_key)
                conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job["id"], s.async_jobs.c.state == "pending",
                ).values(state=job_state, result=content, result_bytes=result_bytes,
                         result_revision=revision, is_error=is_error, result_digest=_digest(content),
                         side_effects_certain=True, finished_at=now, error_type=None,
                         owner=None, lease_until=0,
                         state_revision=s.async_jobs.c.state_revision + 1))
                self.store._job_outbox(
                    conn, dict(job), "job_failed" if is_error else "job_completed",
                    {"job_id": job["id"], "state": job_state, "is_error": is_error,
                     "result_revision": revision, "result_bytes": result_bytes,
                     "side_effects_certain": True}, revision, now)
                self.store._bump_work(conn, conversation_id, run_id=run_id, now=now)
            events = [audit("tool.result_submitted", {
                "external_job_id": cont_row["external_job_id"], "is_error": is_error,
                "digest": digest, "completed_by": completed_by, "blocking": blocking})]
            run_state = run["status"]
            if blocking and run["status"] == "waiting_tool":
                others = conn.scalar(select(func.count()).select_from(s.tool_continuations).where(
                    s.tool_continuations.c.run_id == run_id,
                    s.tool_continuations.c.state == "waiting",
                    s.tool_continuations.c.blocking.is_(True),
                    s.tool_continuations.c.execution_key != execution_key)) or 0
                if not others:
                    self._set_run(conn, run, "queued", reason="tool_result_submitted", now=now)
                    events.append(self._ev(
                        conn, conversation_id, run_id, "agent.run.queued",
                        {"reason": "tool_result_submitted", "execution_key": execution_key},
                        causation_id=events[0].uid))
                    run_state = "queued"
            return {"outcome": "accepted", "run_state": run_state, "events": events,
                    "job_id": job["id"] if job else None}
        return await self.store.call(operation)

    async def audit_rejection(self, conversation_id: str, execution_key: str, reason: str,
                              completed_by: str | None) -> Event:
        def operation(conn: Connection) -> Event:
            run_id = conn.scalar(select(s.tool_continuations.c.run_id).where(
                s.tool_continuations.c.execution_key == execution_key))
            return self._ev(conn, conversation_id, run_id, "tool.result_rejected", {
                "execution_key": execution_key, "reason": reason, "completed_by": completed_by})
        return await self.store.call(operation)

    async def expire_overdue(self, limit: int = 50) -> list[Event]:
        """Mark pending tools whose deadline passed as *uncertain*, never as failed.

        The executor may well have finished; the SDK only knows it was not told. The job
        becomes ``uncertain``, the run needs recovery, and the existing ``resolve_tool``
        path is the way out. Nothing is redispatched.
        """
        def operation(conn: Connection) -> list[Event]:
            now = self.store._now(conn)
            rows = [dict(r) for r in conn.execute(select(s.tool_continuations).where(
                isolation.clause(self.store, column=s.tool_continuations.c.conversation_id),
                s.tool_continuations.c.state == "waiting",
                s.tool_continuations.c.deadline_at.is_not(None),
                s.tool_continuations.c.deadline_at <= now,
            ).order_by(s.tool_continuations.c.deadline_at).limit(limit)
                ).mappings()]
            events: list[Event] = []
            for cid in sorted({r["conversation_id"] for r in rows}):
                isolation.require(self.store, conn, cid)
            for candidate in rows:
                cont = conn.execute(select(s.tool_continuations).where(
                    s.tool_continuations.c.execution_key == candidate["execution_key"],
                    s.tool_continuations.c.state == "waiting",
                    s.tool_continuations.c.deadline_at <= self.store._now(conn),
                ).with_for_update()).mappings().first()
                if cont is None:
                    continue
                key = cont["execution_key"]
                changed = conn.execute(update(s.tool_continuations).where(
                    s.tool_continuations.c.execution_key == key,
                    s.tool_continuations.c.state == "waiting",
                ).values(state="expired", updated_at=now))
                if not changed.rowcount:
                    continue
                job = conn.execute(select(s.async_jobs).where(
                    s.async_jobs.c.conversation_id == cont["conversation_id"],
                    s.async_jobs.c.execution_key == key).with_for_update()).mappings().first()
                if job is not None and job["state"] == "pending":
                    conn.execute(update(s.async_jobs).where(
                        s.async_jobs.c.id == job["id"]).values(
                            state="uncertain", error_type="ToolDeadlineExceeded",
                            side_effects_certain=False, finished_at=now, owner=None,
                            lease_until=0, state_revision=s.async_jobs.c.state_revision + 1))
                    self.store._job_outbox(
                        conn, dict(job), "job_uncertain",
                        {"job_id": job["id"], "error_type": "ToolDeadlineExceeded"}, 0, now)
                    self.store._bump_work(conn, cont["conversation_id"],
                                          run_id=cont["run_id"], now=now)
                events.append(self._ev(conn, cont["conversation_id"], cont["run_id"],
                                       "tool.requires_recovery", {
                                           "execution_key": key, "reason": "deadline_exceeded",
                                           "external_job_id": cont["external_job_id"],
                                           "deadline_at": cont["deadline_at"]}))
                if not cont["blocking"]:
                    continue
                conn.execute(update(s.tool_executions).where(
                    s.tool_executions.c.key == key, s.tool_executions.c.status != "completed",
                ).values(status="uncertain", error_type="ToolDeadlineExceeded"))
                run = dict(conn.execute(select(s.runs).where(
                    s.runs.c.id == cont["run_id"]).with_for_update()).mappings().one())
                if run["status"] in {"waiting_tool", "suspended", "queued"}:
                    self._set_run(conn, run, "needs_recovery",
                                  reason="ToolDeadlineExceeded", now=now)
                    events.append(self._ev(
                        conn, cont["conversation_id"], cont["run_id"],
                        "agent.run.needs_recovery",
                        {"reason": "ToolDeadlineExceeded", "execution_key": key}))
            return events
        return await self.store.call(operation)

    async def cancel_dependents(self, lease: Lease, run_id: str) -> list[Event]:
        """Close every external wait a cancelled run owns, without claiming rollback.

        Pending jobs become ``uncertain`` (the executor may have done the work), deferred
        authorizations are cancelled, and each is announced. A result that arrives later
        is recorded as late and never applied.
        """
        def operation(conn: Connection) -> list[Event]:
            self.store._assert_lease(conn, lease)
            run = conn.execute(select(s.runs).where(s.runs.c.id == run_id)).mappings().one()
            self.store._assert_scope(conn, lease, run["conversation_id"])
            now = self.store._now(conn)
            events: list[Event] = []
            conversation_id = run["conversation_id"]
            for cont in [dict(r) for r in conn.execute(select(s.tool_continuations).where(
                    s.tool_continuations.c.run_id == run_id,
                    s.tool_continuations.c.state.in_(["waiting", "submitted"]),
            ).with_for_update()).mappings()]:
                conn.execute(update(s.tool_continuations).where(
                    s.tool_continuations.c.execution_key == cont["execution_key"],
                ).values(state="cancelled", updated_at=now))
                job = conn.execute(select(s.async_jobs).where(
                    s.async_jobs.c.conversation_id == conversation_id,
                    s.async_jobs.c.execution_key == cont["execution_key"],
                ).with_for_update()).mappings().first()
                if job is not None and job["state"] == "pending":
                    conn.execute(update(s.async_jobs).where(
                        s.async_jobs.c.id == job["id"]).values(
                            state="uncertain", error_type="CancelledByHost",
                            side_effects_certain=False, finished_at=now, owner=None,
                            lease_until=0, cancel_requested_at=now,
                            cancel_reason=(run["cancel_reason"] or "cancelled")[:200],
                            state_revision=s.async_jobs.c.state_revision + 1))
                    self.store._job_outbox(
                        conn, dict(job), "job_uncertain",
                        {"job_id": job["id"], "error_type": "CancelledByHost"}, 0, now)
                events.append(self._ev(conn, conversation_id, run_id, "tool.cancelled", {
                    "execution_key": cont["execution_key"],
                    "external_job_id": cont["external_job_id"],
                    "outcome": "unknown",
                    "note": "Cancellation does not undo effects the executor may have produced."}))
            conn.execute(update(s.tool_authorizations).where(
                s.tool_authorizations.c.run_id == run_id,
                s.tool_authorizations.c.state == "deferred",
            ).values(state="cancelled", decided_at=now))
            return events
        return await self.store.call(operation)

    # ------------------------------------------------------------------ #
    # authorizations
    # ------------------------------------------------------------------ #
    async def get_authorization(self, execution_key: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.tool_authorizations).where(
                s.tool_authorizations.c.execution_key == execution_key)).mappings().first()
            return dict(row) if row else None
        return await self.store.call(operation, write=False)

    async def list_authorizations(self, *, owner_id: str | None = None, conversation_id: str | None = None,
                                  run_id: str | None = None,
                                  states: tuple[str, ...] = ("deferred",),
                                  limit: int = 100) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            query = select(s.tool_authorizations).where(
                s.tool_authorizations.c.state.in_(states),
                isolation.clause(self.store, column=s.tool_authorizations.c.conversation_id))
            if owner_id is not None:
                query = query.where(s.tool_authorizations.c.conversation_id.in_(
                    select(s.conversations.c.id).where(s.conversations.c.owner_id == owner_id)))
            if conversation_id:
                query = query.where(s.tool_authorizations.c.conversation_id == conversation_id)
            if run_id:
                query = query.where(s.tool_authorizations.c.run_id == run_id)
            return [dict(r) for r in conn.execute(query.order_by(
                s.tool_authorizations.c.requested_at).limit(limit)).mappings()]
        return await self.store.call(operation, write=False)

    async def record_authorization(self, lease: Lease, *, tool: JSON, state: str, source: str,
                                   reason: str | None, metadata: JSON) -> JSON:
        """Persist a policy decision before any side effect is attempted.

        A decision that already exists is returned untouched: asking again after a crash
        must not change the answer, and a decision is never silently re-made.
        ``deferred`` also parks the run in ``waiting_authorization`` in the same
        transaction.
        """
        if state not in {"allowed", "denied", "deferred", "failed"}:
            raise ValueError(state)
        kinds = {"allowed": "tool.authorized", "denied": "tool.denied",
                 "deferred": "tool.deferred", "failed": "tool.authorization_failed"}

        def operation(conn: Connection) -> JSON:
            self.store._assert_scope(conn, lease, tool["conversation_id"])
            existing = conn.execute(select(s.tool_authorizations).where(
                s.tool_authorizations.c.execution_key == tool["key"],
            ).with_for_update()).mappings().first()
            if existing is not None:
                return {"row": dict(existing), "created": False, "events": [],
                        "run_state": None}
            now = self.store._now(conn)
            request_id = authorization_request_id(tool["key"])
            row: JSON = dict(
                execution_key=tool["key"], conversation_id=tool["conversation_id"],
                run_id=tool["run_id"], request_id=request_id, tool_name=tool["name"],
                state=state, source=source, reason=(reason or None) and reason[:500],
                metadata=metadata, requested_at=now,
                decided_at=None if state == "deferred" else now)
            conn.execute(s.tool_authorizations.insert().values(**row))
            events = [self._ev(conn, tool["conversation_id"], tool["run_id"], kinds[state], {
                "execution_key": tool["key"], "authorization_request_id": request_id,
                "name": tool["name"], "reason": row["reason"], "source": source,
                "metadata": metadata})]
            run_state = None
            if state == "deferred":
                run = dict(conn.execute(select(s.runs).where(
                    s.runs.c.id == tool["run_id"]).with_for_update()).mappings().one())
                if run["cancel_requested_at"] is None:
                    run_state, rested = self._rest(
                        conn, run, "waiting_authorization", reason="awaiting_authorization",
                        now=now, keys=[request_id])
                    events.extend(rested)
            return {"row": row, "created": True, "events": events, "run_state": run_state}
        return await self.store.call(operation)

    async def enter_waiting_authorization(self, lease: Lease, run_id: str,
                                          execution_key: str) -> JSON:
        """Park the run on a deferred authorization (idempotent on re-entry)."""
        def operation(conn: Connection) -> JSON:
            self.store._assert_lease(conn, lease)
            auth = conn.execute(select(s.tool_authorizations).where(
                s.tool_authorizations.c.execution_key == execution_key,
            ).with_for_update()).mappings().first()
            if auth is None:
                raise ProtocolError("A deferred tool has no authorization record")
            run = dict(conn.execute(select(s.runs).where(
                s.runs.c.id == run_id).with_for_update()).mappings().one())
            self.store._assert_scope(conn, lease, run["conversation_id"])
            if run["cancel_requested_at"] is not None:
                return {"outcome": "cancel_requested", "events": []}
            if auth["state"] in {"allowed", "denied"}:
                return {"outcome": "ready", "events": []}
            if auth["state"] != "deferred":
                return {"outcome": auth["state"], "events": []}
            if run["status"] in {"waiting_authorization", "suspended"}:
                return {"outcome": run["status"], "events": [],
                        "waiting_on": [auth["request_id"]]}
            status, events = self._rest(
                conn, run, "waiting_authorization", reason="awaiting_authorization",
                now=self.store._now(conn), keys=[auth["request_id"]])
            return {"outcome": status, "events": events, "waiting_on": [auth["request_id"]]}
        return await self.store.call(operation)

    async def resolve_authorization(self, conversation_id: str, request_id: str, decision: str,
                                    *, decided_by: str | None, reason: str | None) -> JSON:
        """Apply an out-of-band decision to a deferred authorization, exactly once."""
        if decision not in {"allow", "deny"}:
            raise ValueError("decision must be 'allow' or 'deny'")
        target = "allowed" if decision == "allow" else "denied"

        def operation(conn: Connection) -> JSON:
            isolation.require(self.store, conn, conversation_id)
            row = conn.execute(select(s.tool_authorizations).where(
                s.tool_authorizations.c.request_id == request_id,
            ).with_for_update()).mappings().first()
            if row is None or row["conversation_id"] != conversation_id:
                return {"outcome": "unknown", "events": []}
            auth = dict(row)
            run = dict(conn.execute(select(s.runs).where(
                s.runs.c.id == auth["run_id"]).with_for_update()).mappings().one())
            now = self.store._now(conn)
            key = auth["execution_key"]
            data: JSON = {"execution_key": key, "authorization_request_id": request_id,
                          "decision": target, "decided_by": decided_by}
            if auth["state"] == target:
                return {"outcome": "duplicate", "state": target, "run_state": run["status"],
                        "events": []}
            if auth["state"] == "cancelled":
                return {"outcome": "late", "run_state": run["status"], "events": [self._ev(
                    conn, conversation_id, auth["run_id"], "tool.authorization_late", data)]}
            if auth["state"] != "deferred":
                return {"outcome": "conflict", "existing": auth["state"], "events": [self._ev(
                    conn, conversation_id, auth["run_id"], "tool.authorization_conflict",
                    {**data, "existing": auth["state"]})]}
            conn.execute(update(s.tool_authorizations).where(
                s.tool_authorizations.c.execution_key == key,
            ).values(state=target, source="resolution", decided_by=decided_by,
                     reason=(reason or auth["reason"] or None) and (reason or auth["reason"])[:500],
                     decided_at=now))
            events = [self._ev(conn, conversation_id, auth["run_id"],
                               "tool.authorization_resolved", {**data, "reason": reason})]
            run_state = run["status"]
            if run["status"] == "waiting_authorization":
                others = conn.scalar(select(func.count()).select_from(s.tool_authorizations).where(
                    s.tool_authorizations.c.run_id == auth["run_id"],
                    s.tool_authorizations.c.state == "deferred",
                    s.tool_authorizations.c.execution_key != key)) or 0
                if not others:
                    self._set_run(conn, run, "queued", reason="authorization_resolved", now=now)
                    events.append(self._ev(
                        conn, conversation_id, auth["run_id"], "agent.run.queued",
                        {"reason": "authorization_resolved", "execution_key": key},
                        causation_id=events[0].uid))
                    run_state = "queued"
            return {"outcome": "applied", "state": target, "run_state": run_state,
                    "events": events}
        return await self.store.call(operation)

    # ------------------------------------------------------------------ #
    # retention
    # ------------------------------------------------------------------ #
    async def prune(self, *, older_than_seconds: float, dry_run: bool = False,
                    limit: int = 1000) -> JSON:
        """Delete orchestration bookkeeping that can no longer affect any decision.

        Never touches the permanent transcript, the event log, a wait that is still open, a
        deferral, an uncertain execution, or a signal that has not been shown to the model.
        What it removes: applied/cancelled continuations (their result is in the
        transcript), authorizations whose tool already has its reply, and consumed signals.
        Removing a consumed signal ends its deduplication window, so keep
        ``older_than_seconds`` longer than any producer's retry horizon.
        """
        def operation(conn: Connection) -> JSON:
            cutoff = self.store._now(conn) - max(0.0, older_than_seconds)
            cont_keys = [r[0] for r in conn.execute(select(
                s.tool_continuations.c.execution_key).where(
                s.tool_continuations.c.state.in_(["applied", "cancelled"]),
                s.tool_continuations.c.updated_at < cutoff,
                isolation.clause(self.store, column=s.tool_continuations.c.conversation_id)).limit(limit))]
            auth_keys = [r[0] for r in conn.execute(select(
                s.tool_authorizations.c.execution_key).select_from(
                s.tool_authorizations.join(
                    s.tool_executions,
                    s.tool_executions.c.key == s.tool_authorizations.c.execution_key)).where(
                s.tool_authorizations.c.state.in_(["allowed", "denied", "failed", "cancelled"]),
                s.tool_executions.c.status == "completed",
                s.tool_authorizations.c.decided_at < cutoff,
                isolation.clause(self.store, column=s.tool_authorizations.c.conversation_id)).limit(limit))]
            signal_keys = [(r[0], r[1]) for r in conn.execute(select(
                s.signals.c.conversation_id, s.signals.c.seq).where(
                s.signals.c.status == "consumed",
                s.signals.c.consumed_at < cutoff,
                isolation.clause(self.store, column=s.signals.c.conversation_id)).limit(limit))]
            if not dry_run:
                cids = {cid for cid, _ in signal_keys}
                if cont_keys:
                    cids.update(conn.scalars(select(s.tool_continuations.c.conversation_id).where(s.tool_continuations.c.execution_key.in_(cont_keys))))
                if auth_keys:
                    cids.update(conn.scalars(select(s.tool_authorizations.c.conversation_id).where(s.tool_authorizations.c.execution_key.in_(auth_keys))))
                for cid in sorted(cids):
                    isolation.require(self.store, conn, cid)
                if cont_keys:
                    conn.execute(s.tool_continuations.delete().where(
                        s.tool_continuations.c.execution_key.in_(cont_keys)))
                if auth_keys:
                    conn.execute(s.tool_authorizations.delete().where(
                        s.tool_authorizations.c.execution_key.in_(auth_keys)))
                for conversation_id, seq in signal_keys:
                    conn.execute(s.signals.delete().where(
                        s.signals.c.conversation_id == conversation_id,
                        s.signals.c.seq == seq))
            return {"dry_run": dry_run, "continuations": len(cont_keys),
                    "authorizations": len(auth_keys), "signals": len(signal_keys)}
        return await self.store.call(operation, write=not dry_run)

    # ------------------------------------------------------------------ #
    # discovery for an external scheduler
    # ------------------------------------------------------------------ #
    async def overview(self, conversation_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            now = self.store._now(conn)
            conv = conn.execute(select(s.conversations).where(
                s.conversations.c.id == conversation_id)).mappings().first()
            if conv is None:
                raise KeyError("Unknown conversation")
            run = None
            if conv["active_run_id"]:
                run = dict(conn.execute(select(s.runs).where(
                    s.runs.c.id == conv["active_run_id"])).mappings().one())
            live = bool(conn.scalar(select(func.count()).select_from(s.leases).where(
                s.leases.c.resource == "run:" + conversation_id,
                s.leases.c.expires_at > now)))
            pending_signals = conn.scalar(select(func.count()).select_from(s.signals).where(
                s.signals.c.conversation_id == conversation_id,
                s.signals.c.status == "pending")) or 0
            uncertain: list[str] = []
            if run is not None:
                uncertain = [r[0] for r in conn.execute(select(s.tool_executions.c.key).where(
                    s.tool_executions.c.run_id == run["id"],
                    s.tool_executions.c.status == "uncertain"))]
            return {"conversation": dict(conv), "run": run, "runner_live": live,
                    "pending_signals": int(pending_signals), "uncertain": uncertain}
        return await self.store.call(operation, write=False)

    async def list_runnable(self, limit: int = 50) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            now = self.store._now(conn)
            no_runner = ~select(s.leases.c.resource).where(
                s.leases.c.resource == "run:" + s.conversations.c.id,
                s.leases.c.expires_at > now).exists()
            rows = conn.execute(select(
                s.conversations.c.id, s.runs.c.id, s.runs.c.status,
                s.runs.c.cancel_requested_at, s.conversations.c.partition, s.conversations.c.context,
            ).select_from(s.conversations.join(
                s.runs, s.runs.c.id == s.conversations.c.active_run_id)).where(
                s.conversations.c.status != "deleting", isolation.clause(self.store),
                or_(s.runs.c.status == "queued",
                    and_(s.runs.c.status.in_(["running", "interrupted"]), no_runner),
                    and_(s.runs.c.cancel_requested_at.is_not(None), no_runner)),
            ).order_by(s.runs.c.updated_at).limit(limit)).all()
            found: list[JSON] = []
            for conversation_id, run_id, status, cancel_at, partition, context in rows:
                if cancel_at is not None:
                    reason = "cancel_pending"
                elif status == "queued":
                    reason = "queued"
                elif status == "interrupted":
                    reason = "interrupted"
                else:
                    reason = "runner_lost"
                found.append({"conversation_id": conversation_id, "run_id": run_id,
                              "reason": reason, "partition": partition,
                              "agent_id": ((context or {}).get("identity") or {}).get("agent_id")})
            room = limit - len(found)
            if room > 0:
                oldest = select(func.min(s.signals.c.received_at)).where(
                    s.signals.c.conversation_id == s.conversations.c.id,
                    s.signals.c.status == "pending").correlate(s.conversations).scalar_subquery()
                signalled = conn.execute(select(s.conversations.c.id, s.conversations.c.partition,
                    s.conversations.c.context).where(isolation.clause(self.store),
                    s.conversations.c.status != "deleting", s.conversations.c.active_run_id.is_(None),
                    oldest.is_not(None)).order_by(oldest).limit(room)).all()
                found.extend({"conversation_id": cid, "run_id": None, "reason": "signals_pending",
                    "partition": partition, "agent_id": ((context or {}).get("identity") or {}).get("agent_id")}
                    for cid, partition, context in signalled)
            return found
        return await self.store.call(operation, write=False)
