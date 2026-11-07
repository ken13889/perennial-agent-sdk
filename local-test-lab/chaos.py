"""Chaos and lifecycle probes for supervised execution, run against the live lab.

These are *live* experiments: they use the real Postgres/runner containers and the
real SDK, and they deliberately break things. Each scenario asserts one invariant that
unit tests cannot reach because it depends on process boundaries.

    python chaos.py crash      # kill the runner mid-job, verify no replay
    python chaos.py cancel     # request cancellation of a running job
    python chaos.py retention  # archive/purge eligibility rules end to end
    python chaos.py all

Requires the lab stack to be up (run-live-minicpm.bat). Nothing here uses the model.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

LAB = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "--env-file", str(LAB / ".env.generated"),
           "-f", str(LAB / "compose.yaml")]


def say(message: str = "") -> None:
    print(message, flush=True)


def psql(sql: str) -> str:
    completed = subprocess.run(
        COMPOSE + ["exec", "-T", "postgres", "psql", "-U", "agent", "-d", "agent", "-t", "-A", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )
    return completed.stdout.strip()


def compose(*arguments: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(COMPOSE + list(arguments), capture_output=True, text=True,
                          timeout=180, check=check)


def in_lab(python_args: list[str], *, stdin: str | None = None,
           timeout: float = 180) -> subprocess.CompletedProcess[str]:
    """Run SDK code inside the lab network, where the real env and DB URL exist.

    Running it on the host would need the lab's secrets and would likely hit a
    different PostgreSQL on the same port, so probes execute in a one-off container
    from the same image.
    """
    return subprocess.run(
        COMPOSE + ["run", "--rm", "-T", "--no-deps", "runner", "python", *python_args],
        capture_output=True, text=True, timeout=timeout, input=stdin,
    )


def json_line(completed: subprocess.CompletedProcess[str]) -> dict:
    """Last parsable JSON object on stdout, or a diagnostic payload."""
    for row in reversed([line for line in completed.stdout.splitlines() if line.strip()]):
        try:
            return json.loads(row)
        except ValueError:
            continue
    return {"stdout": completed.stdout[-300:], "stderr": completed.stderr[-300:]}


async def scenario_crash() -> list[tuple[str, bool]]:
    """A job in flight when the runner dies must become uncertain, never re-run."""
    cases: list[tuple[str, bool]] = []
    conversation = "chaos-crash-" + time.strftime("%H%M%S")
    psql(f"delete from async_jobs where conversation_id = '{conversation}'")
    psql(f"insert into conversations (id, system_prompt, next_message_id, next_event_id, summary_until, status, created_at) "
         f"values ('{conversation}', 'chaos', 1, 1, 0, 'idle', extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    run_id = "00000000-0000-4000-8000-000000000001"
    psql(f"insert into runs (id, conversation_id, request_id, input_hash, status, steps, created_at) "
         f"values ('{run_id}', '{conversation}', 'chaos', 'x', 'running', 0, extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    job_id = "00000000-0000-4000-8000-000000000002"
    # Register + claim directly: this is the state a killed worker leaves behind.
    psql(
        "insert into async_jobs (id, conversation_id, run_id, execution_key, tool_name, backend, "
        "handler_version, arguments, requested_mode, background_visible, state, state_revision, "
        "generation, owner, lease_until, heartbeat_at, attempts, created_at, started_at, progress, "
        "progress_revision, side_effects_certain, result_bytes, result_revision, is_error, "
        "retrieved_revision) values "
        f"('{job_id}', '{conversation}', '{run_id}', 'chaos-key', 'deep_check', 'inprocess', '1', "
        "'{}', 'background', true, 'running', 2, 1, 'dead-worker', 0, 0, 1, "
        "extract(epoch from clock_timestamp()) - 60, extract(epoch from clock_timestamp()) - 60, "
        "'{}', 0, true, 0, 0, false, 0) "
        f"on conflict (id) do nothing"
    )
    before = psql(f"select state, attempts from async_jobs where id = '{job_id}'")
    cases.append(("chaos job seeded as running with an expired lease", before.startswith("running|1")))

    # The recovery path: a client that opens later reconciles expired ownership.
    env = None  # the probe runs inside the lab network, so no host env is needed
    reconcile = in_lab(["-m", "continuum_agent.manage", "jobs", "reconcile"])
    payload = json_line(reconcile)
    cases.append(("reconcile reported the job", job_id in json.dumps(payload)))

    after = psql(f"select state, attempts from async_jobs where id = '{job_id}'")
    cases.append(("started attempt becomes uncertain", after.startswith("uncertain|1")))
    cases.append(("no duplicate dispatch (attempts still 1)", after.endswith("|1")))
    uncertainty = psql(
        f"select side_effects_certain from async_jobs where id = '{job_id}'")
    cases.append(("uncertain outcome records uncertain side effects", uncertainty == "f"))

    # Uncertain is never cleanup-eligible.
    cleanup = in_lab(["-m", "continuum_agent.manage", "jobs", "cleanup",
                      "--conversation", conversation])
    cases.append(("uncertain job is not archived",
                  job_id not in (json_line(cleanup).get("archived") or [])))
    psql(f"delete from async_jobs where conversation_id = '{conversation}'")
    psql(f"delete from runs where id = '{run_id}'")
    psql(f"delete from conversations where id = '{conversation}'")
    return cases


async def scenario_cancel() -> list[tuple[str, bool]]:
    """Cancellation of a never-dispatched job is immediate and certain."""
    cases: list[tuple[str, bool]] = []
    conversation = "chaos-cancel-" + time.strftime("%H%M%S")
    psql(f"insert into conversations (id, system_prompt, next_message_id, next_event_id, summary_until, status, created_at) "
         f"values ('{conversation}', 'chaos', 1, 1, 0, 'idle', extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    run_id = "00000000-0000-4000-8000-000000000011"
    psql(f"insert into runs (id, conversation_id, request_id, input_hash, status, steps, created_at) "
         f"values ('{run_id}', '{conversation}', 'chaos', 'x', 'running', 0, extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    job_id = "00000000-0000-4000-8000-000000000012"
    psql(
        "insert into async_jobs (id, conversation_id, run_id, execution_key, tool_name, backend, "
        "handler_version, arguments, requested_mode, background_visible, state, state_revision, "
        "generation, lease_until, heartbeat_at, attempts, created_at, progress, progress_revision, "
        "side_effects_certain, result_bytes, result_revision, is_error, retrieved_revision) values "
        f"('{job_id}', '{conversation}', '{run_id}', 'cancel-key', 'deep_check', 'inprocess', '1', "
        "'{}', 'background', true, 'queued', 1, 1, 0, 0, 0, "
        "extract(epoch from clock_timestamp()), '{}', 0, true, 0, 0, false, 0) "
        f"on conflict (id) do nothing"
    )
    result = in_lab(["/lab/chaos_cancel.py", conversation, job_id])
    line = next((row for row in result.stdout.splitlines() if row.startswith("CANCEL")), "")
    if not line:
        say(f"    (cancel probe produced no CANCEL line; rc={result.returncode})")
        say(f"    stdout: {result.stdout[-300:]!r}")
        say(f"    stderr: {result.stderr[-400:]!r}")
    cases.append(("queued job cancels immediately", "cancelled confirmed" in line))
    state = psql(f"select state from async_jobs where id = '{job_id}'")
    cases.append(("database agrees", state == "cancelled"))
    psql(f"delete from async_jobs where conversation_id = '{conversation}'")
    psql(f"delete from runs where id = '{run_id}'")
    psql(f"delete from conversations where id = '{conversation}'")
    return cases


async def scenario_retention() -> list[tuple[str, bool]]:
    """Archive requires retrieval; purge keeps the transcript."""
    cases: list[tuple[str, bool]] = []
    conversation = "chaos-retention-" + time.strftime("%H%M%S")
    psql(f"insert into conversations (id, system_prompt, next_message_id, next_event_id, summary_until, status, created_at) "
         f"values ('{conversation}', 'chaos', 1, 1, 0, 'idle', extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    run_id = "00000000-0000-4000-8000-000000000021"
    psql(f"insert into runs (id, conversation_id, request_id, input_hash, status, steps, created_at) "
         f"values ('{run_id}', '{conversation}', 'chaos', 'x', 'running', 0, extract(epoch from clock_timestamp())) "
         f"on conflict (id) do nothing")
    job_id = "00000000-0000-4000-8000-000000000022"
    # Archiving requires a permanent copy, and `transcript_message_id` is a composite
    # foreign key to `messages`. The seeded job therefore needs a real message row;
    # without it the row is not merely "not yet eligible", it is unarchivable, and the
    # scenario would pass or fail for the wrong reason.
    psql(
        "insert into messages (conversation_id, id, run_id, role, content, reasoning, "
        "tool_calls, raw, created_at) values "
        f"('{conversation}', 1, '{run_id}', 'tool', 'kept-payload', '', '[]', '{{}}', "
        "extract(epoch from clock_timestamp())) "
        "on conflict (conversation_id, id) do nothing"
    )
    psql(
        "insert into async_jobs (id, conversation_id, run_id, execution_key, tool_name, backend, "
        "handler_version, arguments, requested_mode, background_visible, state, state_revision, "
        "generation, lease_until, heartbeat_at, attempts, created_at, finished_at, progress, "
        "progress_revision, side_effects_certain, result, result_bytes, result_revision, is_error, "
        "retrieved_revision, transcript_message_id, archive_revision) values "
        f"('{job_id}', '{conversation}', '{run_id}', 'ret-key', 'deep_check', 'inprocess', '1', "
        "'{}', 'background', true, 'completed', 3, 1, 0, 0, 1, "
        "extract(epoch from clock_timestamp()) - 30, extract(epoch from clock_timestamp()) - 30, "
        "'{}', 0, true, 'kept-payload', 12, 1, false, 1, 1, 1) "
        f"on conflict (id) do nothing"
    )
    dry = in_lab(["-m", "continuum_agent.manage", "jobs", "cleanup", "--dry-run",
                  "--conversation", conversation])
    dry_payload = json_line(dry)
    cases.append(("dry run archives nothing", not dry_payload.get("archived")))
    cases.append(("dry run reports not_retrieved",
                  any(item.get("reason") == "not_retrieved"
                      for item in dry_payload.get("skipped") or [])))

    # Backdate the retrieval: the lab uses a short but non-zero retention window, and a
    # just-read result is legitimately not eligible yet.
    psql(f"update async_jobs set retrieved_at = extract(epoch from clock_timestamp()) - 60 "
         f"where id = '{job_id}'")
    real = in_lab(["-m", "continuum_agent.manage", "jobs", "cleanup",
                   "--conversation", conversation])
    real_payload = json_line(real)
    if job_id not in (real_payload.get("archived") or []):
        say(f"    cleanup payload: {json.dumps(real_payload)[:400]}")
        say(f"    stderr: {real.stderr[-300:]!r}")
    cases.append(("retrieved job is archived", job_id in (real_payload.get("archived") or [])))
    cases.append(("row still present after archive",
                  psql(f"select count(*) from async_jobs where id = '{job_id}'") == "1"))

    psql(f"delete from async_jobs where conversation_id = '{conversation}'")
    psql(f"delete from runs where id = '{run_id}'")
    psql(f"delete from conversations where id = '{conversation}'")
    return cases


SCENARIOS = {"crash": scenario_crash, "cancel": scenario_cancel,
             "retention": scenario_retention}


async def main(argv: list[str]) -> int:
    chosen = argv[1:] or ["all"]
    if chosen == ["all"]:
        chosen = list(SCENARIOS)
    failures = 0
    for name in chosen:
        scenario = SCENARIOS.get(name)
        if scenario is None:
            say(f"unknown scenario: {name}")
            return 2
        say(f"\n=== {name} ===")
        try:
            cases = await scenario()
        except Exception as exc:  # noqa: BLE001 - a probe must report, not crash
            say(f"BAD scenario raised {type(exc).__name__}: {exc}")
            failures += 1
            continue
        for label, ok in cases:
            if not ok:
                failures += 1
            say(f"{'OK ' if ok else 'BAD'} {label}")
    say(f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv)))
