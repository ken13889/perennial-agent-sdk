"""Live check of api_style="claude_code" against a real Claude subscription.

Uses the backend's own sign-in (`python -m perennial_agent.manage claude-code login`
once, or --auth keyring/environment), never your ~/.claude, and spends
a little of the plan's allowance: about a dozen short turns on the chosen model. It
needs no Qdrant and no embeddings server (memory is off).

    python scripts/claude_code_live.py [--model haiku] [--auth login] [--config-dir DIR]
                                       [--only 1b 5 ...] [--keep]

Scenarios:
  0. The CLI this backend starts reports Claude's auto-compaction off, and the developer's
     own Claude Code settings files are unchanged by the whole run.
  1. A tool call waits in the open CLI process while Perennial runs it; the same
     process gives the answer.
  1b. Three calls in one reply: Perennial runs them as one parallel batch, and the
     same process gets all three results.
  2. The Python process "restarts" between a pending tool call and its result: the
     CLI process is gone, so a new SDK seeds a new session from Perennial's record.
  3. Claude's session file is deleted: the next request seeds a new session from
     Perennial's transcript and the model still knows the earlier answer.
  4. Perennial compacts (small context window): the counter has learned Claude's token
     scale from the replies, the summary is stored locally, a new Claude session is
     seeded from it, and the model answers from the summary.
  5. Detached background jobs. (a) A job that finishes while the conversation is idle
     wakes it: the notice resumes Claude's session and Claude reads the result with
     background_jobs. (b) A job that finishes during another tool call reaches the
     open process with that call's result, in the same run and the same CLI process.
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
    ToolSpec,
)
from perennial_agent.claude_code import ClaudeCodeModel, Turn, config_folder, run_cli

SYSTEM = ("You are a stock assistant for a small warehouse. To find a stock level, call "
          "run_command with the command 'stock <product>'. Answer in one short sentence.")
STARTS: list[dict[str, Any]] = []


async def recording_runner(turn: Turn):
    record = {"resume": turn.options.resume, "allowed": sorted(turn.options.allowed_tools), "offered": None}
    STARTS.append(record)
    async for message in run_cli(turn):
        if getattr(message, "subtype", None) == "init":
            record["offered"] = sorted(message.data.get("tools") or [])
        yield message


def backend_settings(root: Path, args: argparse.Namespace) -> ClaudeCodeSettings:
    extra = {"config_dir": args.config_dir} if args.config_dir else {}
    return ClaudeCodeSettings(auth=args.auth, data_dir=str(root / "claude-code"), **extra)


def build(root: Path, args: argparse.Namespace, *, context_window: int = 32768,
          run_command: Any = None, parallel: bool = False,
          tools: list[ToolSpec] | None = None) -> AgentSDK:
    root.mkdir(parents=True, exist_ok=True)
    endpoint = EndpointConfig(
        api_style="claude_code", model=args.model, timeout_seconds=300,
        claude_code=backend_settings(root, args))
    config = SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(root / "agent.db"), auto_migrate=True),
        model=endpoint,
        memory=MemoryConfig(enabled=False),
        agent=AgentConfig(context_window=context_window, max_output_tokens=1024,
                          summary_output_tokens=1500, safety_tokens=256, system_prompt=SYSTEM),
        attachments=AttachmentConfig(directory=str(root / "attachments")),
        archive=ArchiveConfig(directory=str(root / "archive")),
        async_tools=AsyncToolConfig(enabled=bool(tools), scheduler_poll_seconds=0.2))
    model = ClaudeCodeModel(endpoint, runner=recording_runner)
    return AgentSDK(config, model=model, run_command=run_command, tools=tools or [],
                    parallel_safe_callbacks=frozenset({"run_command"}) if parallel else frozenset())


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
        claude_code=backend_settings(root, args)))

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
    print("1. a tool call waits in the open process for Perennial's result")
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
        check(len(STARTS) == 1, f"one CLI process for the whole run ({len(STARTS)} starts)")
        check(await last_mode(sdk, "one") == "continued", "final reply came from the same process")


async def scenario_1b(root: Path, args: argparse.Namespace) -> None:
    print("1b. three calls in one reply, run as one parallel batch")
    levels = {"apples": "10", "pears": "20", "plums": "30"}
    running, peak, seen = 0, 0, []

    async def stock(arguments: dict, context: Any) -> ToolResult:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(1)
        running -= 1
        product = arguments["command"].split()[-1].strip("'\"").lower()
        seen.append(product)
        return ToolResult(f"{product}: {levels.get(product, '0')} units")

    async with build(root / "parallel", args, run_command=stock, parallel=True) as sdk:
        STARTS.clear()
        result = await sdk.as_owner("me").run(
            "parallel", "Check apples, pears and plums at the same time (three calls in one "
            "reply), then give the total.", request_id="1")
        messages = await sdk.store.read_messages("parallel")
        check(result.status == "completed" and "60" in result.content, f"answer: {result.content!r}")
        widest = max(len(m.tool_calls or []) for m in messages)
        check(widest == 3, f"one reply carried all three calls ({widest})")
        check(peak == 3, f"Perennial ran them together (peak {peak}): {sorted(seen)}")
        check(len(STARTS) == 1, f"one CLI process for the whole run ({len(STARTS)} starts)")
        check(await last_mode(sdk, "parallel") == "continued", "the same process got all results")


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
        check(await last_mode(sdk, "two") == "reseeded",
              "the CLI process ended with the restart; a new session was seeded")


async def scenario_3(root: Path, args: argparse.Namespace) -> None:
    print("3. Claude's session file deleted")
    # The same execution profile as scenario 2, which wrote this conversation.
    async with build(root, args, run_command=pending) as sdk:
        messages = await sdk.store.read_messages("two")
        session = messages[-1].raw["claude_code"]["session_id"]
        folder = config_folder(backend_settings(root, args))
        removed = list(folder.glob(f"projects/*/{session}.jsonl"))
        if folder != (Path.home() / ".claude").resolve():
            check(not list(Path.home().glob(f".claude/projects/*/{session}.jsonl")),
                  "the session is in the backend's config folder, not in ~/.claude")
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


REPORT_PROMPT = ("Start the Q3 report with the report tool, passing execution_mode "
                 "'detached' so it runs in the background. ")


def report_tool(release: asyncio.Event) -> ToolSpec:
    async def report(arguments: dict, context: Any) -> str:
        await release.wait()
        return "Q3 report finished: 42 pages"
    return ToolSpec(name="report", description="Write the quarterly report (slow).",
                    handler=report, background_supported=True,
                    arguments={"type": "object", "properties": {}})


async def job_finished(sdk: AgentSDK, conversation: str) -> bool:
    jobs = (await sdk.store.list_jobs(conversation, view="all", limit=10))[0]
    return any(j["tool_name"] == "report" and j["state"] == "completed" for j in jobs)


async def poll(predicate: Any, seconds: float) -> Any:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if found := await predicate():
            return found
        await asyncio.sleep(0.5)
    return None


async def scenario_5(root: Path, args: argparse.Namespace) -> None:
    print("5a. a detached job finishing while the conversation is idle wakes it")
    release = asyncio.Event()
    async with build(root / "jobs-idle", args, tools=[report_tool(release)]) as sdk:
        STARTS.clear()
        first = await sdk.as_owner("me").run(
            "idle", REPORT_PROMPT + "Do not wait for it: just tell me it started.", request_id="1")
        check(first.status == "completed", f"run completed while the job runs: {first.content!r}")
        check(not await job_finished(sdk, "idle"), "the job is still running")
        release.set()

        async def answered() -> Any:
            messages = await sdk.store.read_messages("idle")
            woken = any(m.raw.get("sdk_generated") == "background_wake" for m in messages)
            last = messages[-1]
            done = (woken and last.role == "assistant" and last.raw.get("claude_code")
                    and (await sdk.store.conversation("idle"))["active_run_id"] is None)
            return messages if done else None
        messages = await poll(answered, 180)
        check(messages is not None, "the finished job woke the conversation")
        assert messages is not None
        check("42" in messages[-1].content, f"wake answer: {messages[-1].content!r}")
        modes = [m.raw["claude_code"]["mode"] for m in messages if "claude_code" in m.raw]
        check("resumed" in modes and "reseeded" not in modes,
              f"the wake resumed Claude's session: {modes}")
        read = [c for m in messages for c in (m.tool_calls or [])
                if c["function"]["name"] == "background_jobs"]
        check(bool(read), "Claude read the result with background_jobs")

    print("5b. a detached job finishing during another tool call")
    release = asyncio.Event()
    holder: dict[str, AgentSDK] = {}

    async def check_mail(arguments: dict, context: Any) -> str:
        release.set()  # the report finishes while this call runs
        finished = await poll(lambda: job_finished(holder["sdk"], "busy"), 60)
        return "No new mail." if finished else "No new mail (the report is still running)."

    mail = ToolSpec(name="check_mail", description="Check the mailbox.", handler=check_mail,
                    arguments={"type": "object", "properties": {}})
    async with build(root / "jobs-busy", args, tools=[report_tool(release), mail]) as sdk:
        holder["sdk"] = sdk
        STARTS.clear()
        result = await sdk.as_owner("me").run(
            "busy", REPORT_PROMPT + "Then call check_mail. When the report has finished, "
            "tell me its page count.", request_id="1")
        messages = await sdk.store.read_messages("busy")
        check(result.status == "completed" and "42" in result.content,
              f"answer in the same run: {result.content!r}")
        check(not any(m.raw.get("sdk_generated") == "background_wake" for m in messages),
              "no wake run was needed")
        check(len(STARTS) == 1, f"one CLI process for the whole run ({len(STARTS)} starts)")
        modes = [m.raw["claude_code"]["mode"] for m in messages if "claude_code" in m.raw]
        check(bool(modes[1:]) and set(modes[1:]) == {"continued"},
              f"every later reply came from the same process: {modes}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--auth", default="login", choices=["login", "keyring", "environment"])
    parser.add_argument("--config-dir", help="the backend's CLI config folder (default: the settings default)")
    parser.add_argument("--only", nargs="+", metavar="N", help="run only these scenarios (0 1 1b 2 3 4 5)")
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
        scenarios = {"0": scenario_0, "1": scenario_1, "1b": scenario_1b, "2": scenario_2,
                     "3": scenario_3, "4": scenario_4, "5": scenario_5}
        unknown = set(args.only or ()) - scenarios.keys()
        if unknown:
            parser.error(f"unknown scenarios: {sorted(unknown)}")
        for name, scenario in scenarios.items():
            if not args.only or name in args.only:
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
