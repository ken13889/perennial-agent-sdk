"""Post-run verification for the local compaction lab.

Required checks prove the compaction/cancellation machinery stayed consistent.
Task checks prove the shop implementation was actually finished. Warnings are
reported without failing the lab.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

from sqlalchemy import select

from continuum_agent import schema as s
from continuum_agent.compaction import validate_tool_pairs

from .settings import LabSettings


def _event_rows(events: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": event.id,
            "kind": event.kind,
            "data": event.data,
            "run_id": event.run_id,
            "created_at": event.created_at,
        }
        for event in events
    ]


async def _rows(store: Any, table: Any, where: Any | None = None) -> list[dict[str, Any]]:
    def operation(conn: Any) -> list[dict[str, Any]]:
        query = select(table)
        if where is not None:
            query = query.where(where)
        return [dict(row) for row in conn.execute(query).mappings()]
    return await store.call(operation, write=False)


MATERIALIZED_KINDS = ("background_job_result", "background_job_notice")


async def _delivery_accounting(store: Any, conversation_id: str,
                               messages: list[Any]) -> tuple[int, int]:
    """Verify live delivery accounting and permanent archives after purge."""
    materialized = [m for m in messages if m.raw.get("sdk_generated") in MATERIALIZED_KINDS]
    if not materialized:
        return 0, 0
    rows = await _rows(store, s.async_job_deliveries,
                       s.async_job_deliveries.c.conversation_id == conversation_id)
    live_jobs = {row["id"] for row in await _rows(
        store, s.async_jobs, s.async_jobs.c.conversation_id == conversation_id)}
    accounted = {row["message_id"] for row in rows if row["message_id"] is not None}
    verifiable = 0
    matched = 0
    for message in materialized:
        job_ids = message.raw.get("job_ids") or []
        verifiable += 1
        purged = [job_id for job_id in job_ids if job_id not in live_jobs]
        archives_valid = True
        for job_id in purged:
            anchor = await store.historical_job(conversation_id, job_id)
            if not anchor:
                archives_valid = False
                break
            archive = await store.read_messages(conversation_id,
                anchor["history_message_id"], anchor["history_message_id"])
            if (len(archive) != 1
                    or archive[0].raw.get("job_id") != job_id
                    or archive[0].raw.get("revision") != anchor["revision"]
                    or hashlib.sha256(archive[0].content.encode()).hexdigest() != anchor["digest"]):
                archives_valid = False
                break
        has_live_jobs = any(job_id in live_jobs for job_id in job_ids)
        if archives_valid and (not has_live_jobs and bool(purged) or message.id in accounted):
            matched += 1
    return matched, verifiable


def _pair_error(messages: list[Any]) -> str | None:
    try:
        validate_tool_pairs(messages)
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def _workspace_snapshot(root: Path) -> tuple[list[dict[str, Any]], int]:
    ignored = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules", ".mypy_cache", ".ruff_cache"}
    files: list[dict[str, Any]] = []
    total = 0
    if not root.is_dir():
        return files, total
    for path in sorted(root.rglob("*")):
        if len(files) >= 5000:
            break
        if any(part in ignored for part in path.parts):
            continue
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        relative = path.relative_to(root).as_posix()
        files.append({"path": relative, "size": stat.st_size, "mtime": stat.st_mtime})
        total += stat.st_size
    return files, total


def _file_contains(root: Path, relative: str, needles: tuple[str, ...]) -> bool:
    try:
        text = (root / relative).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return all(needle in text for needle in needles)


def _check(checks: list[dict[str, Any]], identifier: str, ok: bool, severity: str, detail: str) -> None:
    checks.append({"id": identifier, "ok": bool(ok), "severity": severity, "detail": detail})


async def build_report(
    sdk: Any,
    settings: LabSettings,
    *,
    started_at: float,
    stop_reason: str,
    compactions_observed: int,
    agent_result: dict[str, Any] | None,
    agent_error: str | None,
    cancelled: bool,
    gateway_stats: dict[str, Any] | None,
    smoke_test: dict[str, Any] | None,
    task_complete_seen: bool = False,
    completion_attempts: int = 0,
    completion_failures: int = 0,
    nudges: int = 0,
) -> dict[str, Any]:
    conversation_id = settings.conversation_id
    conversation = await sdk.store.conversation(conversation_id)
    messages = await sdk.store.read_messages(conversation_id)
    events = _event_rows(await sdk.store.list_events(conversation_id, 0, 100000))
    runs = await _rows(sdk.store, s.runs, s.runs.c.conversation_id == conversation_id)
    tools = await _rows(sdk.store, s.tool_executions, s.tool_executions.c.conversation_id == conversation_id)
    summaries = await _rows(sdk.store, s.summaries, s.summaries.c.conversation_id == conversation_id)
    job_stats = await sdk.store.job_stats(conversation_id)
    attempts = await _rows(sdk.store, s.summary_attempts, s.summary_attempts.c.conversation_id == conversation_id)
    summaries.sort(key=lambda row: row["through_id"])
    attempts.sort(key=lambda row: row["created_at"])

    kinds = Counter(event["kind"] for event in events)
    started = kinds.get("compaction_started", 0)
    completed = kinds.get("compaction_completed", 0)
    failed = kinds.get("compaction_failed", 0)
    summary_attempt_failures = kinds.get("summarization_attempt_failed", 0)
    terminal_failures = [
        event for event in events if event["kind"] in {"agent.run.failed", "agent.run.needs_recovery"}
    ]
    embedding_warnings = kinds.get("embedding_retry_or_dead_letter", 0)
    paused_events = [event for event in events if event["kind"] == "agent.run.paused"]
    checks: list[dict[str, Any]] = []

    # The memory path is only reachable after a compaction: `memory.archive()` is
    # called from the compaction step, so with zero compactions there is nothing to
    # summarize and nothing to index. In `task_complete` mode a focused build can
    # legitimately finish long before the context window fills, and reporting "no
    # summaries" as a required failure mislabels a successful run. Those checks stay
    # required in `compactions` mode, which is the experiment that exercises them.
    memory_stage_required = settings.stop_mode == "compactions"
    memory_stage = "required" if memory_stage_required else "warning"
    # The agent's own pause reason, which is distinct from the lab's stop decision. A
    # bounded `model_stalled` pause is the SDK working as designed, so it must be
    # reported as such rather than as a lifecycle defect.
    run_reason = ((agent_result or {}).get("reason") or "") if agent_result else ""

    # --- lifecycle ---------------------------------------------------------
    _check(
        checks,
        "run_status",
        conversation["status"] in {"cancelled", "completed", "paused"},
        "required",
        f"conversation status={conversation['status']!r}, "
        f"run status={runs[0]['status']!r}" if runs else "no run row",
    )
    if settings.stop_mode == "compactions":
        stop_ok = (cancelled and conversation["status"] == "cancelled") or (
            conversation["status"] == "completed"
            and completed >= settings.stop_after_compactions
        )
        stop_detail = f"mode=compactions target={settings.stop_after_compactions}"
    else:
        # Completion-driven run: either the model finished cleanly, the completion
        # grace period elapsed, or the host cancelled it. All are accounted for.
        stop_ok = conversation["status"] in {"completed", "cancelled"} and (
            task_complete_seen or cancelled
        )
        stop_detail = f"mode=task_complete accepted={task_complete_seen}"
        # A model that keeps returning an unusable response now pauses with an explicit
        # `model_stalled` reason instead of being prompted forever. That is the SDK
        # behaving correctly, so it must not be reported as a lifecycle defect — the
        # task still failed, and `task_ok` stays false because no completion was claimed.
        # `output_budget_exhausted` is the same bounded stop with a sharper cause: the
        # model spent the whole output budget on reasoning and emitted nothing, so the
        # remedy is a larger MODEL_OUTPUT_TOKENS, not another retry.
        if run_reason in {"model_stalled", "output_budget_exhausted"}:
            stop_ok = conversation["status"] == "paused"
            stop_detail = (
                f"mode=task_complete: the run paused at `{run_reason}` after repeated "
                "unusable model responses; the SDK bounded the loop instead of prompting "
                "forever"
            )
    _check(
        checks,
        "stop_condition",
        stop_ok,
        "required",
        f"{stop_detail}, stop_reason={stop_reason!r}, cancelled={cancelled}, "
        f"conversation={conversation['status']!r}",
    )
    _check(
        checks,
        "no_terminal_failures",
        not terminal_failures,
        "required",
        f"{len(terminal_failures)} failed/needs_recovery event(s)",
    )
    _check(
        checks,
        "event_ids_contiguous",
        [event["id"] for event in events] == list(range(1, len(events) + 1)),
        "required",
        f"{len(events)} events; first={events[0]['id'] if events else None}, "
        f"last={events[-1]['id'] if events else None}",
    )

    # --- compaction --------------------------------------------------------
    min_compactions = settings.stop_after_compactions if settings.stop_mode == "compactions" else 1
    _check(
        checks,
        "compactions_observed_minimum",
        completed >= min_compactions,
        "required" if settings.stop_mode == "compactions" else "warning",
        f"compaction_completed={completed}, minimum={min_compactions}, forced={compactions_observed}, "
        f"mode={settings.stop_mode}",
    )
    _check(
        checks,
        "compactions_reached_target",
        completed >= settings.stop_after_compactions,
        "required" if settings.stop_mode == "compactions" else "warning",
        f"compaction_completed={completed}, target={settings.stop_after_compactions}, observed={compactions_observed}",
    )
    _check(
        checks,
        "summarization_stage_exercised",
        completed > 0,
        "required" if memory_stage_required else "warning",
        "compaction/summarization ran"
        if completed
        else (
            f"not exercised: the run stopped by {settings.stop_mode!r} after "
            f"{completed} compaction(s), before the context window filled. "
            "Run with --stop-after-compactions to test the memory path."
        ),
    )
    _check(
        checks,
        "compaction_events_paired",
        completed <= started and failed == 0,
        "required",
        f"started={started}, completed={completed}, failed={failed}",
    )
    _check(
        checks,
        "summaries_committed",
        len(summaries) == completed and len(summaries) >= min_compactions,
        memory_stage,
        f"summaries={len(summaries)}, compaction_completed={completed}, mode={settings.stop_mode}",
    )
    if settings.stop_mode == "task_complete":
        _check(
            checks,
            "task_complete_accepted",
            task_complete_seen,
            "task",
            f"accepted={task_complete_seen}, claims={completion_attempts}, "
            f"rejected={completion_failures}",
        )
        _check(
            checks,
            "completion_claims_verified",
            completion_failures == 0,
            "warning",
            f"{completion_failures} completion claim(s) were rejected by the lab verification",
        )
        _check(
            checks,
            "continuation_nudges",
            nudges <= 3,
            "warning",
            f"{nudges} automatic continuation nudge(s) were needed",
        )
    _check(
        checks,
        "summary_chain",
        bool(summaries)
        and all(
            summaries[index]["previous_id"] == summaries[index - 1]["id"]
            for index in range(1, len(summaries))
        ),
        memory_stage,
        "previous summary ids form a chain"
        if summaries
        else f"no summaries (0 compactions, mode={settings.stop_mode})",
    )
    _check(
        checks,
        "summary_cursor",
        bool(summaries)
        and conversation["summary_until"] == summaries[-1]["through_id"]
        and conversation["summary_id"] == summaries[-1]["id"],
        memory_stage,
        f"summary_until={conversation['summary_until']}, "
        f"last_through={summaries[-1]['through_id'] if summaries else None}",
    )
    _check(
        checks,
        "summary_attempts_observed",
        len(attempts) >= completed,
        "required",
        f"attempts={len(attempts)}, committed={completed}",
    )
    _check(
        checks,
        "summarization_fallbacks",
        summary_attempt_failures == 0,
        "warning",
        f"{summary_attempt_failures} summarization attempt(s) fell back or failed",
    )

    # --- transcript integrity ---------------------------------------------
    active = [m for m in messages if m.id > conversation["summary_until"]]
    full_pair_error = _pair_error(messages)
    active_pair_error = _pair_error(active)
    _check(
        checks,
        "tool_pair_integrity",
        full_pair_error is None and active_pair_error is None,
        "required",
        f"full={full_pair_error or 'ok'}; active={active_pair_error or 'ok'}",
    )
    ids = [m.id for m in messages]
    _check(
        checks,
        "message_ids_contiguous",
        ids == list(range(1, len(ids) + 1)),
        "required",
        f"{len(ids)} messages; first={ids[0] if ids else None}, last={ids[-1] if ids else None}",
    )

    # --- tool execution ----------------------------------------------------
    tool_statuses = Counter(tool["status"] for tool in tools)
    unfinished = [tool for tool in tools if tool["status"] != "completed"]
    uncertain = [tool for tool in tools if tool["status"] == "uncertain"]
    _check(
        checks,
        "tool_execution_complete",
        not unfinished,
        "required",
        f"statuses={dict(tool_statuses)}",
    )
    _check(
        checks,
        "no_uncertain_tools",
        not uncertain,
        "warning",
        f"{len(uncertain)} uncertain external action(s)",
    )
    _check(
        checks,
        "no_paused_run",
        not paused_events,
        "warning",
        f"{len(paused_events)} paused event(s) (step limit or host pause)",
    )
    _check(
        checks,
        "embeddings_healthy",
        embedding_warnings == 0,
        "warning",
        f"{embedding_warnings} embedding retry/dead-letter event(s)",
    )

    # --- memory/Qdrant -----------------------------------------------------
    memory = await sdk.store.memory_stats(conversation_id)
    qdrant_points: int | None = None
    qdrant_error: str | None = None
    if settings.history_search:
        try:
            points = await sdk.index.point_ids(conversation_id)
            qdrant_points = len(points)
        except Exception as exc:
            qdrant_error = f"{type(exc).__name__}: {exc}"
        _check(
            checks,
            "lexical_index_ready",
            int(memory.get("lexical_ready", 0)) > 0,
            memory_stage,
            f"lexical_ready={memory.get('lexical_ready')}, chunks={memory.get('chunks')}, "
            f"qdrant_points={qdrant_points}, error={qdrant_error}",
        )
        _check(
            checks,
            "dense_index_progress",
            int(memory.get("dense_ready", 0)) > 0,
            "warning",
            f"dense_ready={memory.get('dense_ready')}, jobs={memory.get('jobs')}",
        )
        _check(
            checks,
            "qdrant_count_matches",
            qdrant_points is not None and qdrant_points == int(memory.get("chunks", 0)),
            "warning",
            f"qdrant_points={qdrant_points}, active_chunks={memory.get('chunks')}, error={qdrant_error}",
        )
        # Real embeddings make dense retrieval part of the contract, so prove it works
        # by running an actual hybrid search and rejecting any BM25-only degradation.
        dense_ok = int(memory.get("dense_ready", 0)) > 0 and int(memory.get("chunks", 0)) > 0
        dense_ratio = (
            int(memory.get("dense_ready", 0)) / max(1, int(memory.get("chunks", 0)))
        )
        _check(
            checks,
            "dense_index_complete",
            dense_ok and dense_ratio > 0.99,
            memory_stage,
            f"dense_ready={memory.get('dense_ready')}/{memory.get('chunks')} "
            f"({dense_ratio:.0%}), jobs={memory.get('jobs')}",
        )
        search_probe: dict[str, Any] = {}
        try:
            search_probe = await sdk.memory.search(conversation_id, "cart total tax shipping", limit=5)
        except Exception as exc:
            search_probe = {"error": f"{type(exc).__name__}: {exc}"}
        probe_mode = search_probe.get("mode")
        probe_degraded = search_probe.get("degraded_reason")
        _check(
            checks,
            "semantic_search_live",
            probe_mode == "hybrid" and not probe_degraded,
            memory_stage,
            f"mode={probe_mode}, degraded_reason={probe_degraded}, "
            f"hits={len(search_probe.get('hits') or [])}",
        )
    else:
        # The retrieval opt-out must remove the cost, not merely hide the result. So the
        # assertion is the absence of work: no chunks, no index points, no embedding
        # jobs, and never a history tool on the model's surface.
        _check(
            checks,
            "history_search_disabled",
            True,
            "task",
            "history search disabled for this conversation by configuration",
        )
        _check(
            checks,
            "no_history_index_built",
            int(memory.get("chunks", 0)) == 0
            and int(memory.get("lexical_ready", 0)) == 0,
            "required",
            f"chunks={memory.get('chunks')}, lexical_ready={memory.get('lexical_ready')} "
            f"(a disabled conversation must not pay for indexing)",
        )
        _check(
            checks,
            "no_embedding_jobs",
            not (memory.get("jobs") or {}),
            "required",
            f"jobs={memory.get('jobs')} (an empty index owes no embeddings)",
        )
        history_calls = [t for t in tools if t["name"] in {"search_history", "read_history"}]
        _check(
            checks,
            "history_tools_absent",
            not history_calls,
            "required",
            f"history tool executions={len(history_calls)} "
            "(the tools must not be offered, so the model cannot call them)",
        )
        skip_events = kinds.get("history_indexing_skipped", 0)
        _check(
            checks,
            "indexing_skipped_event_observed",
            skip_events > 0 or completed == 0,
            "warning",
            f"history_indexing_skipped={skip_events}, compactions={completed}",
        )

    # --- workspace / task --------------------------------------------------
    files, total_bytes = _workspace_snapshot(settings.workspace_dir)
    present = {item["path"] for item in files}
    missing = [name for name in settings.required_files if name not in present]
    _check(
        checks,
        "required_files_present",
        not missing,
        "task",
        f"missing={missing}",
    )
    checks_needed = {
        "shop/server.py": ("api/checkout", "--self-test"),
        "shop/pricing.py": ("TAX_RATE", "SHIPPING_FEE", "DISCOUNTS"),
        "shop/index.html": ("product-grid", "cart-panel", "checkout-form"),
        "shop/app.js": ("priceCart", "checkout", "localStorage"),
    }
    content_checks = {
        name: _file_contains(settings.workspace_dir, name, needles)
        for name, needles in checks_needed.items()
        if name in present
    }
    _check(
        checks,
        "implementation_markers",
        all(content_checks.values()) and len(content_checks) == len(checks_needed),
        "task",
        f"markers={content_checks}",
    )
    smoke_ok = bool(smoke_test and not smoke_test.get("is_error"))
    spec = (smoke_test or {}).get("spec_tests") or {}
    tampered = list(spec.get("modified") or []) + list(spec.get("removed") or [])
    if tampered:
        detail = f"agent-modified spec tests: {tampered}"
    elif spec.get("protected"):
        detail = "the provided tests were unchanged (read-only mount enforced)"
    else:
        detail = "the provided tests were unchanged"
    _check(checks, "spec_tests_intact", not tampered, "required", detail)
    _check(
        checks,
        "smoke_test",
        smoke_ok,
        "task",
        f"exit_code={smoke_test.get('exit_code') if smoke_test else None}",
    )

    # --- transparency ------------------------------------------------------
    if gateway_stats:
        counters = gateway_stats.get("counters", {}) or {}
        state = gateway_stats.get("state", {}) or {}
        fallbacks = counters.get("guided_fallbacks", 0)
        summary_fallbacks = counters.get("summary_fallback", 0)
        rejection = state.get("last_summary_rejection") or ""
        _check(
            checks,
            "model_fallbacks",
            fallbacks == 0,
            "warning",
            f"guided fallbacks={fallbacks}, summary fallbacks={summary_fallbacks}"
            + (f", last summary rejection={rejection!r}" if rejection else ""),
        )
        _check(
            checks,
            "nudges_issued",
            int(state.get("nudges", 0)) <= 3,
            "warning",
            f"gateway nudges={state.get('nudges', 0)}",
        )
        _check(
            checks,
            "model_upstream_errors",
            gateway_stats.get("counters", {}).get("upstream_errors", 0) == 0,
            "warning",
            f"upstream_errors={gateway_stats.get('counters', {}).get('upstream_errors', 0)}",
        )
        _check(
            checks,
            "no_stalled_model",
            not state.get("stalled"),
            "warning",
            "gateway declared the model stalled"
            if state.get("stalled")
            else f"loops broken={gateway_stats.get('counters', {}).get('loops_broken', 0)}, "
            f"calls blocked={gateway_stats.get('counters', {}).get('calls_blocked', 0)}",
        )

    # --- supervised execution ---------------------------------------------
    # When the lab enables background execution, the run must actually exercise it.
    # A silent no-op would otherwise look like a pass.
    async_jobs = job_stats or {}
    if settings.async_tools_enabled:
        by_state = async_jobs.get("by_state") or {}
        total_jobs = sum(int(count) for count in by_state.values())
        _check(
            checks,
            "async_jobs_used",
            total_jobs > 0,
            "task",
            f"jobs={total_jobs} by_state={by_state}"
            if total_jobs
            else "no supervised execution was recorded",
        )
        _check(
            checks,
            "async_jobs_terminal",
            total_jobs > 0 and by_state.get("uncertain", 0) == 0
            and not by_state.get("running") and not by_state.get("queued"),
            "task",
            f"uncertain={by_state.get('uncertain', 0)}, running={by_state.get('running', 0)}, "
            f"queued={by_state.get('queued', 0)}",
        )
        _check(
            checks,
            "async_results_retrieved",
            int(async_jobs.get("unretrieved", 0)) == 0,
            "task",
            f"unretrieved={async_jobs.get('unretrieved', 0)} "
            f"(a background result the model never read leaves work incomplete)",
        )
        _check(
            checks,
            "async_background_exercised",
            int(by_state.get("completed", 0)) > 0 or total_jobs == 0,
            "warning",
            f"completed={by_state.get('completed', 0)} of {total_jobs} job(s)",
        )
        handoffs = kinds.get("background_results_delivered", 0)
        _check(
            checks,
            "async_delivery_observed",
            handoffs > 0 or by_state.get("completed", 0) == 0,
            "warning",
            f"background deliveries={handoffs}, wakeups={kinds.get('background_wakeup', 0)}",
        )
        # PLAN §6.2: materialization and its delivery links commit together. If they do
        # not, a concurrent reader can observe a payload that no delivery row accounts
        # for and then either re-deliver it or lose track of it entirely.
        accounted, materialized = await _delivery_accounting(
            sdk.store, conversation_id, messages)
        _check(
            checks,
            "async_delivery_links_complete",
            materialized == 0 or accounted == materialized,
            "required",
            f"materialized data messages={materialized}, with delivery rows={accounted}",
        )
        _check(
            checks,
            "async_no_orphaned_jobs",
            not by_state.get("queued"),
            "warning",
            f"queued={by_state.get('queued', 0)} job(s) never dispatched",
        )
        _check(
            checks,
            "async_retention_ran",
            kinds.get("jobs_archived", 0) > 0 or total_jobs == 0,
            "warning",
            f"archival sweeps={kinds.get('jobs_archived', 0)}, "
            f"purges={kinds.get('jobs_purged', 0)}, "
            f"reconciliations={kinds.get('jobs_reconciled', 0)}",
        )
        _check(
            checks,
            "async_scheduler_healthy",
            kinds.get("scheduler_iteration_failed", 0) == 0,
            "required",
            f"scheduler failures={kinds.get('scheduler_iteration_failed', 0)} "
            "(a failing wakeup loop strands finished work)",
        )

    required_ok = all(check["ok"] for check in checks if check["severity"] == "required")
    task_ok = all(check["ok"] for check in checks if check["severity"] == "task")
    warnings = [check for check in checks if check["severity"] == "warning" and not check["ok"]]

    last_summary = summaries[-1] if summaries else None
    duration = round(time.time() - started_at, 2)
    by_kind = dict(kinds)
    failures = [
        event
        for event in events
        if event["kind"] in {
            "compaction_failed",
            "failed",
            "needs_recovery",
            "embedding_retry_or_dead_letter",
            "summarization_attempt_failed",
        }
    ]
    report: dict[str, Any] = {
        "run_id": settings.run_id,
        "conversation_id": conversation_id,
        "status": "passed" if required_ok else "failed",
        "ok": required_ok,
        "task_ok": task_ok,
        "modes": {"model": settings.model_mode, "summary": settings.summary_mode},
        "history_search": settings.history_search,
        "started_at": started_at,
        "finished_at": time.time(),
        "duration_seconds": duration,
        "stop": {
            "mode": settings.stop_mode,
            "reason": stop_reason,
            "cancelled": cancelled,
            "requested_after_compactions": settings.stop_after_compactions,
            "compactions_observed": compactions_observed,
            "task_complete_accepted": task_complete_seen,
            "completion_claims": completion_attempts,
            "completion_rejections": completion_failures,
            "nudges": nudges,
        },
        "agent": {
            "conversation_status": conversation["status"],
            "run_status": runs[0]["status"] if runs else None,
            "steps": runs[0]["steps"] if runs else None,
            "active_run_id": conversation["active_run_id"],
            "result": agent_result,
            "error": agent_error,
        },
        "checks": checks,
        "warnings": warnings,
        "metrics": {
            "messages": len(messages),
            "active_messages": len(active),
            "events": len(events),
            "events_by_kind": by_kind,
            "tool_calls": len(tools),
            "tool_statuses": dict(tool_statuses),
            "summaries": len(summaries),
            "summary_attempts": len(attempts),
            "duration_seconds": duration,
            "compactions": completed,
        },
        "summaries": [
            {
                "id": row["id"],
                "through_id": row["through_id"],
                "previous_id": row["previous_id"],
                "chars": len(row["text"]),
                "created_at": row["created_at"],
            }
            for row in summaries
        ],
        "summary_attempts": [
            {
                "id": row["id"],
                "mode": row["mode"],
                "through_id": row["through_id"],
                "error": row["error"],
                "elapsed_ms": row["elapsed_ms"],
                "created_at": row["created_at"],
            }
            for row in attempts
        ],
        "events": {
            "total": len(events),
            "by_kind": by_kind,
            "failures": [
                {"id": event["id"], "kind": event["kind"], "data": event["data"]}
                for event in failures
            ],
            "paused": [
                {"id": event["id"], "data": event["data"]} for event in paused_events
            ],
        },
        "tools": {
            "counts": dict(tool_statuses),
            "unfinished": [
                {"name": tool["name"], "status": tool["status"], "error": tool["error_type"]}
                for tool in unfinished
            ],
        },
        "memory": {**memory, "qdrant_points": qdrant_points, "qdrant_error": qdrant_error},
        "workspace": {
            "root": str(settings.workspace_dir),
            "file_count": len(files),
            "total_bytes": total_bytes,
            "missing_required": missing,
            "files": files,
        },
        "smoke_test": smoke_test,
        "gateway": gateway_stats,
        "last_summary": {
            "summary_id": last_summary["id"] if last_summary else None,
            "through_id": last_summary["through_id"] if last_summary else None,
            "text": last_summary["text"] if last_summary else None,
        },
    }
    return report


def render_markdown(report: dict[str, Any]) -> str:
    state = "PASS" if report["ok"] else "FAIL"
    task = "PASS" if report["task_ok"] else "FAIL"
    lines = [
        f"# Continuum agent lab — {report['run_id']}",
        "",
        f"- Compaction/lifecycle: **{state}**",
        f"- Shop task verification: **{task}**",
        f"- Conversation: `{report['conversation_id']}`",
        f"- Modes: model=`{report['modes']['model']}`, summary=`{report['modes']['summary']}`",
        f"- Stop: `{report['stop']['reason']}`, compactions={report['stop']['compactions_observed']}",
        f"- Duration: {report['duration_seconds']}s",
        "",
        "## Checks",
        "",
        "| Severity | Check | Result | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for check in report["checks"]:
        result = "PASS" if check["ok"] else ("FAIL" if check["severity"] == "required" else "WARN")
        detail = str(check["detail"]).replace("|", "\\|")[:220]
        lines.append(f"| {check['severity']} | `{check['id']}` | {result} | {detail} |")
    # An early failure (services never came up) produces a report without metrics; do
    # not let report rendering raise a second, more confusing error on top of it.
    metrics = report.get("metrics") or {}
    if metrics:
        lines += [
            "",
            "## Metrics",
            "",
            f"- Messages: {metrics.get('messages')} ({metrics.get('active_messages')} active after the last summary)",
            f"- Events: {metrics.get('events')}",
            f"- Tool calls: {metrics.get('tool_calls')} — {metrics.get('tool_statuses')}",
            f"- Summaries: {metrics.get('summaries')} ({metrics.get('summary_attempts')} attempts)",
            f"- Workspace: {(report.get('workspace') or {}).get('file_count')} files, "
            f"{(report.get('workspace') or {}).get('total_bytes')} bytes",
            f"- Qdrant points: {(report.get('memory') or {}).get('qdrant_points')}",
        ]
    lines += [
        "",
        "## Failure events",
        "",
    ]
    if report["events"]["failures"]:
        for event in report["events"]["failures"]:
            lines.append(f"- `{event['kind']}`: {json.dumps(event['data'], ensure_ascii=False)[:300]}")
    else:
        lines.append("- None")
    lines += ["", "## Last summary", ""]
    summary_text = report["last_summary"].get("text")
    if summary_text:
        lines += ["```text", summary_text, "```"]
    else:
        lines.append("No summary was committed.")
    return "\n".join(lines) + "\n"
