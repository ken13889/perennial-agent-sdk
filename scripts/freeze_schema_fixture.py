"""Freeze a populated database of one SDK revision as an upgrade-test fixture.

Run it against the checkout of the revision being frozen, before the schema changes:

    git worktree add ../sdk-old <commit>
    python scripts/freeze_schema_fixture.py --sdk-root ../sdk-old \
        --sqlite-out tests/fixtures/schema<N>.sqlite.sql
    python scripts/freeze_schema_fixture.py --sdk-root ../sdk-old \
        --postgres-url postgresql+psycopg://user:pass@host/empty_db
    pg_dump --inserts --no-owner --no-privileges empty_db > tests/fixtures/schema<N>.postgres.sql

The data is written by that revision's own public API: one finished conversation, one
conversation waiting on an external tool result, and the events both produced.
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path


async def populate(url: str) -> int:
    from continuum_agent import AgentConfig, Completion, DatabaseConfig, EmbeddingConfig, MemoryConfig, SDKConfig
    from continuum_agent.migrations import HEAD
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
    return HEAD


# A 1x1 PNG. Upgrade tests recreate its blob from these bytes: a SQL dump holds no blobs.
FIXTURE_IMAGE = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cf000000030101005d0e6d5e0000000049454e44ae426082")


async def populate_timelines(sdk, config) -> None:
    """Revision 24 and later: a conversation timeline with text, an image file and its
    description, an answer, and a closed call session with its summaries."""
    from continuum_agent.store import Store
    from continuum_agent.timeline import Part, Timelines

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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk-root", required=True, type=Path, help="Checkout of the revision to freeze.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--sqlite-out", type=Path, help="Write a SQLite SQL dump here.")
    target.add_argument("--postgres-url", help="Populate this empty PostgreSQL database; dump it with pg_dump.")
    args = parser.parse_args()
    root = args.sdk_root.resolve()
    sys.path[:0] = [str(root / "src"), str(root)]
    if args.postgres_url:
        print("revision", asyncio.run(populate(args.postgres_url)))
        return 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        database = Path(directory) / "fixture.db"
        revision = asyncio.run(populate("sqlite:///" + database.as_posix()))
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
