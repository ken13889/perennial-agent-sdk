"""Build and print the extraction tool schema used by the model.

Usage:
    python lab/experiments/build_model_schema.py
    python lab/experiments/build_model_schema.py discovery.json --file-ref 001__invoice.txt
    python lab/experiments/build_model_schema.py discovery.json --output artifacts/extraction_schema.json

The input file must contain the JSON returned by the discovery tool (the object
with ``excluded_files`` and ``fields``). The output is the complete function
tool passed to ``responses.create(tools=[...])``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Allow the helper to be run directly from the repository root without first
# installing the package (``python lab/experiments/build_model_schema.py ...``).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import DiscoveryResult
from app.schema_builder import build_extraction_tool, specialize_extraction_tool
from app.tool_schemas import DISCOVERY_TOOL


def build_model_schema(
    discovery_path: Path,
    *,
    file_ref: str | None = None,
) -> dict[str, Any]:
    """Load discovery output and build the exact model-facing extraction tool."""
    discovery_payload = json.loads(discovery_path.read_text(encoding="utf-8"))
    discovery = DiscoveryResult.model_validate(discovery_payload)
    tool = build_extraction_tool(discovery)
    if file_ref is not None:
        tool = specialize_extraction_tool(tool, file_ref)
    return tool


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build the complete extraction JSON schema passed to the model."
    )
    parser.add_argument(
        "discovery_json",
        nargs="?",
        type=Path,
        help=(
            "JSON file containing discovery tool arguments. If omitted, exports "
            "the static discovery schema."
        ),
    )
    parser.add_argument(
        "--file-ref",
        help="Restrict file_ref to one document, matching extract_one().",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSON path. Defaults based on the exported schema type.",
    )
    args = parser.parse_args()

    if args.discovery_json is None:
        if args.file_ref is not None:
            parser.error("--file-ref requires a discovery JSON input file")
        schema = DISCOVERY_TOOL
        output = args.output or Path("artifacts/discovery_tool_schema.json")
    else:
        schema = build_model_schema(args.discovery_json, file_ref=args.file_ref)
        output = args.output or Path("artifacts/extraction_tool_schema.json")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(schema, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote model-facing schema to {output}")


if __name__ == "__main__":
    main()
