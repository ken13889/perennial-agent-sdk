"""Create the current schema on an empty database; never upgrade existing data."""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    DefaultClause,
    UniqueConstraint,
    insert,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Connection

from .. import schema as s
from ..errors import ConfigurationError

HEAD = 23


def seed(conn: Connection) -> None:
    conn.execute(insert(s.schema_revision).values(id=1, revision=HEAD))
    conn.execute(insert(s.sdk_state).values(id=1, feed_epoch=str(uuid4())))


def migrate(conn: Connection) -> None:
    if conn.dialect.name != "sqlite":
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614837)")
    tables = set(inspect(conn).get_table_names())
    if not tables:
        s.metadata.create_all(conn)
        seed(conn)
        check(conn)
        return
    current = None
    if "sdk_schema_revision" in tables:
        columns = {c["name"] for c in inspect(conn).get_columns("sdk_schema_revision")}
        if {"id", "revision"} <= columns:
            current = conn.scalar(select(s.schema_revision.c.revision).where(s.schema_revision.c.id == 1))
    if current != HEAD:
        raise ConfigurationError(
            f"Database revision {current!r}; current schema is {HEAD}. This build does not migrate; "
            "the database must be dropped and recreated.")
    try:
        check(conn)
    except ConfigurationError as exc:
        raise ConfigurationError(
            f"Database revision {current!r}; current schema is {HEAD}, but its structure is invalid. "
            "This build does not migrate; the database must be dropped and recreated.") from exc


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
