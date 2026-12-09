from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from perennial_agent import (
    AgentConfig,
    AsyncToolConfig,
    DatabaseConfig,
    EmbeddingConfig,
    EndpointConfig,
    MemoryConfig,
    SDKConfig,
)

HARNESS_DIR = Path(__file__).resolve().parent
LAB_ROOT = HARNESS_DIR.parent
SCENARIO_DIR = Path(os.getenv("LAB_SCENARIO_DIR", str(LAB_ROOT / "scenario")))
WORKSPACE_DIR = Path(os.getenv("LAB_WORKSPACE_DIR", "/workspace"))
DATA_DIR = Path(os.getenv("LAB_DATA_DIR", "/data"))

ALLOWED_MODES = {"local", "guided", "scripted"}
ALLOWED_SUMMARY_MODES = {"local", "local-fallback", "deterministic"}
ALLOWED_STOP_MODES = {"task_complete", "compactions"}


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None or value == "" else value


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class LabSettings:
    run_id: str
    conversation_id: str
    run_dir: Path
    scenario_dir: Path
    solution_dir: Path
    seed_dir: Path
    skills_dir: Path
    workspace_dir: Path
    data_dir: Path
    task_file: Path
    model_mode: str
    summary_mode: str
    upstream_base_url: str
    upstream_model: str
    gateway_url: str
    executor_url: str
    tokenizer_url: str
    model_name: str
    embedding_model: str
    embedding_dimensions: int
    chunk_chars: int
    overlap_chars: int
    database_url: str
    qdrant_url: str
    qdrant_collection: str
    context_window: int
    max_output_tokens: int
    summary_output_tokens: int
    safety_tokens: int
    compaction_ratio: float
    max_steps: int
    max_tool_calls_per_response: int
    max_tool_context_chars: int
    model_timeout_seconds: float
    model_retries: int
    stop_after_compactions: int
    stop_mode: str
    task_complete_grace_seconds: float
    max_resumes: int
    embedding_drain_seconds: float
    max_wall_seconds: float
    reset_workspace: bool
    strict: bool
    smoke_test_command: str
    async_tools_enabled: bool = False
    # Exercises the per-conversation retrieval opt-out: no chunking, no BM25, no
    # embedding jobs, and no history tools on the model's surface.
    history_search: bool = True
    required_files: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls) -> LabSettings:
        run_id = _env("LAB_RUN_ID", "lab-" + time.strftime("%Y%m%d-%H%M%S"))
        mode = _env("LAB_MODEL_MODE", "guided").strip().lower()
        summary_mode = _env("LAB_SUMMARY_MODE", "local-fallback").strip().lower()
        if mode not in ALLOWED_MODES:
            raise ValueError(f"LAB_MODEL_MODE must be one of {sorted(ALLOWED_MODES)}")
        if summary_mode not in ALLOWED_SUMMARY_MODES:
            raise ValueError(f"LAB_SUMMARY_MODE must be one of {sorted(ALLOWED_SUMMARY_MODES)}")
        stop_mode = _env("LAB_STOP_MODE", "task_complete").strip().lower()
        if stop_mode not in ALLOWED_STOP_MODES:
            raise ValueError(f"LAB_STOP_MODE must be one of {sorted(ALLOWED_STOP_MODES)}")
        data_dir = DATA_DIR
        required = tuple(
            item for item in _env(
                "LAB_REQUIRED_FILES",
                "TASK.md,README.md,shop/pricing.py,shop/server.py,shop/index.html,"
                "shop/styles.css,shop/app.js,shop/tests/test_shop.py",
            ).split(",")
            if item
        )
        return cls(
            run_id=run_id,
            conversation_id=_env("LAB_CONVERSATION_ID", f"kiosk-shop-{run_id}"),
            run_dir=data_dir / "runs" / run_id,
            scenario_dir=SCENARIO_DIR,
            solution_dir=SCENARIO_DIR / "solution",
            seed_dir=SCENARIO_DIR / "seed",
            skills_dir=Path(_env("LAB_SKILLS_DIR", "/skills")),
            workspace_dir=WORKSPACE_DIR,
            data_dir=data_dir,
            task_file=SCENARIO_DIR / "TASK.md",
            model_mode=mode,
            summary_mode=summary_mode,
            upstream_base_url=_env("MODEL_UPSTREAM_URL", "http://host.docker.internal:8080/v1").rstrip("/"),
            upstream_model=_env("MODEL_UPSTREAM_NAME", ""),
            gateway_url=_env("LAB_GATEWAY_URL", "http://model-gateway:8000").rstrip("/"),
            executor_url=_env("LAB_EXECUTOR_URL", "http://executor:8000").rstrip("/"),
            tokenizer_url=_env("TOKENIZER_BASE_URL", "http://host.docker.internal:8080").rstrip("/"),
            model_name=_env("MODEL_NAME", "minicpm5-2b-local"),
            embedding_model=_env("EMBEDDING_MODEL", "all-minilm-l6-v2"),
            embedding_dimensions=_int("EMBEDDING_DIMENSIONS", 384),
            chunk_chars=_int("LAB_CHUNK_CHARS", 800),
            overlap_chars=_int("LAB_OVERLAP_CHARS", 120),
            database_url=_env(
                "DATABASE_URL",
                "postgresql+psycopg://agent:agent@postgres:5432/agent",
            ),
            qdrant_url=_env("QDRANT_URL", "http://qdrant:6333").rstrip("/"),
            qdrant_collection=_env("QDRANT_COLLECTION", "agent_history_lab_minilm"),
            context_window=_int("MODEL_CONTEXT_WINDOW", 131072),
            max_output_tokens=_int("MODEL_OUTPUT_TOKENS", 8192),
            summary_output_tokens=_int("SUMMARY_OUTPUT_TOKENS", 4096),
            safety_tokens=_int("MODEL_SAFETY_TOKENS", 1024),
            compaction_ratio=_float("COMPACTION_RATIO", 0.72),
            max_steps=_int("LAB_MAX_STEPS", 200),            # A wide round of whole-file dumps can exceed the input budget by itself,
            # which the SDK correctly refuses to compact. Keep rounds narrow.
            max_tool_calls_per_response=_int("LAB_MAX_TOOL_CALLS", 4),
            # Real token counts are used, so a tool result can be generous again.
            max_tool_context_chars=_int("LAB_MAX_TOOL_CONTEXT_CHARS", 12000),
            model_timeout_seconds=_float("MODEL_TIMEOUT_SECONDS", 900),
            model_retries=_int("MODEL_RETRIES", 2),
            stop_after_compactions=_int("LAB_STOP_AFTER_COMPACTIONS", 2),
            stop_mode=stop_mode,
            task_complete_grace_seconds=_float("LAB_TASK_COMPLETE_GRACE_SECONDS", 120),
            max_resumes=_int("LAB_MAX_RESUMES", 10),
            embedding_drain_seconds=_float("LAB_EMBEDDING_DRAIN_SECONDS", 180),
            max_wall_seconds=_float("LAB_MAX_WALL_SECONDS", 3600),
            reset_workspace=_bool("LAB_RESET_WORKSPACE", True),
            strict=_bool("LAB_STRICT", True),
            async_tools_enabled=_bool("LAB_ASYNC_TOOLS", False),
            history_search=_bool("LAB_HISTORY_SEARCH", True),
            smoke_test_command=_env(
                "LAB_SMOKE_TEST",
                "python -m pytest -q shop/tests && python shop/server.py --self-test",
            ),
            required_files=required,
        )

    @property
    def control_dir(self) -> Path:
        return self.data_dir / "control"

    @property
    def stop_file(self) -> Path:
        return self.control_dir / "stop.json"

    @property
    def events_file(self) -> Path:
        return self.run_dir / "events.jsonl"

    @property
    def report_file(self) -> Path:
        return self.run_dir / "report.json"

    @property
    def report_markdown_file(self) -> Path:
        return self.run_dir / "report.md"

    @property
    def metadata_file(self) -> Path:
        return self.run_dir / "metadata.json"

    @property
    def runner_log_file(self) -> Path:
        return self.run_dir / "runner.log"

    @property
    def sdk_log_file(self) -> Path:
        return self.run_dir / "sdk.log"


SYSTEM_PROMPT = """You are an autonomous software engineer working inside a disposable test lab.
Your writable project root is /workspace. The user's task is in /workspace/TASK.md.
Skill instructions are in /skills.

Operate like a careful engineer:
- Use run_command for every inspection, file write, and verification step.
- Never start a long-running server in a tool call. Use the project's --self-test mode.
- Prefer complete non-interactive commands and heredocs.
- Read files in targeted ranges (`sed -n '1,80p' file`, `grep -n`) instead of dumping
  whole files; one or two tool calls per turn is enough. Large dumps make compaction
  impossible because the retained round alone exceeds the context budget.
- Write each file **completely** in one tool call when it fits (about 120 lines or
  fewer). A partially written file is worse than no file: the tests then fail on
  missing elements you already intended to add.
- Only split a larger file, and then finish it in the same turn: `cat > shop/app.js
  <<'EOF'` for the first part, `cat >> shop/app.js <<'EOF'` for every later part
  (`>>` appends; `>` erases). A split write is not done until the last part has closed
  the file, so check it with `wc -l shop/app.js` and then run the tests.
- `shop/tests/` is READ-ONLY and is the task's grading specification. Never modify,
  delete, or rewrite those files; a write attempt fails. If a test fails, fix
  `shop/pricing.py`, `shop/server.py`, or the UI code - never the test.
- Catalog entries passed to pricing code may contain ONLY `id`, `name`, `price`,
  `stock`, `category`. `image`, `description`, `rating`, `tags`, and `featured` are
  display-only and may be absent, so read them with `.get()`; indexing them raises
  KeyError. See "Data contract" in TASK.md.
- Run the test suite after each meaningful code change.
- Do not claim success without a confirming tool result.
- Do not ask questions. Keep working until the task is genuinely verified.
- Be terse. Write at most two short sentences before a tool call. The output budget is
  finite: a long prose analysis gets cut off at the token limit, which wastes the turn
  and produces no tool call.

FINISHING PROTOCOL (important):
- The run does NOT end when you simply stop calling tools. If you answer without a tool
  call before the project is done, you will be told to continue.
- When the project is fully implemented and `python -m pytest -q shop/tests` and
  `python shop/server.py --self-test` both pass, declare completion with either the
  `task_complete` tool or `execute_skill({"skill": "task_complete", ...})`. The lab
  re-runs the verification itself and only accepts a claim that actually passes.
- Then give a brief final handoff.
"""


def build_sdk_config(settings: LabSettings) -> SDKConfig:
    return SDKConfig(
        database=DatabaseConfig(url=settings.database_url, workers=8, auto_migrate=True),
        model=EndpointConfig(
            base_url=settings.gateway_url + "/v1",
            model=settings.model_name,
            timeout_seconds=settings.model_timeout_seconds,
            retries=settings.model_retries,
            retry_base_seconds=0.5,
            extra_body={"temperature": 0.2, "top_p": 0.9},
        ),
        embedding=EmbeddingConfig(
            base_url=settings.gateway_url + "/v1",
            model=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            revision="1",
            timeout_seconds=60,
            retries=2,
            retry_base_seconds=0.25,
        ),
        memory=MemoryConfig(
            qdrant_url=settings.qdrant_url,
            collection=settings.qdrant_collection,
            max_chunks_per_conversation=1000,
            # MiniLM-L6-v2 has 512 position embeddings and llama.cpp caps the physical
            # batch near that. 800 chars stays under ~400 tokens even for dense code.
            chunk_chars=settings.chunk_chars,
            overlap_chars=settings.overlap_chars,
            history_search=settings.history_search,
            embedding_workers=2,
            embedding_batch_size=16,
            embedding_attempts=6,
            retry_base_seconds=1,
            poll_seconds=0.5,
            query_embedding_timeout=10,
        ),
        agent=AgentConfig(
            context_window=settings.context_window,
            max_output_tokens=settings.max_output_tokens,
            summary_output_tokens=settings.summary_output_tokens,
            safety_tokens=settings.safety_tokens,
            compaction_ratio=settings.compaction_ratio,
            max_steps=settings.max_steps,
            max_tool_calls_per_response=settings.max_tool_calls_per_response,
            max_tool_context_chars=settings.max_tool_context_chars,
            lease_ttl=120,
            tool_timeout_seconds=300,
            event_callback_timeout=5,
            skills_directory=str(settings.skills_dir),
            system_prompt=SYSTEM_PROMPT,
        ),
        async_tools=AsyncToolConfig(
            enabled=_env("LAB_ASYNC_TOOLS", "false").lower() in {"1", "true", "yes", "on"},
            # Lowered on purpose in the lab so a fast model still crosses the threshold.
            foreground_yield_after_seconds=float(_env("LAB_FOREGROUND_YIELD_SECONDS", "30")),
            execution_timeout_seconds=float(_env("LAB_EXECUTION_TIMEOUT_SECONDS", "900")),
            default_delivery=_env("LAB_DELIVERY_MODE", "automatic"),  # type: ignore[arg-type]
            # At least LAB_MAX_TOOL_CALLS so one full round can always run.
            max_running_jobs_per_conversation=int(
                _env("LAB_MAX_RUNNING_PER_CONVERSATION", "16")),
            wait_default_seconds=float(_env("LAB_WAIT_DEFAULT_SECONDS", "30")),
            wait_max_seconds=float(_env("LAB_WAIT_MAX_SECONDS", "60")),
            scheduler_poll_seconds=float(_env("LAB_SCHEDULER_POLL_SECONDS", "0.5")),
            reconcile_interval_seconds=float(_env("LAB_RECONCILE_INTERVAL_SECONDS", "30")),
            # Short windows in the lab so archive/purge run during a single live run.
            retrieved_retention_seconds=float(_env("LAB_RETRIEVED_RETENTION_SECONDS", "604800")),
            archived_retention_seconds=float(_env("LAB_ARCHIVED_RETENTION_SECONDS", "2592000")),
            heartbeat_seconds=float(_env("LAB_JOB_HEARTBEAT_SECONDS", "5")),
            shutdown_grace_seconds=float(_env("LAB_SHUTDOWN_GRACE_SECONDS", "5")),
            result_preview_chars=int(_env("LAB_RESULT_PREVIEW_CHARS", "12000")),
            allow_model_cancel=_env("LAB_ALLOW_MODEL_CANCEL", "true").lower() in {"1", "true", "yes", "on"},
            allow_model_cleanup=_env("LAB_ALLOW_MODEL_CLEANUP", "true").lower() in {"1", "true", "yes", "on"},
        ),
    )
