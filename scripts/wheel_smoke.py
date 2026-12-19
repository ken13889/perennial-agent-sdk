"""Validate an installed wheel outside the source checkout.

Run this with the wheel environment's interpreter, from a directory that is not the
repository root, so an installed package is the only import candidate.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkout", type=pathlib.Path, required=True)
    args = parser.parse_args()
    checkout = args.checkout.resolve()

    # A clean wheel environment has no service configuration. The smoke only creates and
    # closes a throwaway database, so a synthetic sealing key is enough.
    os.environ.setdefault("PERENNIAL_BLOB_KEYS", "test:" + "A" * 43)

    import perennial_agent
    from perennial_agent import (
        TOOL_SCHEMAS,
        AgentConfig,
        AgentSDK,
        DatabaseConfig,
        ExternalSignal,
        GenerationHooks,
        LifecycleHooks,
        SDKConfig,
        ToolHooks,
        ToolPending,
    )
    from perennial_agent.responses import ResponsesConfig, create_responses_app
    from perennial_agent.store import Store

    # The orchestration surface and the optional ASGI adapter must ship in the wheel and
    # import without any extra dependency.
    assert ToolPending("job").external_job_id == "job"
    assert ExternalSignal(event_id="e", event_type="timer.triggered", source="s").digest()
    assert ToolHooks().timeout_seconds == LifecycleHooks().timeout_seconds == 5.0
    assert ResponsesConfig().models and callable(create_responses_app)

    origin = pathlib.Path(perennial_agent.__file__).resolve()
    if origin.is_relative_to(checkout):
        raise SystemExit(f"wheel smoke imported the checkout source: {origin}")
    names = [schema["function"]["name"] for schema in TOOL_SCHEMAS]
    assert names == [
        "search_history", "read_history", "read_tool_result", "run_command", "execute_skill",
    ], names
    assert any("execution_mode" in json.dumps(schema) for schema in TOOL_SCHEMAS)

    from importlib.resources import files
    prompt = files("perennial_agent").joinpath("prompts/vscode_summary.txt").read_text(
        encoding="utf-8")
    assert prompt.strip()
    page = files("perennial_agent").joinpath("web/index.html").read_text(encoding="utf-8")
    assert page.strip()
    from perennial_agent import migrations
    assert isinstance(migrations.HEAD, int) and migrations.HEAD >= migrations.OLDEST_UPGRADABLE
    from perennial_agent import ContextAwareExecutionAdapter, GlobalEventPage, QueuedRequestReceipt
    assert GlobalEventPage([], None).coverage == "complete"
    assert QueuedRequestReceipt("c", "r", 1, "queued_behind_run").run_id is None
    assert ContextAwareExecutionAdapter is not None

    async def check() -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = SDKConfig(
                database=DatabaseConfig(url="sqlite:///" + str(pathlib.Path(directory) / "smoke.db"),
                                        auto_migrate=True),
                agent=AgentConfig(),  # type: ignore[call-arg]
            )
            store = Store(config.database)
            try:
                await store.migrate()
                await store.check_schema()
            finally:
                await store.close()
        sdk = AgentSDK(config, generation_hooks=GenerationHooks())
        try:
            await sdk.close()
        finally:
            await sdk.close()

    asyncio.run(check())
    print(json.dumps({"wheel_smoke": "ok", "origin": str(origin)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
