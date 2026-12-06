"""Create the current schema on an empty database, or upgrade a supported older one.

Every schema change bumps HEAD and adds one upgrade step to UPGRADES. A step changes
the structure and rows of exactly one revision into the next. All steps of one
`migrate` run share a single transaction with the final structural `check`, so a
failure leaves the database exactly as it was. Run it with workers stopped.
"""
from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    DefaultClause,
    UniqueConstraint,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection

from .. import schema as s
from ..errors import ConfigurationError

HEAD = 24
OLDEST_UPGRADABLE = 22


def seed(conn: Connection) -> None:
    conn.execute(insert(s.schema_revision).values(id=1, revision=HEAD))
    conn.execute(insert(s.sdk_state).values(id=1, feed_epoch=str(uuid4())))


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
    for table in (s.timelines, s.timeline_beats, s.timeline_derivations):
        table.create(conn)
    _reached(conn, 24)


# Key: the revision a step produces from the one before it.
UPGRADES: dict[int, Callable[[Connection], None]] = {23: _upgrade23, 24: _upgrade24}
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
