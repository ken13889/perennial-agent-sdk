"""Freeze a populated database of one SDK revision as an upgrade-test fixture.

Run it against the checkout of the revision being frozen, before the schema changes (the
data is written through the public API, so a checkout older than the ``ToolHook`` API, from
revision 34 on, needs the earlier version of this script):

    git worktree add ../sdk-old <commit>
    python scripts/freeze_schema_fixture.py --sdk-root ../sdk-old \
        --sqlite-out tests/fixtures/schema<N>.sqlite.sql
    python scripts/freeze_schema_fixture.py --sdk-root ../sdk-old \
        --postgres-url postgresql+psycopg://user:pass@host/empty_db
    pg_dump --inserts --no-owner --no-privileges empty_db > tests/fixtures/schema<N>.postgres.sql

pg_dump 17.6 and later write psql-only lines (backslash-restrict and -unrestrict); remove
them, since the tests run the dump through the driver, not psql.

The data is written by that revision's own public API: one finished conversation, one
conversation waiting on an external tool result, and the events both produced. Later
revisions add the timeline record (24) and, from 25, a fork, a compacted conversation
whose summarized messages are archived, a run waiting on an authorization with a queued
request carrying a file, and stored Responses with a branch. A SQL dump holds no blobs:
pass ``--archive-out`` to keep the archive segments (sealed with the test key).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

# The key the SDK's tests use (tests/conftest.py): archive segments are sealed with it.
os.environ.setdefault("PERENNIAL_BLOB_KEYS", "test:" + "A" * 43)


async def populate(url: str, work: Path) -> int:
    # Files and archive segments go to the default relative directories, under `work`:
    # the infrastructure identity recorded in the database stays the one the tests use.
    home = Path.cwd()
    os.chdir(work)
    try:
        return await _populate(url)
    finally:
        os.chdir(home)


async def _populate(url: str) -> int:
    from perennial_agent import (
        AgentConfig,
        Completion,
        DatabaseConfig,
        EmbeddingConfig,
        MemoryConfig,
        SDKConfig,
    )
    from perennial_agent.migrations import HEAD
    from tests.helpers import ScriptedModel
    from tests.orch import PendingExecutor, build_then_answer, make_sdk

    config = SDKConfig(
        database=DatabaseConfig(url=url, auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, chunk_chars=400, overlap_chars=40, retry_base_seconds=0),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000, summary_output_tokens=2000, safety_tokens=100),
    )
    async with make_sdk(config, ScriptedModel([Completion("hello from the old revision")])) as sdk:
        done = await sdk.as_owner("fixture-owner").run("done", "say hello", request_id="fixture-r1")
        assert done.status == "completed", done
    async with make_sdk(config, build_then_answer(), partition="builder",
                        run_command=PendingExecutor()) as sdk:
        waiting = await sdk.as_owner("fixture-owner").run("waiting", "build the image", request_id="fixture-r2")
        assert waiting.status == "waiting_tool", waiting
        if HEAD >= 24:
            await populate_timelines(sdk, config)
    if HEAD >= 25:
        await populate_revision25(config)
    if HEAD >= 29:
        await populate_vendors(config)
    return HEAD


# A 1x1 PNG. Upgrade tests recreate its blob from these bytes: a SQL dump holds no blobs.
FIXTURE_IMAGE = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cf000000030101005d0e6d5e0000000049454e44ae426082")


async def populate_timelines(sdk, config) -> None:
    """Revision 24 and later: a conversation timeline with text, an image file and its
    description, an answer, and a closed call session with its summaries."""
    from perennial_agent.store import Store
    from perennial_agent.timeline import Part, Timelines

    image = await sdk.as_owner("fixture-owner").upload_file(
        FIXTURE_IMAGE, filename="pixel.png", media_type="image/png")
    store = Store(config.database)
    try:
        owner = Timelines(store).as_owner("fixture-owner")
        await owner.create("conv-fixture", "multi", title="Fixture conversation")
        await owner.append("conv-fixture", "user", [Part.of_text("hello timeline")], client_ref="m:1")
        await owner.append("conv-fixture", "user", [Part.of_text("a picture"), Part("image", file_id=image["id"])],
                           client_ref="m:2")
        await owner.put_derivation("conv-fixture", "description", "one white pixel", producer="fixture",
                                   seq=2, part=1)
        await owner.append("conv-fixture", "model", [Part.of_text("nice pixel")], client_ref="m:3")
        await owner.open_session("conv-fixture", "call-fixture", client_ref="call:1")
        await owner.append("call-fixture", "user", [Part.of_text("spoken hello", spoken=True)], client_ref="m:4")
        await owner.close("call-fixture")
        await owner.put_derivation("call-fixture", "summary_short", "a short call", producer="fixture")
        await owner.put_derivation("call-fixture", "summary_detailed", "a short call, in detail", producer="fixture")
    finally:
        await store.close()


async def populate_revision25(config) -> None:
    """Revision 25 and later: everything an upgrade must carry beyond plain turns."""
    from sqlalchemy import update

    from perennial_agent import Completion, FileRef, ToolDecision, ToolHook
    from perennial_agent import schema as s
    from perennial_agent.responses import Principal, ResponsesService
    from tests.helpers import ScriptedModel, tool_completion
    from tests.orch import make_sdk

    # A fork of the finished conversation, with a turn of its own.
    async with make_sdk(config, ScriptedModel([Completion("the fork answers")])) as sdk:
        owner = sdk.as_owner("fixture-owner")
        await owner.fork_conversation("done", "forked")
        forked = await owner.run("forked", "continue on the fork", request_id="fixture-r3")
        assert forked.status == "completed", forked

    # A conversation compacted mid-run, whose summarized messages are then archived (its
    # messages are aged; its events stay hot).
    compacting = config.model_copy(update={"agent": config.agent.model_copy(update={
        "context_window": 9000, "compaction_ratio": 0.6, "summary_output_tokens": 1800})})
    rounds = {"n": 0}

    async def execute(arguments, context):
        rounds["n"] += 1
        return ("zircon-first-result " if rounds["n"] == 1 else "latest-round-content ") * 550
    model = ScriptedModel([
        tool_completion("run_command", {"command": "first"}, "a", reasoning="an early thought"),
        tool_completion("run_command", {"command": "second"}, "b"),
        tool_completion("run_command", {"command": "third"}, "c"),
        tool_completion("run_command", {"command": "fourth"}, "d"),
        tool_completion("run_command", {"command": "fifth"}, "e"),
        Completion("all done")])
    async with make_sdk(compacting, model, partition="compacting", run_command=execute) as sdk:
        long = await sdk.as_owner("fixture-owner").run("long", "Implement and verify the task",
                                                       request_id="fixture-r4")
        assert long.status == "completed", long
        status = await sdk.as_owner("fixture-owner").status("long")
        assert status["summary_until"], status
        # Archived: what the second-last summary covers (revision 26), so two compactions.
        for table in (s.run_items, s.events):
            await sdk.store.call(lambda c, table=table: c.execute(update(table).where(
                table.c.conversation_id == "long").values(created_at=1)))
        archived = await sdk.as_system().archive("long")
        assert any(r.get("stream") == "messages" for r in archived), archived

    # A run waiting on an authorization, and a queued request with a file behind it.
    class Defer(ToolHook):
        id = "fixture.defer"

        async def before(self, request):
            return ToolDecision.defer("approval needed")
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "deploy"}, "deploy")]),
                        partition="guarded", run_command=lambda a, c: "deployed",
                        tool_hooks=[Defer()]) as sdk:
        owner = sdk.as_owner("fixture-owner")
        guarded = await owner.run("guarded", "deploy the site", request_id="fixture-r5")
        assert guarded.status == "waiting_authorization", guarded
        notes = await owner.upload_file(b"release notes: synthetic", filename="notes.txt", media_type="text/plain")
        await owner.enqueue("guarded", "then summarize the notes", request_id="fixture-r6",
                            attachments=[FileRef(notes["id"])], when_busy="queue")

    # Stored Responses: a chain, and a branch from its first response.
    async with make_sdk(config, ScriptedModel([Completion("first response"), Completion("second response"),
                                               Completion("branch response")])) as sdk:
        service = ResponsesService(sdk)
        try:
            principal = Principal("fixture-owner")
            first = await service.create(principal, {"model": "perennial-local", "input": "first question"})
            await service.create(principal, {"model": "perennial-local", "input": "second question",
                                             "previous_response_id": first["id"]})
            await service.create(principal, {"model": "perennial-local", "input": "branch question",
                                             "previous_response_id": first["id"]})
        finally:
            await service.close()

    # The infrastructure identity names this machine's blob directories. A fixture is
    # loaded on other machines, where it binds on first start like a new database.
    from perennial_agent.store import Store
    store = Store(config.database)
    try:
        await store.call(lambda c: c.execute(update(s.sdk_state).values(infrastructure=None)))
    finally:
        await store.close()


async def populate_vendors(config) -> None:
    """Revision 29 and later: a vendor with a sealed key and a model. The upgrade tests
    open the key with the same master key."""
    from perennial_agent import Perennial, SecretBox
    from perennial_agent.blobcrypt import Keyring

    box = SecretBox(Keyring({"fixture": b"f" * 32}, "fixture"))
    async with Perennial(config, secrets=box) as platform:
        await platform.vendors.add("fixture-vendor", base_url="https://api.example.com/v1")
        await platform.vendors.add_key("fixture-vendor", "main", "sk-fixture-not-a-real-key")
        await platform.vendors.set_model("fixture-vendor", "fixture-model", context_window=32768)


def keep_archive(work: Path, out: Path | None) -> None:
    if out is None:
        return
    if out.exists():
        shutil.rmtree(out)
    source = work / "archive"
    if source.exists():
        shutil.copytree(source, out)
    else:
        out.mkdir(parents=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk-root", required=True, type=Path, help="Checkout of the revision to freeze.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--sqlite-out", type=Path, help="Write a SQLite SQL dump here.")
    target.add_argument("--postgres-url", help="Populate this empty PostgreSQL database; dump it with pg_dump.")
    parser.add_argument("--archive-out", type=Path, help="Copy the archive segments (revision 25 and later) here.")
    args = parser.parse_args()
    root = args.sdk_root.resolve()
    sys.path[:0] = [str(root / "src"), str(root)]
    if args.postgres_url:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            print("revision", asyncio.run(populate(args.postgres_url, Path(directory))))
            keep_archive(Path(directory), args.archive_out)
        return 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        database = Path(directory) / "fixture.db"
        revision = asyncio.run(populate("sqlite:///" + database.as_posix(), Path(directory)))
        keep_archive(Path(directory), args.archive_out)
        conn = sqlite3.connect(database)
        try:
            dump = "\n".join(conn.iterdump()) + "\n"
        finally:
            conn.close()
    args.sqlite_out.write_text(dump, encoding="utf-8", newline="\n")
    print("revision", revision, "->", args.sqlite_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
