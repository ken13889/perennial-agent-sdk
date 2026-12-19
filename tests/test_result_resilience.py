"""Regressions from the result-storage resilience review."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest
from sqlalchemy import select, update

from perennial_agent import Completion, EndpointConfig, ToolResultConfig
from perennial_agent import schema as s
from perennial_agent.blob_lifecycle import write_pending
from perennial_agent.blobstores import FilesystemBlobStore
from perennial_agent.tool_results import SummaryContext, ToolResultStore
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk
from tests.test_async_jobs import _stop_scheduler
from tests.test_synthetic_delivery import complete, lifecycle


def isolated(config, tmp_path, **changes):
    return config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")}), **changes})


async def save(results, content, *, key=None, is_error=False, summarize=False):
    return await results.persist(conversation_id="c", owner_id="test-owner", run_id=None,
        call_id="call", execution_key=key, tool_name="run_command", job_id=None,
        content=content, is_error=is_error, summarize=summarize,
        summary_context=SummaryContext([], {}))


@pytest.fixture
async def results(store, tmp_path):
    await store.create_conversation("c", "system", owner_id="test-owner")
    return ToolResultStore(store, FilesystemBlobStore(tmp_path / "blobs"), ToolResultConfig())


@pytest.mark.parametrize("content", [
    '{"type":"stored_tool_result"}',
    '{"type":"stored_tool_result","result_id":"res_fake","bytes":"invalid"}',
    '{"type":"stored_tool_result","result_id":"res_fake","bytes":-999}',
    '{"type":"stored_tool_result","result_id":"res_fake","bytes":999999999}',
    "[" * 1500 + "0" + "]" * 1500,
])
async def test_application_output_cannot_impersonate_sdk_metadata(config, tmp_path, content):
    async def handler(arguments, context):
        return content
    async with make_sdk(isolated(config, tmp_path), ScriptedModel([
        tool_completion("run_command", {"command": "test"}), Completion("done")]), run_command=handler) as sdk:
        run = await sdk.as_owner("test-owner").run("c", "task")
        assert run.status == "completed"
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["result"] == content
        assert jobs[0]["result_bytes"] == len(content.encode())


async def test_large_fake_envelope_is_offloaded_as_application_text(config, tmp_path):
    content = json.dumps({"type": "stored_tool_result", "bytes": 1, "padding": "x" * 15000})
    async def handler(arguments, context):
        return content
    async with make_sdk(isolated(config, tmp_path), ScriptedModel([
        tool_completion("run_command", {"command": "test"}), Completion("done")]), run_command=handler) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        assert row["byte_size"] == len(content.encode())
        assert sdk.attachment_store.blobs.get(row["key"]) == content.encode()


@pytest.mark.parametrize("content", ["x" * 15000, "\0\n" * 8000])
async def test_quota_prefix_is_not_persisted_again_during_reply_commit(config, tmp_path, content):
    async def handler(arguments, context):
        return content
    tuned = isolated(config, tmp_path, tool_results=ToolResultConfig(max_total_bytes_per_owner=1))
    async with make_sdk(tuned, ScriptedModel([
        tool_completion("run_command", {"command": "test"}), Completion("done")]), run_command=handler) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        message = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        payload = json.loads(message.content)
        assert payload["type"] == "truncated_tool_result" and payload["truncated_reason"] == "quota"
        assert payload["text"] == content[:tuned.tool_results.inline_max_chars]
        assert await sdk.store.call(lambda c: c.scalar(select(s.tool_results.c.id))) is None


async def test_result_from_another_execution_cannot_be_anchored_or_spoof_size(config, tmp_path):
    body = []
    async def handler(arguments, context):
        return body[0]
    async with make_sdk(isolated(config, tmp_path), ScriptedModel([
        tool_completion("run_command", {"command": "test"}), Completion("done")]), run_command=handler) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        saved = await save(sdk.tool_results, "x" * 13000, key="another-execution")
        body.append(saved.text)
        await sdk.as_owner("test-owner").run("c", "task")
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        assert row["message_id"] is None
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["result_bytes"] == len(saved.text.encode())


async def test_swept_write_never_resurrects_a_row_or_bypasses_quota(results, monkeypatch):
    results.config = ToolResultConfig(max_total_bytes_per_owner=13000)
    started, release = threading.Event(), threading.Event()
    put = results.blobs.put
    def blocked(key, data):
        if data.startswith(b"a"):
            started.set()
            assert release.wait(10)
        put(key, data)
    monkeypatch.setattr(results.blobs, "put", blocked)
    writing = asyncio.create_task(save(results, "a" * 13000))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await results.store.call(lambda c: c.execute(update(s.tool_results).values(created_at=0)))
        assert await results.sweep() == 1
        second = await save(results, "b" * 13000)
        assert second.result_id
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="reservation expired"):
        await writing
    rows = await results.store.call(lambda c: list(c.execute(select(s.tool_results)).mappings()))
    assert len(rows) == 1 and rows[0]["id"] == second.result_id
    assert len([p for p in results.blobs.root.rglob("*") if p.is_file()]) == 1


async def test_result_age_uses_the_database_clock(results, monkeypatch):
    monkeypatch.setattr("perennial_agent.tool_results.time.time", lambda: 0)
    saved = await save(results, "x" * 13000)
    assert saved.row["created_at"] > results.config.pending_grace_seconds
    assert await results.sweep() == 0


async def test_blob_cleanup_intent_survives_delete_failure(results, monkeypatch):
    saved = await save(results, "x" * 13000)
    await results.store.call(lambda c: c.execute(update(s.tool_results).values(created_at=0)))
    delete_blob = results.blobs.delete

    def unavailable(key):
        raise OSError("temporary storage failure")

    monkeypatch.setattr(results.blobs, "delete", unavailable)
    assert await results.sweep() == 1
    assert await results.store.call(lambda c: c.scalar(select(s.archive_gc.c.key))) == saved.row["key"]
    assert results.blobs.get(saved.row["key"])

    monkeypatch.setattr(results.blobs, "delete", delete_blob)
    assert await results.sweep() == 0
    assert await results.store.call(lambda c: c.scalar(select(s.archive_gc.c.key))) is None
    with pytest.raises(FileNotFoundError):
        results.blobs.get(saved.row["key"])


@pytest.mark.parametrize("phase", ["write", "summary"])
async def test_lost_result_lease_cannot_publish_or_mutate_metadata(results, monkeypatch, phase):
    from perennial_agent import LeaseLost
    started, release_thread = threading.Event(), threading.Event()
    summarizing, release_summary = asyncio.Event(), asyncio.Event()
    put = results.blobs.put
    def blocked(key, data):
        started.set()
        assert release_thread.wait(10)
        put(key, data)
    async def summary(*args):
        summarizing.set()
        await release_summary.wait()
        return "late digest", 13000
    if phase == "write":
        monkeypatch.setattr(results.blobs, "put", blocked)
    results.summarizer = summary
    task = asyncio.create_task(save(results, "x" * 13000, key="execution", summarize=phase == "summary"))
    try:
        if phase == "write":
            assert await asyncio.to_thread(started.wait, 5)
        else:
            await asyncio.wait_for(summarizing.wait(), 5)
        await results.store.call(lambda c: c.execute(update(s.leases).where(
            s.leases.c.resource.startswith("tool-result:")).values(
                owner="successor", fence=s.leases.c.fence + 1)))
    finally:
        release_thread.set()
        release_summary.set()
    with pytest.raises(LeaseLost):
        await task
    rows = await results.store.call(lambda c: list(c.execute(select(s.tool_results)).mappings()))
    if phase == "write":
        assert rows == []
        assert not [p for p in results.blobs.root.rglob("*") if p.is_file()]
    else:
        assert len(rows) == 1 and rows[0]["state"] == "ready"
        assert rows[0]["summary"] is None and rows[0]["summary_status"] == "none"


@pytest.mark.parametrize("mode", ["read", "regex"])
@pytest.mark.parametrize("broken", [b"short", b"\xff"])
async def test_corrupt_blobs_are_reported_instead_of_returning_stuck_cursors(results, mode, broken):
    saved = await save(results, "x" * 13000)
    results.blobs.put(saved.row["key"], broken)
    result = await results.read("c", result_id=saved.result_id, mode=mode, pattern="absent")
    assert result.is_error and saved.result_id in result.content


@pytest.mark.parametrize("pattern,expected", [("^needle", 0), ("needle$", 0), ("tail$", 1), ("^next$", 1)])
async def test_regex_anchors_use_real_line_boundaries(results, pattern, expected):
    content = "z" * 7680 + "needle" + "z" * 10000 + "tail\nnext\n"
    saved = await save(results, content)
    page = await results.read("c", result_id=saved.result_id, mode="regex", pattern=pattern)
    assert not page.is_error
    payload = json.loads(page.content)
    assert payload["complete"] and len(payload["hits"]) == expected


async def test_error_flag_is_part_of_result_reuse(results):
    first = await save(results, "x" * 13000, key="execution")
    second = await save(results, "x" * 13000, key="execution", is_error=True)
    assert first.result_id != second.result_id
    assert json.loads(second.text)["is_error"] is True


async def test_truncated_prefix_reuse_preserves_original_size(results):
    results.config = ToolResultConfig(max_bytes=1024)
    first = await save(results, "x" * 13000, key="execution")
    second = await save(results, "x" * 14000, key="execution")
    assert first.result_id != second.result_id
    assert second.row["original_byte_size"] == 14000
    assert first.row["key"] == second.row["key"]


@pytest.mark.parametrize("limits", [ToolResultConfig(max_bytes=1024), ToolResultConfig(max_total_bytes_per_owner=1)])
async def test_submission_conflicts_compare_full_text(config, tmp_path, limits):
    from perennial_agent import ToolResultConflict
    from tests.orch import PendingExecutor, build_then_answer

    async with make_sdk(isolated(config, tmp_path, tool_results=limits), build_then_answer(),
                        run_command=PendingExecutor()) as sdk:
        owner = sdk.as_owner("test-owner")
        run = await owner.run("c", "task")
        key = run.waiting_on[0]
        prefix = "x" * 15000

        async def submit(tail):
            return await owner.submit_tool_result("c", execution_key=key, result=prefix + tail,
                                                  executor_ref="docker-gw")

        assert (await submit("first")).status == "accepted"
        assert (await submit("first")).status == "duplicate"
        with pytest.raises(ToolResultConflict):
            await submit("other")
        assert (await owner.resume("c")).status == "completed"


async def test_escaped_regex_pages_fit_and_resume_without_losing_hits(results):
    results.config = ToolResultConfig(page_max_chars=1024)
    text = ("x\0" * 100 + "tag") * 100
    saved = await save(results, text)
    cursor, starts = None, []
    for _ in range(101):
        result = await results.read("c", result_id=saved.result_id, mode="regex",
                                    pattern="tag", context_lines=0, cursor=cursor)
        assert not result.is_error and len(result.content) <= 1024
        page = json.loads(result.content)
        assert all("tag" in hit["text"] for hit in page["hits"])
        starts.extend(hit["start"] for hit in page["hits"])
        if page["complete"]:
            break
        assert page["hits"] and page["next_cursor"] != cursor
        cursor = page["next_cursor"]
    else:
        pytest.fail("regex pagination did not finish")
    assert starts == [i for i in range(len(text)) if text.startswith("tag", i)]


async def test_reduce_coverage_excludes_digests_dropped_to_fit(config, tmp_path):
    tuned = isolated(config, tmp_path, model=EndpointConfig(context_window=4096),
        tool_results=ToolResultConfig(summarize=True, summary_max_requests=3, summary_max_input_chars=40000))
    async def handler(arguments, context):
        return "x" * 40000
    model = ScriptedModel([tool_completion("run_command", {"command": "test"}), Completion("done")],
        summaries=[Completion("D" * 6000), Completion("E" * 6000), Completion("reduced")])
    async with make_sdk(tuned, model, run_command=handler) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        calls = [c for c in model.calls if c["summarizing"]]
        assert len(calls) == 3 and row["summary_status"] == "ready"
        first_chunk = calls[0]["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
        assert row["summary_covered_chars"] == len(first_chunk)
        assert "E" * 20 not in calls[-1]["messages"][-1]["content"]


async def test_result_observer_errors_cannot_discard_a_ready_result(results, caplog):
    class Events:
        async def emit(self, *args):
            raise RuntimeError("PRIVATE_OBSERVER_DETAIL")
    async def summary(*args):
        return "digest", 13000
    results.events, results.summarizer = Events(), summary
    saved = await save(results, "x" * 13000, summarize=True)
    assert saved.row["state"] == "ready" and saved.row["summary_status"] == "ready"
    assert "PRIVATE_OBSERVER_DETAIL" not in caplog.text


async def test_cleanup_failure_does_not_mask_the_original_write_failure():
    error = OSError("primary")
    def write():
        raise error
    async def ready():
        pytest.fail("ready cannot run after a failed write")
    async def discard():
        raise RuntimeError("secondary")
    with pytest.raises(OSError) as caught:
        await write_pending(write=write, ready=ready, discard=discard)
    assert caught.value is error


async def test_expired_file_upload_reservation_is_not_recreated(config, tmp_path, monkeypatch):
    async with make_sdk(isolated(config, tmp_path), ScriptedModel([])) as sdk:
        async def expired(file_id):
            await sdk.store.delete_file_row(file_id)
            return False
        monkeypatch.setattr(sdk.store, "mark_file_ready", expired)
        with pytest.raises(RuntimeError, match="reservation expired"):
            await sdk.as_owner("test-owner").upload_file(b"text content", filename="content.txt", media_type="text/plain")
        assert await sdk.store.call(lambda c: c.scalar(select(s.files.c.id))) is None
        assert not [p for p in (tmp_path / "files").rglob("*") if p.is_file()]


async def test_expired_upload_retains_retry_when_blob_deletion_fails(config, tmp_path, monkeypatch):
    async with make_sdk(isolated(config, tmp_path), ScriptedModel([])) as sdk:
        await _stop_scheduler(sdk)
        async def expired(file_id):
            await sdk.store.delete_file_row(file_id)
            return False
        original = sdk.attachment_store.blobs.delete

        def fail(key):
            raise OSError("storage unavailable")

        monkeypatch.setattr(sdk.store, "mark_file_ready", expired)
        monkeypatch.setattr(sdk.attachment_store.blobs, "delete", fail)
        with pytest.raises(RuntimeError, match="reservation expired"):
            await sdk.as_owner("test-owner").upload_file(
                b"text content", filename="content.txt", media_type="text/plain")
        assert len(await sdk.store.stale_pending_files(sdk.config.attachments.pending_grace_seconds)) == 1
        monkeypatch.setattr(sdk.attachment_store.blobs, "delete", original)
        assert await sdk.files.sweep_stale_uploads() == 1
        assert not [path for path in (tmp_path / "files").rglob("*") if path.is_file()]


async def test_notice_event_failure_cannot_discard_a_successful_generation(config):
    class Model:
        calls = 0
        async def complete(self, *args, **kwargs):
            from perennial_agent import ProviderError
            self.calls += 1
            if self.calls == 1:
                raise ProviderError("reject", status_code=400)
            return Completion("accepted")
    generation = await lifecycle(config, Model())
    async def event(*args):
        raise RuntimeError("observer unavailable")
    generation.delivery_event = event
    result = await complete(generation)
    assert result.content == "accepted" and result.raw["delivery_form"] == "notice"
