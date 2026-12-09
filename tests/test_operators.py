import asyncio
import json

import pytest
from sqlalchemy import event, insert, inspect, update

from perennial_agent import Completion, OwnerScope, PendingRun, SDKConfig
from perennial_agent import schema as s
from perennial_agent.manage import format_operator_result, operator_command
from perennial_agent.operations import ATTENTION_STATES
from tests.helpers import ScriptedModel
from tests.orch import make_sdk
from tests.test_archive import age


async def seed_run(sdk, cid, owner, state, reason=None, seconds=100):
    await sdk.as_owner(owner).create_conversation(cid)
    lease = await sdk.store.acquire("run:" + cid, 30)
    run = await sdk.store.start_run(lease, cid, "PRIVATE_PROMPT_SENTINEL", "request")
    assistant = await sdk.store.append_message(
        lease, cid, run_id=run["id"], role="assistant", content="PRIVATE_OUTPUT_SENTINEL"
    )
    await sdk.store.release(lease)

    def populate(conn):
        now = sdk.store._now(conn)
        conn.execute(
            update(s.runs)
            .where(s.runs.c.id == run["id"])
            .values(status=state, reason=reason, updated_at=now - seconds)
        )
        conn.execute(
            update(s.conversations).where(s.conversations.c.id == cid).values(status=state)
        )
        conn.execute(
            insert(s.tool_executions).values(
                key="key-" + cid,
                conversation_id=cid,
                run_id=run["id"],
                assistant_message_id=assistant.id,
                ordinal=0,
                call_id="call",
                name="run_command",
                arguments="PRIVATE_ARGUMENT_SENTINEL",
                status="uncertain",
            )
        )
        conn.execute(
            insert(s.run_async_state).values(
                run_id=run["id"],
                waiting_reason=reason,
                required_jobs=[],
                created_at=now,
                updated_at=now,
            )
        )

    await sdk.store.call(populate)
    return run


async def quiet_scheduler(sdk):
    sdk._scheduler.cancel()
    await asyncio.gather(sdk._scheduler, return_exceptions=True)


async def test_attention_query_filters_index_and_content_free_single_query(config):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await quiet_scheduler(sdk)
        for i, state in enumerate(ATTENTION_STATES):
            await seed_run(
                sdk,
                "run-" + state,
                "alice" if i % 2 else "bob",
                state,
                "awaiting_generation_gate" if state == "paused" else None,
                seconds=100 + i,
            )
        await seed_run(sdk, "running", "alice", "running", seconds=1)
        queries = []

        def record(conn, cursor, statement, parameters, context, many):
            queries.append(statement)

        event.listen(sdk.store.engine, "before_cursor_execute", record)
        try:
            rows = await sdk.as_system().list_runs()
        finally:
            event.remove(sdk.store.engine, "before_cursor_execute", record)
        assert len(queries) == 1
        assert {row["state"] for row in rows} == set(ATTENTION_STATES)
        assert all(
            row["tool_count"] == 1 and row["execution_keys"] == ["key-" + row["conversation_id"]]
            for row in rows
        )
        assert "PRIVATE_" not in json.dumps(rows)
        assert all("owner_id" in row and row["age_seconds"] >= 100 for row in rows)
        assert len(await sdk.as_system().list_runs(limit=2)) == 2
        assert await sdk.as_system().list_runs(older_than_seconds=1000) == []
        assert all(
            row["owner_id"] == "alice" for row in await sdk.as_system().list_runs(owner_id="alice")
        )
        assert [
            row["state"]
            for row in await sdk.as_system().list_runs(reason="awaiting_generation_gate")
        ] == ["paused"]
        assert [row["state"] for row in await sdk.as_system().list_runs(state="running")] == [
            "running"
        ]
        indexes = await sdk.store.call(lambda c: inspect(c).get_indexes("runs"), write=False)
        assert any(index["column_names"] == ["status", "updated_at", "id"] for index in indexes)
        assert not hasattr(OwnerScope, "list_runs") and not hasattr(OwnerScope, "archive")


@pytest.mark.parametrize(
    "options",
    [
        {"state": "invalid"},
        {"older_than_seconds": -1},
        {"older_than_seconds": float("nan")},
        {"limit": 0},
        {"limit": 1001},
        {"owner_id": ""},
    ],
)
async def test_operator_query_rejects_invalid_filters(config, options):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        with pytest.raises(ValueError):
            await sdk.as_system().list_runs(**options)


async def test_cli_thin_dispatch_json_tables_and_required_confirmation(config, monkeypatch):
    import perennial_agent.manage as manage

    def factory(cfg, **kwargs):
        return make_sdk(cfg, ScriptedModel([]), **kwargs)

    monkeypatch.setattr(manage, "AgentSDK", factory)
    async with factory(config) as sdk:
        await quiet_scheduler(sdk)
        await seed_run(sdk, "attention", "alice", "paused", "awaiting_generation_gate")
    rows, json_output = await operator_command(
        config, ["runs", "--owner", "alice", "--state", "paused", "--json"]
    )
    assert json_output and rows[0]["conversation_id"] == "attention"
    encoded = format_operator_result(rows, json_output=True)
    assert json.loads(encoded) == rows and "PRIVATE_" not in encoded
    table = format_operator_result(rows, json_output=False)
    assert "owner_id" in table and "alice" in table and "key-attention" in table
    assert format_operator_result([], json_output=False) == "No matching records."
    assert "\x1b" not in format_operator_result([{"id": "bad\x1b[31m"}], json_output=False)
    assert await operator_command(config, ["queues", "--json"]) == ([], True)
    with pytest.raises(SystemExit) as error:
        await operator_command(config, ["delete-conversation", "attention"])
    assert error.value.code == 2
    with pytest.raises(PendingRun):
        await operator_command(config, ["delete-conversation", "attention", "--yes"])


async def test_cli_archive_dry_run_and_delete_counts(config, monkeypatch):
    import perennial_agent.manage as manage

    monkeypatch.setattr(manage, "AgentSDK", lambda cfg, **kwargs: make_sdk(cfg, ScriptedModel([]), **kwargs))
    config = config.model_copy(
        update={
            "archive": config.archive.model_copy(
                update={"directory": config.database.url.removeprefix("sqlite:///") + "-archive"}
            )
        }
    )
    async with make_sdk(config, ScriptedModel([Completion("answer")])) as sdk:
        await sdk.as_owner("alice").run("archive", "prompt")
        await age(sdk.store, "archive", 2)
    candidate, _ = await operator_command(
        config, ["archive", "--conversation", "archive", "--dry-run"]
    )
    assert any(row["stream"] == "messages" for row in candidate)
    async with make_sdk(config, ScriptedModel([])) as sdk:
        assert (await sdk.store.conversation("archive"))["archived_until"] == 0
    results, _ = await operator_command(config, ["archive", "--conversation", "archive"])
    assert any(row["stream"] == "messages" for row in results)
    counts, _ = await operator_command(config, ["delete-conversation", "archive", "--yes"])
    assert counts["conversations"] == 1 and counts["blobs"] >= 1
    assert "sql.run_items" in format_operator_result(counts, json_output=False)


def test_operator_configuration_from_environment(monkeypatch):
    for name, value in {
        "ADMISSION_REDIS_URL": "redis://user:secret@localhost/0",
        "ADMISSION_NAMESPACE": "operator-test",
        "MODEL_RPM": "10",
        "MODEL_TPM": "5000",
        "MODEL_QUEUE_KEY": "shared-chat",
        "EMBEDDING_RPD": "100",
        "MODEL_FALLBACKS_JSON": '[{"base_url":"http://backup/v1","model":"fallback","rpm":20}]',
        "ARCHIVE_ENABLED": "true",
        "ARCHIVE_DIRECTORY": "private-archive",
    }.items():
        monkeypatch.setenv(name, value)
    config = SDKConfig.from_env()
    assert config.admission.redis_url.get_secret_value().startswith("redis://")
    assert "secret" not in repr(config)
    assert (
        config.model.rpm == 10
        and config.model.tpm == 5000
        and config.model.queue_key == "shared-chat"
    )
    assert config.embedding.rpd == 100 and config.model_fallbacks[0].model == "fallback"
    assert config.archive.enabled and config.archive.directory == "private-archive"
