"""Check code citations against a workspace. Standard library only: hosts run this file
inside the agent's sandbox with ``python3 - < citation_probe.py`` and JSON on stdin.

The input is ``{"root": "<workspace directory>", "citations": [{"kind", "path", "target"}]}``
and the output one answer per citation: ``{"state": "found" | "missing" | "unavailable",
"fingerprint": ..., "detail": ...}``. Nothing here imports the rest of the package.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

MAX_BYTES = 5_000_000
_SPACE = re.compile(r"\s+")


def _read(root: Path, path: str) -> bytes | None:
    base = root.resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:      # symlink or path escape
        return None
    if not target.is_file() or target.stat().st_size > MAX_BYTES:
        return None
    return target.read_bytes()


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return node.name
    if (isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)):
        return node.targets[0].id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def _symbol(source: bytes, dotted: str) -> ast.AST | None:
    tree = ast.parse(source)
    nodes: list[ast.stmt] = tree.body
    found: ast.AST | None = None
    for part in dotted.split("."):
        found = next((n for n in nodes if _name(n) == part), None)
        if found is None:
            return None
        nodes = getattr(found, "body", [])
    return found


def check(root: str, citation: dict[str, Any]) -> dict[str, Any]:
    kind, path, target = citation["kind"], citation["path"], citation.get("target")
    try:
        data = _read(Path(root), path)
        if data is None:
            return {"state": "missing"}
        if kind == "file":
            digest = hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
            return {"state": "found", "fingerprint": "sha256-lf:" + digest}
        text = data.decode("utf-8")
        if kind == "text":
            present = _SPACE.sub(" ", target or "") in _SPACE.sub(" ", text)
            return ({"state": "found", "fingerprint": "present:1"} if present
                    else {"state": "missing"})
        if not path.endswith(".py"):
            return {"state": "unavailable", "detail": "symbol citations are Python only"}
        node = _symbol(data, target or "")
        if node is None:
            return {"state": "missing"}
        dump = ast.dump(node, annotate_fields=True, include_attributes=False)
        scheme = f"py{sys.version_info.major}.{sys.version_info.minor}"
        return {"state": "found",
                "fingerprint": scheme + ":" + hashlib.sha256(dump.encode()).hexdigest()}
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError) as exc:
        return {"state": "unavailable", "detail": type(exc).__name__}


def main() -> None:
    request = json.load(sys.stdin)
    json.dump([check(request["root"], c) for c in request["citations"]], sys.stdout)


if __name__ == "__main__":
    main()
