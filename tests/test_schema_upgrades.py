"""Upgrades of real older databases, refusals that change nothing, and the schema-change guard."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from perennial_agent import ALL_PARTITIONS, Completion, ConfigurationError, ToolResult, migrations
from perennial_agent import schema as s
from perennial_agent.blobcrypt import Keyring
from perennial_agent.secretbox import SecretBox
from perennial_agent.store import Store
from perennial_agent.vendors import Vendors
from tests.helpers import ScriptedModel
from tests.orch import PendingExecutor, make_sdk

FIXTURES = Path(__file__).parent / "fixtures"
HEAD_RECORD = Path(__file__).parent / "contracts" / "schema_head.json"


def schema_fingerprint() -> dict[str, str]:
    """Digest of the packaged schema's DDL per dialect, independent of any database."""
    result = {}
    for name, dialect in (("sqlite", sqlite.dialect()), ("postgresql", postgresql.dialect())):
        statements = []
        for table in s.metadata.sorted_tables:
            statements.append(str(CreateTable(table).compile(dialect=dialect)).strip())
            statements.extend(sorted(str(CreateIndex(index).compile(dialect=dialect)) for index in table.indexes))
        result[name] = hashlib.sha256("\n".join(statements).encode()).hexdigest()
    return result


def load_sqlite_fixture(config, revision: int) -> None:
    path = config.database.url.removeprefix("sqlite:///")
    conn = sqlite3.connect(path)
    try:
        conn.executescript((FIXTURES / f"schema{revision}.sqlite.sql").read_text(encoding="utf-8"))
    finally:
        conn.close()


def snapshot(conn):
    names = sorted(inspect(conn).get_table_names())
    return [(name, [c["name"] for c in inspect(conn).get_columns(name)],
             sorted(map(tuple, conn.exec_driver_sql('SELECT * FROM "' + name + '"')), key=repr)) for name in names]


def test_schema_changes_come_with_a_revision_and_an_upgrade_step():
    recorded = json.loads(HEAD_RECORD.read_text(encoding="utf-8"))
    assert recorded == {"revision": migrations.HEAD, **schema_fingerprint()}, (
        "The packaged schema changed. Freeze tests/fixtures/schema<old>.*.sql from the previous commit "
        "(scripts/freeze_schema_fixture.py), bump migrations.HEAD, add UPGRADES[HEAD], then record the "
        "new revision and fingerprint in tests/contracts/schema_head.json.")
    for revision in range(migrations.OLDEST_UPGRADABLE, migrations.HEAD):
        for dialect in ("sqlite", "postgres"):
            assert (FIXTURES / f"schema{revision}.{dialect}.sql").is_file(), (revision, dialect)


@pytest.mark.parametrize("revision", [22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35])
async def test_older_database_written_by_that_revision_upgrades_and_keeps_working(config, revision):
    load_sqlite_fixture(config, revision)
    await exercise_upgraded_database(config, revision)


async def exercise_upgraded_database(config, revision):
    """Shared by the SQLite test and the PostgreSQL integration test. Every fixture holds
    the same scenario: a finished conversation and one waiting on an external build."""
    store = Store(config.database)
    try:
        await store.migrate()
        await store.migrate()
        await store.check_schema()
        assert await store.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == migrations.HEAD
        # Revision 34: hook notices exist and start empty.
        assert await store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.hook_notices)), write=False) == 0
        # Revision 35: the notebook's tables exist and start empty.
        for table in (s.notebook_entries, s.notebook_versions, s.notebook_citations,
                      s.notebook_watch):
            assert await store.call(lambda c, t=table: c.scalar(
                select(func.count()).select_from(t)), write=False) == 0
        # Revision 36: tool suggestions exist and start empty.
        assert await store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.tool_suggestions)), write=False) == 0
        # Revision 28: every job has a short code, in creation order within its conversation.
        jobs = await store.call(lambda c: [dict(r) for r in c.execute(select(
            s.async_jobs.c.conversation_id, s.async_jobs.c.code).order_by(
            s.async_jobs.c.conversation_id, s.async_jobs.c.created_at, s.async_jobs.c.id)).mappings()], write=False)
        by_conversation: dict[str, list[str]] = {}
        for job in jobs:
            by_conversation.setdefault(job["conversation_id"], []).append(job["code"])
        for codes in by_conversation.values():
            assert codes == ["aaa", "aab", "aac", "aad", "aae"][:len(codes)], codes
        anchors = await store.call(lambda c: [r[0] for r in c.execute(select(
            s.tool_executions.c.job_anchor).where(s.tool_executions.c.job_anchor.is_not(None)))], write=False)
        live = await store.call(lambda c: {r[0]: r[1] for r in c.execute(select(
            s.async_jobs.c.id, s.async_jobs.c.code))}, write=False)
        for anchor in anchors:
            if anchor["job_id"] in live:
                assert anchor["code"] == live[anchor["job_id"]]
    finally:
        await store.close()
    if revision >= 29:
        # The vendor's key was sealed by the old revision and still opens.
        store = Store(config.database)
        try:
            box = SecretBox(Keyring({"fixture": b"f" * 32}, "fixture"))
            pool = await Vendors(store, box).keys("fixture-vendor", "https://api.example.com/v1")
            assert (await pool.acquire(set())).secret == "sk-fixture-not-a-real-key"
        finally:
            await store.close()
    if revision >= 25:
        config = await migrate_archived_history(config, revision)

    store = Store(config.database)
    try:
        from perennial_agent import Part, Timelines
        mine = Timelines(store).as_owner("fixture-owner")
        upgraded = await store.call(lambda c: c.scalar(select(s.timelines.c.id).where(
            s.timelines.c.id == "conv-fixture")), write=False)
        if upgraded:
            await exercise_upgraded_timelines(config, store, mine, revision)
        await mine.create("after-upgrade", "multi", conversation_id="done")
        assert (await mine.append("after-upgrade", "user", [Part.of_text("hi")])).seq == 1
    finally:
        await store.close()

    # The conversation waiting on an external build since the old revision completes once the
    # host adopts it with its original registration.
    model = ScriptedModel([Completion("the image is built")])
    executor = PendingExecutor()
    async with make_sdk(config, model, partition="builder", run_command=executor) as sdk:
        owner = sdk.as_owner("fixture-owner")
        if revision < migrations.HEAD:
            # The execution profile changed with the revision: the host adopts explicitly.
            with pytest.raises(ConfigurationError, match="different execution profile"):
                await owner.list_pending_tools("waiting")
            with pytest.raises(ConfigurationError, match="Source profile changed"):
                await sdk.as_system().adopt_conversation("waiting", expected_partition=None)
            adopted = await sdk.as_system().adopt_conversation("waiting", expected_partition="builder")
            assert adopted["profile_fingerprint"] == sdk.profile_fingerprint
            with pytest.raises(ConfigurationError, match="Source profile changed"):
                await sdk.as_system().adopt_conversation("waiting", expected_partition="builder")
        pending = await owner.list_pending_tools("waiting")
        assert [p.external_job_id for p in pending] == ["job-1"]
        receipt = await owner.submit_tool_result("waiting", execution_key=pending[0].execution_key,
                                                 result=ToolResult("sha256:abc built\n" + "build log line\n" * 2000),
                                                 executor_ref="docker-gw", completed_by="build-service")
        assert receipt.status == "accepted"
        done = await owner.resume("waiting")
        assert done.status == "completed" and done.content == "the image is built"
        assert executor.calls == [], "nothing is dispatched again after the upgrade"
        assert await sdk.store.call(lambda c: c.scalar(select(s.tool_results.c.tool_name)), write=False) \
            == "run_command"

    # The finished conversation keeps its history and accepts a new turn.
    async with make_sdk(config, ScriptedModel([Completion("still here")])) as sdk:
        owner = sdk.as_owner("fixture-owner")
        if revision < migrations.HEAD:
            await sdk.as_system().adopt_conversation("done", expected_partition=None)
        again = await owner.run("done", "are you there?", request_id="after-upgrade")
        assert again.status == "completed" and again.content == "still here"
        contents = [m.content for m in await sdk.store.read_messages("done")]
        assert contents[:2] == ["say hello", "hello from the old revision"]
        # Revision 26: the conversation's history is its timeline. Users see their turns
        # and the answers; the run detail stays in run items.
        from perennial_agent import Timelines
        beats = await Timelines(sdk.store).as_owner("fixture-owner").beats("conv-done")
        assert [(b.actor_type, b.text) for b in beats] == [
            ("user", "say hello"), ("model", "hello from the old revision"),
            ("user", "are you there?"), ("model", "still here")]
        page = await sdk.as_system().read_all_events(after=None, limit=500, partition=ALL_PARTITIONS)
        assert {e.conversation_id for e in page.events} >= {"done", "waiting"}
    if revision >= 25:
        await exercise_revision25(config)


async def migrate_archived_history(config, revision):
    """Revision 25 and 26 fixtures hold an archived message range. Restore its segments
    (a dump holds no blobs); from revision 25, write its beats, which the SDK requires
    before it starts."""
    import shutil
    import tempfile

    from perennial_agent import ArchiveReader, FilesystemBlobStore
    from perennial_agent.blobcrypt import EncryptedBlobStore, Keyring
    from perennial_agent.history_migration import migrate_history
    dialect = "sqlite" if config.database.url.startswith("sqlite") else "postgres"
    work = Path(tempfile.mkdtemp())
    directory = work / "archive"
    shutil.copytree(FIXTURES / f"schema{revision}.{dialect}.archive", directory)
    config = config.model_copy(update={
        "archive": config.archive.model_copy(update={"directory": str(directory)}),
        "attachments": config.attachments.model_copy(update={"directory": str(work / "files")})})
    if revision == 25:
        with pytest.raises(ConfigurationError, match="migrate-history"):
            async with make_sdk(config, ScriptedModel([])):
                pass
    store = Store(config.database)
    store.archive_reader = ArchiveReader(EncryptedBlobStore(FilesystemBlobStore(str(directory)), Keyring.from_env()),
                                         1024 * 1024)
    try:
        # The queued request's file: its bytes, sealed where revision 25 wrote them.
        key = await store.call(lambda c: c.scalar(select(s.files.c.key).where(s.files.c.filename == "notes.txt")),
                               write=False)
        EncryptedBlobStore(FilesystemBlobStore(str(work / "files")), Keyring.from_env()).put(
            key, b"release notes: synthetic")
        if revision == 25:
            report = await migrate_history(store)
            assert report.as_dict() == {"conversations": 1, "beats": 1, "done": True}
            assert (await migrate_history(store)).beats == 0, "the pass can be repeated"
    finally:
        await store.close()
    return config


async def exercise_revision25(config):
    """Forks, archived history, a deferred authorization with a queued request carrying a
    file, and stored Responses all keep working after the upgrade."""
    from perennial_agent import Timelines
    from perennial_agent.responses import Principal, ResponsesService
    async with make_sdk(config, ScriptedModel([Completion("fork goes on")])) as sdk:
        owner = sdk.as_owner("fixture-owner")
        await sdk.as_system().adopt_conversation("forked", expected_partition=None)
        assert [m.content for m in await sdk.store.read_messages("forked")] == [
            "say hello", "hello from the old revision", "continue on the fork", "the fork answers"]
        assert (await owner.run("forked", "and now?", request_id="fork-after")).content == "fork goes on"
        timelines = Timelines(sdk.store).as_owner("fixture-owner")
        fork = await timelines.get("conv-forked")
        assert (fork.link, fork.parent_id, fork.parent_seq) == ("fork", "conv-done", 2)
        assert [b.text for b in await timelines.beats("conv-forked")] == [
            "say hello", "hello from the old revision", "continue on the fork", "the fork answers",
            "and now?", "fork goes on"]
        # The compacted conversation reads its archived start through the archive; the
        # migration wrote the archived user turn's beat.
        long = await sdk.store.read_messages("long")
        assert long[0].content == "Implement and verify the task" and long[-1].content == "all done"
        assert [b.text for b in await timelines.beats("conv-long")] == ["Implement and verify the task", "all done"]
    async def deploy(arguments, context):
        return "deployed"
    async with make_sdk(config, ScriptedModel([Completion("deployed"), Completion("notes summarized")]),
                        partition="guarded", run_command=deploy) as sdk:
        owner = sdk.as_owner("fixture-owner")
        await sdk.as_system().adopt_conversation("guarded", expected_partition="guarded")
        waiting = await owner.list_pending_authorizations("guarded")
        assert len(waiting) == 1
        await owner.resolve_authorization("guarded", waiting[0].authorization_request_id, "allow")
        assert (await owner.resume("guarded")).content == "deployed"
        queued = await owner.get_queued_request("guarded", "fixture-r6")
        done = await owner.get_run_result("guarded", queued["run_id"]) if queued.get("run_id") else None
        if done is None or done.status != "completed":
            done = await owner.resume("guarded")
        assert done.content == "notes summarized"
        beats = await Timelines(sdk.store).as_owner("fixture-owner").beats("conv-guarded")
        notes = beats[-2]
        assert notes.text == "then summarize the notes" and [p.type for p in notes.parts] == ["text", "file"]
    async with make_sdk(config, ScriptedModel([Completion("third response")])) as sdk:
        service = ResponsesService(sdk)
        try:
            principal = Principal("fixture-owner")
            rows = await sdk.store.call(lambda c: [dict(r) for r in c.execute(
                select(s.responses).order_by(s.responses.c.created_at)).mappings()], write=False)
            for conversation_id in sorted({row["conversation_id"] for row in rows}):
                await sdk.as_system().adopt_conversation(conversation_id, expected_partition=None)
            third = await service.create(principal, {"model": "perennial-local", "input": "third question",
                                                     "previous_response_id": rows[1]["id"]})
            assert third["status"] == "completed"
        finally:
            await service.close()


async def exercise_upgraded_timelines(config, store, mine, revision):
    """Revision 24 and later: the conversation keeps its beats (now complete) and the call
    its summaries. From revision 24, the image file is sealed by the one-time pass before
    the SDK starts; revision 25 wrote it sealed."""
    from perennial_agent.blobcrypt import EncryptedBlobStore, Keyring, is_sealed
    from perennial_agent.blobstores import FilesystemBlobStore
    from perennial_agent.files import Files
    from perennial_agent.sealing import blobs_sealed, seal_blobs
    from scripts.freeze_schema_fixture import FIXTURE_IMAGE

    beats = await mine.beats("conv-fixture")
    assert [(b.client_ref, b.state, b.error) for b in beats] == [
        ("m:1", "complete", None), ("m:2", "complete", None), ("m:3", "complete", None), ("call:1", "complete", None)]
    call = await mine.get("call-fixture")
    assert call.link == "session" and call.parent_id == "conv-fixture" and call.root_id is None
    described = await mine.derivations("conv-fixture", seq=2)
    assert [(d.kind, d.text) for d in described] == [("description", "one white pixel")]
    if revision >= 25:
        return

    # The dump holds no blobs: put the plaintext file back where revision 24 wrote it.
    row = await store.call(lambda c: c.execute(select(s.files)).mappings().one(), write=False)
    inner = FilesystemBlobStore(config.attachments.directory)
    inner.put(row["key"], FIXTURE_IMAGE)
    assert not await blobs_sealed(store)
    with pytest.raises(ConfigurationError, match="seal-blobs"):
        async with make_sdk(config, ScriptedModel([])):
            pass
    keyring = Keyring.from_env()
    attachments = EncryptedBlobStore(inner, keyring)
    report = await seal_blobs(store, attachments=attachments,
                              archive=EncryptedBlobStore(FilesystemBlobStore(config.archive.directory), keyring))
    assert (report.files, report.missing) == (1, []) and await blobs_sealed(store)
    sealed = await store.call(lambda c: c.execute(select(s.files)).mappings().one(), write=False)
    assert sealed["key"] != row["key"] and "/v1-" in sealed["key"] and row["sha256"] not in sealed["key"]
    assert is_sealed(inner.get(sealed["key"])) and not (inner.root / row["key"]).exists()
    files = Files(store, attachments, config.attachments)
    assert await files.as_owner("fixture-owner").read(row["id"]) == FIXTURE_IMAGE
    assert (await seal_blobs(store, attachments=attachments, archive=attachments)).as_dict()["done"]


async def test_revision33_backfills_dispatch_journal_conservatively(config):
    load_sqlite_fixture(config, 32)
    path = config.database.url.removeprefix("sqlite:///")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(async_jobs)")]
        row = dict(conn.execute(
            "SELECT * FROM async_jobs WHERE state = 'completed' LIMIT 1").fetchone())
        queued = dict(row)
        queued.update({
            "id": "queued-unstarted-job", "state": "queued", "state_revision": 1,
            "execution_key": "queued-unstarted-execution",
            "started_at": None, "finished_at": None, "attempts": 0, "owner": None,
            "lease_until": 0.0, "heartbeat_at": 0.0, "deadline_at": None,
            "claim_generation": 0, "remote_operation_id": None, "result": None,
            "result_bytes": 0, "result_digest": None, "result_revision": 0,
            "is_error": 0, "retrieved_at": None, "retrieved_revision": 0,
            "archived_at": None, "purge_after": None, "transcript_message_id": None,
            "cancel_requested_at": None, "cancel_confirmed_at": None,
            "cancel_reason": None, "progress": "{}", "progress_revision": 0,
            "awaiting_detail": None, "error_type": None, "side_effects_certain": 1,
        })
        # Give the new queued row a unique job code within its conversation.
        used = {r[0] for r in conn.execute(
            "SELECT code FROM async_jobs WHERE conversation_id = ?",
            (queued["conversation_id"],))}
        code = "aaf"
        while code in used:
            code = code[:-1] + chr(ord(code[-1]) + 1)
        queued["code"] = code
        placeholders = ",".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO async_jobs ({','.join(columns)}) VALUES ({placeholders})",
            [queued[name] for name in columns])
        conn.commit()
    finally:
        conn.close()
    store = Store(config.database)
    try:
        await store.migrate()
        rows = await store.call(lambda c: [dict(r) for r in c.execute(select(
            s.async_jobs.c.id, s.async_jobs.c.state, s.async_jobs.c.launch_number,
            s.async_jobs.c.dispatch_intent_at, s.async_jobs.c.recovery_policy,
            s.async_jobs.c.max_launches, s.async_jobs.c.observation_policy,
            s.async_jobs.c.started_at, s.async_jobs.c.created_at,
            s.async_jobs.c.remote_operation_id)).mappings()], write=False)
        by_id = {row["id"]: row for row in rows}
        unstarted = by_id["queued-unstarted-job"]
        assert unstarted["launch_number"] == 0
        assert unstarted["dispatch_intent_at"] is None
        assert unstarted["recovery_policy"] == "manual"
        assert unstarted["max_launches"] == 1
        assert unstarted["observation_policy"] == "active"
        for job in rows:
            if job["id"] == "queued-unstarted-job":
                continue
            assert job["launch_number"] == 1, job
            assert job["dispatch_intent_at"] == (job["started_at"] or job["created_at"])
            assert job["recovery_policy"] == "manual"
            assert job["max_launches"] == 1
            assert job["observation_policy"] == "active"
        pending = by_id["880d85d6-cb83-45c3-b451-48141e298102"]
        assert pending["remote_operation_id"] == "job-1"
        assert pending["launch_number"] == 1
    finally:
        await store.close()


@pytest.mark.parametrize("accept_missing", [False, True])
async def test_sealing_missing_blob_requires_explicit_acceptance(store, config, accept_missing):
    from sqlalchemy import update

    from perennial_agent.blobcrypt import EncryptedBlobStore, Keyring
    from perennial_agent.blobstores import FilesystemBlobStore
    from perennial_agent.files import Files
    from perennial_agent.sealing import blobs_sealed, seal_blobs

    data = b"legacy content"
    key = "owner/legacy"
    row = await store.create_pending_file(
        owner_id="owner", kind="other", media_type="application/octet-stream",
        filename=None, purpose="user_data", sha256=hashlib.sha256(data).hexdigest(),
        key=key, byte_size=len(data))
    await store.call(lambda conn: conn.execute(update(s.sdk_state).values(blobs_sealed_at=None)))
    inner = FilesystemBlobStore(config.attachments.directory)
    blobs = EncryptedBlobStore(inner, Keyring.from_env())
    report = await seal_blobs(store, attachments=blobs, archive=blobs,
                              accept_missing=accept_missing)
    assert report.as_dict()["missing_keys"] == [key]
    assert await blobs_sealed(store) is accept_missing
    if not accept_missing:
        inner.put(key, data)
        assert (await seal_blobs(store, attachments=blobs, archive=blobs)).as_dict()["done"]
        await store.mark_file_ready(row["id"])
        assert await Files(store, blobs, config.attachments).as_owner("owner").read(row["id"]) == data


async def test_seal_blobs_cli_reports_missing_and_accepts_override(store, config, monkeypatch, capsys):
    from sqlalchemy import update

    from perennial_agent.manage import main

    await store.create_pending_file(
        owner_id="owner", kind="other", media_type="application/octet-stream",
        filename=None, purpose="user_data", sha256="a" * 64, key="owner/missing",
        byte_size=4)
    await store.call(lambda conn: conn.execute(update(s.sdk_state).values(blobs_sealed_at=None)))
    monkeypatch.setattr("perennial_agent.manage.SDKConfig.from_env", lambda: config)
    assert await main(["seal-blobs"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["missing_keys"] == ["owner/missing"] and not result["done"]
    assert await main(["seal-blobs", "--accept-missing"]) == 0
    assert json.loads(capsys.readouterr().out)["done"]
    with pytest.raises(ValueError):
        await main(["seal-blobs", "--unknown"])


@pytest.mark.parametrize("damage", [
    "DROP INDEX ix_pending_external_job",
    "UPDATE sdk_state SET feed_ready = 0, feed_origin = 'pending'",
    "DROP TABLE run_request_files",
])
async def test_damaged_revision_22_upgrade_rolls_back_completely(config, damage):
    load_sqlite_fixture(config, 22)
    path = config.database.url.removeprefix("sqlite:///")
    conn = sqlite3.connect(path)
    try:
        conn.execute(damage)
        conn.commit()
    finally:
        conn.close()
    store = Store(config.database)
    try:
        before = await store.call(snapshot, write=False)
        with pytest.raises(ConfigurationError, match=f"22 to {migrations.HEAD} failed and was rolled back; nothing was changed"):
            await store.migrate()
        assert await store.call(snapshot, write=False) == before
    finally:
        await store.close()


@pytest.mark.parametrize(("ddl", "found"), [
    (["CREATE TABLE sdk_schema_revision (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)",
      "INSERT INTO sdk_schema_revision VALUES (1, 21)"], "21"),
    (["CREATE TABLE sdk_schema_revision (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)",
      f"INSERT INTO sdk_schema_revision VALUES (1, {migrations.HEAD + 1})"], str(migrations.HEAD + 1)),
    (["CREATE TABLE schema_versions (version INTEGER)", "INSERT INTO schema_versions VALUES (19)"], "None"),
    (["CREATE TABLE sample (value TEXT)", "INSERT INTO sample VALUES ('unchanged')"], "None"),
    (["CREATE TABLE sdk_schema_revision (partial INTEGER)", "INSERT INTO sdk_schema_revision VALUES (1)"], "None"),
])
async def test_unsupported_database_is_refused_without_modification(config, ddl, found):
    store = Store(config.database)
    try:
        def create(conn):
            for statement in ddl:
                conn.exec_driver_sql(statement)
        await store.call(create)
        before = await store.call(snapshot, write=False)
        with pytest.raises(ConfigurationError, match=f"revision {found} cannot be upgraded.*Nothing was changed"):
            await store.migrate()
        assert await store.call(snapshot, write=False) == before
    finally:
        await store.close()
