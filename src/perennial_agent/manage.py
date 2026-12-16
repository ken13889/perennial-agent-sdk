"""Operational entry points, not an agent CLI. No argument parser dependency."""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
from types import SimpleNamespace
from typing import Any

from sqlalchemy.exc import OperationalError

from .compaction import SUMMARY_PROMPT, SUMMARY_REQUEST, extract_summary
from .config import SDKConfig
from .errors import AgentError, IndexUnavailable
from .json_logging import JsonEventFormatter
from .providers import OpenAICompatible, build_chat_model
from .qdrant import QdrantIndex
from .sdk import AgentSDK
from .store import Store

HELP = (
    "Usage: python -m perennial_agent.manage "
    "{runs [--state S] [--reason R] [--older-than SECONDS] [--owner ID] [--limit N] [--json] "
    "|queues [--json]|archive [--conversation ID] [--dry-run] [--json]|delete-conversation ID --yes [--json] "
    "|migrate (create, check or upgrade the schema; workers stopped)|seal-blobs [--accept-missing] (SDK stopped)|migrate-history (once after upgrading to revision 26; SDK stopped)|rotate-event-epoch|initialize|check|worker|probe-model|jobs <status|reconcile|cleanup> [--dry-run] [--conversation ID]"
    "|orchestration <status|prune> [--dry-run] [--older-than-seconds N]"
    "|secrets-key PATH"
    "|serve [--host H --port N] (serve --help)"
    "|claude-code <login|setup-token|status|accounts|add|remove|enable|disable|retry> (claude-code help)}"
)


async def jobs_command(config: SDKConfig, arguments: list[str]) -> dict[str, object]:
    """Operational job diagnostics. Read-only unless cleanup is requested without --dry-run.

    Scoped to `--conversation` when supplied; otherwise it reports every conversation
    that still holds operational records.
    """
    subcommand = arguments[0] if arguments else "status"
    dry_run = "--dry-run" in arguments
    conversation = None
    if "--conversation" in arguments:
        index = arguments.index("--conversation")
        if index + 1 < len(arguments):
            conversation = arguments[index + 1]
    if subcommand not in {"status", "reconcile", "cleanup"}:
        raise ValueError("jobs subcommand must be status, reconcile, or cleanup")

    store = Store(config.database)
    try:
        await store.check_schema()
        async def inventory():
            found = []
            after = None
            while True:
                page = await store.conversations_with_work(limit=500, after=after)
                found.extend(page)
                if len(page) < 500:
                    return found
                after = page[-1]
        if subcommand == "status":
            targets = [conversation] if conversation else await inventory()
            report: dict[str, object] = {}
            for target in targets:
                report[target] = await store.job_stats(target)
            return {"command": "jobs status", "conversations": report}

        if subcommand == "reconcile":
            expired = await store.expired_jobs(limit=config.async_tools.cleanup_batch_size,
                                               conversation_id=conversation)
            if conversation:
                # Scope before mutating: an operator targeting one conversation must not
                # change another conversation's job state.
                expired = [job for job in expired if job["conversation_id"] == conversation]
            outcome: dict[str, Any] = {"examined": len(expired), "uncertain": [], "recovered": [], "recoverable": []}
            for job in expired:
                if job["started_at"] is None and int(job["attempts"] or 0) == 0:
                    outcome["recoverable"].append(job["id"])
                    continue
                # A started attempt may have had side effects; it is never replayed.
                if dry_run:
                    outcome["uncertain"].append(job["id"])
                elif await store.mark_job_uncertain(
                    job["id"], None, "OwnerLost",
                    expected_generation=int(job["claim_generation"] or 0),
                ):
                    outcome["uncertain"].append(job["id"])
            return {"command": "jobs reconcile", "dry_run": dry_run, **outcome}

        targets = [conversation] if conversation else await inventory()
        archived: list[str] = []
        skipped: list[dict[str, object]] = []
        for target in targets:
            if dry_run:
                # Apply the *real* retention cutoff so a dry run predicts the actual
                # candidates instead of listing everything terminal.
                cutoff = await store.call(
                    lambda conn: store._now(conn) - config.async_tools.retrieved_retention_seconds,
                    write=False)
                rows = await store.list_eligible_for_archive(
                    target,
                    older_than_seconds=config.async_tools.retrieved_retention_seconds,
                    limit=config.async_tools.cleanup_batch_size,
                    # Every terminal job must appear in one of the two lists. Filtering by
                    # eligibility first hid never-retrieved jobs entirely, which is the
                    # one case an operator most needs named.
                    include_blocked=True)
                for job in rows:
                    reason = store._archive_blocker(job)
                    if reason is None:
                        retrieved = job["retrieved_at"]
                        if retrieved is None or float(retrieved) > float(cutoff):
                            reason = "retention_window"
                    if reason:
                        skipped.append({"job_id": job["id"], "conversation_id": target,
                                        "reason": reason})
                    else:
                        archived.append(job["id"])
                continue
            outcome = await store.archive_eligible_jobs(
                target, older_than_seconds=config.async_tools.retrieved_retention_seconds,
                batch_size=config.async_tools.cleanup_batch_size,
            )
            archived.extend(outcome.get("archived") or [])
        return {"command": "jobs cleanup", "dry_run": dry_run,
                "archived": archived, "skipped": skipped}
    finally:
        await store.close()


async def orchestration_command(config: SDKConfig, arguments: list[str]) -> dict[str, object]:
    """Read-only overview of runnable/waiting work, or prune closed bookkeeping."""
    subcommand = arguments[0] if arguments else "status"
    if subcommand not in {"status", "prune"}:
        raise ValueError("orchestration subcommand must be status or prune")
    store = Store(config.database)
    try:
        await store.check_schema()
        if subcommand == "status":
            return {"command": "orchestration status",
                    "runnable": await store.control.list_runnable(500),
                    "waiting_tools": [r.to_json() for r in await store.control.list_continuations(
                        limit=500)],
                    "pending_authorizations": [
                        {"authorization_request_id": a["request_id"],
                         "conversation_id": a["conversation_id"], "tool": a["tool_name"]}
                        for a in await store.control.list_authorizations(limit=500)]}
        seconds = 7 * 86400.0
        if "--older-than-seconds" in arguments:
            seconds = float(arguments[arguments.index("--older-than-seconds") + 1])
        report = await store.control.prune(older_than_seconds=seconds,
                                           dry_run="--dry-run" in arguments)
        return {"command": "orchestration prune", **report}
    finally:
        await store.close()


async def initialize(config: SDKConfig, *, migrate: bool, wait_seconds: float = 120) -> None:
    """Wait for service startup, fail fast on an incompatible schema/index configuration."""
    store = Store(config.database)
    index = QdrantIndex(config.memory, config.embedding)
    deadline = asyncio.get_running_loop().time() + wait_seconds
    try:
        while True:
            try:
                if migrate:
                    await store.migrate()
                else:
                    # Establish the connection first, so transient startup connection
                    # errors are distinguished from a missing/incompatible schema.
                    await store.call(lambda conn: conn.exec_driver_sql("SELECT 1").scalar(), write=False)
                    await store.check_schema()
                await index.initialize()
                return
            except (OperationalError, IndexUnavailable):
                if asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(1)
    finally:
        await index.close()
        await store.close()


async def probe_model(config: SDKConfig) -> dict[str, object]:
    """Explicit opt-in endpoint probe. Makes inference requests; executes no tools."""
    model, embedder = build_chat_model(config.model), OpenAICompatible(config.embedding)
    try:
        answer = await model.complete([{"role": "user", "content": "Reply with the single word READY."}], max_output_tokens=256)
        vectors = await embedder.embed(["A local conversation-memory endpoint probe."])
        summary = await model.complete([
            {"role": "system", "content": SUMMARY_PROMPT + "\nKeep analysis brief and each summary section to one sentence."},
            {"role": "user", "content": "The user asked to run project tests. A confirmed tool result reported 12 passing tests. No files were changed. The next action is to report these verified results."},
            {"role": "user", "content": SUMMARY_REQUEST},
        ], max_output_tokens=config.agent.summary_output_tokens, summarizing=True)
        extracted = extract_summary(summary.content, summary.finish_reason)
        return {"model_responded": bool(answer.content), "embedding_dimensions": len(vectors[0]),
                "summary_format_valid": bool(extracted), "reasoning_field_received": bool(summary.reasoning)}
    finally:
        await model.close()
        await embedder.close()


async def operator_command(config: SDKConfig, arguments: list[str]) -> tuple[Any, bool]:
    if not arguments or arguments[0] not in {"runs", "queues", "archive", "delete-conversation"}:
        raise SystemExit(2)
    command, *remaining = arguments
    options = SimpleNamespace(command=command, json=False, yes=False, state=None, reason=None,
        older_than=None, owner=None, limit=100, conversation=None, dry_run=False, conversation_id=None)
    def invalid(message: str) -> None:
        print(message + "\n" + HELP, file=sys.stderr)
        raise SystemExit(2)
    if command == "delete-conversation":
        if not remaining or remaining[0].startswith("--"):
            invalid("delete-conversation requires a conversation ID and --yes")
        options.conversation_id = remaining.pop(0)
    all_value_options: dict[str, dict[str, tuple[str, Any]]] = {
        "runs": {"--state": ("state", str), "--reason": ("reason", str),
                 "--older-than": ("older_than", float), "--owner": ("owner", str),
                 "--limit": ("limit", int)},
        "archive": {"--conversation": ("conversation", str)},
    }
    value_options = all_value_options.get(command, {})
    flag_options = {"--json": "json"}
    if command == "archive":
        flag_options["--dry-run"] = "dry_run"
    if command == "delete-conversation":
        flag_options["--yes"] = "yes"
    index = 0
    while index < len(remaining):
        option = remaining[index]
        if option in flag_options:
            setattr(options, flag_options[option], True)
        elif option in value_options:
            index += 1
            if index >= len(remaining) or remaining[index].startswith("--"):
                invalid("An operator option is missing its value")
            attribute, convert = value_options[option]
            try:
                setattr(options, attribute, convert(remaining[index]))
            except ValueError:
                invalid("An operator option has an invalid value")
        else:
            invalid("Unknown operator option")
        index += 1
    if command == "delete-conversation" and not options.yes:
        invalid("delete-conversation requires --yes")
    async with AgentSDK(config, operator_only=True) as sdk:
        system = sdk.as_system()
        result: Any
        if options.command == "runs":
            result = await system.list_runs(state=options.state, reason=options.reason,
                older_than_seconds=options.older_than, owner_id=options.owner, limit=options.limit)
        elif options.command == "queues":
            result = await sdk.queue_stats()
        elif options.command == "archive":
            result = await system.archive(options.conversation, dry_run=options.dry_run)
        else:
            result = await system.delete_conversation(options.conversation_id)
    return result, options.json


def format_operator_result(result: Any, *, json_output: bool) -> str:
    if json_output:
        return json.dumps(result, sort_keys=True)
    if isinstance(result, dict):
        rows = [{"kind": key, "count": value} for key, value in result.items() if key != "rows"]
        rows.extend({"kind": "sql." + key, "count": value} for key, value in result.get("rows", {}).items())
    else:
        rows = result
    if not rows:
        return "No matching records."
    columns = list(dict.fromkeys(key for row in rows for key in row))
    def cell(value: Any) -> str:
        if value is None:
            return "-"
        if isinstance(value, list):
            return ",".join(str(item) for item in value) or "-"
        # IDs and host labels are untrusted terminal text; suppress control sequences.
        return "".join(character if character.isprintable() else " " for character in str(value))
    cells = [[cell(row.get(key)) for key in columns] for row in rows]
    widths = [max(len(column), *(len(row[index]) for row in cells)) for index, column in enumerate(columns)]
    return "\n".join("  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip()
                     for row in [columns, *cells])


async def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    if not arguments or arguments in (["help"], ["--help"], ["-h"]):
        print(HELP)
        return 0
    command = arguments[0]
    if command == "secrets-key":
        if len(arguments) != 2:
            print("usage: secrets-key PATH", file=sys.stderr)
            return 2
        from .secretbox import write_key_file
        write_key_file(arguments[1])
        print(f"New master key written to {arguments[1]}. Keep it outside the database and its "
              "backups; set PERENNIAL_SECRETS_KEY_FILE to its path.")
        return 0
    if command == "claude-code":
        # Interactive sign-in for api_style='claude_code'; needs no database.
        from .claude_code import claude_code_command
        return claude_code_command(arguments[1:])
    if command in {"runs", "queues", "archive", "delete-conversation"}:
        result, json_output = await operator_command(SDKConfig.from_env(), arguments)
        print(format_operator_result(result, json_output=json_output))
        return 0
    if command == "rotate-event-epoch":
        if len(arguments) != 1:
            raise ValueError("Invalid feed-maintenance arguments")
        from .archive import ArchiveReader
        from .blobcrypt import EncryptedBlobStore, Keyring
        from .blobstores import FilesystemBlobStore
        config = SDKConfig.from_env()
        store = Store(config.database)
        store.archive_reader = ArchiveReader(EncryptedBlobStore(FilesystemBlobStore(config.archive.directory),
                                                                Keyring.from_env()), config.archive.cache_max_bytes)
        try:
            await store.check_schema()
            from .sealing import require_sealed
            await require_sealed(store)
            print(await store.feed.rotate_epoch())
        finally:
            await store.close()
        return 0
    if command == "seal-blobs":
        if arguments[1:] not in ([], ["--accept-missing"]):
            raise ValueError("seal-blobs accepts only --accept-missing")
        from .blobcrypt import EncryptedBlobStore, Keyring
        from .blobstores import FilesystemBlobStore, select_attachment_store
        from .sealing import seal_blobs
        config = SDKConfig.from_env()
        keyring = Keyring.from_env()
        store = Store(config.database)
        try:
            await store.check_schema()
            report = await seal_blobs(
                store, attachments=EncryptedBlobStore(select_attachment_store(config.attachments.directory), keyring),
                archive=EncryptedBlobStore(FilesystemBlobStore(config.archive.directory), keyring),
                accept_missing="--accept-missing" in arguments)
        finally:
            await store.close()
        print(json.dumps({"command": command, **report.as_dict()}))
        return 0 if report.sealed_at is not None else 1
    if command == "migrate-history":
        if len(arguments) != 1:
            raise ValueError("migrate-history takes no arguments")
        from .archive import ArchiveReader
        from .blobcrypt import EncryptedBlobStore, Keyring
        from .blobstores import FilesystemBlobStore
        from .history_migration import migrate_history
        from .sealing import require_sealed
        config = SDKConfig.from_env()
        store = Store(config.database)
        store.archive_reader = ArchiveReader(EncryptedBlobStore(FilesystemBlobStore(config.archive.directory),
                                                                Keyring.from_env()), config.archive.cache_max_bytes)
        try:
            await store.check_schema()
            await require_sealed(store)
            history_report = await migrate_history(store)
        finally:
            await store.close()
        print(json.dumps({"command": command, **history_report.as_dict()}))
        return 0
    if command == "jobs":
        config = SDKConfig.from_env()
        # Job records exist for foreground executions too, so diagnostics and cleanup are
        # not gated on background execution being enabled.
        print(json.dumps(await jobs_command(config, arguments[1:])))
        return 0
    if command == "orchestration":
        print(json.dumps(await orchestration_command(SDKConfig.from_env(), arguments[1:])))
        return 0
    if len(arguments) != 1 or command not in {"migrate", "initialize", "check", "worker", "probe-model"}:
        print(HELP, file=sys.stderr)
        return 2
    config = SDKConfig.from_env()
    if command == "migrate":
        store = Store(config.database)
        try:
            await store.migrate()
        finally:
            await store.close()
    elif command in {"initialize", "check"}:
        await initialize(config, migrate=command == "initialize")
    elif command == "probe-model":
        print(json.dumps(await probe_model(config)))
        return 0
    else:
        if config.memory.embedding_workers < 1:
            raise ValueError("The worker service requires EMBEDDING_WORKERS >= 1")
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        installed = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
                installed.append(sig)
            except NotImplementedError:
                pass  # On platforms without signal handlers, cancellation still closes the SDK.
        try:
            async with AgentSDK(config):
                await stop.wait()
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)
    print(json.dumps({"command": command, "status": "ok"}))
    return 0


if __name__ == "__main__":
    handler = logging.StreamHandler()
    handler.setFormatter(JsonEventFormatter())
    logging.getLogger("perennial_agent").addHandler(handler)
    logging.getLogger("perennial_agent").setLevel(logging.INFO)
    try:
        if sys.argv[1:2] == ["serve"]:
            # No event loop here: the server runs its own.
            from .serve import serve_command
            raise SystemExit(serve_command(sys.argv[2:]))
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        # URLs may contain database credentials; do not log full exception strings here.
        payload = {"status": "failed", "error_type": type(exc).__name__}
        if isinstance(exc, AgentError):
            payload["message"] = str(exc)
        print(json.dumps(payload), file=sys.stderr)
        raise SystemExit(1) from None
