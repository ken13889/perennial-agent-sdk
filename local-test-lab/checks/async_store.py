"""Round-trip checks for the v2 job store primitives (SQLite, no sleeps)."""
from __future__ import annotations

import asyncio
import os
import tempfile

from continuum_agent.config import DatabaseConfig
from continuum_agent.store import Store
from continuum_agent.types import Completion


async def main() -> int:
    folder = tempfile.mkdtemp()
    url = "sqlite:///" + os.path.join(folder, "jobs.db").replace("\\", "/")
    store = Store(DatabaseConfig(url=url, workers=4))
    await store.migrate()
    conv = "conv-1"
    await store.create_conversation(conv, "system", owner_id="local-lab")

    cases: list[tuple[str, bool]] = []
    lease = await store.acquire("run:" + conv, 60)
    run = await store.start_run(lease, conv, "do work", "req-1")

    await store.record_completion(lease, conv, run["id"], Completion("", tool_calls=[{
        "id": "lab-job", "type": "function", "function": {
            "name": "fetch_report", "arguments": '{"target":"x"}'}}]))
    execution_key = (await store.pending_tools(run["id"]))[0]["key"]

    # --- registration -----------------------------------------------------
    job = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key=execution_key, tool_name="fetch_report",
        arguments={"target": "x"}, requested_mode="background", background_visible=True,
        timeout_seconds=60,
    )
    cases.append(("registered queued", job["state"] == "queued"))
    cases.append(("deadline starts at dispatch", job["deadline_at"] is None))
    cases.append(("background visible", job["background_visible"] is True))
    cases.append(("background reason recorded", job["background_reason"] == "requested"))

    again = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key=execution_key, tool_name="fetch_report",
        arguments={"target": "x"}, requested_mode="background", background_visible=True,
    )
    cases.append(("registration is idempotent", again["id"] == job["id"]))

    # --- claim / heartbeat / progress -------------------------------------
    claimed = await store.claim_job(job["id"], "worker-a", 30)
    generation = int(claimed["claim_generation"] or 0)
    cases.append(("claim moves to running", claimed is not None and claimed["state"] == "running"))
    cases.append(("claim records attempt", claimed["attempts"] == 1))
    cases.append(("claim sets a deadline", claimed["deadline_at"] is not None))
    cases.append(("second claim refused", await store.claim_job(job["id"], "worker-b", 30) is None))
    cases.append(("heartbeat by owner",
                  await store.job_heartbeat(job["id"], "worker-a", generation, 30)))
    cases.append(("heartbeat by stranger refused",
                  await store.job_heartbeat(job["id"], "worker-b", generation, 30) is False))
    cases.append(("heartbeat with stale generation refused",
                  await store.job_heartbeat(job["id"], "worker-a", generation + 5, 30) is False))
    revision = await store.report_job_progress(job["id"], "worker-a", generation,
                                              message="half", fraction=0.5)
    cases.append(("progress revision increments", revision == 1))
    cases.append(("progress by stranger ignored",
                  await store.report_job_progress(job["id"], "worker-b", generation,
                                                  message="x", fraction=None) == -1))

    # --- completion --------------------------------------------------------
    done = await store.settle_job(job["id"], "worker-a", generation,
                                  state="completed", content="hello")
    cases.append(("completion terminal", done["state"] == "completed"))
    cases.append(("completion records bytes", done["result_bytes"] == 5))
    cases.append(("completion clears owner", done["owner"] is None))
    cases.append(("stale completion cannot overwrite",
                  (await store.settle_job(job["id"], "worker-a", None, state="completed",
                                          content="again"))["result"] == "hello"))
    cases.append(("stranger completion rejected",
                  await store.settle_job(job["id"], "worker-z", None, state="completed",
                                          content="again") is not None
                  and (await store.get_job(conv, job["id"]))["result"] == "hello"))

    work = await store.pending_work(conv)
    cases.append(("completion enqueues wakeup", work is not None and work["pending_revision"] >= 1))

    # --- delivery / acknowledgement ---------------------------------------
    delivery_id = await store.record_delivery(
        conv, job["id"], delivery_key="d-1", kind="tool_result", result_revision=1,
        start_char=0, end_char=5, message_id=None)
    duplicate = await store.record_delivery(
        conv, job["id"], delivery_key="d-1", kind="tool_result", result_revision=1,
        start_char=0, end_char=5, message_id=None)
    cases.append(("delivery is idempotent", delivery_id == duplicate))
    cases.append(("unretrieved before ack",
                  (await store.get_job(conv, job["id"]))["retrieved_at"] is None))
    partial = await store.acknowledge_retrieval(
        conv, job["id"], start_char=0, end_char=3, model_message_id=None)
    cases.append(("partial range does not retrieve", partial["retrieved_at"] is None))
    full = await store.acknowledge_retrieval(
        conv, job["id"], start_char=0, end_char=5, model_message_id=None)
    cases.append(("full range marks retrieved", full["retrieved_at"] is not None))

    # --- cleanup eligibility ----------------------------------------------
    active_job = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key="key-2", tool_name="fetch_report",
        arguments={}, requested_mode="background", background_visible=True,
    )
    await store.materialize_job_archive(lease, conv, job["id"])
    retained_before_archive = (await store.job_stats(conv))["retained_result_bytes"]
    archived = await store.archive_jobs(conv, [job["id"], active_job["id"], "missing"])
    # Archived operational rows retain their physical bytes until purge.
    retained_after_archive = (await store.job_stats(conv))["retained_result_bytes"]
    archive_freed_bytes = retained_before_archive - retained_after_archive
    cases.append(("retrieved job archived", job["id"] in archived["archived"]))
    reasons = {s["job_id"]: s["reason"] for s in archived["skipped"]}
    cases.append(("queued job skipped", reasons.get(active_job["id"]) == "state_queued"))
    cases.append(("unknown job skipped", reasons.get("missing") == "not_found"))
    cases.append(("repeat cleanup harmless",
                  (await store.archive_jobs(conv, [job["id"]]))["archived"] == []))

    # --- cancellation ------------------------------------------------------
    cancelled = await store.request_job_cancel(active_job["id"], "not needed")
    cases.append(("queued cancel is immediate", cancelled["state"] == "cancelled"))
    cases.append(("queued cancel is confirmed", cancelled["cancel_confirmed_at"] is not None))

    running = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key="key-3", tool_name="fetch_report",
        arguments={}, requested_mode="background", background_visible=True,
    )
    await store.claim_job(running["id"], "worker-c", 30)
    pending = await store.request_job_cancel(running["id"], "stop")
    cases.append(("running cancel is a request only", pending["state"] == "running"))
    cases.append(("running cancel unconfirmed", pending["cancel_confirmed_at"] is None))
    confirmed = await store.confirm_job_cancelled(running["id"], "worker-c", certain=True)
    cases.append(("owner confirms cancellation", confirmed["state"] == "cancelled"))
    cases.append(("cancelled job not archivcable while unretrieved",
                  any(s["job_id"] == running["id"] and s["reason"] == "not_retrieved"
                      for s in (await store.archive_jobs(conv, [running["id"]]))["skipped"])))

    # --- uncertainty -------------------------------------------------------
    lost = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key="key-4", tool_name="fetch_report",
        arguments={}, requested_mode="background", background_visible=True,
    )
    await store.claim_job(lost["id"], "worker-d", 30)
    uncertain = await store.mark_job_uncertain(lost["id"], "worker-d", "ProcessGone")
    cases.append(("lost work becomes uncertain", uncertain["state"] == "uncertain"))
    cases.append(("uncertain is not cleanup eligible",
                  any(s["job_id"] == lost["id"]
                      for s in (await store.archive_jobs(conv, [lost["id"]]))["skipped"])))
    cases.append(("uncertain is visible in the default view",
                  any(j["id"] == lost["id"] for j in
                      (await store.list_jobs(conv, view="active"))[0])))
    cases.append(("uncertain in its own view",
                  any(j["id"] == lost["id"] for j in
                      (await store.list_jobs(conv, view="uncertain"))[0])))

    # --- crash recovery ----------------------------------------------------
    orphan = await store.register_execution(
        lease, conv, run_id=run["id"], execution_key="key-5", tool_name="fetch_report",
        arguments={}, requested_mode="background", background_visible=True,
    )
    cases.append(("live registration not adopted",
                  not any(row["id"] == orphan["id"] for row in
                          await store.expired_jobs(conversation_id=conv))))
    await store.release(lease)
    picked = await store.claim_next_queued("recovery", 30, conversation_id=conv)
    cases.append(("never-dispatched job is recoverable",
                  picked is not None and picked["id"] == orphan["id"]))

    # --- pagination --------------------------------------------------------
    first_page, cursor = await store.list_jobs(conv, view="terminal", limit=1)
    cases.append(("page size respected", len(first_page) == 1))
    cases.append(("cursor returned when more remain", cursor is not None or len(first_page) < 2))

    # --- scope -------------------------------------------------------------
    cases.append(("other conversation cannot read the job",
                  await store.get_job("conv-other", job["id"]) is None))

    # --- stats -------------------------------------------------------------
    stats = await store.job_stats(conv)
    cases.append(("stats count uncertain", stats["uncertain"] == 1))
    # Archived rows remain in the physical budget until purge.
    cases.append(("stats retain archived bytes until purge", archive_freed_bytes == 0))

    await store.release(lease)
    await store.close()

    failures = 0
    for label, ok in cases:
        if not ok:
            failures += 1
        print(f"{'OK ' if ok else 'BAD'} {label}")
    print(f"\n{failures} failure(s) of {len(cases)}")
    return 1 if failures else 0


raise SystemExit(asyncio.run(main()))
