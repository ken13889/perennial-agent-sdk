"""Packaged, ordered schema revisions. Run with workers stopped; no downgrade guessing."""
from __future__ import annotations

import json
from importlib.resources import files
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

HEAD = 22


def _baseline(conn: Connection) -> None:
    expected = json.loads(files(__package__).joinpath("baseline19.json").read_text())
    inspector = inspect(conn)
    if set(inspector.get_table_names()) != set(expected):
        raise ConfigurationError("Incomplete or unrelated schema 19; adoption refused")
    for name, spec in expected.items():
        columns = inspector.get_columns(name)
        actual = {c["name"]: {"affinity": getattr(c["type"]._type_affinity, "__name__", "Unknown"),
                               "nullable": c["nullable"], "sqltype": str(c["type"]).upper().replace("DOUBLE PRECISION", "FLOAT")}
                  for c in columns}
        if actual != spec["columns"] or inspector.get_pk_constraint(name)["constrained_columns"] != spec["pk"]:
            raise ConfigurationError(f"Incomplete schema 19 table {name!r}; adoption refused")
        expected_unique = {tuple(v) for v in spec["unique"]}
        actual_unique = {tuple(v["column_names"]) for v in inspector.get_unique_constraints(name)}
        expected_indexes = {(tuple(v["columns"]), v["unique"]) for v in spec["indexes"]}
        actual_indexes = {(tuple(v["column_names"]), bool(v["unique"])) for v in inspector.get_indexes(name)}
        if not expected_unique <= actual_unique or not expected_indexes <= actual_indexes:
            raise ConfigurationError(f"Missing baseline constraints/indexes on {name!r}")
        expected_foreign = {(tuple(v["columns"]), v["table"], tuple(v["referred"])) for v in spec["foreign_keys"]}
        if conn.dialect.name == "sqlite":
            # Schema 19 contains duplicate FK endpoints; use the actual catalog rather
            # than SQL-text parsing that warns/drops one of those duplicates.
            quoted = conn.dialect.identifier_preparer.quote(name)
            grouped: dict[int, list[dict]] = {}
            for fk in conn.exec_driver_sql(f"PRAGMA foreign_key_list({quoted})").mappings():
                grouped.setdefault(fk["id"], []).append(dict(fk))
            actual_foreign = {(tuple(r["from"] for r in sorted(rows, key=lambda r: r["seq"])),
                               rows[0]["table"], tuple(r["to"] for r in sorted(rows, key=lambda r: r["seq"])))
                              for rows in grouped.values()}
        else:
            actual_foreign = {(tuple(v["constrained_columns"]), v["referred_table"], tuple(v["referred_columns"]))
                              for v in inspector.get_foreign_keys(name)}
        if not expected_foreign <= actual_foreign:
            raise ConfigurationError(f"Missing baseline foreign keys on {name!r}")


def seed(conn: Connection, *, ready: bool = True, revision: int = HEAD) -> None:
    conn.execute(insert(s.schema_revision).values(id=1, revision=revision))
    conn.execute(insert(s.sdk_state).values(id=1, feed_epoch=str(uuid4()), feed_ready=ready, feed_origin="complete" if ready else "pending"))


def _upgrade20(conn: Connection) -> None:
    _baseline(conn)
    conn.exec_driver_sql("ALTER TABLE conversations ADD COLUMN partition VARCHAR(128)")
    conn.exec_driver_sql("ALTER TABLE conversations ADD COLUMN profile_fingerprint VARCHAR(64)")
    conn.exec_driver_sql("ALTER TABLE conversations ADD COLUMN next_request_seq BIGINT NOT NULL DEFAULT 1")
    for table in (s.schema_revision, s.sdk_state, s.partition_profiles, s.event_feed,
                  s.run_requests, s.run_request_files):
        table.create(conn)
    for index in (*s.conversations.indexes, *s.tool_continuations.indexes):
        index.create(conn, checkfirst=True)
    # Archival bootstrap is explicit before workers start or the feed may be read.
    # Historical rows use tx_id=0 and the database has a fresh feed epoch.
    seed(conn, ready=False, revision=20)
    conn.exec_driver_sql("DROP TABLE schema_versions")


def _upgrade21(conn: Connection) -> None:
    # Effective service descriptors replace the old raw-configuration hash.
    # Workers are stopped during migration; the first new registration attests it.
    conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(infrastructure=None))
    conn.execute(update(s.schema_revision).where(s.schema_revision.c.id == 1).values(revision=21))


def _upgrade22(conn: Connection) -> None:
    conn.exec_driver_sql("ALTER TABLE responses ADD COLUMN input_files JSON")
    s.response_input_files.create(conn)
    for index in s.event_feed.indexes:
        index.create(conn, checkfirst=True)
    conn.execute(update(s.schema_revision).where(s.schema_revision.c.id == 1).values(revision=22))


REVISIONS = {20: _upgrade20, 21: _upgrade21, 22: _upgrade22}


def migrate(conn: Connection) -> None:
    if conn.dialect.name != "sqlite":
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614837)")
    tables = set(inspect(conn).get_table_names())
    if not tables:
        s.metadata.create_all(conn)
        seed(conn)
        check(conn)
        return
    if "sdk_schema_revision" in tables:
        current = conn.scalar(select(s.schema_revision.c.revision).where(s.schema_revision.c.id == 1))
    elif "schema_versions" in tables:
        versions = list(conn.scalars(text("SELECT version FROM schema_versions")))
        if versions != [19]:
            raise ConfigurationError("Unsupported schema baseline; only complete schema 19 is adoptable")
        current = 19
    else:
        raise ConfigurationError("Unversioned or incomplete database; migration refused")
    if current is None or current < 19 or current > HEAD:
        raise ConfigurationError(f"Unsupported database revision {current}; packaged head is {HEAD}")
    for revision in range(current + 1, HEAD + 1):
        REVISIONS[revision](conn)
    check(conn)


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
