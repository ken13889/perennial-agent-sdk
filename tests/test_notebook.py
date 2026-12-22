"""The notebook: notes, citations, the memory tool, its two hooks and the host API."""
from __future__ import annotations

import asyncio
import sys

import pytest
from sqlalchemy import func, select

from perennial_agent import (
    Completion,
    ExecutionIdentity,
    LocalCitationResolver,
    NotebookConfig,
    ScriptCitationResolver,
    ToolContext,
    UnknownNote,
)
from perennial_agent import schema as s
from perennial_agent.citations import (
    Citation,
    CitationState,
    ResolveContext,
    citation_status,
    parse_citations,
)
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import events_of, make_sdk

OWNER = "test-owner"
CODE = "class Cart:\n    def total(self):\n        return 1 + 2\n"


def enabled(config, **options):
    return config.model_copy(update={"notebook": NotebookConfig(enabled=True, **options)})


def context(key: str = "k1", *, conversation: str = "c", project: str | None = "p1",
            owner: str = OWNER) -> ToolContext:
    return ToolContext(conversation_id=conversation, run_id="r1", message_id=1, call_id=key,
                       idempotency_key=key, owner_id=owner,
                       identity=ExecutionIdentity(project_id=project, sandbox_id="sb"))


async def conversation(sdk, name: str = "c", project: str | None = "p1") -> None:
    await sdk.as_owner(OWNER).create_conversation(
        name, identity=ExecutionIdentity(project_id=project, sandbox_id="sb"))


def write(title="Pricing", body="Tax after discounts", category="important", **extra):
    return {"action": "write", "category": category, "title": title, "body": body, **extra}


def note_id(result) -> str:
    return result.content.split()[2]


class StubResolver:
    """Answers from a dict ``{(kind, path, target): fingerprint or None for missing}``."""

    def __init__(self, table=None, *, error: Exception | None = None, delay: float = 0) -> None:
        self.table = dict(table or {})
        self.error, self.delay, self.seen = error, delay, 0

    async def resolve(self, citations, context):
        self.seen += len(citations)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        out = []
        for c in citations:
            value = self.table.get((c.kind, c.path, c.target), "py3.12:aaa")
            out.append(CitationState("missing") if value is None
                       else CitationState("found", value))
        return out


# ---- the citation syntax ---------------------------------------------------------------- #

def test_parser_accepts_the_three_kinds_and_two_on_one_line():
    found, problems = parse_citations(
        'See [[file:a/b.md]] and [[symbol:shop/p.py#Cart.total]]\nQuote [[text:x.py#"TAX = \\"1\\""]]')
    assert problems == []
    assert [(c.kind, c.path, c.target, c.line) for c in found] == [
        ("file", "a/b.md", None, 1), ("symbol", "shop/p.py", "Cart.total", 1),
        ("text", "x.py", 'TAX = "1"', 2)]


@pytest.mark.parametrize("body", [
    "[[file:a.py#x]]", "[[symbol:a.py]]", "[[text:a.py]]", "[[symbol:a.py#",
    "[[file:/etc/passwd]]", "[[file:C:/x]]", "[[file:../x]]", "[[file:a/../x]]",
    "[[file:a\\b]]", "[[file:a//b]]", "ok [[symbol:a.py#Cart.total and more"])
def test_parser_refuses_bad_citations(body):
    found, problems = parse_citations(body)
    assert problems and not found


def test_status_compares_only_matching_schemes():
    ok = CitationState("found", "py3.12:abc")
    assert citation_status("py3.12:abc", ok) == "OK"
    assert citation_status("py3.12:old", ok) == "CHANGED"
    assert citation_status("py3.11:abc", ok) == "UNVERIFIED"
    assert citation_status(None, ok) == "UNVERIFIED"
    assert citation_status("py3.12:abc", CitationState("missing")) == "MISSING"
    assert citation_status("py3.12:abc", CitationState("unavailable")) == "UNVERIFIED"


# ---- LocalCitationResolver -------------------------------------------------------------- #

async def resolve_local(root, *citations):
    ctx = ResolveContext(OWNER, "c", None)
    return list(await LocalCitationResolver(root).resolve(citations, ctx))


async def test_local_resolver_tracks_code_not_formatting(tmp_path):
    (tmp_path / "shop").mkdir()
    path = tmp_path / "shop" / "p.py"
    path.write_text(CODE, newline="\n")
    symbol = Citation("symbol", "shop/p.py", "Cart.total", 1)
    text = Citation("text", "shop/p.py", "return 1 + 2", 1)
    first = await resolve_local(tmp_path, symbol, text, Citation("file", "shop/p.py", None, 1))
    assert all(a.state == "found" and a.fingerprint for a in first)

    # Reformatting, a comment and moving the method keep the symbol fingerprint.
    path.write_text("# header\n\n\nclass Cart:\n    x = 1\n\n    def total(self):\n"
                    "        return (1 + 2)  # sum\n", newline="\n")
    again = await resolve_local(tmp_path, symbol)
    assert citation_status(first[0].fingerprint, again[0]) == "OK"

    path.write_text(CODE.replace("1 + 2", "1 + 3"), newline="\n")
    changed = await resolve_local(tmp_path, symbol, text)
    assert citation_status(first[0].fingerprint, changed[0]) == "CHANGED"
    assert changed[1].state == "missing"          # the quoted text is gone

    path.write_text(CODE.replace("total", "sum_all"), newline="\n")
    gone = await resolve_local(tmp_path, symbol)
    assert gone[0].state == "missing"


async def test_local_resolver_file_fingerprint_ignores_line_endings(tmp_path):
    (tmp_path / "a.md").write_bytes(b"one\ntwo\n")
    lf = (await resolve_local(tmp_path, Citation("file", "a.md", None, 1)))[0]
    (tmp_path / "a.md").write_bytes(b"one\r\ntwo\r\n")
    crlf = (await resolve_local(tmp_path, Citation("file", "a.md", None, 1)))[0]
    assert lf.fingerprint == crlf.fingerprint


async def test_local_resolver_does_not_leave_the_root(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("x")
    answers = await resolve_local(root, Citation("file", "../secret.txt", None, 1),
                                  Citation("file", "/etc/hostname", None, 1))
    assert [a.state for a in answers] == ["missing", "missing"]
    try:
        (root / "link").symlink_to(tmp_path / "secret.txt")
    except OSError:
        return                                     # symlinks need privileges on Windows
    assert (await resolve_local(root, Citation("file", "link", None, 1)))[0].state == "missing"


async def test_script_resolver_runs_the_probe_in_a_subprocess(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")

    # The probe reads its payload from stdin; the script is the program.
    async def run_probe(script: str, payload: str, ctx: ResolveContext) -> str:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate(payload.encode())
        return out.decode()
    resolver = ScriptCitationResolver(run_probe, root=str(tmp_path))
    (answer,) = await resolver.resolve([Citation("symbol", "a.py", "f", 1)],
                                       ResolveContext(OWNER, "c", None))
    assert answer.state == "found" and answer.fingerprint


# ---- the memory tool -------------------------------------------------------------------- #

async def test_round_trip_list_read_edit_delete(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        nb = sdk.notebook
        saved = await nb.call(context("k1"), write())
        assert not saved.is_error and "revision 1" in saved.content
        nid = note_id(saved)
        listing = await nb.call(context("k2"), {"action": "list"})
        assert nid in listing.content and "important" in listing.content
        read = await nb.call(context("k3"), {"action": "read", "id": nid})
        assert "Tax after discounts" in read.content and "revision 1" in read.content
        # A short id, as the notices show it, finds the same note.
        assert "revision 1" in (await nb.call(context("k4"), {"action": "read", "id": nid[:8]})).content
        edited = await nb.call(context("k5"), {"action": "edit", "id": nid, "expected_revision": 1,
                                               "title": "Pricing v2"})
        assert "revision 2" in edited.content
        deleted = await nb.call(context("k6"), {"action": "delete", "id": nid,
                                                "expected_revision": 2})
        assert "Deleted" in deleted.content
        assert (await nb.call(context("k7"), {"action": "read", "id": nid})).is_error
        versions = await sdk.store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.notebook_versions)), write=False)
        assert versions == 3


async def test_protected_notes_cannot_be_deleted_or_moved(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        nid = note_id(await sdk.notebook.call(context("k1"), write(category="final_report")))
        for key, args in (("k2", {"action": "delete"}), ("k3", {"action": "edit",
                                                                  "category": "important"})):
            result = await sdk.notebook.call(context(key), {**args, "id": nid,
                                                            "expected_revision": 1})
            assert result.is_error and "final_report" in result.content
        # Editing the body of a protected note is allowed.
        assert not (await sdk.notebook.call(context("k4"), {
            "action": "edit", "id": nid, "expected_revision": 1, "body": "new"})).is_error


async def test_a_stale_revision_is_refused_and_writes_nothing(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        nid = note_id(await sdk.notebook.call(context("k1"), write()))
        await sdk.notebook.call(context("k2"), {"action": "edit", "id": nid,
                                                "expected_revision": 1, "body": "second"})
        stale = await sdk.notebook.call(context("k3"), {"action": "edit", "id": nid,
                                                        "expected_revision": 1, "body": "third"})
        assert stale.is_error and "revision 2" in stale.content
        read = await sdk.notebook.call(context("k4"), {"action": "read", "id": nid})
        assert "second" in read.content and "third" not in read.content


async def test_the_same_call_twice_writes_one_version(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        first = await sdk.notebook.call(context("same"), write())
        second = await sdk.notebook.call(context("same"), write())
        assert first.content == second.content
        counts = await sdk.store.call(lambda c: (
            c.scalar(select(func.count()).select_from(s.notebook_entries)),
            c.scalar(select(func.count()).select_from(s.notebook_versions))), write=False)
        assert tuple(counts) == (1, 1)


async def test_notes_are_private_to_their_owner_and_scope(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk, "c", "p1")
        await conversation(sdk, "d", "p2")
        await conversation(sdk, "e", None)
        nid = note_id(await sdk.notebook.call(context("k1"), write()))
        unknown = await sdk.notebook.call(context("k2"), {"action": "read", "id": "0" * 32})
        for other in (context("k3", conversation="d", project="p2"),
                      context("k4", conversation="e", project=None),
                      context("k5", owner="someone-else")):
            result = await sdk.notebook.call(other, {"action": "read", "id": nid})
            assert result.is_error
            assert result.content == f"No note with id {nid}." and unknown.is_error
            assert "no notes" in (await sdk.notebook.call(other, {"action": "list"})).content
        # Another conversation of the same project sees it.
        await conversation(sdk, "c2", "p1")
        assert not (await sdk.notebook.call(context("k6", conversation="c2"),
                                            {"action": "read", "id": nid})).is_error


async def test_limits_are_enforced(config):
    async with make_sdk(enabled(config, max_body_chars=200, max_entries_per_scope=2),
                        ScriptedModel([])) as sdk:
        await conversation(sdk)
        assert (await sdk.notebook.call(context("k1"), write(body="x" * 201))).is_error
        assert (await sdk.notebook.call(context("k2"), write(category="nope"))).is_error
        assert (await sdk.notebook.call(context("k3"), write(body="[[symbol:a.py#"))).is_error
        for key in ("k4", "k5"):
            assert not (await sdk.notebook.call(context(key), write(title=key))).is_error
        assert "full" in (await sdk.notebook.call(context("k6"), write())).content


# ---- citations through the tool --------------------------------------------------------- #

async def test_a_missing_citation_refuses_the_write(config):
    resolver = StubResolver({("symbol", "a.py", "Cart.totl"): None})
    async with make_sdk(enabled(config), ScriptedModel([]), citation_resolver=resolver) as sdk:
        await conversation(sdk)
        result = await sdk.notebook.call(context("k1"), write(body="See [[symbol:a.py#Cart.totl]]"))
        assert result.is_error and "Cart.totl" in result.content and "line 1" in result.content
        assert await sdk.store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.notebook_entries)), write=False) == 0


async def test_an_unavailable_resolver_accepts_and_marks_unverified(config):
    resolver = StubResolver(delay=5)
    async with make_sdk(enabled(config, resolve_timeout_seconds=1), ScriptedModel([]),
                        citation_resolver=resolver) as sdk:
        await conversation(sdk)
        saved = await sdk.notebook.call(context("k1"), write(body="See [[file:a.md]]"))
        assert not saved.is_error and "0 verified, 1 could not be checked" in saved.content
        read = await sdk.notebook.call(context("k2"), {"action": "read", "id": note_id(saved)})
        assert "UNVERIFIED" in read.content
    async with make_sdk(enabled(config, resolve_timeout_seconds=1), ScriptedModel([]),
                        citation_resolver=StubResolver(error=RuntimeError("down"))) as sdk:
        saved = await sdk.notebook.call(context("k3"), write(body="See [[file:a.md]]"))
        assert not saved.is_error and "could not be checked" in saved.content


async def test_read_marks_changed_citations_and_edit_keeps_them(config):
    resolver = StubResolver({("symbol", "a.py", "f"): "py3.12:one"})
    async with make_sdk(enabled(config), ScriptedModel([]), citation_resolver=resolver) as sdk:
        await conversation(sdk)
        saved = await sdk.notebook.call(context("k1"), write(
            body="Line one\nCalls [[symbol:a.py#f]] always"))
        assert "1 verified" in saved.content
        nid = note_id(saved)
        resolver.table[("symbol", "a.py", "f")] = "py3.12:two"
        read = await sdk.notebook.call(context("k2"), {"action": "read", "id": nid})
        assert "2  Calls" in read.content and "<-- CHANGED symbol:a.py#f" in read.content
        assert "check it, then edit or delete" in read.content
        # An edit without a body copies the citations of the previous revision.
        await sdk.notebook.call(context("k3"), {"action": "edit", "id": nid,
                                                "expected_revision": 1, "title": "Renamed"})
        again = await sdk.notebook.call(context("k4"), {"action": "read", "id": nid})
        assert "CHANGED" in again.content and "revision 2" in again.content


# ---- the hooks -------------------------------------------------------------------------- #

def user_notices(messages) -> list[str]:
    return [m.content for m in messages if m.raw.get("sdk_generated") == "hook_notices"]


async def test_the_index_is_shown_at_run_start_once(config):
    model = ScriptedModel([tool_completion("memory", {"action": "list"}, "m1"), Completion("a"),
                           Completion("b")])
    async with make_sdk(enabled(config), model) as sdk:
        await conversation(sdk)
        await sdk.notebook.call(context("k1"), write(title="Pricing rules"))
        await sdk.as_owner(OWNER).run("c", "go")
        first = user_notices(await sdk.store.read_messages("c"))
        assert len(first) == 1 and "Pricing rules" in first[0] and "important" in first[0]
        await sdk.as_owner(OWNER).run("c", "again")
        assert len(user_notices(await sdk.store.read_messages("c"))) == 1   # not repeated


async def test_staleness_is_told_once_per_change(config):
    resolver = StubResolver({("symbol", "a.py", "f"): "py3.12:one"})
    model = ScriptedModel([Completion("a"), Completion("b"), Completion("c"), Completion("d")])
    async with make_sdk(enabled(config, index_limit=0), model, citation_resolver=resolver) as sdk:
        await conversation(sdk)
        nid = note_id(await sdk.notebook.call(context("k1"), write(body="Uses [[symbol:a.py#f]]")))
        owner = sdk.as_owner(OWNER)
        await owner.run("c", "one")
        assert user_notices(await sdk.store.read_messages("c")) == []       # nothing changed
        resolver.table[("symbol", "a.py", "f")] = "py3.12:two"
        await owner.run("c", "two")
        found = user_notices(await sdk.store.read_messages("c"))
        assert len(found) == 1 and "CHANGED symbol:a.py#f" in found[0]
        await owner.run("c", "three")
        assert len(user_notices(await sdk.store.read_messages("c"))) == 1   # same change: silent
        resolver.table[("symbol", "a.py", "f")] = "py3.12:three"
        await owner.run("c", "four")
        assert len(user_notices(await sdk.store.read_messages("c"))) == 2   # a new change
        assert nid


async def test_a_note_the_conversation_never_used_is_not_checked(config):
    resolver = StubResolver()
    model = ScriptedModel([Completion("a")])
    async with make_sdk(enabled(config, index_limit=0), model, citation_resolver=resolver) as sdk:
        await conversation(sdk, "writer")
        await conversation(sdk, "other")
        await sdk.notebook.call(context("k1", conversation="writer"),
                                write(body="Uses [[symbol:a.py#f]]"))
        seen = resolver.seen
        await sdk.as_owner(OWNER).run("other", "go")
        assert resolver.seen == seen


# ---- switching it off ------------------------------------------------------------------- #

def test_disabled_notebook_adds_nothing(config):
    off = make_sdk(config, ScriptedModel([]))
    assert "memory" not in [x["function"]["name"] for x in off.tool_schemas]
    assert not [h for h in off.hooks.tool_hooks if h.id.startswith("perennial.")]
    on = make_sdk(enabled(config), ScriptedModel([]))
    assert [x["function"]["name"] for x in on.tool_schemas][-1] == "memory"
    assert on._profile_fingerprint != off._profile_fingerprint
    assert [h.id for h in on.hooks.tool_hooks] == ["perennial.notebook.index",
                                                   "perennial.notebook.staleness"]
    enum = next(x for x in on.tool_schemas if x["function"]["name"] == "memory")[
        "function"]["parameters"]["properties"]["category"]["enum"]
    assert enum == ["final_report", "important", "decision", "reference"]
    assert "Keep lasting findings in memory" in on._system_prompt()


# ---- deletion and the host API ----------------------------------------------------------- #

async def test_deleting_a_conversation_removes_its_own_notes_only(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk, "solo", None)
        await conversation(sdk, "team", "p1")
        await sdk.notebook.call(context("k1", conversation="solo", project=None), write(title="mine"))
        await sdk.notebook.call(context("k2", conversation="team"), write(title="shared"))
        await sdk.as_owner(OWNER).delete_conversation("solo")
        rows = await sdk.store.call(lambda c: [r["scope"] for r in c.execute(
            select(s.notebook_entries)).mappings()], write=False)
        assert rows == ["project:p1"]
        watch = await sdk.store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.notebook_watch)), write=False)
        assert watch == 1


async def test_host_api_lists_reads_and_deletes_protected_notes(config):
    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        nid = note_id(await sdk.notebook.call(context("k1"), write(category="final_report")))
        owner = sdk.as_owner(OWNER)
        assert [n["id"] for n in await owner.list_notes(project_id="p1")] == [nid]
        assert await owner.list_notes(conversation_id="c") == []
        with pytest.raises(ValueError):
            await owner.list_notes()
        full = await owner.read_note(nid)
        assert full["revision"] == 1 and len(full["versions"]) == 1
        with pytest.raises(UnknownNote):
            await sdk.as_owner("intruder").read_note(nid)
        with pytest.raises(UnknownNote):
            await sdk.as_owner("intruder").delete_note(nid)
        assert (await owner.delete_note(nid))["state"] == "deleted"
        assert await owner.list_notes(project_id="p1") == []
        last = (await owner.read_note(nid))["versions"][-1]
        assert last["action"] == "delete" and last["execution_key"] is None


async def test_the_tool_runs_through_a_model_turn(config):
    model = ScriptedModel([tool_completion("memory", write(), "m1"), Completion("noted")])
    async with make_sdk(enabled(config), model) as sdk:
        await conversation(sdk)
        result = await sdk.as_owner(OWNER).run("c", "remember this")
        assert result.status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "Saved note" in reply.content
        assert "notebook.changed" in [e.kind for e in await events_of(sdk, "c")]


async def test_the_notebook_hooks_add_no_per_call_authorization(config):
    """Boundary-only hooks must not make every tool call go through authorization."""
    async def command(arguments, context):
        return "ok"
    model = ScriptedModel([tool_completion("run_command", {"command": "ls"}, "c1"),
                           Completion("done")])
    async with make_sdk(enabled(config), model, run_command=command) as sdk:
        assert sdk.hooks.observes_tools is False
        await sdk.as_owner(OWNER).run("c", "go")
        assert await sdk.store.call(lambda c: c.scalar(
            select(func.count()).select_from(s.tool_authorizations)), write=False) == 0


async def test_an_executor_edit_is_noticed_at_the_next_boundary_of_the_same_run(config):
    resolver = StubResolver({("symbol", "a.py", "f"): "py3.12:one"})

    async def command(arguments, context):
        resolver.table[("symbol", "a.py", "f")] = "py3.12:two"     # the tool edits the code
        return "edited"
    model = ScriptedModel([tool_completion("run_command", {"command": "sed"}, "c1"),
                           Completion("done")])
    async with make_sdk(enabled(config, index_limit=0), model, run_command=command,
                        citation_resolver=resolver) as sdk:
        await conversation(sdk)
        await sdk.notebook.call(context("k1"), write(body="Uses [[symbol:a.py#f]]"))
        await sdk.as_owner(OWNER).run("c", "go")
        found = user_notices(await sdk.store.read_messages("c"))
        assert len(found) == 1 and "CHANGED symbol:a.py#f" in found[0]
        # It came after the tool reply, before the model's next request.
        roles = [m.role for m in await sdk.store.read_messages("c")]
        assert roles.index("tool") < max(i for i, m in enumerate(
            await sdk.store.read_messages("c")) if m.raw.get("sdk_generated") == "hook_notices")


async def test_the_index_changes_key_after_compaction_and_when_titles_change(config):
    from perennial_agent.hooks import BoundaryContext
    from perennial_agent.notebook import NotebookIndexHook

    async with make_sdk(enabled(config), ScriptedModel([])) as sdk:
        await conversation(sdk)
        await sdk.notebook.call(context("k1"), write(title="First"))
        hook = NotebookIndexHook(sdk.notebook)

        def boundary(summary_id, first=True):
            return BoundaryContext("c", "r1", OWNER, ExecutionIdentity(project_id="p1"),
                                   first, (), summary_id)
        (before,) = await hook.boundary(boundary(None))
        (same,) = await hook.boundary(boundary(None))
        (compacted,) = await hook.boundary(boundary("sum-1"))
        assert before.key == same.key != compacted.key
        await sdk.notebook.call(context("k2"), write(title="Second"))
        (grown,) = await hook.boundary(boundary(None))
        assert grown.key != before.key and "Second" in grown.text
        assert await hook.boundary(boundary(None, first=False)) == ()
