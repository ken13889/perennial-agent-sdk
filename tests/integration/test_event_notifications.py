"""PostgreSQL notifications cross process boundaries and survive listener loss."""
import asyncio
import os
import sys
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from perennial_agent import schema as s
from tests.helpers import ScriptedModel
from tests.integration.test_orchestration_live import pg_config as pg_config
from tests.integration.test_orchestration_live import worker

pytestmark = pytest.mark.integration


async def test_cross_process_wake_and_listener_recovery(pg_config, monkeypatch):
    cid = "events-" + uuid4().hex
    async with worker(pg_config, ScriptedModel([])) as first, worker(pg_config, ScriptedModel([])) as second:
        try:
            await first.as_owner("alice").create_conversation(cid)
            listener = first.events_bus._listener
            assert listener is second.events_bus._listener
            await listener.wait_connected(timeout_seconds=10)
            queried = asyncio.Event()
            original = first.store.list_events
            async def read(*args, **kwargs):
                result = await original(*args, **kwargs)
                queried.set()
                return result
            monkeypatch.setattr(first.store, "list_events", read)
            follower = first.events_bus.watch(cid)
            pending = asyncio.create_task(anext(follower))
            await asyncio.wait_for(queried.wait(), 5)
            code = "\n".join([
                "import asyncio, os",
                "from perennial_agent.config import DatabaseConfig",
                "from perennial_agent.store import Store",
                "async def main():",
                "    store = Store(DatabaseConfig(url=os.environ['TEST_DATABASE_URL']))",
                "    try:",
                "        await store.emit(os.environ['PERENNIAL_EVENT_CID'], 'test.cross_process')",
                "    finally:",
                "        await store.close()",
                "asyncio.run(main())",
            ])
            env = {**os.environ, "PERENNIAL_EVENT_CID": cid, "TEST_DATABASE_URL": pg_config.database.url}
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
            assert process.returncode == 0, stderr.decode()
            event = await asyncio.wait_for(pending, 2)
            assert event.kind == "test.cross_process"
            generation, pid = listener.generation, listener.backend_pid
            queried.clear()
            pending = asyncio.create_task(anext(follower))
            await asyncio.wait_for(queried.wait(), 5)
            assert await second.store.call(lambda conn: conn.scalar(select(func.pg_terminate_backend(pid))))
            await second.store.emit(cid, "test.during_reconnect")
            recovered = await asyncio.wait_for(pending, 2)
            assert recovered.kind == "test.during_reconnect" and recovered.id == event.id + 1
            await listener.wait_connected(after_generation=generation, timeout_seconds=10)
            assert listener.backend_pid != pid
            await follower.aclose()
        finally:
            await first.store.call(lambda conn: conn.execute(delete(s.index_profiles).where(
                s.index_profiles.c.collection == pg_config.memory.collection)))
