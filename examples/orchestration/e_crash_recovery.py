"""Example E: terminate a worker between tool dispatch and completion, then recover.

Two real operating-system processes share one database file.

* Scenario 1 — the executor *accepted* the job and the worker is killed right after the
  SDK persisted the reference. Recovery is clean: another process receives the result and
  resumes. The command ran once.
* Scenario 2 — the worker is killed *while* the command was in flight and before any
  reference existed. Nobody knows whether it ran, so the SDK refuses to run it again: the
  run needs recovery, and the application supplies the known outcome with ``resolve_tool``.

    python examples/orchestration/e_crash_recovery.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ScriptedModel,
    make_config,
    make_worker,
    scratch_directory,
    tool_call,
)

from continuum_agent import Completion, RecoveryRequired, ToolPending, ToolResult  # noqa: E402

LEDGER = "ledger.txt"  # the "outside world": every real execution appends one line


def record_execution(directory: Path, line: str) -> None:
    with (directory / LEDGER).open("a") as ledger:
        ledger.write(line + "\n")


def source_root() -> Path:
    return Path(sys.modules["continuum_agent"].__file__ or "").resolve().parent.parent


def make_executor(directory: Path, scenario: str, *, inject_crash: bool = True):
    async def run_command(arguments: dict, context) -> ToolPending:
        record_execution(directory, f"{scenario}:{context.idempotency_key[:8]}")
        if inject_crash and scenario == "crash-in-flight":
            os._exit(17)
        return ToolPending(external_job_id="job-42", executor_ref="gateway")
    return run_command


async def worker_process(directory: Path, scenario: str) -> None:
    """Dies abruptly, with the same logical executor registered by its successor."""
    run_command = make_executor(directory, scenario)
    model = ScriptedModel([tool_call("run_command", {"command": "deploy"})])
    sdk = make_worker(make_config(directory), model, run_command=run_command)
    await sdk.__aenter__()
    result = await sdk.as_owner("example-user").run(scenario, "Deploy it.", history_search=False)
    print(f"[child] {scenario}: {result.status}", flush=True)
    os._exit(0 if result.status == "waiting_tool" else 1)  # simulate sudden death


async def let_dead_leases_expire(sdk) -> None:
    """Fast-forward the passage of time.

    A dead worker's conversation lease (``lease_ttl``) and execution lease expire on their
    own after their TTLs, and only then may another process take over. The example
    expires them directly instead of sleeping; production code just waits.
    """
    from sqlalchemy import update

    from continuum_agent import schema
    await sdk.store.call(lambda conn: (
        conn.execute(update(schema.leases).values(expires_at=0)),
        conn.execute(update(schema.async_jobs).values(lease_until=0))))


async def spawn(directory: Path, scenario: str) -> int:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(source_root()), env.get("PYTHONPATH", "")])
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(HERE / "e_crash_recovery.py"), "worker", str(directory), scenario,
        env=env)
    return await process.wait()


async def main() -> dict:
    directory = scratch_directory()
    facts: dict = {}
    ledger = directory / LEDGER

    # ---- scenario 1: died after the executor accepted the job -----------------------
    facts["exit_1"] = await spawn(directory, "crash-after-accept")
    async with make_worker(make_config(directory),
                           ScriptedModel([Completion("Deployed successfully.")]),
                           run_command=make_executor(directory, "crash-after-accept", inject_crash=False)) as sdk:
        pending = (await sdk.as_owner("example-user").list_pending_tools("crash-after-accept"))[0]
        await sdk.as_owner("example-user").submit_tool_result("crash-after-accept", execution_key=pending.execution_key,
                                     result="deployed v2", executor_ref="gateway")
        result = await sdk.as_owner("example-user").resume("crash-after-accept")
        facts["recovered_1"] = result.content
    print("scenario 1 ->", facts["recovered_1"])

    # ---- scenario 2: died with the command in flight ----------------------------------
    facts["exit_2"] = await spawn(directory, "crash-in-flight")
    model = ScriptedModel([Completion("Understood: the deploy ran.")])
    async with make_worker(make_config(directory), model,
                           run_command=make_executor(directory, "crash-in-flight", inject_crash=False)) as sdk:
        await let_dead_leases_expire(sdk)
        try:
            await sdk.as_owner("example-user").resume("crash-in-flight")
        except RecoveryRequired as error:
            facts["refused_to_rerun"] = True
            # The application checks its own system of record and supplies the truth.
            await sdk.as_owner("example-user").resolve_tool("crash-in-flight", error.execution_key,
                                   ToolResult("deploy v2 confirmed by the release log"))
        result = await sdk.as_owner("example-user").resume("crash-in-flight")
        facts["recovered_2"] = result.content
    print("scenario 2 ->", facts["recovered_2"])

    lines = ledger.read_text().splitlines()
    facts["executions"] = {line.split(":")[0]: lines.count(line) for line in lines}
    print("real executions:", facts["executions"])
    return facts


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "worker":
        asyncio.run(worker_process(Path(sys.argv[2]), sys.argv[3]))
    else:
        asyncio.run(main())
