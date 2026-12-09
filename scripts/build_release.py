"""Build the wheel and write RELEASE_MANIFEST.json beside the actual artifact.

The manifest must describe bytes that exist. It therefore records:

* the built wheel's name, size, and SHA-256,
* the source commit and branch,
* a content-addressed digest of the source tree, which is an immutable identity even
  when the working tree is not a commit.

Run with ``--allow-dirty`` only for a deliberate pre-commit build; the resulting
manifest then states ``working_tree_dirty: true`` explicitly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "RELEASE_MANIFEST.json"
DIST = ROOT / "dist"
EXCLUDED = {MANIFEST.name, "AGENTS.md"}


def _git(*arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=ROOT).decode().strip()


def _source_files() -> list[str]:
    tracked = [name for name in _git("ls-files", "-z").split("\x00") if name]
    untracked = [name for name in
                 _git("ls-files", "--others", "--exclude-standard", "-z").split("\x00") if name]
    selected = []
    for name in sorted(set(tracked) | set(untracked)):
        if name in EXCLUDED or name.startswith(("dist/", ".pytest_cache/", "reports/")):
            continue
        if "__pycache__" in name or not (ROOT / name).is_file():
            continue
        selected.append(name)
    return selected


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_wheel() -> Path:
    DIST.mkdir(exist_ok=True)
    for stale in DIST.glob("*.whl"):
        stale.unlink()
    # Build from source every time. The build frontend is a declared dev dependency;
    # unlike `python -m pip`, it also works in uv-created environments without pip.
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(DIST)],
        cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
    )
    wheels = sorted(DIST.glob("*.whl"), key=lambda item: item.stat().st_mtime)
    if not wheels:
        raise SystemExit("No wheel was produced")
    return wheels[-1]


def verify_wheel(wheel: Path, version: str) -> None:
    """A reused artifact must prove that it actually contains the current package."""
    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(next(name for name in archive.namelist()
                                     if name.endswith(".dist-info/METADATA"))).decode()
        if f"Version: {version}" not in metadata.splitlines():
            raise SystemExit("Wheel version does not match pyproject.toml")
        source = ROOT / "src/perennial_agent"
        expected = {"perennial_agent/" + path.relative_to(source).as_posix(): path
                    for path in source.rglob("*") if path.is_file()
                    and "__pycache__" not in path.parts and path.suffix != ".pyc"}
        actual = {name for name in archive.namelist() if name.startswith("perennial_agent/")
                  and not name.endswith("/")}
        if actual != set(expected):
            raise SystemExit("Wheel package inventory does not match source")
        for name, path in expected.items():
            if archive.read(name) != path.read_bytes():
                raise SystemExit(f"Wheel differs from source: {name}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-dirty", action="store_true",
                        help="write a manifest that explicitly states the tree is dirty")
    parser.add_argument("--no-build", action="store_true",
                        help="reuse the newest wheel in dist/ instead of rebuilding")
    arguments = parser.parse_args()

    dirty = bool(_git("status", "--porcelain"))
    if dirty and not arguments.allow_dirty:
        raise SystemExit(
            "Working tree is dirty. Commit first, or pass --allow-dirty to record that "
            "the manifest describes an uncommitted tree."
        )

    wheel = (sorted(DIST.glob("*.whl"), key=lambda item: item.stat().st_mtime)[-1]
             if arguments.no_build and list(DIST.glob("*.whl")) else build_wheel())
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    verify_wheel(wheel, version)
    files = _source_files()
    tree_hasher = hashlib.sha256()
    hashes = {}
    for name in files:
        digest = _digest(ROOT / name)
        hashes[name] = digest
        tree_hasher.update(f"{name}\0{digest}\n".encode())

    manifest = {
        "distribution": "perennial-agent-sdk",
        "version": version,
        "source": {
            "commit": _git("rev-parse", "HEAD"),
            "commit_subject": _git("log", "-1", "--pretty=%s"),
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "working_tree_dirty": dirty,
            # Content-addressed identity: stable regardless of whether a commit exists.
            "tree_sha256": tree_hasher.hexdigest(),
            "file_count": len(files),
        },
        "artifact": {
            "name": wheel.name,
            "size_bytes": wheel.stat().st_size,
            "sha256": _digest(wheel),
            "build_command": "python -m build --wheel --outdir dist",
        },
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
        },
        "files": hashes,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    print(json.dumps({"manifest": str(MANIFEST), "artifact": manifest["artifact"],
                      "dirty": dirty, "files": len(files)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
