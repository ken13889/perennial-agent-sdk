"""Code citations inside notes: the syntax, the resolver contract and two resolvers.

A note may cite code inline: ``[[file:shop/README.md]]``, ``[[symbol:shop/pricing.py#Cart.total]]``
or ``[[text:shop/pricing.py#"TAX = 0.22"]]``. When a note is written the host's resolver
fingerprints what each citation points at; later it says whether the code still matches. A
fingerprint proves the cited code has not changed since the note was written. It does not
prove the note was right.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from .types import ExecutionIdentity

CITATION = re.compile(
    r'\[\[(?P<kind>file|symbol|text):(?P<path>[^\]#"\s]+)'
    r'(?:#(?:"(?P<quote>(?:[^"\\\]]|\\.){1,200})"|(?P<name>[A-Za-z_][\w.]{0,200})))?\]\]')
ANY_CITATION = re.compile(r"\[\[(?:file|symbol|text):")
MAX_RESOLVE_BATCH = 200


@dataclass(frozen=True, slots=True)
class Citation:
    kind: Literal["file", "symbol", "text"]
    path: str
    target: str | None    # symbol: dotted name; text: the quote, unescaped; file: None
    line: int             # 1-based line of the body


def _unescape(quote: str) -> str:
    return re.sub(r"\\(.)", r"\1", quote)


def check_path(path: str) -> str | None:
    if path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path):
        return f"{path!r} must be relative to the workspace"
    if "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
        return f"{path!r}: use forward slashes, no '.' or '..' parts"
    if len(path) > 1024:
        return "path too long"
    return None


def parse_citations(body: str) -> tuple[list[Citation], list[str]]:
    """The citations of a body and the problems found. Any problem refuses the write."""
    found: list[Citation] = []
    problems: list[str] = []
    for number, line in enumerate(body.split("\n"), start=1):
        matched_spans: list[tuple[int, int]] = []
        for match in CITATION.finditer(line):
            matched_spans.append(match.span())
            kind, path = match["kind"], match["path"]
            target = match["name"] or (_unescape(match["quote"]) if match["quote"] else None)
            if kind == "file" and target is not None:
                problems.append(f"line {number}: file citations take no #target")
            elif kind == "symbol" and match["name"] is None:
                problems.append(f"line {number}: symbol citations need #Name.attr")
            elif kind == "text" and match["quote"] is None:
                problems.append(f'line {number}: text citations need #"quoted text"')
            elif (problem := check_path(path)) is not None:
                problems.append(f"line {number}: {problem}")
            else:
                found.append(Citation(cast(Any, kind), path, target, number))
        for start in (m.start() for m in ANY_CITATION.finditer(line)):
            if not any(a <= start < b for a, b in matched_spans):
                problems.append(f"line {number}: malformed citation at column {start + 1}")
    return found, problems


def render_citation(kind: str, path: str, target: str | None) -> str:
    """``symbol:shop/pricing.py#Cart.total``: how a citation is named in messages."""
    return f"{kind}:{path}" + (f"#{target}" if target else "")


@dataclass(frozen=True, slots=True)
class CitationState:
    state: Literal["found", "missing", "unavailable"]
    fingerprint: str | None = None     # "<scheme>:<hex>", only when found
    detail: str | None = None          # short reason, never shown in full to the model


@dataclass(frozen=True, slots=True)
class ResolveContext:
    owner_id: str
    conversation_id: str
    identity: ExecutionIdentity | None  # sandbox_id says which workspace


class CitationResolver(Protocol):
    """Answers, for each citation, whether it still points at something and what.

    It must answer for the workspace of ``context.identity.sandbox_id``: the same note can
    be current in one sandbox and stale in another.
    """

    async def resolve(self, citations: Sequence[Citation],
                      context: ResolveContext) -> Sequence[CitationState]: ...


def citation_status(stored: str | None, current: CitationState) -> str:
    """The only place that compares fingerprints."""
    if current.state == "missing":
        return "MISSING"
    if current.state != "found" or stored is None or current.fingerprint is None:
        return "UNVERIFIED"
    if stored.split(":", 1)[0] != current.fingerprint.split(":", 1)[0]:
        return "UNVERIFIED"        # different scheme, e.g. another Python version
    return "OK" if stored == current.fingerprint else "CHANGED"


def _as_dict(citation: Citation) -> dict[str, str | None]:
    return {"kind": citation.kind, "path": citation.path, "target": citation.target}


class LocalCitationResolver:
    """For hosts whose workspace is a local directory (one workspace for all conversations)."""

    def __init__(self, root: str | Path) -> None:
        self.root = str(Path(root).resolve())

    async def resolve(self, citations: Sequence[Citation],
                      context: ResolveContext) -> Sequence[CitationState]:
        from . import citation_probe

        def run() -> list[dict[str, Any]]:
            return [citation_probe.check(self.root, _as_dict(c)) for c in citations]
        return [CitationState(state=item["state"], fingerprint=item.get("fingerprint"),
                              detail=item.get("detail"))
                for item in await asyncio.to_thread(run)]


class ScriptCitationResolver:
    """For sandboxes: ``run(script, stdin, context)`` runs ``python3 -`` with the script,
    feeding ``stdin``, in the workspace of ``context``, and returns stdout."""

    def __init__(self, run: Callable[[str, str, ResolveContext], Awaitable[str]],
                 root: str = ".") -> None:
        self.run, self.root = run, root

    async def resolve(self, citations: Sequence[Citation],
                      context: ResolveContext) -> Sequence[CitationState]:
        from . import citation_probe
        script = await asyncio.to_thread(
            Path(citation_probe.__file__).read_text, encoding="utf-8")
        payload = json.dumps({"root": self.root,
                              "citations": [_as_dict(c) for c in citations]})
        answer = json.loads(await self.run(script, payload, context))
        return [CitationState(state=a["state"], fingerprint=a.get("fingerprint"),
                              detail=a.get("detail")) for a in answer]
