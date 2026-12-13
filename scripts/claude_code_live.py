"""Live check of api_style="claude_code" against a real Claude subscription.

Uses the Claude Code sign-in of this machine (or --auth keyring/environment) and spends
a little of the plan's allowance: about a dozen short turns on the chosen model. It
needs no Qdrant and no embeddings server (memory is off).

    python scripts/claude_code_live.py [--model haiku] [--auth login] [--keep]

Scenarios:
  0. The CLI this backend starts reports Claude's auto-compaction off, and the developer's
     own Claude Code settings files are unchanged by the whole run.
  1. A tool call is deferred, Perennial runs it, the same Claude session resumes.
  2. The Python process "restarts" between a pending tool call and its result: a new
     SDK and a new model instance resume the same Claude session from the record.
  3. Claude's session file is deleted: the next request seeds a new session from
     Perennial's transcript and the model still knows the earlier answer.
  4. Perennial compacts (small context window): the counter has learned Claude's token
     scale from the replies, the summary is stored locally, a new Claude session is
     seeded from it, and the model answers from the summary.
Every CLI start is checked to offer exactly the request's tools.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from perennial_agent import (
    AgentConfig,
    AgentSDK,
    ArchiveConfig,
    AsyncToolConfig,
    AttachmentConfig,
    ClaudeCodeSettings,
    DatabaseConfig,
    EndpointConfig,
    MemoryConfig,
    SDKConfig,
    ToolPending,
    ToolResult,
)
from perennial_agent.claude_code import ClaudeCodeModel, Turn, run_cli

SYSTEM = ("You are a stock assistant for a small warehouse. To find a stock level, call "
          "run_command with the command 'stock <product>'. Answer in one short sentence.")
STARTS: list[dict[str, Any]] = []


async def recording_runner(turn: Turn):
    record = {"resume": turn.options.resume, "prompt": turn.prompt is not None,
              "allowed": sorted(turn.options.allowed_tools), "offered": None}
    STARTS.append(record)
    async for message in run_cli(turn):
        if getattr(message, "subtype", None) == "init":
            record["offered"] = sorted(message.data.get("tools") or [])
        yield message


def build(root: Path, args: argparse.Namespace, *, context_window: int = 32768,
          run_command: Any = None) -> AgentSDK:
    root.mkdir(parents=True, exist_ok=True)
    endpoint = EndpointConfig(
        api_style="claude_code", model=args.model, timeout_seconds=300,
        claude_code=ClaudeCodeSettings(auth=args.auth, data_dir=str(root / "claude-code")))
    config = SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(root / "agent.db"), auto_migrate=True),
        model=endpoint,
        memory=MemoryConfig(enabled=False),
        agent=AgentConfig(context_window=context_window, max_output_tokens=1024,
                          summary_output_tokens=1500, safety_tokens=256, system_prompt=SYSTEM),
        attachments=AttachmentConfig(directory=str(root / "attachments")),
        archive=ArchiveConfig(directory=str(root / "archive")),
        async_tools=AsyncToolConfig(enabled=False))
    model = ClaudeCodeModel(endpoint, runner=recording_runner)
    return AgentSDK(config, model=model, run_command=run_command)


async def last_mode(sdk: AgentSDK, conversation: str) -> str:
    messages = await sdk.store.read_messages(conversation)
    assistant = [m for m in messages if m.role == "assistant"]
    return assistant[-1].raw.get("claude_code", {}).get("mode", "?")


def check(condition: bool, label: str) -> None:
    print(("  ok   " if condition else "  FAIL ") + label)
    if not condition:
        raise SystemExit(1)


async def scenario_0(root: Path, args: argparse.Namespace) -> None:
    print("0. Claude's auto-compaction is off for this backend's CLI only")
    import claude_agent_sdk as cc
    model = ClaudeCodeModel(EndpointConfig(
        api_style="claude_code", model=args.model,
        claude_code=ClaudeCodeSettings(auth=args.auth, data_dir=str(root / "claude-code"))))

    async def no_hook(*_: Any) -> dict:
        return {}

    options = model._options("Probe.", [], [], no_hook, 1000, cwd=root / "probe",
                             resume=None, persist=False)
    async with cc.ClaudeSDKClient(options) as client:
        usage = await client.get_context_usage()
    check(usage.get("isAutoCompactEnabled") is False,
          f"app CLI: auto-compaction enabled={usage.get('isAutoCompactEnabled')}")
    async with cc.ClaudeSDKClient(cc.ClaudeAgentOptions(model=args.model, tools=[],
            strict_mcp_config=True, env={"ENABLE_CLAUDEAI_MCP_SERVERS": "false"})) as client:
        mine = await client.get_context_usage()
    check(mine.get("isAutoCompactEnabled") is True,
          "a CLI started with your own settings still compacts (unchanged)")


def user_settings() -> dict[str, bytes | None]:
    folder = Path.home() / ".claude"
    return {name: (folder / name).read_bytes() if (folder / name).is_file() else None
            for name in ("settings.json", "settings.local.json")}


async def scenario_1(root: Path, args: argparse.Namespace) -> None:
    print("1. deferred tool call, resumed in the same session")
    calls: list[str] = []

    async def stock(arguments: dict, context: Any) -> ToolResult:
        calls.append(arguments["command"])
        return ToolResult("blue widgets: 42 units in warehouse B")

    async with build(root, args, run_command=stock) as sdk:
        STARTS.clear()
        result = await sdk.as_owner("me").run("one", "How many blue widgets do we have?",
                                              request_id="1")
        check(result.status == "completed", f"run completed: {result.content!r}")
        check("42" in result.content, "answer uses Perennial's tool result")
        check(calls and calls[0].startswith("stock"), f"Perennial ran the tool once: {calls}")
        check(len(STARTS) >= 2 and STARTS[1]["resume"] is not None and not STARTS[1]["prompt"],
              "second CLI start resumed the session without a prompt")
        check(await last_mode(sdk, "one") == "resumed", "final reply came from the resumed session")


async def pending(arguments: dict, context: Any) -> ToolPending:
    return ToolPending(external_job_id="stock-job-1", executor_ref="warehouse")


async def scenario_2(root: Path, args: argparse.Namespace) -> None:
    print("2. restart between a pending tool call and its result")
    async with build(root, args, run_command=pending) as sdk:
        result = await sdk.as_owner("me").run("two", "How many red gears do we have?", request_id="1")
        check(result.status == "waiting_tool", f"run waits on the tool: {result.status}")
    # A new process: new SDK, new model instance, same data folder.
    async with build(root, args, run_command=pending) as sdk:
        owner = sdk.as_owner("me")
        [waiting] = await owner.list_pending_tools("two")
        await owner.submit_tool_result("two", execution_key=waiting.execution_key,
                                       result=ToolResult("red gears: 17 units in warehouse A"),
                                       executor_ref="warehouse", completed_by="live-check")
        done = await owner.resume("two")
        check(done.status == "completed" and "17" in done.content, f"resumed answer: {done.content!r}")
        check(await last_mode(sdk, "two") == "resumed", "the Claude session survived the restart")


async def scenario_3(root: Path, args: argparse.Namespace) -> None:
    print("3. Claude's session file deleted")
    # The same execution profile as scenario 2, which wrote this conversation.
    async with build(root, args, run_command=pending) as sdk:
        messages = await sdk.store.read_messages("two")
        session = messages[-1].raw["claude_code"]["session_id"]
        removed = [path for path in Path.home().joinpath(".claude", "projects").glob(f"*/{session}.jsonl")]
        removed += list((root / "claude-code").glob(f"config/projects/*/{session}.jsonl"))
        for path in removed:
            path.unlink()
        check(bool(removed), f"deleted the session file ({len(removed)})")
        again = await sdk.as_owner("me").run("two", "Remind me: how many red gears, digits only?",
                                             request_id="2")
        check(again.status == "completed" and "17" in again.content, f"answer: {again.content!r}")
        check(await last_mode(sdk, "two") == "reseeded", "a new session was seeded from the transcript")


async def scenario_4(root: Path, args: argparse.Namespace) -> None:
    print("4. Perennial's own compaction, sized by the calibrated counter")
    filler = " ".join(["The warehouse log continues with routine entries."] * 120)
    # Its own database: a different context window is a different execution profile.
    async with build(root / "compaction", args, context_window=16384) as sdk:
        owner = sdk.as_owner("me")
        first = await owner.run("four", "Remember this: the vault code is 7342. " + filler,
                                request_id="1")
        check(first.status == "completed", f"turn 1: {first.status} {first.reason or ''}")
        index = 1
        while (await sdk.store.conversation("four"))["summary_id"] is None and index < 20:
            index += 1
            page = await owner.run("four", f"Log page {index}. " + filler, request_id=str(index))
            check(page.status == "completed", f"turn {index}: {page.status} {page.reason or ''}")
        conversation = await sdk.store.conversation("four")
        check(conversation["summary_id"] is not None, f"Perennial stored its own summary (turn {index})")
        scale = sdk.model.token_counter.scale
        check(scale < 0.6, f"the counter learned Claude's scale: {scale:.2f} of the byte estimate")
        answer = await owner.run("four", "What is the vault code? Digits only.", request_id="final")
        check("7342" in answer.content, f"answer from the summary: {answer.content!r}")
        check(await last_mode(sdk, "four") in {"seeded", "resumed"}, "replies after compaction recorded")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--auth", default="login", choices=["login", "keyring", "environment"])
    parser.add_argument("--keep", action="store_true", help="keep the data folder")
    args = parser.parse_args()
    if not os.environ.get("PERENNIAL_BLOB_KEYS"):
        # The data folder is thrown away after the run, so a one-off key is enough.
        from perennial_agent.blobcrypt import Keyring
        os.environ["PERENNIAL_BLOB_KEYS"] = "live:" + Keyring.generate_key()
    root = Path(tempfile.gettempdir()) / "perennial-claude-code-live"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    before = user_settings()
    try:
        for scenario in (scenario_0, scenario_1, scenario_2, scenario_3, scenario_4):
            await scenario(root, args)
        check(user_settings() == before, "your Claude Code settings files are unchanged")
        mismatched = [s for s in STARTS if s["offered"] is not None and s["offered"] != s["allowed"]]
        check(not mismatched, f"every CLI start offered exactly our tools ({len(STARTS)} starts)")
        print("all scenarios passed")
        return 0
    finally:
        if args.keep:
            print("data kept in", root)
        else:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
