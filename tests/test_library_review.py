"""Further full-library regressions: adapter scope, durable input and cleanup."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select, update

from continuum_agent import ArchiveConfig, Completion, ConversationBusy, FileRef
from continuum_agent import schema as s
from continuum_agent.responses import Principal, ResponsesError, ResponsesService
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, make_sdk
from tests.test_sdk_audit_fixes import stop_scheduler
from tests.test_sdk_upgrades import role


def attached(config, tmp_path):
    return config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")})})


async def staged(sdk, *, files=None):
    await sdk.as_owner("owner").create_conversation("c")
    return (await sdk.store.responses.create(principal_id="owner", conversation_id="c",
        model="continuum-local", input_text="inspect", background=True, metadata={},
        request_hash="fixture", previous_response_id=None, idempotency_key=None, files=files))["row"]


async def drain(service):
    tasks = list(service._tasks.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


async def test_responses_recovery_and_reads_are_scoped_to_the_execution_profile(config):
    entered, release = asyncio.Event(), asyncio.Event()
    class Model:
        async def complete(self, messages, **kwargs):
            entered.set()
            await release.wait()
            return Completion("PRIVATE_A_RESPONSE")
    async with make_sdk(config, Model(), partition="a") as a, \
            make_sdk(role(config, "role B"), ScriptedModel([]), partition="b") as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        first, wrong = ResponsesService(a), ResponsesService(b)
        try:
            response = await first.create(Principal("owner"), {
                "model": "continuum-local", "input": "go", "background": True})
            await asyncio.wait_for(entered.wait(), 5)
            await wrong.start()
            assert not wrong._tasks
            with pytest.raises(ResponsesError) as error:
                await wrong.get(Principal("owner"), response["id"])
            assert error.value.status == 404
            assert (await a.store.responses.get(response["id"]))["status"] != "failed"
            release.set()
            await drain(first)
            assert "PRIVATE_A_RESPONSE" in str(await first.get(Principal("owner"), response["id"]))
        finally:
            release.set()
            await first.close()
            await wrong.close()


async def test_idempotency_replay_cannot_return_another_profiles_output(config):
    async with make_sdk(config, ScriptedModel([Completion("PRIVATE_A")]), partition="a") as a, \
            make_sdk(role(config, "role B"), ScriptedModel([]), partition="b") as b:
        first, second = ResponsesService(a), ResponsesService(b)
        try:
            body = {"model": "continuum-local", "input": "go"}
            await first.create(Principal("owner"), body, idempotency_key="shared-key")
            with pytest.raises(ResponsesError) as error:
                await second.create(Principal("owner"), body, idempotency_key="shared-key")
            assert error.value.status == 409
            assert "PRIVATE_A" not in str(error.value)
            assert await b.as_owner("owner").list_conversations() == []
        finally:
            await first.close()
            await second.close()


async def test_conversation_adapter_rechecks_profile_after_its_preflight(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([Completion("A")]), partition="a") as a, \
            make_sdk(role(config, "B"), ScriptedModel([Completion("PRIVATE_B")]), partition="b") as b:
        await a.as_owner("owner").run("c", "first")
        service = ResponsesService(a)
        original = a.store.read_messages
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(a.store, "read_messages", delayed)
        reader = asyncio.create_task(service.conversation_items(Principal("owner"), "c"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await b.as_system().reconfigure_partition("c", expected_partition="a",
                                                    expected_fingerprint=a.profile_fingerprint)
            await b.as_owner("owner").run("c", "private second turn")
            release.set()
            with pytest.raises(ResponsesError) as error:
                await reader
            assert error.value.status == 404
        finally:
            release.set()
            await asyncio.gather(reader, return_exceptions=True)
            await service.close()


async def test_response_cancel_remains_pinned_after_another_caller_promotes_next_turn(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "wait"})]),
                        run_command=PendingExecutor()) as sdk:
        await stop_scheduler(sdk)
        service = ResponsesService(sdk)
        original = sdk._cancel
        try:
            response = await service.create(Principal("owner"), {
                "model": "continuum-local", "input": "go", "background": True})
            await drain(service)
            row = await sdk.store.responses.get(response["id"])
            scope = sdk.as_owner("owner")
            await scope.enqueue(row["conversation_id"], "next", request_id="next", when_busy="queue")
            async def delayed(*args, **kwargs):
                entered.set()
                await release.wait()
                return await original(*args, **kwargs)
            monkeypatch.setattr(sdk, "_cancel", delayed)
            cancellation = asyncio.create_task(service.cancel(Principal("owner"), response["id"]))
            await asyncio.wait_for(entered.wait(), 5)
            await original(row["conversation_id"], run_id=row["run_id"])
            promoted = (await scope.get_queued_request(row["conversation_id"], "next"))["run_id"]
            release.set()
            await cancellation
            assert (await scope.status(row["conversation_id"]))["active_run_id"] == promoted
            assert (await sdk.store.get_run(promoted))["cancel_requested_at"] is None
        finally:
            release.set()
            await service.close()


async def test_staged_response_attachments_survive_restart_and_cleanup(config, tmp_path):
    config = attached(config, tmp_path)
    async with make_sdk(config, ScriptedModel([])) as first:
        file = await first.as_owner("owner").upload_file(b"PRIVATE_STAGED_FILE", filename="proof.txt", media_type="text/plain")
        row = await staged(first, files=[file])
        await first.store.delete_file_rows([file["id"]])
        assert await first.as_owner("owner").get_file(file["id"])
    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model) as restarted:
        service = ResponsesService(restarted)
        try:
            await service.start()
            await drain(service)
            assert (await service.get(Principal("owner"), row["id"]))["status"] == "completed"
            assert "PRIVATE_STAGED_FILE" in str(model.calls[0]["messages"])
            assert await restarted.store.call(lambda conn: conn.scalar(select(func.count()).select_from(s.response_input_files))) == 0
            await restarted.store.delete_file_rows([file["id"]])
            assert await restarted.as_owner("owner").get_file(file["id"])
        finally:
            await service.close()


async def test_unaccepted_legacy_response_with_unknown_files_fails_without_model_execution(config):
    model = ScriptedModel([])
    async with make_sdk(config, model) as sdk:
        row = await staged(sdk)
        await sdk.store.call(lambda conn: conn.execute(update(s.responses).values(input_files=None)))
        service = ResponsesService(sdk)
        try:
            await service.start()
            await drain(service)
            result = await service.get(Principal("owner"), row["id"])
            assert result["error"]["code"] == "input_acceptance_unknown"
            assert not model.calls
        finally:
            await service.close()


async def test_response_recovery_retries_a_live_acceptance_lease_instead_of_failing(config, monkeypatch):
    busy = asyncio.Event()
    async with make_sdk(config, ScriptedModel([Completion("done")])) as sdk:
        row = await staged(sdk)
        lease = await sdk.store.acquire("run:c", 30)
        original = sdk._enqueue
        async def observed(*args, **kwargs):
            try:
                return await original(*args, **kwargs)
            except ConversationBusy:
                busy.set()
                raise
        monkeypatch.setattr(sdk, "_enqueue", observed)
        service = ResponsesService(sdk)
        try:
            await service.start()
            await asyncio.wait_for(busy.wait(), 5)
            assert (await sdk.store.responses.get(row["id"]))["status"] != "failed"
            await sdk.store.release(lease)
            await drain(service)
            assert (await service.get(Principal("owner"), row["id"]))["status"] == "completed"
        finally:
            await sdk.store.release(lease)
            await service.close()


async def test_response_usage_survives_event_archival(config, tmp_path):
    config = config.model_copy(update={"archive": ArchiveConfig(enabled=True, directory=str(tmp_path / "archives"), cold_after_days=0)})
    model = ScriptedModel([Completion("done", usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})])
    async with make_sdk(config, model) as sdk:
        await stop_scheduler(sdk)
        row = await staged(sdk)
        run = await sdk.as_owner("owner").run("c", "inspect", request_id=row["id"])
        await sdk.store.responses.update(row["id"], run_id=run.run_id)
        await sdk.archive.archive("c", "events")
        assert await sdk.store.call(lambda conn: conn.scalar(select(func.count()).select_from(s.events).where(s.events.c.kind == "model.usage.recorded"))) == 0
        service = ResponsesService(sdk)
        try:
            result = await service.get(Principal("owner"), row["id"])
            assert result["usage"]["input_tokens"] == 7
            assert result["usage"]["output_tokens"] == 3
        finally:
            await service.close()


async def test_delete_preserves_a_file_reserved_by_another_staged_response(config, tmp_path):
    config = attached(config, tmp_path)
    async with make_sdk(config, ScriptedModel([Completion("A"), Completion("B")])) as sdk:
        scope = sdk.as_owner("owner")
        file = await scope.upload_file(b"shared proof", filename="proof.txt", media_type="text/plain")
        await scope.run("a", "go", attachments=[FileRef(file["id"])])
        row = await staged(sdk, files=[file])
        await scope.delete_conversation("a")
        assert await scope.get_file(file["id"])
        service = ResponsesService(sdk)
        try:
            await service.start()
            await drain(service)
            assert (await service.get(Principal("owner"), row["id"]))["status"] == "completed"
        finally:
            await service.close()


async def test_conversation_list_and_cursor_exclude_other_profiles(config):
    async with make_sdk(config, ScriptedModel([]), partition="a") as a, \
            make_sdk(role(config, "B"), ScriptedModel([]), partition="b") as b:
        await a.as_owner("owner").create_conversation("a")
        await b.as_owner("owner").create_conversation("b")
        assert [row["id"] for row in await a.as_owner("owner").list_conversations()] == ["a"]
        from continuum_agent import UnknownConversation
        with pytest.raises(UnknownConversation):
            await a.as_owner("owner").list_conversations(after="b")


async def test_failed_response_insert_rolls_back_its_new_branch(config, monkeypatch):
    from continuum_agent import responses_store
    async with make_sdk(config, ScriptedModel([Completion("first"), Completion("second")])) as sdk:
        service = ResponsesService(sdk)
        try:
            principal = Principal("owner")
            first = await service.create(principal, {"model": "continuum-local", "input": "first"})
            await service.create(principal, {"model": "continuum-local", "input": "second", "previous_response_id": first["id"]})
            before = await sdk.as_owner("owner").list_conversations()
            monkeypatch.setattr(responses_store, "new_response_id", lambda: first["id"])
            with pytest.raises(ResponsesError) as error:
                await service.create(principal, {"model": "continuum-local", "input": "branch", "previous_response_id": first["id"]})
            assert error.value.status == 409
            assert await sdk.as_owner("owner").list_conversations() == before
        finally:
            await service.close()


async def test_cancelled_enqueue_cleans_only_unreferenced_uploads(config, tmp_path, monkeypatch):
    config = attached(config, tmp_path)
    accepted, release = asyncio.Event(), asyncio.Event()
    from continuum_agent import Attachment
    async with make_sdk(config, ScriptedModel([Completion("done")])) as sdk:
        original = sdk.store.requests.accept
        async def pause_after_commit(*args, **kwargs):
            result = await original(*args, **kwargs)
            accepted.set()
            await release.wait()
            return result
        monkeypatch.setattr(sdk.store.requests, "accept", pause_after_commit)
        scope = sdk.as_owner("owner")
        request = asyncio.create_task(scope.enqueue("c", "go", request_id="stable",
            when_busy="queue", attachments=[Attachment(b"DURABLE_CANCELLED_INPUT", "text/plain", "input.txt")]))
        await asyncio.wait_for(accepted.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert (await scope.get_queued_request("c", "stable"))["state"] == "promoted"
        assert (await scope.resume("c")).status == "completed"


async def test_response_creation_rejects_replacement_of_its_target_generation(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([])) as sdk:
        scope = sdk.as_owner("owner")
        await scope.create_conversation("c")
        original = sdk.store.responses.create
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(sdk.store.responses, "create", delayed)
        service = ResponsesService(sdk)
        request = asyncio.create_task(service.create(Principal("owner"), {
            "model": "continuum-local", "input": "old request", "conversation": "c"}))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await scope.delete_conversation("c")
            await scope.create_conversation("c")
            release.set()
            with pytest.raises(ResponsesError) as error:
                await request
            assert error.value.status == 404
            assert (await scope.status("c"))["active_run_id"] is None
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)
            await service.close()

async def test_delayed_response_resume_does_not_drive_the_next_run(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    model = ScriptedModel([Completion("original"), Completion("NEXT_MUST_NOT_RUN")])
    async with make_sdk(config, model) as sdk:
        await stop_scheduler(sdk)
        row = await staged(sdk)
        first = await sdk.as_owner("owner").enqueue("c", "inspect", request_id=row["id"])
        await sdk.store.responses.update(row["id"], run_id=first.run_id)
        service = ResponsesService(sdk)
        original = sdk._resume
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(sdk, "_resume", delayed)
        try:
            await service.start()
            await asyncio.wait_for(entered.wait(), 5)
            await original("c")
            next_run = await sdk.as_owner("owner").enqueue("c", "next", request_id="next")
            release.set()
            await drain(service)
            assert len(model.calls) == 1
            assert (await sdk.store.get_run(next_run.run_id))["status"] == "queued"
            assert (await service.get(Principal("owner"), row["id"]))["status"] == "completed"
        finally:
            release.set()
            await service.close()


async def test_staged_cancellation_finds_an_unbound_accepted_run(config):
    model = ScriptedModel([])
    async with make_sdk(config, model) as sdk:
        await stop_scheduler(sdk)
        row = await staged(sdk)
        run = await sdk.as_owner("owner").enqueue("c", "inspect", request_id=row["id"])
        await sdk.store.responses.update(row["id"], cancel_requested=True)
        service = ResponsesService(sdk)
        try:
            await service.start()
            await drain(service)
            assert (await sdk.store.get_run(run.run_id))["status"] == "cancelled"
            assert not model.calls
        finally:
            await service.close()


async def test_terminal_staging_cancellation_blocks_late_run_acceptance(config):
    from continuum_agent import ProtocolError
    async with make_sdk(config, ScriptedModel([])) as sdk:
        row = await staged(sdk)
        await sdk.store.responses.update(row["id"], cancel_requested=True)
        assert (await sdk.store.responses.cancel_staged(row["id"]))["status"] == "cancelled"
        with pytest.raises(ProtocolError):
            await sdk.as_owner("owner").enqueue("c", "inspect", request_id=row["id"])
        assert (await sdk.as_owner("owner").status("c"))["active_run_id"] is None


async def test_schema21_migration_preserves_response_and_feed_state(config):
    from continuum_agent.store import Store
    async with make_sdk(config, ScriptedModel([])) as sdk:
        row = await staged(sdk)
        before = await sdk.store.call(lambda conn: dict(conn.execute(select(s.sdk_state)).mappings().one()), write=False)
        def downgrade(conn):
            conn.exec_driver_sql("DROP TABLE response_input_files")
            conn.exec_driver_sql("ALTER TABLE responses DROP COLUMN input_files")
            conn.exec_driver_sql("DROP INDEX ix_event_feed_conversation_kind")
            conn.execute(update(s.schema_revision).values(revision=21))
        await sdk.store.call(downgrade)
    store = Store(config.database)
    try:
        await store.migrate()
        await store.check_schema()
        restored = await store.responses.get(row["id"])
        assert restored["input_files"] is None
        assert restored["input_text"] == "inspect"
        after = await store.call(lambda conn: dict(conn.execute(select(s.sdk_state)).mappings().one()), write=False)
        assert before == after
    finally:
        await store.close()

async def test_empty_response_cleanup_preserves_signals_and_other_profiles(config):
    from continuum_agent import ExternalSignal
    async with make_sdk(config, ScriptedModel([]), partition="a") as a, \
            make_sdk(role(config, "B"), ScriptedModel([]), partition="b") as b:
        await a.as_owner("owner").create_conversation("signalled")
        await a.as_owner("owner").submit_signal("signalled", ExternalSignal(
            event_id="event", event_type="message.received", source="host", payload={"value": 1}))
        assert not await a.store.delete_conversation_if_empty("signalled", "owner")
        assert await a.as_owner("owner").pending_signals("signalled")
        await b.as_owner("owner").create_conversation("foreign")
        assert not await a.store.delete_conversation_if_empty("foreign", "owner")
        assert await b.as_owner("owner").status("foreign")

async def test_legacy_response_recovers_its_already_accepted_file_input(config, tmp_path):
    config = attached(config, tmp_path)
    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model) as sdk:
        await stop_scheduler(sdk)
        scope = sdk.as_owner("owner")
        file = await scope.upload_file(b"LEGACY_ACCEPTED_FILE", filename="proof.txt", media_type="text/plain")
        row = await staged(sdk, files=[file])
        run = await scope.enqueue("c", "inspect", request_id=row["id"], attachments=[FileRef(file["id"])])
        await sdk.store.call(lambda conn: conn.execute(update(s.responses).where(
            s.responses.c.id == row["id"]).values(input_files=None)))
        service = ResponsesService(sdk)
        try:
            await service.start()
            await drain(service)
            result = await service.get(Principal("owner"), row["id"])
            assert result["status"] == "completed"
            assert (await sdk.store.responses.get(row["id"]))["run_id"] == run.run_id
            assert "LEGACY_ACCEPTED_FILE" in str(model.calls)
            assert await sdk.store.call(lambda conn: conn.scalar(select(func.count()).select_from(s.runs))) == 1
        finally:
            await service.close()

async def test_staged_response_prevents_reconfiguration_until_terminal(config):
    from continuum_agent import PendingRun
    async with make_sdk(config, ScriptedModel([]), partition="a") as a, \
            make_sdk(role(config, "B"), ScriptedModel([]), partition="b") as b:
        row = await staged(a)
        with pytest.raises(PendingRun, match="staged response"):
            await a.as_owner("owner").reconfigure_identity("c", None)
        with pytest.raises(PendingRun, match="staged response"):
            await a.as_owner("owner").reconfigure_history_search("c", False)
        with pytest.raises(PendingRun, match="staged response"):
            await b.as_system().reconfigure_partition("c", expected_partition="a",
                expected_fingerprint=a.profile_fingerprint)
        await a.store.responses.update(row["id"], cancel_requested=True)
        assert (await a.store.responses.cancel_staged(row["id"]))["status"] == "cancelled"
        moved = await b.as_system().reconfigure_partition("c", expected_partition="a",
            expected_fingerprint=a.profile_fingerprint)
        assert moved["partition"] == "b"
