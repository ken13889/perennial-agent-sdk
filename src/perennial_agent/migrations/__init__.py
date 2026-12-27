"""Create the current schema on an empty database, or upgrade a supported older one.

Every schema change bumps HEAD and adds one upgrade step to UPGRADES. A step changes
the structure and rows of exactly one revision into the next. All steps of one
`migrate` run share a single transaction with the final structural `check`, so a
failure leaves the database exactly as it was. Run it with workers stopped.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    DefaultClause,
    UniqueConstraint,
    func,
    insert,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection

from .. import schema as s
from ..errors import ConfigurationError

HEAD = 36
OLDEST_UPGRADABLE = 22


def seed(conn: Connection) -> None:
    conn.execute(insert(s.schema_revision).values(id=1, revision=HEAD))
    # A new database holds no blobs yet: everything it stores is sealed from the start.
    conn.execute(insert(s.sdk_state).values(id=1, feed_epoch=str(uuid4()), blobs_sealed_at=time.time(),
                                            history_migrated_at=time.time()))


def _reached(conn: Connection, revision: int) -> None:
    conn.execute(update(s.schema_revision).where(s.schema_revision.c.id == 1).values(revision=revision))


def _upgrade23(conn: Connection) -> None:
    """Revision 23 dropped the event-feed bootstrap markers and added stored tool results."""
    state = conn.execute(text("SELECT feed_ready, feed_origin FROM sdk_state WHERE id = 1")).first()
    if state is None or not state[0] or state[1] != "complete":
        raise ConfigurationError("its event feed was never completely bootstrapped, which revision 23 requires")
    conn.exec_driver_sql("ALTER TABLE sdk_state DROP COLUMN feed_ready")
    conn.exec_driver_sql("ALTER TABLE sdk_state DROP COLUMN feed_origin")
    s.tool_results.create(conn)
    _reached(conn, 23)


def _upgrade24(conn: Connection) -> None:
    """Revision 24 added multimodal timelines; no existing row changes."""
    from . import revision24
    for table in (revision24.timelines, revision24.timeline_beats, revision24.timeline_derivations):
        table.create(conn)
    _reached(conn, 24)


def _upgrade25(conn: Connection) -> None:
    """Revision 25: beat state and error, branches and conversation heads, sealed blobs.

    Every existing beat is complete. Blobs written by earlier revisions are not encrypted:
    ``blobs_sealed_at`` stays NULL until ``manage seal-blobs`` has sealed them, and until
    then the SDK refuses to start.
    """
    postgres = conn.dialect.name == "postgresql"
    conn.exec_driver_sql("ALTER TABLE timeline_beats ADD COLUMN state VARCHAR(16) DEFAULT 'complete' NOT NULL")
    if postgres:
        # The packaged schema has no server default: new beats always name their state.
        conn.exec_driver_sql("ALTER TABLE timeline_beats ALTER COLUMN state DROP DEFAULT")
    conn.exec_driver_sql("ALTER TABLE timeline_beats ADD COLUMN error VARCHAR(200)")
    conn.exec_driver_sql("ALTER TABLE timeline_beats ADD COLUMN meta JSON")
    for column in ("link VARCHAR(16)", "root_id VARCHAR(128)", "head_id VARCHAR(128)"):
        conn.exec_driver_sql("ALTER TABLE timelines ADD COLUMN " + column)
    conn.execute(update(s.timelines).where(s.timelines.c.parent_id.is_not(None)).values(link="session"))
    next(index for index in s.timelines.indexes if index.name == "ix_timelines_root").create(conn)
    next(index for index in s.timeline_beats.indexes if index.name == "ix_timeline_beats_state").create(conn)
    conn.exec_driver_sql("ALTER TABLE sdk_state ADD COLUMN blobs_sealed_at " + ("DOUBLE PRECISION" if postgres else "FLOAT"))
    stored = any(conn.execute(select(table.c.key).limit(1)).first() is not None
                 for table in (s.files, s.tool_results, s.archive_segments))
    if not stored:
        conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(blobs_sealed_at=time.time()))
    _reached(conn, 25)


def _upgrade26(conn: Connection) -> None:
    """Revision 26: an SDK conversation's history is its timeline (see ``revision26``)."""
    from . import revision26
    postgres = conn.dialect.name == "postgresql"
    revision26.run_items.create(conn)
    conn.exec_driver_sql("ALTER TABLE conversations ADD COLUMN timeline_id VARCHAR(128) DEFAULT '' NOT NULL")
    if postgres:
        conn.exec_driver_sql("ALTER TABLE conversations ALTER COLUMN timeline_id DROP DEFAULT")
    revision26.convert(conn)
    conn.exec_driver_sql("DROP TABLE messages")
    conn.exec_driver_sql("ALTER TABLE conversations DROP COLUMN next_message_id")
    conn.exec_driver_sql("ALTER TABLE timeline_beats DROP COLUMN message_id")
    conn.exec_driver_sql("ALTER TABLE tool_executions ADD COLUMN step_reason VARCHAR(120)")
    conn.exec_driver_sql("ALTER TABLE sdk_state ADD COLUMN history_migrated_at " + ("DOUBLE PRECISION" if postgres else "FLOAT"))
    # Archived messages need their beats written by `manage migrate-history`.
    archived = conn.execute(text("SELECT 1 FROM archive_segments WHERE stream = 'messages' LIMIT 1")).first()
    if archived is None:
        conn.execute(text("UPDATE sdk_state SET history_migrated_at = :now WHERE id = 1"), {"now": time.time()})
    _reached(conn, 26)


def _upgrade27(conn: Connection) -> None:
    """Revision 27: a job records where its result goes after a fork. Every existing job
    was made before detached calls existed, so it stays with the conversation that made
    it (``origin``)."""
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN delivery VARCHAR(16) DEFAULT 'origin' NOT NULL")
    if conn.dialect.name == "postgresql":
        # The packaged schema has no server default: new jobs always name their delivery.
        conn.exec_driver_sql("ALTER TABLE async_jobs ALTER COLUMN delivery DROP DEFAULT")
    _reached(conn, 27)


def _upgrade28(conn: Connection) -> None:
    """Revision 28: a job has a short code within its conversation (``aaa``, ``aab``, ...)
    that the model uses instead of its UUID. Existing jobs get codes in the order they
    were created, and a journal anchor of a job that still exists records its code."""
    from ..shortcodes import next_code
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN code VARCHAR(12) DEFAULT '' NOT NULL")
    if conn.dialect.name == "postgresql":
        # The packaged schema has no server default: a new job always gets its code.
        conn.exec_driver_sql("ALTER TABLE async_jobs ALTER COLUMN code DROP DEFAULT")
    last: dict[str, str] = {}
    codes: dict[str, str] = {}
    for job in conn.execute(select(s.async_jobs.c.id, s.async_jobs.c.conversation_id).order_by(
            s.async_jobs.c.conversation_id, s.async_jobs.c.created_at, s.async_jobs.c.id)).mappings():
        code = last[job["conversation_id"]] = next_code(last.get(job["conversation_id"]))
        codes[job["id"]] = code
        conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job["id"]).values(code=code))
    for key, anchor in conn.execute(select(s.tool_executions.c.key, s.tool_executions.c.job_anchor).where(
            s.tool_executions.c.job_anchor.is_not(None))).all():
        if isinstance(anchor, dict) and anchor.get("job_id") in codes:
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key).values(
                job_anchor={**anchor, "code": codes[anchor["job_id"]]}))
    next(index for index in s.async_jobs.indexes if index.name == "ux_async_job_code").create(conn)
    _reached(conn, 28)


def _upgrade29(conn: Connection) -> None:
    """Revision 29 added model vendors with their keys and models; no existing row changes."""
    for table in (s.vendors, s.vendor_keys, s.vendor_models):
        table.create(conn)
    _reached(conn, 29)


def _upgrade30(conn: Connection) -> None:
    """Revision 30: a run and a queued request name their project (unassigned for every
    existing one), and token usage is kept as running totals."""
    for table in ("runs", "run_requests"):
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN project VARCHAR(200) DEFAULT '' NOT NULL")
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(f"ALTER TABLE {table} ALTER COLUMN project DROP DEFAULT")
    s.usage_totals.create(conn)
    _reached(conn, 30)


def _upgrade31(conn: Connection) -> None:
    """Revision 31 added price rules; no existing row changes."""
    s.price_rules.create(conn)
    _reached(conn, 31)


def _upgrade32(conn: Connection) -> None:
    """Revision 32 added budgets and their alerts; no existing row changes."""
    s.budgets.create(conn)
    s.budget_alerts.create(conn)
    _reached(conn, 32)


def _upgrade33(conn: Connection) -> None:
    """Revision 33 added the dispatch journal and recovery policy to jobs.

    Backfill conservatively: a job that was ever started (or whose attempt/history
    permits a prior dispatch) keeps a nonzero launch and a dispatch-intent marker, while
    an untouched queued row starts at launch zero with no intent. Unknown old replay
    contracts become ``manual`` recovery.
    """
    postgres = conn.dialect.name == "postgresql"
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN launch_number INTEGER DEFAULT 0 NOT NULL")
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN dispatch_intent_at "
                         + ("DOUBLE PRECISION" if postgres else "FLOAT"))
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN recovery_due_at "
                         + ("DOUBLE PRECISION" if postgres else "FLOAT"))
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN recovery_policy VARCHAR(32) DEFAULT 'manual' NOT NULL")
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN max_launches INTEGER DEFAULT 1 NOT NULL")
    conn.exec_driver_sql("ALTER TABLE async_jobs ADD COLUMN observation_policy VARCHAR(16) DEFAULT 'active' NOT NULL")
    if postgres:
        for column in ("launch_number", "recovery_policy", "max_launches", "observation_policy"):
            conn.exec_driver_sql(f"ALTER TABLE async_jobs ALTER COLUMN {column} DROP DEFAULT")
    table = s.async_jobs
    may_have_dispatched = or_(
        table.c.started_at.is_not(None),
        table.c.attempts > 0,
        table.c.remote_operation_id.is_not(None),
        table.c.state.in_(["running", "awaiting_external", "pending", "completed", "failed",
                           "cancelled", "uncertain"]),
    )
    conn.execute(update(table).where(may_have_dispatched).values(
        launch_number=1,
        dispatch_intent_at=func.coalesce(table.c.started_at, table.c.created_at),
    ))
    conn.execute(update(table).where(~may_have_dispatched).values(
        launch_number=0, dispatch_intent_at=None))
    next(index for index in s.async_jobs.indexes if index.name == "ix_async_job_recovery").create(conn)
    _reached(conn, 33)


def _upgrade34(conn: Connection) -> None:
    """Revision 34 added hook notices; no existing row changes."""
    s.hook_notices.create(conn)
    _reached(conn, 34)


def _upgrade35(conn: Connection) -> None:
    """Revision 35 added the agent's notebook; no existing row changes."""
    s.notebook_entries.create(conn)
    s.notebook_versions.create(conn)
    s.notebook_citations.create(conn)
    s.notebook_watch.create(conn)
    _reached(conn, 35)


def _upgrade36(conn: Connection) -> None:
    """Revision 36 added the agent's tool suggestions; no existing row changes."""
    s.tool_suggestions.create(conn)
    _reached(conn, 36)


# Key: the revision a step produces from the one before it.
UPGRADES: dict[int, Callable[[Connection], None]] = {
    23: _upgrade23, 24: _upgrade24, 25: _upgrade25, 26: _upgrade26, 27: _upgrade27,
    28: _upgrade28, 29: _upgrade29,
    30: _upgrade30, 31: _upgrade31,
    32: _upgrade32, 33: _upgrade33, 34: _upgrade34, 35: _upgrade35,
    36: _upgrade36}
if set(UPGRADES) != set(range(OLDEST_UPGRADABLE + 1, HEAD + 1)):
    raise RuntimeError("every revision after OLDEST_UPGRADABLE up to HEAD needs exactly one upgrade step")


def _revision(conn: Connection, tables: set[str]) -> int | None:
    if "sdk_schema_revision" not in tables:
        return None
    columns = {c["name"] for c in inspect(conn).get_columns("sdk_schema_revision")}
    if not {"id", "revision"} <= columns:
        return None
    return conn.scalar(select(s.schema_revision.c.revision).where(s.schema_revision.c.id == 1))


def migrate(conn: Connection) -> None:
    if conn.dialect.name != "sqlite":
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614837)")
    tables = set(inspect(conn).get_table_names())
    if not tables:
        s.metadata.create_all(conn)
        seed(conn)
        check(conn)
        return
    current = _revision(conn, tables)
    if current == HEAD:
        try:
            check(conn)
        except ConfigurationError as exc:
            raise ConfigurationError(
                f"Database revision {HEAD} is current, but its structure is invalid: {exc}. "
                "Nothing was changed; restore it from a backup.") from exc
        return
    if not isinstance(current, int) or not OLDEST_UPGRADABLE <= current < HEAD:
        raise ConfigurationError(
            f"Database revision {current!r} cannot be upgraded: this build upgrades revisions "
            f"{OLDEST_UPGRADABLE} to {HEAD - 1} to the current revision {HEAD}. Nothing was changed.")
    try:
        for revision in range(current + 1, HEAD + 1):
            UPGRADES[revision](conn)
        # Infrastructure and profile fingerprints are derived from configuration models that
        # a new revision may change, so none survives an upgrade. Workers are stopped: the
        # first worker of the new revision attests the infrastructure and its partition
        # again, and every conversation waits, unscheduled, until the host explicitly adopts
        # it with the registration it was created with (`adopt_conversation`).
        conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(infrastructure=None))
        conn.execute(update(s.conversations).values(profile_fingerprint=None))
        conn.execute(s.partition_profiles.delete())
        check(conn)
    except Exception as exc:
        # The caller's transaction rolls back every step on this exception.
        raise ConfigurationError(
            f"Upgrade of database revision {current} to {HEAD} failed and was rolled back; "
            f"nothing was changed: {exc}") from exc


def check(conn: Connection) -> None:
    try:
        revision = conn.scalar(select(s.schema_revision.c.revision).where(s.schema_revision.c.id == 1))
    except Exception as exc:
        raise ConfigurationError("Database schema is not current; run manage migrate with workers stopped") from exc
    if revision != HEAD:
        raise ConfigurationError(f"Database revision {revision} differs from packaged head {HEAD}; run manage migrate")

    inspector = inspect(conn)
    if set(inspector.get_table_names()) != set(s.metadata.tables):
        raise ConfigurationError("Incomplete or unrelated current schema")
    for table in s.metadata.sorted_tables:
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()):
            raise ConfigurationError(f"Current schema table {table.name!r} differs from packaged head")
        def invalid(detail, table_name=table.name):
            raise ConfigurationError(f"Current schema table {table_name!r} has invalid {detail}")
        for column in table.columns:
            actual = columns[column.name]
            expected_type = column.type.compile(dialect=conn.dialect).upper().replace("DOUBLE PRECISION", "FLOAT")
            actual_type = str(actual["type"]).upper().replace("DOUBLE PRECISION", "FLOAT")
            if actual_type != expected_type or actual["nullable"] != column.nullable:
                invalid("column type/nullability")
            if isinstance(column.server_default, DefaultClause):
                expected_default = str(column.server_default.arg).strip("()'")
                if str(actual["default"]).strip("()'") != expected_default:
                    invalid("server default")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
            invalid("primary key")
        required_unique = {tuple(c.name for c in constraint.columns) for constraint in table.constraints
                           if isinstance(constraint, UniqueConstraint)}
        actual_unique = {tuple(c["column_names"]) for c in inspector.get_unique_constraints(table.name)}
        if not required_unique <= actual_unique:
            invalid("unique constraints")
        required_indexes = {(tuple(c.name for c in index.columns), bool(index.unique)) for index in table.indexes}
        actual_indexes = {(tuple(index["column_names"]), bool(index["unique"])) for index in inspector.get_indexes(table.name)}
        if not required_indexes <= actual_indexes:
            invalid("indexes")
        required_foreign = {(tuple(c.name for c in constraint.columns),
                            tuple(e.column.table.name for e in constraint.elements),
                            tuple(e.column.name for e in constraint.elements),
                            (constraint.ondelete or "NO ACTION").upper()) for constraint in table.foreign_key_constraints}
        if conn.dialect.name == "sqlite":
            grouped: dict[int, list[dict]] = {}
            quoted = conn.dialect.identifier_preparer.quote(table.name)
            for fk in conn.exec_driver_sql(f"PRAGMA foreign_key_list({quoted})").mappings():
                grouped.setdefault(fk["id"], []).append(dict(fk))
            actual_foreign = {(tuple(r["from"] for r in sorted(rows, key=lambda r: r["seq"])),
                               tuple(r["table"] for r in sorted(rows, key=lambda r: r["seq"])),
                               tuple(r["to"] for r in sorted(rows, key=lambda r: r["seq"])),
                               rows[0]["on_delete"].upper()) for rows in grouped.values()}
        else:
            actual_foreign = {(tuple(fk["constrained_columns"]),
                               tuple(fk["referred_table"] for _ in fk["constrained_columns"]),
                               tuple(fk["referred_columns"]),
                               (fk.get("options", {}).get("ondelete") or "NO ACTION").upper())
                              for fk in inspector.get_foreign_keys(table.name)}
        if not required_foreign <= actual_foreign:
            invalid("foreign keys")
        def normalize(value):
            return "".join(str(value).upper().split()).strip("()")
        required_checks = {normalize(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint)}
        actual_checks = {normalize(c["sqltext"]) for c in inspector.get_check_constraints(table.name)}
        if not required_checks <= actual_checks:
            invalid("check constraints")
    if conn.dialect.name == "sqlite":
        ddl = conn.scalar(text("SELECT sql FROM sqlite_master WHERE name='event_feed' AND type='table'"))
        if not ddl or "AUTOINCREMENT" not in ddl.upper():
            raise ConfigurationError("Event feed requires a non-reusing AUTOINCREMENT allocator")
    elif not next(c for c in inspector.get_columns("event_feed") if c["name"] == "seq").get("identity"):
        raise ConfigurationError("Event feed requires an identity allocator")
    if conn.scalar(select(s.sdk_state.c.feed_epoch).where(s.sdk_state.c.id == 1)) is None:
        raise ConfigurationError("Current schema is missing its runtime seed state")
