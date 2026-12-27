from __future__ import annotations

import asyncio
import json
import threading

import pytest
from sqlalchemy import select, update

from perennial_agent import Completion, ToolResultConfig
from perennial_agent import schema as s
from perennial_agent.blobstores import FilesystemBlobStore, S3BlobStore
from perennial_agent.tool_results import DENIED, EmptySummaryError, SummaryContext, ToolResultStore
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk


@pytest.fixture
async def results(store, tmp_path):
    await store.create_conversation("c", "system", owner_id="owner")
    return ToolResultStore(store, FilesystemBlobStore(tmp_path / "results"), ToolResultConfig())


async def persist(results, content, **kwargs):
    return await results.persist(conversation_id="c", owner_id="owner", run_id=None,
        call_id="call", execution_key=kwargs.pop("execution_key", None), tool_name="test",
        job_id=None, content=content, is_error=False, summarize=kwargs.pop("summarize", False),
        summary_context=SummaryContext([], {}), **kwargs)


async def test_threshold_utf8_ranged_pages_and_cursor_binding(results):
    assert (await persist(results, "x" * 12000)).row is None
    content = "résumé 日本 😀\n" * 2100
    saved = await persist(results, content, execution_key="key")
    assert saved.row["state"] == "ready"
    assert json.loads(saved.text)["bytes"] == len(content.encode())
    assert (await persist(results, content, execution_key="key")).result_id == saved.result_id
    assert results.blobs.get(saved.row["key"]) == content.encode()
    cursor, parts = None, []
    while True:
        page = await results.read("c", result_id=saved.result_id, max_chars=137, cursor=cursor)
        assert not page.is_error
        header, text = page.content.split("\n", 1)
        parts.append(text)
        cursor = header.split("next_cursor=", 1)[1][:-1]
        if cursor == "none":
            break
    assert "".join(parts) == content
    another = await persist(results, content + "!")
    page = await results.read("c", result_id=saved.result_id, max_chars=5)
    cursor = page.content.split("next_cursor=", 1)[1].split("]", 1)[0]
    assert (await results.read("c", result_id=another.result_id, cursor=cursor)).is_error
    assert (await results.read("c", result_id=saved.result_id, mode="regex", pattern="résumé", cursor=cursor)).is_error
    assert (await results.read("c", result_id=saved.result_id, cursor="not-base64!")).is_error


async def test_regex_limits_unicode_literal_case_and_invalid_patterns(results, capfd):
    content = ("before\nrésumé TAG=value\nafter\n" * 900)
    saved = await persist(results, content)
    cursor, found = None, []
    while True:
        page = await results.read("c", result_id=saved.result_id, mode="regex", pattern="tag=VALUE",
            case_sensitive=False, fixed_string=True, limit=3, cursor=cursor)
        assert not page.is_error
        value = json.loads(page.content)
        assert len(page.content) <= results.config.page_max_chars
        found.extend(value["hits"])
        cursor = value["next_cursor"]
        if value["complete"]:
            break
    expected = [i for i in range(len(content)) if content.startswith("TAG=value", i)]
    assert [hit["start"] for hit in found] == expected
    assert found[0]["line"] == 2
    assert found[0]["context_before"] == ["before"]
    for pattern in ["(", r"(a)\1", "(?=a)"]:
        result = await results.read("c", result_id=saved.result_id, mode="regex", pattern=pattern)
        assert result.is_error
    assert capfd.readouterr().err == ""
    literal = json.loads((await results.read("c", result_id=saved.result_id,
        mode="regex", pattern=".*", fixed_string=True)).content)
    assert literal["hits"] == []


async def test_regex_overlap_and_large_pathological_pattern(results):
    content = "a" * 8188 + "MARKER" + "a" * 20000
    saved = await persist(results, content)
    result = json.loads((await results.read("c", result_id=saved.result_id,
        mode="regex", pattern="MARKER")).content)
    assert [(h["start"], h["end"]) for h in result["hits"]] == [(8188, 8194)]
    line = await results.read("c", result_id=saved.result_id, cursor=result["hits"][0]["read_cursor"])
    assert "characters 0-" in line.content
    saved = await persist(results, "a" * (5 * 1024 * 1024))
    result = await asyncio.wait_for(results.read("c", result_id=saved.result_id,
        mode="regex", pattern="(a+)+$", limit=1), timeout=15)
    assert not result.is_error


async def test_access_lineage_and_missing_blob(results):
    saved = await persist(results, "private\n" * 3000)
    await results.store.create_conversation("other", "system", owner_id="someone")
    assert (await results.read("other", result_id=saved.result_id)).content == DENIED
    assert (await results.read("c", result_id="res_unknown")).content == DENIED
    results.blobs.delete(saved.row["key"])
    result = await results.read("c", result_id=saved.result_id)
    assert result.is_error and saved.result_id in result.content


async def test_truncation_quota_summary_reuse_and_failure(results):
    results.config = ToolResultConfig(max_bytes=1003)
    saved = await persist(results, "😀" * 12001)
    assert saved.row["byte_size"] == 1000
    assert saved.row["truncated_reason"] == "max_bytes"
    assert results.blobs.get(saved.row["key"]).decode() == "😀" * 250
    results.config = ToolResultConfig(max_total_bytes_per_owner=1000)
    quota = await persist(results, "x" * 12001)
    assert quota.row is None and json.loads(quota.text)["truncated_reason"] == "quota"
    results.config = ToolResultConfig()
    summaries = []
    async def summarize(row, text, context):
        summaries.append(row["id"])
        return "digest", len(text)
    results.summarizer = summarize
    saved = await persist(results, "y" * 13000, summarize=True, execution_key="once")
    assert saved.row["summary_status"] == "ready"
    assert (await persist(results, "y" * 13000, summarize=True, execution_key="once")).result_id == saved.result_id
    assert len(summaries) == 1
    for exc, code in [(TimeoutError(), "timeout"), (RuntimeError(), "provider_error"),
                      (EmptySummaryError(), "empty"), (ValueError("invalid context"), "provider_error"), (asyncio.CancelledError(), "cancelled")]:
        async def fail(row, text, context, error=exc):
            raise error
        results.summarizer = fail
        saved = await persist(results, "z" * 13000, summarize=True)
        assert saved.row["summary_status"] == "failed"
        assert saved.row["summary_error"] == code


async def test_blob_failure_sweep_and_shared_references(results, monkeypatch):
    put = results.blobs.put
    def fail(*args):
        raise OSError("failed")
    monkeypatch.setattr(results.blobs, "put", fail)
    with pytest.raises(OSError):
        await persist(results, "a" * 13000)
    assert await results.store.call(lambda c: c.scalar(select(s.tool_results.c.id))) is None
    monkeypatch.setattr(results.blobs, "put", put)
    first = await persist(results, "b" * 13000)
    second = await persist(results, "b" * 13000)
    await results.store.call(lambda c: c.execute(update(s.tool_results).where(
        s.tool_results.c.id == first.result_id).values(created_at=0)))
    assert await results.sweep() == 1
    assert results.blobs.get(second.row["key"]) == b"b" * 13000
    await results.store.call(lambda c: c.execute(update(s.tool_results).values(created_at=0)))
    assert await results.sweep() == 1
    with pytest.raises(FileNotFoundError):
        results.blobs.get(first.row["key"])


async def test_blob_write_releases_database_workers(results, monkeypatch):
    results.store._slots = asyncio.Semaphore(1)
    started, release = threading.Event(), threading.Event()
    put = results.blobs.put
    def blocked(key, data):
        started.set()
        assert release.wait(10)
        put(key, data)
    monkeypatch.setattr(results.blobs, "put", blocked)
    task = asyncio.create_task(persist(results, "x" * 13000))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await asyncio.wait_for(results.store.create_conversation("unblocked", "system", owner_id="other"), 2)
    finally:
        release.set()
        await task


def test_blob_ranges_and_s3_range_header(tmp_path):
    blobs = FilesystemBlobStore(tmp_path)
    blobs.put("key", "résumé".encode())
    assert b"".join(blobs.iter_bytes("key", 2, start=3)) == "sumé".encode()
    class Client:
        def get_object(self, **kwargs):
            import io
            assert kwargs == {"Bucket": "bucket", "Key": "key", "Range": "bytes=3-"}
            return {"Body": io.BytesIO(b"suffix")}
    assert b"".join(S3BlobStore("bucket", client=Client()).iter_bytes("key", start=3)) == b"suffix"


async def test_foreground_uses_reference_and_read_tool_without_history(config, tmp_path):
    text = "result 日本\n" * 3000
    model = ScriptedModel([tool_completion("run_command", {"command": "large"}, "c1"), Completion("done")])
    async def handler(arguments, context):
        return text
    async with make_sdk(config, model, run_command=handler) as sdk:
        await sdk.as_owner("test-owner").run("c", "task", history_search=False)
        messages = await sdk.store.read_messages("c")
        tool = next(m for m in messages if m.role == "tool")
        envelope = json.loads(tool.content)
        assert envelope["type"] == "stored_tool_result"
        assert tool.wire(max_tool_chars=100)["content"] == tool.content
        page = await sdk.tool_results.read("c", result_id=envelope["result_id"])
        assert not page.is_error
        assert "read_tool_result" in {x["function"]["name"] for x in sdk._profile_surface.schemas_for(False)}
        assert "search_history" not in {x["function"]["name"] for x in sdk._profile_surface.schemas_for(False)}


async def test_concurrent_recovery_summarizes_once(results):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def summarize(row, text, context):
        calls.append(row["id"])
        entered.set()
        await release.wait()
        return "one digest", len(text)
    results.summarizer = summarize
    first = asyncio.create_task(persist(results, "x" * 13000, execution_key="same", summarize=True))
    await asyncio.wait_for(entered.wait(), 5)
    second = asyncio.create_task(persist(results, "x" * 13000, execution_key="same", summarize=True))
    release.set()
    a, b = await asyncio.gather(first, second)
    assert a.result_id == b.result_id and len(calls) == 1


async def test_envelope_budget_includes_json_escaping(results):
    async def summarize(row, text, context):
        return "\x00\n" * 3000, len(text)
    results.summarizer = summarize
    saved = await persist(results, "x" * 13000, summarize=True)
    assert len(saved.text) <= results.config.inline_max_chars
    assert json.loads(saved.text)["summary_status"] == "ready"


@pytest.mark.parametrize("requests", [1, 3])
async def test_summary_pipeline_context_coverage_usage_and_request_cap(config, tmp_path, requests):
    from perennial_agent import GenerationHooks
    config = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")}),
        "tool_results": ToolResultConfig(summarize=True, summary_max_requests=requests,
            summary_max_input_chars=40000, summary_max_chars=200),
    })
    if requests > 1:
        config = config.model_copy(update={"model": config.model.model_copy(update={"context_window": 4096})})
    observed = []
    async def before(request):
        observed.append(request)
    async def handler(arguments, context):
        return "OUTPUT_ONLY_MARKER\n" * 2500
    model = ScriptedModel([tool_completion("run_command", {"command": "inspect"}, "c1"), Completion("done")],
        summaries=[Completion("exact digest " + "d" * 500)] * 4)
    async with make_sdk(config, model, run_command=handler,
                        generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        await sdk.as_owner("test-owner").run("c", "USER_ONLY_SECRET")
        rows = await sdk.store.call(lambda c: [dict(r) for r in c.execute(select(s.tool_results)).mappings()])
        assert len(rows) == 1
        row = rows[0]
        assert row["summary_status"] == "ready"
        assert row["summary_covered_chars"] <= 40000
        assert len(row["summary"]) <= 200
        assert row["summary"].startswith("Covers characters")
        summaries = [r for r in observed if r.kind == "tool_result_summary"]
        assert 1 <= len(summaries) <= requests
        assert all(r.tools is None for r in summaries)
        for request in summaries:
            assert "USER_ONLY_SECRET" not in str(request.messages)
            assert "inspect" in str(request.messages)
            assert all("OUTPUT_ONLY_MARKER" not in m["content"] for m in request.messages if m["role"] == "user")
        events = await sdk.store.list_events("c")
        assert any(e.kind == "tool.result_summarized" for e in events)
        assert any(e.kind == "model.usage.recorded" and e.data["kind"] == "tool_result_summary" for e in events)


async def test_host_submitted_large_result_and_branch_access(config, tmp_path):
    from perennial_agent import ToolResult
    from tests.orch import PendingExecutor, build_then_answer
    config = config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")})})
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer(), run_command=executor) as sdk:
        owner = sdk.as_owner("test-owner")
        result = await owner.run("c", "task")
        tool = (await sdk.store.pending_tools(result.run_id))[0]
        await owner.submit_tool_result("c", execution_key=tool["key"], result=ToolResult("large 日本\n" * 2500), executor_ref="docker-gw")
        await owner.resume("c")
        message = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        reference = json.loads(message.content)["result_id"]
        await owner.fork_conversation("c", "after")
        await owner.fork_conversation("c", "before", through_message_id=1)
        assert not (await sdk.tool_results.read("after", result_id=reference)).is_error
        assert (await sdk.tool_results.read("before", result_id=reference)).content == DENIED


@pytest.mark.parametrize("global_flag,override,expected", [(True, False, False), (False, True, True)])
async def test_per_tool_summary_override(config, tmp_path, global_flag, override, expected):
    from perennial_agent import ToolSpec
    from perennial_agent.tools import Arguments
    async def handler(arguments, controller):
        return "output" * 3000
    config = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")}),
        "tool_results": ToolResultConfig(summarize=global_flag)})
    model = ScriptedModel([tool_completion("application", {}, "call"), Completion("done")],
                          summaries=[Completion("digest")])
    spec = ToolSpec("application", "d", Arguments, handler, summarize_large_results=override)
    async with make_sdk(config, model, tools=[spec]) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        assert bool([r for r in model.calls if r["summarizing"]]) == expected


async def test_sdk_tools_are_exempt_and_executors_are_not(config):
    from perennial_agent import AsyncToolConfig, ToolResult
    async with make_sdk(config.model_copy(update={"async_tools": AsyncToolConfig(enabled=True)}),
                        ScriptedModel([]), run_command=lambda *a: "ok",
                        execute_skill=lambda *a: "ok") as sdk:
        exempt = {d.name for d in sdk.registry if not d.stores_large_results}
        assert {"search_history", "read_history", "read_tool_result", "background_jobs"} == exempt
        assert not {"run_command", "execute_skill"} & exempt
        for name in exempt:
            result = ToolResult("x" * 13000)
            assert await sdk._persist_application_result({"name": name}, result) is result


async def test_cancel_summary_commits_the_result_without_promotion(config, tmp_path):
    from perennial_agent import AsyncToolConfig, ToolSpec
    from perennial_agent.tools import Arguments
    entered = asyncio.Event()
    async def handler(arguments, controller):
        return "result" * 3000
    config = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")}),
        "async_tools": AsyncToolConfig(enabled=True, foreground_yield_after_seconds=0.01,
            heartbeat_seconds=0.05, scheduler_poll_seconds=1),
        "tool_results": ToolResultConfig(summarize=True)})
    model = ScriptedModel([tool_completion("application", {}, "call"), Completion("done")])
    spec = ToolSpec("application", "d", Arguments, handler, background_supported=True)
    async with make_sdk(config, model, tools=[spec]) as sdk:
        async def summarize(*args):
            entered.set()
            await asyncio.Event().wait()
        sdk.tool_results.summarizer = summarize
        run = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(entered.wait(), 5)
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job = jobs[0]
        assert job["state"] == "running" and not job["background_visible"]
        await sdk.supervisor.cancel_job("c", job["id"], "stop digest")
        result = await asyncio.wait_for(run, 5)
        assert result.status == "completed"
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        assert row["summary_status"] == "failed" and row["summary_error"] == "cancelled"
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "completed" and not current["background_visible"]


async def test_operator_deletion_collects_results(config, tmp_path):
    config = config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")})})
    async def handler(arguments, context):
        return "output" * 3000
    async with make_sdk(config, ScriptedModel([
        tool_completion("run_command", {"command": "large"}, "call"), Completion("done")]),
        run_command=handler) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        await sdk.as_owner("test-owner").delete_conversation("c")
        assert await sdk.store.call(lambda c: c.scalar(select(s.tool_results.c.id))) is None
        with pytest.raises(FileNotFoundError):
            sdk.attachment_store.blobs.get(row["key"])


async def test_separate_summary_endpoint_is_used_exclusively(config, tmp_path, monkeypatch):
    from perennial_agent import EndpointConfig
    config = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")}),
        "tool_results": ToolResultConfig(summarize=True, summary_endpoint=EndpointConfig(model="digest-only"))})
    async def handler(arguments, context):
        return "output" * 3000
    main = ScriptedModel([tool_completion("run_command", {"command": "large"}, "c"), Completion("done")])
    summary = ScriptedModel([], summaries=[Completion("digest")])
    closed = []
    async def close():
        closed.append(True)
    summary.close = close
    async with make_sdk(config, main, run_command=handler) as sdk:
        monkeypatch.setattr("perennial_agent.sdk.build_chat_model", lambda *a, **k: summary)
        await sdk.as_owner("test-owner").run("c", "task")
        assert len(summary.calls) == 1 and closed == [True]
        assert not any(c["summarizing"] for c in main.calls)


async def test_shared_result_blob_survives_one_conversation_deletion(config, tmp_path):
    config = config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")})})
    async def handler(arguments, context):
        return "shared" * 3000
    model = ScriptedModel([tool_completion("run_command", {"command": "large"}, "a"), Completion("done"),
                           tool_completion("run_command", {"command": "large"}, "b"), Completion("done")])
    async with make_sdk(config, model, run_command=handler) as sdk:
        owner = sdk.as_owner("test-owner")
        await owner.run("a", "task")
        await owner.run("b", "task")
        rows = await sdk.store.call(lambda c: [dict(r) for r in c.execute(select(s.tool_results)).mappings()])
        assert len(rows) == 2 and rows[0]["key"] == rows[1]["key"]
        await owner.delete_conversation("a")
        assert sdk.attachment_store.blobs.get(rows[0]["key"]) == ("shared" * 3000).encode()
        await owner.delete_conversation("b")
        with pytest.raises(FileNotFoundError):
            sdk.attachment_store.blobs.get(rows[0]["key"])


async def test_wrong_executor_reference_never_writes_a_blob(config, tmp_path):
    from perennial_agent import ToolCompletionRejected
    from tests.orch import PendingExecutor, build_then_answer
    config = config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": str(tmp_path / "files")})})
    async with make_sdk(config, build_then_answer(), run_command=PendingExecutor()) as sdk:
        owner = sdk.as_owner("test-owner")
        run = await owner.run("c", "task")
        key = run.waiting_on[0]
        with pytest.raises(ToolCompletionRejected):
            await owner.submit_tool_result("c", execution_key=key, result="x" * 13000, executor_ref="wrong")
        assert await sdk.store.call(lambda c: c.scalar(select(s.tool_results.c.id))) is None


async def test_resolved_background_result_is_anchored_for_branches(config, tmp_path):
    from perennial_agent import AsyncToolConfig, ToolSpec
    from perennial_agent.tools import Arguments
    from tests.test_sdk_audit_fixes import stop_scheduler
    config = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")}),
        "async_tools": AsyncToolConfig(enabled=True, default_delivery="manual", unread_grace_turns=0,
                                       model_modes=("foreground", "background", "detached"))})
    async def unknown(arguments, controller):
        raise RuntimeError("outcome unknown")
    model = ScriptedModel([tool_completion("application", {"execution_mode": "background"}, "call"),
                           Completion("draft"), Completion("done")])
    async with make_sdk(config, model, tools=[ToolSpec("application", "d", Arguments, unknown,
                                                     background_supported=True)]) as sdk:
        await stop_scheduler(sdk)
        owner = sdk.as_owner("test-owner")
        await owner.run("c", "task")
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job = await sdk.supervisor.wait_for_job("c", jobs[0]["id"], 5)
        assert job["state"] == "uncertain"
        message_id = await owner.resolve_tool("c", job["execution_key"], "confirmed " * 2000)
        row = await sdk.store.call(lambda c: c.execute(select(s.tool_results)).mappings().one())
        assert row["message_id"] == message_id
        message = (await sdk.store.read_messages("c", message_id, message_id))[0]
        assert message.role == "assistant"
        assert message.wire(max_tool_chars=100)["content"] == message.content
        await owner.resume("c")
        await owner.fork_conversation("c", "branch", through_message_id=message_id)
        assert not (await sdk.tool_results.read("branch", result_id=row["id"])).is_error


async def test_summary_usage_does_not_reset_main_endpoint_circuit(config):
    from types import SimpleNamespace
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        sdk.router.failures[0] = 2
        sdk.router.open_until[0] = 999999999999
        usage = SimpleNamespace(status="success", model_invoked=True, kind="tool_result_summary",
            run_id=None, conversation_id="c", usage_source="provider", token_types={},
            to_json=lambda: {"kind": "tool_result_summary"})
        await sdk._record_usage(usage)
        assert sdk.router.failures[0] == 2 and sdk.router.open_until[0] == 999999999999
