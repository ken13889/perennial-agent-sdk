"""Shared pending-upload write and reference-counted cleanup primitives."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select

from .async_utils import wait_uncancelled
from .blobstores import BlobStore

logger = logging.getLogger("perennial_agent")
_cleanup_tasks: set[asyncio.Task[None]] = set()


async def write_pending(*, write: Callable[[], None], ready: Callable[[], Awaitable[Any]],
                        discard: Callable[[], Awaitable[Any]]) -> Any:
    """Never remove a pending reference while its worker can still write bytes.

Cancellation cannot stop a running thread. Shield it and leave a tracked cleanup
task to discard the row after that thread finishes; a process crash leaves the
pending row for the grace sweep instead.
    """
    task = asyncio.create_task(asyncio.to_thread(write))
    try:
        await asyncio.shield(task)
        return await ready()
    except asyncio.CancelledError:
        try:
            await wait_uncancelled(task)
        except Exception:
            pass
        async def clean() -> None:
            try:
                await task
            except Exception:
                pass
            try:
                await discard()
            except Exception as exc:
                logger.warning("pending_blob_cleanup_failed", extra={"error_type": type(exc).__name__})
        cleanup = asyncio.create_task(clean())
        _cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(_cleanup_tasks.discard)
        raise
    except Exception:
        try:
            await discard()
        except Exception as exc:
            # Preserve the write/commit failure instead of masking it with a
            # secondary best-effort cleanup error.
            logger.warning("pending_blob_cleanup_failed", extra={"error_type": type(exc).__name__})
        raise


async def remove_unreferenced(store: Any, blobs: BlobStore, table: Any, key: str) -> bool:
    """Serialize cleanup with pending-row insertion using the common key guard.

Only deletion runs in this short database callback; blob reads and writes never do.
    """
    def remove(conn: Any) -> bool:
        if conn.scalar(select(table.c.id).where(table.c.key == key).limit(1)):
            return False
        blobs.delete(key)
        return True
    return await store.blob_guard(key, remove)
