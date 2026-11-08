"""Run the discovery schema against a list of local files.

Example:
    python lab/experiments/run_schema_on_files.py samples/*.txt --output artifacts/discovery.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.openai_service import DISCOVERY_INSTRUCTIONS
from app.tool_schemas import DISCOVERY_TOOL


def expand_file_arguments(arguments: list[Path]) -> list[Path]:
    """Expand wildcards consistently on shells that do not expand them."""
    expanded: list[Path] = []
    for argument in arguments:
        pattern = str(argument)
        if any(character in pattern for character in "*?["):
            matches = sorted(Path().glob(pattern))
            expanded.extend(match for match in matches if match.is_file())
        else:
            expanded.append(argument)
    return expanded


async def run(paths: list[Path]) -> dict:
    settings = get_settings()
    if not settings.openai_api_key.strip():
        raise RuntimeError("OPENAI_API_KEY is empty. Add it to .env first.")

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    uploaded = []
    try:
        manifest = []
        content = []
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(path)
            file_ref = path.name
            with path.open("rb") as handle:
                remote = await client.files.create(file=handle, purpose="user_data")
            uploaded.append(remote.id)
            manifest.append({"file_ref": file_ref, "original_name": path.name})
            item = {"type": "input_file", "file_id": remote.id}
            if path.suffix.lower() == ".pdf":
                item["detail"] = "high"
            content.append(item)

        prompt = (
            "Analyze the attached files. Here is the authoritative file manifest:\n"
            + json.dumps(manifest, indent=2)
            + "\nReturn the semantic intersection using the required tool."
        )
        response = await client.responses.create(
            model=settings.openai_model,
            reasoning={"effort": settings.openai_reasoning_effort},
            instructions=DISCOVERY_INSTRUCTIONS,
            input=[{
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}, *content],
            }],
            tools=[DISCOVERY_TOOL],
            tool_choice={"type": "function", "name": DISCOVERY_TOOL["name"]},
            parallel_tool_calls=False,
            max_output_tokens=32_000,
        )
        calls = [item for item in response.output if item.type == "function_call"]
        if len(calls) != 1 or calls[0].name != DISCOVERY_TOOL["name"]:
            raise RuntimeError("The model did not return exactly one discovery tool call.")
        return json.loads(calls[0].arguments)
    finally:
        if settings.delete_remote_files:
            for file_id in uploaded:
                try:
                    await client.files.delete(file_id)
                except Exception:
                    pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the discovery schema on local files.")
    parser.add_argument("files", nargs="+", type=Path, help="Files to send to the model.")
    parser.add_argument("--output", type=Path, default=Path("artifacts/discovery.json"))
    args = parser.parse_args()
    files = expand_file_arguments(args.files)
    if len(files) < 2:
        parser.error("provide at least two files")
    result = asyncio.run(run(files))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote discovery response to {args.output}")


if __name__ == "__main__":
    main()
