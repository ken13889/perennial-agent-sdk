"""Export and import of the conversation record: timelines (with branches and sessions),
beats, derivations, and the files they hold.

The export is a set of named members written through a callback, so the host decides
where they go and how they are protected (for example sealed in its own encrypted backup).
File bytes are exported decrypted and verified; an import seals them again with the
importing deployment's active key. Ids are kept, so beats still name their files.

Members::

    record.json                     format, revision, counts
    rows/<table>/<n>.json           JSON arrays of rows (timelines, beats, derivations, files)
    blobs/<sha256>                  file bytes, once per distinct content
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, insert, select

from . import schema as s
from .attachments import owner_prefix
from .migrations import HEAD

if TYPE_CHECKING:
    from .files import Files
    from .store import Store

# Marks archives already exported, so it keeps the SDK's former name.
FORMAT = "continuum-conversation-record"
VERSION = 1
_PAGE = 500
_MEMBER_BYTES = 8 * 1024 * 1024
TABLES = (s.timelines, s.timeline_beats, s.timeline_derivations, s.files)


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _scope(table, owner_id: str | None):
    if owner_id is None:
        return None
    if table is s.timelines or table is s.files:
        return table.c.owner_id == owner_id
    owned = select(s.timelines.c.id).where(s.timelines.c.owner_id == owner_id)
    return table.c.timeline_id.in_(owned)


def _order(table):
    if table is s.timelines:
        return (table.c.created_at, table.c.id)
    if table is s.files:
        return (table.c.created_at, table.c.id)
    return tuple(table.primary_key.columns)


async def export_record(store: Store, files: Files, write: Callable[[str, bytes], None], *,
                        owner_id: str | None = None) -> dict[str, int]:
    """Write every conversation (of one owner, or of all) through ``write(name, data)``.
    Run it while no writer changes the record, or accept a fuzzy snapshot."""
    counts: dict[str, int] = {}
    for table in TABLES:
        scope = _scope(table, owner_id)
        index, offset, size = 0, 0, 0
        chunk: list[bytes] = []
        while True:
            def page(conn, offset=offset, table=table, scope=scope):
                statement = select(table)
                if scope is not None:
                    statement = statement.where(scope)
                if table is s.files:
                    statement = statement.where(table.c.state == "ready")
                return [dict(r) for r in conn.execute(statement.order_by(*_order(table)).offset(offset).limit(_PAGE))
                        .mappings()]
            rows = await store.call(page, write=False)
            for row in rows:
                if table is s.files:
                    row.pop("key", None)   # deployment-specific: an import stores the bytes anew
                raw = _json(row)
                if size + len(raw) > _MEMBER_BYTES and chunk:
                    write(f"rows/{table.name}/{index:06d}.json", b"[" + b",".join(chunk) + b"]")
                    index, chunk, size = index + 1, [], 0
                chunk.append(raw)
                size += len(raw) + 1
            counts[table.name] = counts.get(table.name, 0) + len(rows)
            if len(rows) < _PAGE:
                break
            offset += _PAGE
        if chunk:
            write(f"rows/{table.name}/{index:06d}.json", b"[" + b",".join(chunk) + b"]")

    seen: set[str] = set()
    offset = 0
    while True:
        def file_page(conn, offset=offset):
            statement = select(s.files).where(s.files.c.state == "ready")
            if owner_id is not None:
                statement = statement.where(s.files.c.owner_id == owner_id)
            return [dict(r) for r in conn.execute(statement.order_by(s.files.c.created_at, s.files.c.id)
                                                  .offset(offset).limit(_PAGE)).mappings()]
        rows = await store.call(file_page, write=False)
        for row in rows:
            if row["sha256"] in seen:
                continue
            seen.add(row["sha256"])
            write("blobs/" + row["sha256"], await files.read_row(row))
        if len(rows) < _PAGE:
            break
        offset += _PAGE
    counts["blobs"] = len(seen)
    write("record.json", _json({"format": FORMAT, "version": VERSION, "revision": HEAD, "counts": counts,
                                "owner_id": owner_id}))
    return counts


async def import_record(store: Store, files: Files, read: Callable[[str], bytes], names: Iterable[str]) -> dict[str, int]:
    """Load an export into a database whose conversation record is empty. Each file's bytes
    are checked against its digest and sealed with the active key before any row commits.
    Unfinished derivation leases are released; the work is done again."""
    names = sorted(names)
    header = json.loads(read("record.json"))
    if header.get("format") != FORMAT or header.get("version") != VERSION:
        raise ValueError("Not a conversation record export of a supported version")
    if int(header.get("revision", 0)) != HEAD:
        raise ValueError(f"The export was made at schema revision {header.get('revision')}; this SDK is at {HEAD}")

    def rows_of(table) -> list[dict[str, Any]]:
        prefix = f"rows/{table.name}/"
        out: list[dict[str, Any]] = []
        for name in (n for n in names if n.startswith(prefix)):
            out.extend(json.loads(read(name)))
        return out

    loaded = {table.name: rows_of(table) for table in TABLES}
    for row in loaded["files"]:
        data = read("blobs/" + row["sha256"])
        if hashlib.sha256(data).hexdigest() != row["sha256"] or len(data) != int(row["byte_size"]):
            raise ValueError("An exported file does not match its digest")
        row["key"] = files.keyring.blob_name(owner_prefix(row["owner_id"]), row["sha256"])
    for row in loaded["timeline_derivations"]:
        if row["state"] == "running":
            row.update(state="pending", lease_owner=None, lease_until=0)

    def empty(conn) -> None:
        for table in TABLES:
            if conn.scalar(select(func.count()).select_from(table)):
                raise ValueError(f"The import target is not empty: {table.name}")
    await store.call(empty, write=False)
    # Bytes first: a row never points at a blob that is not there.
    stored: set[str] = set()
    for row in loaded["files"]:
        if row["key"] not in stored:
            files.blobs.put(row["key"], read("blobs/" + row["sha256"]))
            stored.add(row["key"])

    def insert_all(conn) -> None:
        empty(conn)
        timelines = {row["id"]: row for row in loaded["timelines"]}
        done: set[str] = set()

        def add(row) -> None:
            # Parents before children (the parent_id foreign key); heads after their branch.
            if row["id"] in done:
                return
            if row["parent_id"] and row["parent_id"] in timelines:
                add(timelines[row["parent_id"]])
            conn.execute(insert(s.timelines).values(**{**row, "head_id": None}))
            done.add(row["id"])
        for row in loaded["timelines"]:
            add(row)
        for row in loaded["timelines"]:
            if row["head_id"]:
                conn.execute(s.timelines.update().where(s.timelines.c.id == row["id"]).values(head_id=row["head_id"]))
        for table in (s.timeline_beats, s.timeline_derivations, s.files):
            rows = loaded[table.name]
            for start in range(0, len(rows), _PAGE):
                conn.execute(insert(table), rows[start:start + _PAGE])
    await store.call(insert_all)
    return {name: len(rows) for name, rows in loaded.items()} | {"blobs": len(stored)}


__all__ = ["export_record", "import_record"]
