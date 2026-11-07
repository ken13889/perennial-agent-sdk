"""Deterministic agent plan used by the lab's scripted/guided model modes.

The plan is deliberately long: it performs many inspect -> edit -> test rounds so
that the real Context compactor has to run more than once.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PlanStep:
    tool: str
    arguments: dict[str, Any]
    label: str


def _cmd(
    command: str,
    *,
    cwd: str | None = None,
    timeout: float = 180,
    label: str | None = None,
) -> PlanStep:
    step_label = label or command.strip().splitlines()[0][:100]
    return PlanStep("run_command", {"command": command, "cwd": cwd, "timeout_seconds": timeout}, step_label)


def _cat(*paths: str, extra: str = "") -> PlanStep:
    command = " && ".join(f'echo "===== {path} ====="; cat {path}' for path in paths)
    if extra:
        command += "\n" + extra
    return _cmd(command)


def _write_file(path: str, source: Path) -> PlanStep:
    content = source.read_text(encoding="utf-8")
    if not content.endswith("\n"):
        content += "\n"
    delimiter = "LAB_EOF_" + hashlib.sha256(content.encode()).hexdigest()[:12]
    while delimiter in content:
        delimiter += "X"
    parent = str(Path(path).parent).replace("\\", "/")
    py_check = f" && python -m py_compile {path}" if path.endswith(".py") else ""
    command = (
        f"mkdir -p {parent} && cat > {path} <<'{delimiter}'\n"
        f"{content}"
        f"{delimiter}\n"
        f"wc -c {path}"
        f"{py_check}\n"
        f"echo 'wrote {path}'"
    )
    return _cmd(command, label=f"write {path}")


def _pytest(*paths: str) -> PlanStep:
    return _cmd("python -m pytest -q " + " ".join(paths), label="run tests")


def build_plan(solution_dir: Path) -> list[PlanStep]:
    solution = solution_dir / "shop"
    return [
        _cmd(
            "pwd; find . -maxdepth 3 -type f -printf '%p\\t%s bytes\\n' | sort",
            label="inspect workspace tree",
        ),
        _cat("TASK.md", "README.md", "shop/README.md"),
        _cat("shop/pricing.py", "shop/tests/test_shop.py"),
        _write_file("shop/__init__.py", solution / "__init__.py"),
        _write_file("shop/tests/__init__.py", solution / "tests" / "__init__.py"),
        _write_file("shop/pricing.py", solution / "pricing.py"),
        _pytest("shop/tests/test_shop.py"),
        _cat(
            "shop/data/products.json",
            extra=(
                "python - <<'PY'\n"
                "import json, collections, pathlib\n"
                "rows = json.loads(pathlib.Path('shop/data/products.json').read_text(encoding='utf-8'))\n"
                "print('products', len(rows))\n"
                "print('categories', sorted({r['category'] for r in rows}))\n"
                "print('total stock', sum(r['stock'] for r in rows))\n"
                "print('price range', min(r['price'] for r in rows), max(r['price'] for r in rows))\n"
                "PY"
            ),
        ),
        _write_file("shop/server.py", solution / "server.py"),
        _write_file("shop/index.html", solution / "index.html"),
        _write_file("shop/styles.css", solution / "styles.css"),
        _write_file("shop/app.js", solution / "app.js"),
        _cat("shop/server.py", "shop/index.html", "shop/app.js"),
        _pytest("shop/tests"),
        _write_file("shop/tests/test_server.py", solution / "tests" / "test_server.py"),
        _pytest("shop/tests"),
        _cmd("python shop/server.py --self-test", label="run server self-test"),
        _write_file("shop/README.md", solution / "README.md"),
        _cat("shop/data/products.json"),
        _cmd(
            "python - <<'PY'\n"
            "import hashlib, pathlib\n"
            "root = pathlib.Path('.')\n"
            "records = []\n"
            "for path in sorted(root.rglob('*')):\n"
            "    if path.is_file() and '.git' not in path.parts and '__pycache__' not in path.parts:\n"
            "        data = path.read_bytes()\n"
            "        records.append((path.as_posix(), len(data), hashlib.sha256(data).hexdigest()[:12]))\n"
            "print(f'{len(records)} files, {sum(r[1] for r in records)} bytes')\n"
            "for name, size, digest in records:\n"
            "    print(f'{name}\\t{size}\\tsha256:{digest}')\n"
            "PY",
            label="hash and inventory workspace",
        ),
        _cat("shop/app.js", "shop/styles.css"),
        _pytest("shop/tests"),
        _cmd(
            "python shop/server.py --self-test && "
            "python - <<'PY'\n"
            "import json, pathlib\n"
            "rows = json.loads(pathlib.Path('shop/data/products.json').read_text())\n"
            "print(json.dumps({'products': len(rows), 'files': len(list(pathlib.Path('shop').rglob('*'))), 'self_test': 'ok'}, indent=2))\n"
            "PY",
            label="run final verification",
        ),
        PlanStep(
            "execute_skill",
            {"skill": "workspace_inventory", "arguments": {}},
            "skill: workspace inventory",
        ),
        PlanStep(
            "execute_skill",
            {
                "skill": "task_complete",
                "arguments": {
                    "notes": (
                        "Implemented pricing rules, checkout, the stdlib server, and the responsive "
                        "storefront UI; tests and the offline self-test were executed in the workspace."
                    )
                },
            },
            "declare task complete",
        ),
        _cmd(
            "find shop -type f | sort; printf '\\n--- line counts ---\\n'; wc -l shop/*.py shop/*.js shop/*.css shop/*.html shop/tests/*.py",
            label="final inventory",
        ),
    ]


STEP_KINDS = {"run_command", "execute_skill", "search_history", "read_history"}
