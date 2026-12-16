from __future__ import annotations

import ast
import hashlib
import json
import tomllib
from importlib.resources import files
from pathlib import Path

import yaml

import perennial_agent
from perennial_agent import TOOL_SCHEMAS

ROOT = Path(__file__).resolve().parents[1]


def test_vendored_source_manifest_and_schemas():
    manifest = json.loads((ROOT / "vendor/vscode/source_manifest.json").read_text())
    prompt = (ROOT / manifest["prompt_file"]).read_bytes()
    assert hashlib.sha256(prompt).hexdigest() == manifest["sha256"]
    # Compare against the importable package, not a checkout-relative path: the
    # container test stage installs a wheel and intentionally omits `src`.
    packaged = files("perennial_agent").joinpath("prompts/vscode_summary.txt").read_bytes()
    assert prompt == packaged
    assert (ROOT / "vendor/vscode/LICENSE.txt").read_text().startswith("MIT License")
    assert "Microsoft Corporation" in (ROOT / "vendor/vscode/LICENSE.txt").read_text()
    schema_file = ROOT / "docs/tool-schemas.json"
    if schema_file.exists():
        assert json.loads(schema_file.read_text()) == TOOL_SCHEMAS


def test_release_manifest_records_artifact_and_source_identity():
    """Release evidence must name the artifact's bytes and an immutable source identity.

    The manifest is produced by ``scripts/build_release.py`` together with the wheel. This
    test checks the contract (digest present, tree digest self-consistent, and the wheel
    itself when it is present), not that every source hash happens to be current.
    """
    manifest = json.loads((ROOT / "RELEASE_MANIFEST.json").read_text())
    source = manifest["source"]
    assert source["commit"]
    assert len(source["tree_sha256"]) == 64
    assert isinstance(source["working_tree_dirty"], bool)
    artifact = manifest["artifact"]
    assert len(artifact["sha256"]) == 64
    assert artifact["size_bytes"] > 0
    assert artifact["name"].endswith(".whl")
    wheel = ROOT / "dist" / artifact["name"]
    if wheel.exists():
        assert hashlib.sha256(wheel.read_bytes()).hexdigest() == artifact["sha256"]
        assert wheel.stat().st_size == artifact["size_bytes"]
    hasher = hashlib.sha256()
    for name in sorted(manifest["files"]):
        hasher.update(f"{name}\0{manifest['files'][name]}\n".encode())
    assert hasher.hexdigest() == source["tree_sha256"]
    assert manifest["files"], "the manifest must list the files it covers"


def test_package_metadata():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["name"] == "perennial-agent-sdk"
    assert project["requires-python"] == ">=3.12"
    assert "psycopg" in project["optional-dependencies"]["postgres"][0]


def test_no_builtin_shell_execution_or_argument_parser():
    # SDK delegates external effects. Docker build RUN directives are unrelated.
    # Scan the *importable* package rather than the checkout's `src` directory: the
    # container test stage installs a wheel without `src`, and a checkout-only path made
    # this check pass vacuously there.
    forbidden = {"parse_args", "create_subprocess_exec", "create_subprocess_shell", "Popen"}
    package = Path(perennial_agent.__file__).resolve().parent
    # The one process the SDK starts itself: the Claude CLI's own `auth` commands, with
    # fixed arguments, for the account owner's sign-in page. Nothing a model writes
    # reaches it.
    allowed = {("claude_service.py", "create_subprocess_exec")}
    scanned = 0
    for path in package.rglob("*.py"):
        scanned += 1
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in forbidden or (path.name, node.func.attr) in allowed
                    assert not (isinstance(node.func.value, ast.Name) and node.func.value.id == "os" and node.func.attr in {"system", "popen"})
    assert scanned > 0, "no package modules were scanned"


def test_container_manifests():
    path = ROOT / "compose.yaml"
    if not path.exists():
        return  # Container test stage need not include deployment files.
    deployment = yaml.safe_load(path.read_text(encoding="utf-8"))
    test_stack = yaml.safe_load((ROOT / "compose.test.yaml").read_text())
    assert deployment["services"]["qdrant"]["image"] == "qdrant/qdrant:v1.20.0"
    assert deployment["services"]["postgres"]["image"] == "postgres:18-alpine"
    assert test_stack["services"]["tests"]["environment"]["REQUIRE_INTEGRATION"] == "1"
    assert not test_stack["services"]["qdrant"].get("ports")


def test_release_verifier_rejects_incomplete_or_stale_wheel(tmp_path, monkeypatch):
    import shutil
    import zipfile

    import pytest

    from scripts import build_release
    from scripts.build_release import verify_wheel

    # Verify against a detached inventory of the imported package. This also works
    # in the wheel-only image without putting a source tree on its import path.
    source = tmp_path / "reference/src/perennial_agent"
    shutil.copytree(Path(perennial_agent.__file__).parent, source,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    monkeypatch.setattr(build_release, "ROOT", source.parent.parent)
    paths = {"perennial_agent/" + path.relative_to(source).as_posix(): path.read_bytes()
             for path in source.rglob("*") if path.is_file()
             and "__pycache__" not in path.parts and path.suffix != ".pyc"}
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    wheel = tmp_path / "candidate.whl"

    def write(contents):
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("candidate.dist-info/METADATA", f"Name: perennial-agent-sdk\nVersion: {version}\n")
            for name, data in contents.items():
                archive.writestr(name, data)

    write(paths)
    verify_wheel(wheel, version)
    omitted = dict(paths)
    omitted.pop("perennial_agent/scopes.py")
    write(omitted)
    with pytest.raises(SystemExit, match="inventory"):
        verify_wheel(wheel, version)
    stale = dict(paths)
    stale["perennial_agent/scopes.py"] += b"\n# stale wheel\n"
    write(stale)
    with pytest.raises(SystemExit, match="differs"):
        verify_wheel(wheel, version)
