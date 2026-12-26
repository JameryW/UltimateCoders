"""Worker — executes subtasks via sandbox coding agents.

Previously supported an LLM tool-calling mode — removed in favor of
sandbox-only execution. Coding agents (Grok Build, Claude Code, Codex) have
their own tool chains and don't need a Python-side tool-calling loop.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import math
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ultimate_coders.agent.agent_kinds import (
    GENERAL_TASK_TEMPLATE,
    AgentKind,
    apply_agent_profile,
    get_agent_profile,
)
from ultimate_coders.agent.conflict import (
    ConflictDetector,
    ConflictResult,
    EditIntent,
    EditType,
    LineRange,
)
from ultimate_coders.agent.context_compiler import (
    compile_context,
    from_gateway_context_block,
    from_hy_memory_channels,
    from_search_block,
)
from ultimate_coders.agent.contract import contract_digest
from ultimate_coders.agent.hy_memory import (
    build_hy_memory_channels,
)
from ultimate_coders.agent.llm import (
    LLMRetryExhaustedError,
    _classify_llm_error,
)
from ultimate_coders.agent.progress import AttemptEvidence, ProgressTracker
from ultimate_coders.agent.push_status import (
    TRANSIENT_PUSH_STATUSES,
    UNCONFIRMED_PUSH_STATUSES,
)
from ultimate_coders.agent.review import REVIEW_INSTRUCTIONS, parse_review
from ultimate_coders.agent.routing import ModelRouter, classify_failure
from ultimate_coders.agent.sandbox import (
    AgentOutput,
    SandboxConfig,
    SandboxManager,
    subtask_usage_from_token_usage,
)
from ultimate_coders.agent.stall_redispatch import build_stall_signal
from ultimate_coders.agent.state_sync import (
    ContextInjector,
    FileChangeEvent,
    FileChangeEventType,
)
from ultimate_coders.agent.step_condition import ConditionError, evaluate
from ultimate_coders.agent.types import (
    FileChange,
    StepUsage,
    Subtask,
    SubtaskResult,
    SubtaskStatus,
    WorkerInfo,
    WorkflowStep,
)
from ultimate_coders.agent.workspace import WorkspaceHandle, WorkspaceManager
from ultimate_coders.architecture.credential_broker import credential_broker_enabled
from ultimate_coders.architecture.mandate import (
    Mandate,
    MandateError,
    mandate_envelope_enabled,
)
from ultimate_coders.architecture.trajectory_export import (
    TrajectoryExporter,
    TrajectoryRecord,
    TrajectoryTurn,
    trajectory_export_enabled,
)
from ultimate_coders.knowledge import rollout
from ultimate_coders.knowledge.attempt_chain import (
    AttemptChainLedger,
    AttemptRound,
    locate_symbols,
)
from ultimate_coders.knowledge.claims import (
    ACCEPTED_MERGE_STATUSES,
    attempt_scope,
    record_delivery_claim,
    record_failure_claim,
    validate_and_promote_delivery,
)
from ultimate_coders.knowledge.evidence import EvidenceLedger
from ultimate_coders.knowledge.model import AttemptRef, EvidenceKind, KnowledgeScope, safe_text
from ultimate_coders.knowledge.recovery import (
    RecoveryView,
    build_recovery_view,
    recovery_context_items,
)
from ultimate_coders.knowledge.retrieval import knowledge_context_items
from ultimate_coders.knowledge.signatures import normalize_failure_signature
from ultimate_coders.knowledge.verdicts import VerificationReport, extract_verification

#: Worktree ``git status`` change types mapped onto the patch-ledger vocabulary
#: (``FilePatch.change_type``): the workspace capture says what happened to the
#: file, the ledger says how the diff represents it.
_DIFF_CHANGE_TYPES = {
    "created": "added",
    "added": "added",
    "deleted": "deleted",
    "removed": "deleted",
    "modified": "modified",
    "renamed": "renamed",
    "copied": "copied",
}


logger = logging.getLogger(__name__)
_VULN_GUARD_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SOEI_DEFAULT_CAPACITY = 4096
VULN_GUARD_ENV = "UC_VULN_GUARD"
VULN_GUARD_ENFORCE_ENV = "UC_VULN_GUARD_ENFORCE"


def vuln_guard_enabled() -> bool:
    """Whether the worker audits changed files with the vulnerability guard."""

    return os.environ.get(VULN_GUARD_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY


def vuln_guard_enforce_enabled() -> bool:
    """Whether vulnerability findings fail the attempt."""

    return os.environ.get(VULN_GUARD_ENFORCE_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY


def _vuln_added_lines(diff: str) -> list[str]:
    """Return added unified-diff lines without the leading plus marker."""

    return [
        line[1:]
        for line in str(diff or "").splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


SWE_GATE_ENV = "UC_SWE_GATE_VERIFIER"
SWE_GATE_ENFORCE_ENV = "UC_SWE_GATE_ENFORCE"


def swe_gate_verifier_enabled() -> bool:
    """Whether the worker evaluates task-declared SWE-Gate constraints."""

    return os.environ.get(SWE_GATE_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY


def swe_gate_enforce_enabled() -> bool:
    """Whether a blocked SWE-Gate report fails the attempt."""

    return os.environ.get(SWE_GATE_ENFORCE_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY


MONITOR_FIREWALL_ENV = "UC_MONITOR_FIREWALL"
MONITOR_FIREWALL_ENFORCE_ENV = "UC_MONITOR_FIREWALL_ENFORCE"


def monitor_firewall_enabled() -> bool:
    """Whether the worker reviews structured evidence through the firewall."""

    return os.environ.get(MONITOR_FIREWALL_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY


def monitor_firewall_enforce_enabled() -> bool:
    """Whether a denied monitor request fails the attempt."""

    return (
        os.environ.get(MONITOR_FIREWALL_ENFORCE_ENV, "").strip().lower() in _VULN_GUARD_TRUTHY
    )


_MANDATE_CHECKED_SUBTASK: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_uc_mandate_checked_subtask", default=None
)


def _is_test_file(path: Path) -> bool:
    """Whether a changed path is a Python test file the process review covers."""

    name = path.name
    return name.startswith("test_") and name.endswith(".py") or name.endswith("_test.py")

#: Release verdicts that mean the accepted work did not reach the remote.
_DELIVERY_TERMINAL_FAILURES = ("conflict", "commit_failed")


def _delivery_verdict(merge_result: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(failed, retryable)`` for a workspace release result.

    ``push_status`` "unknown" (a publish awaiting reconciliation) and "busy" (the
    effect claim is held elsewhere) mean the branch may not be on the remote at
    all. They are transient, so the subtask must be retried -- the retry is what
    runs reconciliation and settles the publish -- while a conflict, a failed
    commit or a definite push failure is not retryable.

    The verdict set comes from ``agent.push_status`` so that a status added by a
    producer is classified here rather than silently treated as success (T68).
    """
    if merge_result.get("status") in _DELIVERY_TERMINAL_FAILURES:
        return True, False
    push_status = merge_result.get("push_status")
    if push_status in UNCONFIRMED_PUSH_STATUSES:
        return True, push_status in TRANSIENT_PUSH_STATUSES
    return False, False


DEFAULT_SUBTASK_TIMEOUT_SECONDS = 600
SUBTASK_TIMEOUT_ENV_VAR = "UC_SUBTASK_TIMEOUT_SECONDS"
DESCRIPTION_PROFILES_ENV_VAR = "UC_DISABLE_DESCRIPTION_PROFILES"


def _default_subtask_timeout_seconds() -> int:
    """Return the default per-subtask timeout, overridable by env.

    Long content phases routinely exceed ten minutes; deployments can raise
    the default without changing every plan.
    """
    raw = os.environ.get(SUBTASK_TIMEOUT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_SUBTASK_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Ignoring invalid %s=%r; using %d",
            SUBTASK_TIMEOUT_ENV_VAR,
            raw,
            DEFAULT_SUBTASK_TIMEOUT_SECONDS,
        )
        return DEFAULT_SUBTASK_TIMEOUT_SECONDS
    if value <= 0:
        logger.warning(
            "Ignoring non-positive %s=%r; using %d",
            SUBTASK_TIMEOUT_ENV_VAR,
            raw,
            DEFAULT_SUBTASK_TIMEOUT_SECONDS,
        )
        return DEFAULT_SUBTASK_TIMEOUT_SECONDS
    return value


def _description_profiles_enabled() -> bool:
    """Whether subtask-description keyword profiles are enabled."""
    raw = os.environ.get(DESCRIPTION_PROFILES_ENV_VAR, "").strip().lower()
    return raw not in {"1", "true", "yes", "on"}


async def _engine_call(
    engine: Any,
    sync_name: str,
    async_name: str,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Call an Engine method without blocking the event loop.

    ponytail: F59 — in gRPC mode the sync engine API is a blocking RPC
    (up to grpc_timeout_seconds=30), which froze the worker's whole loop —
    stalling the 30s NATS heartbeat toward the gateway's 90s stale-worker
    eviction. Prefer the engine's ``*_async`` variant when present; fall
    back to the sync call for engines without one (in-memory engine /
    legacy test mocks — fast and non-blocking anyway).
    """
    # ponytail: iscoroutinefunction guard — plain MagicMocks auto-create the
    # *_async attribute as a non-coroutine; treat those as sync engines.
    async_fn = getattr(engine, async_name, None)
    if async_fn is not None and inspect.iscoroutinefunction(async_fn):
        return await async_fn(*args, **kwargs)
    return getattr(engine, sync_name)(*args, **kwargs)


# ponytail: map mcp:<server> tags to semantic capability aliases.
# Add rows as more in-process MCP servers land.
_MCP_CAP_ALIASES: dict[str, str] = {
    "mcp:uc-fs": "file-edit",
    "mcp:uc-engine": "search",  # uc-engine already implies search; no-op if present
    "mcp:uc-lsp": "lsp",  # uc-lsp provides real-time LSP symbol tools
}

_SUBTASK_USER_TEMPLATE = """\
Original user request and constraints: {user_request}

Current subtask: {description}
Complete only the current subtask while honoring the original request.

Expected output: {expected_output}

Allowed files to modify (file constraints): {file_constraints}
"""


# ── Sandbox stdout line parser ────────────────────────────────────

# Patterns Claude Code emits during execution
_TOOL_CALL_RE = re.compile(
    r"^\s*(?:⚙|🔧|tool)\s*(?:call|using|running)[:\s]+(.+?)(?:\((.+?)\))?\s*$",
    re.IGNORECASE,
)
_FILE_MODIFIED_RE = re.compile(
    r"^\s*(?:📝|✏️|edit|wrote|modified|created|deleted)[:\s]+(.+?)\s*$",
    re.IGNORECASE,
)
_DIFF_RE = re.compile(r"^\s*```diff")
_THINKING_RE = re.compile(r"^\s*(?:💭|thinking)[:\s]", re.IGNORECASE)
# Claude Code stream-json events: {"type":"tool_use","name":"...","input":{...}}
_STREAM_JSON_TOOL_USE_RE = re.compile(r'^\s*\{.*"type"\s*:\s*"tool_use"')
_STREAM_JSON_TOOL_RESULT_RE = re.compile(r'^\s*\{.*"type"\s*:\s*"tool_result"')


def _parse_sandbox_line(line: str) -> tuple[str, dict[str, Any]] | None:
    """Parse a single sandbox stdout line into an event type + data.

    Returns None for uninteresting lines (plain text output, blank lines).
    Recognized patterns:
    - Stream-JSON events: {"type":"tool_use",...} / {"type":"tool_result",...}
    - Tool calls: "⚙ ToolName(args)" → ("tool_call", {...})
    - File changes: "📝 path" → ("file_modified", {...})
    - Diff blocks: "```diff" → ("diff_start", {})
    - Thinking: "💭 ..." → ("thinking", {...})

    ponytail: try JSON first (stream-json mode), then regex fallback.
    """
    if not line.strip():
        return None

    # ── Try stream-JSON parsing first ────────────────────────
    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            evt_type = obj.get("type", "")
            if obj.get("event") == "inference_phase":
                return "subtask_progress", {
                    "phase": obj.get("phase"),
                    "experiment_id": obj.get("experiment_id"),
                    "cleanup_pending": obj.get("cleanup_pending", False),
                }
            if obj.get("event") == "drift_advisor":
                return "subtask_progress", {
                    "phase": "drift advisor",
                    "percent": 0,
                    "drift_signals": obj.get("signals", []),
                    "drift_prompt": str(obj.get("prompt") or "")[:500],
                }
            if obj.get("event") == "radio_post":
                message = obj.get("message") or {}
                data = {
                    "phase": "agent radio",
                    "percent": 0,
                    "radio_message_id": str(message.get("message_id") or "")[:64],
                    "radio_kind": str(message.get("kind") or ""),
                    "radio_node": str(message.get("node_id") or "")[:64],
                    "radio_text": str(message.get("text") or "")[:300],
                }
                from ultimate_coders.agent.radio import RadioMessage, subject_for

                try:
                    radio = RadioMessage.from_dict(message)
                except (TypeError, ValueError):
                    pass
                else:
                    data["radio_subject"] = subject_for(radio)
                    data["radio_payload"] = radio.to_dict()
                return "subtask_progress", data
            if obj.get("event") == "teammate_radio_update":
                return "subtask_progress", {
                    "phase": "teammate radio update",
                    "percent": 0,
                    "radio_update": str(obj.get("text") or "")[:500],
                }
            if evt_type == "tool_use":
                return (
                    "tool_call",
                    {
                        "tool_name": obj.get("name", "unknown"),
                        "tool_id": obj.get("id", ""),
                        "input_summary": json.dumps(obj.get("input", {}), ensure_ascii=False)[:300],
                    },
                )
            if evt_type == "tool_result":
                content = obj.get("content", "")
                if isinstance(content, list):
                    # content_block list — extract text summaries
                    texts = []
                    for block in content:
                        if isinstance(block, dict):
                            texts.append(block.get("text", "")[:100])
                    content = " ".join(texts)[:300]
                elif isinstance(content, str):
                    content = content[:300]
                else:
                    content = str(content)[:300]
                return (
                    "tool_result",
                    {
                        "tool_id": obj.get("tool_use_id", ""),
                        "is_error": obj.get("is_error", False),
                        "content_summary": content,
                    },
                )
            # Other stream-json event types (assistant, result, etc.) — skip
            return None
        except (json.JSONDecodeError, TypeError):
            pass  # Not valid JSON — fall through to regex

    # ── Regex fallback ────────────────────────────────────────

    # Tool call
    m = _TOOL_CALL_RE.match(line)
    if m:
        tool_name = m.group(1).strip()
        tool_args = m.group(2).strip() if m.group(2) else ""
        return (
            "tool_call",
            {
                "tool_name": tool_name,
                "args": tool_args[:200],
            },
        )

    # File modification
    m = _FILE_MODIFIED_RE.match(line)
    if m:
        file_path = m.group(1).strip()
        return ("file_modified", {"file_path": file_path})

    # Diff block start
    if _DIFF_RE.match(line):
        return ("diff_start", {})

    # Thinking
    m = _THINKING_RE.match(line)
    if m:
        return ("thinking", {"snippet": line[:200]})

    return None


def _build_friendly_error(e: Exception) -> tuple[str, str]:
    """Build a friendly error summary and error field from an exception.

    Detects LLMRetryExhaustedError to extract the classification (transient/
    permanent, retry count). Falls back to generic classification for other
    exceptions.

    Returns:
        (summary, error) tuple — summary is the user-facing friendly message,
        error is the root-cause string for the SubtaskResult.error field.
    """
    if isinstance(e, LLMRetryExhaustedError):
        cls = e.classification
        root = cls.message.strip()
        if cls.kind == "transient":
            summary = f"LLM 瞬时错误（已重试 {cls.retry_count} 次）: {root[:200]}"
        elif cls.kind == "permanent":
            summary = f"LLM 永久错误: {root[:200]}"
        else:
            summary = f"LLM 错误（已重试 {cls.retry_count} 次）: {root[:200]}"
        return summary, root[:2000]

    # Non-LLM exception — try classification anyway (string-based, no harm)
    cls = _classify_llm_error(e, 0)
    root = str(e).strip()
    if cls.kind == "transient":
        return f"瞬时错误: {root[:200]}", root[:2000]
    if cls.kind == "permanent":
        return f"永久错误: {root[:200]}", root[:2000]
    return f"Execution error: {root[:200]}", root[:2000]


def _step_usage(
    step_index: int,
    parallel_group: str,
    agent: str,
    output: AgentOutput,
) -> StepUsage:
    """Build one step's usage record from its identity and its output (T18 #668).

    The single construction point for ``payload.steps[]`` entries, so the three
    invariants that make that array trustworthy live in one place:

    * ``step_index`` is the **caller's** — the position in the subtask's
      execution sequence, never a re-count of the collected list. Re-counting
      would erase the gap that is how a skipped step (condition false) shows
      up; a skipped step produces no entry at all.
    * ``usage`` is ``None`` when the adapter reported nothing. It is never a
      zeroed block: ``subtask_usage_from_token_usage`` already returns ``None``
      for an absent block, and synthesising one here would put a real
      measurement where the adapter said nothing (D13 #657).
    * ``source`` prefers the adapter's own stamp (``usage.source``, set at its
      parse site) and falls back to the step's declared ``agent`` — so a step
      that reported no numbers still names who ran it, which is the only thing
      left to name it by once ``usage`` is ``None``.
    """
    usage = subtask_usage_from_token_usage(output.token_usage)
    source: str | None = None
    if usage is not None and usage.source:
        source = usage.source
    elif agent:
        source = agent
    return StepUsage(
        step_index=step_index,
        parallel_group=parallel_group,
        usage=usage,
        source=source,
    )


# Guard-name words for the CASE-Bench safeguard context (#94).  Symbols are
# split on camelCase/snake_case before matching, so ``validate_token`` and
# ``validateToken`` expose both words while ``tokenizer`` exposes neither.
_GUARD_WORD_KINDS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "auth",
        frozenset(
            {
                "acl",
                "auth",
                "authenticate",
                "authorise",
                "authorize",
                "credential",
                "credentials",
                "grant",
                "login",
                "permission",
                "rbac",
                "token",
            }
        ),
    ),
    (
        "input_sanitization",
        frozenset({"clean", "escape", "quote", "sanitise", "sanitize", "validate", "validator"}),
    ),
    ("bounds_check", frozenset({"bound", "bounds", "clamp", "len", "length", "truncate"})),
)

_SYMBOL_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _guard_kind_name(symbol: str) -> str | None:
    """Classify a symbol as a security guard by its name words, if it is one.

    Classification is advisory: a false positive only reorders context, never
    suppresses code, which is why the check is lexical rather than structural.
    """
    words = {match.group(0).lower() for match in _SYMBOL_WORD.finditer(symbol)}
    for kind, tokens in _GUARD_WORD_KINDS:
        if words & tokens:
            return kind
    return None


def _mentions_symbol(snippet: str, symbol: str) -> bool:
    """Whether ``snippet`` mentions ``symbol`` as a whole identifier."""
    if not snippet or not symbol:
        return False
    pattern = rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])"
    return re.search(pattern, snippet) is not None


def _with_prelude(prelude: str | None, block: str | None) -> str | None:
    """Prepend ``prelude`` to ``block``; never turn a missing block into one."""
    if prelude is None or block is None:
        return block
    return f"{prelude}\n\n{block}"


class Worker:
    """Executes subtasks via sandbox agent.

    Usage:
        worker = Worker(engine=engine, sandbox_config=config)
        result = await worker.execute_subtask(subtask)
    """

    # T12 #654 / D12 #649 — bound on the affinity recent-files summary this
    # worker advertises on every heartbeat. Twin of the gateway's
    # ``uc_grpc::placement::MAX_RECENT_FILES``; both sides bound defensively
    # because the wire is untrusted in each direction.
    MAX_RECENT_FILES: int = 64

    def __init__(
        self,
        worker_id: str = "",
        engine: Any = None,
        capabilities: list[str] | None = None,
        max_capacity: int = 3,
        conflict_detector: ConflictDetector | None = None,
        sandbox_config: SandboxConfig | None = None,
        event_emitter: Any | None = None,
        nats_publisher: Any | None = None,
        workspace_manager: WorkspaceManager | None = None,
        model_router: Any = None,
    ):
        self.worker_id = worker_id or os.environ.get("UC_WORKER_ID") or str(uuid.uuid4())
        self.engine = engine
        if sandbox_config is None:
            from ultimate_coders.agent.network_mode import resolve_network_default

            # T16 — opt-in default Restricted; explicit SandboxConfig wins.
            self._sandbox_config = SandboxConfig(network=resolve_network_default())
        else:
            self._sandbox_config = sandbox_config
        # Auto-register in-process MCP servers for sandbox agent tools.
        # uc-engine: search + memory (needs engine). uc-fs: file edit (workspace-scoped).
        # Guarded on engine != None so test stubs (SandboxConfig() + no engine) stay
        # MCP-free, preserving the legacy "no mcp_configs ⇒ no mcp capability" contract.
        if engine is not None and self._sandbox_config.mcp_configs is None:
            self._sandbox_config.mcp_configs = [
                {
                    "uc-engine": {
                        "command": "python",
                        "args": ["-m", "ultimate_coders.agent.engine_mcp"],
                    },
                },
                {
                    "uc-fs": {
                        "command": "python",
                        "args": ["-m", "ultimate_coders.agent.fs_mcp"],
                    },
                },
                {
                    "uc-lsp": {
                        "command": "python",
                        "args": ["-m", "ultimate_coders.agent.lsp_mcp"],
                    },
                },
            ]
        elif engine is not None and self._sandbox_config.mcp_configs is not None:
            # ponytail: ensure uc-fs + uc-lsp are registered even if caller
            # supplied custom mcp_configs
            names = {
                name
                for entry in self._sandbox_config.mcp_configs or []
                if isinstance(entry, dict)
                for name in entry
            }
            if "uc-fs" not in names:
                self._sandbox_config.mcp_configs.append(
                    {
                        "uc-fs": {
                            "command": "python",
                            "args": ["-m", "ultimate_coders.agent.fs_mcp"],
                        },
                    }
                )
            if "uc-lsp" not in names:
                self._sandbox_config.mcp_configs.append(
                    {
                        "uc-lsp": {
                            "command": "python",
                            "args": ["-m", "ultimate_coders.agent.lsp_mcp"],
                        },
                    }
                )
        self.capabilities = capabilities or self._derive_capabilities()
        self.max_capacity = max_capacity
        self.current_task: Subtask | None = None
        self._active_count = 0
        self.conflict_detector = conflict_detector or ConflictDetector()

        # Sandbox execution (always)
        self._sandbox_manager = SandboxManager(self._sandbox_config, engine)

        # Event publishing — NATS (preferred) or local event_emitter fallback
        self.nats_publisher = nats_publisher
        self.event_emitter = event_emitter

        # Workspace isolation for distributed execution
        self._workspace_manager = workspace_manager

        # Context injection — completed subtask summaries flow to dependents
        self._context_injector = ContextInjector()
        # Compact description (counts, drops, cost; never content) of the
        # last compiled context manifest, surfaced on subtask_started.
        self._last_context_manifest: dict[str, Any] | None = None
        # P5 read face: counts-only summary of graph knowledge injected into
        # this attempt's context (empty unless stage >= graph).
        self._last_knowledge_summary: dict[str, Any] = {}

        # Model routing (agent-os-architecture.md §5). The router answers
        # two questions per attempt: which model/budget this (stage, risk)
        # should use, and whether a failure is worth another LLM call. The
        # decision is recorded on subtask_started / retry events so the
        # routing choice is auditable even where the sandboxed agent owns
        # the actual call; with no UC_ROUTE_TABLE configured every decision
        # is the identity and the event fields are omitted entirely.
        # ``model_router`` is injectable so tests describe a table instead
        # of the process environment.
        self._model_router: Any = model_router if model_router is not None else ModelRouter()
        self._last_route: Any = None

        # Self-heartbeat monitoring — track last heartbeat timestamp
        # so stale_worker_cleanup can detect local worker stalls
        self._last_heartbeat_at: datetime = datetime.now(timezone.utc)

        # T12 #654 / D12 #649 — bounded, newest-first summary of the files
        # this worker has recently touched. Advertised on every heartbeat as
        # the affinity-placement input: the gateway scores a node's declared
        # file_constraints against it to pick WHERE a node goes first. Pure
        # advisory state — never used to gate execution.
        self._recent_files: list[str] = []

        # Search cache — LRU + TTL to reduce gRPC round-trips
        from ultimate_coders.agent.search_cache import get_default_cache

        self._search_cache = get_default_cache()

        # Strong refs for fire-and-forget broadcast tasks. asyncio only holds
        # tasks weakly, so an unreferenced create_task() can be GC'd before it
        # completes (CPython documented behavior). done callback self-removes.
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _derive_capabilities(self) -> list[str]:
        """Derive worker capabilities from SandboxConfig tool/mcp settings.

        ponytail: simple string matching — upgrade path is tool introspection.
        """
        # T16 (#661): "review" is deliberately NOT a default capability.
        #
        # D14 requires that the worker which produced a result must not also
        # review it. T19 (#670) has since added the dispatch-side exclusion
        # primitive, so independence is now enforced in two places; this one
        # stays because it is the cheaper of the two — a review node requires
        # the "review" capability, so a worker that never opted in cannot even
        # become a candidate, and the exclusion set only ever has to reason
        # about workers that did opt in.
        # Advertising it by default would let every producing worker claim its
        # own review, i.e. turn review into self-assessment with no code change
        # anywhere else.
        # Opt in with UC_CAP_REVIEW (same pattern as UC_CAP_BROWSER/DEBUG).
        caps = ["code", "search", "memory", "test", "decompose"]
        cfg = self._sandbox_config
        if cfg.mcp_configs:
            caps.append("mcp")
            # Derive per-server capabilities from mcp_configs
            for entry in cfg.mcp_configs or []:
                if isinstance(entry, dict):
                    for name in entry:
                        caps.append(f"mcp:{name}")
                elif isinstance(entry, str) and (os.sep in entry or "/" in entry):
                    # File path — extract server name from filename
                    name = os.path.basename(entry.replace("/", os.sep)).replace(".json", "")
                    caps.append(f"mcp:{name}")
        if cfg.tools:
            for t in cfg.tools:
                if t.startswith("mcp__"):
                    # mcp__<server>__* → mcp:<server>
                    parts = t.split("__")
                    if len(parts) >= 2:
                        caps.append(f"mcp:{parts[1]}")
                if t.startswith("mcp__codegraph") and "codegraph" not in caps:
                    caps.append("codegraph")
                    # codegraph MCP provides LSP semantics (goToDefinition/findReferences/hover/
                    # documentSymbol) — declare lsp so the scheduler routes symbol-ops subtasks.
                    # ponytail: codegraph lags writes ~1s; uc-lsp (multilspy) now provides
                    # real-time LSP for Python. Both coexist — codegraph for cross-repo/history.
                    caps.append("lsp")
        # Map specific mcp:<server> tags to semantic capability aliases.
        for entry in cfg.mcp_configs or []:
            server_names: list[str] = []
            if isinstance(entry, dict):
                server_names = list(entry.keys())
            elif isinstance(entry, str) and ("/" in entry or os.sep in entry):
                server_names = [os.path.basename(entry.replace("/", os.sep)).replace(".json", "")]
            for sn in server_names:
                tag = f"mcp:{sn}"
                alias = _MCP_CAP_ALIASES.get(tag)
                if alias and alias not in caps:
                    caps.append(alias)
        # Opt-in capability flags for tools whose server bodies aren't implemented here.
        # ponytail: declare-only extension point — set UC_CAP_BROWSER/UC_CAP_DEBUG to advertise
        # the capability when an external MCP server provides it.
        for flag, cap in (
            ("UC_CAP_BROWSER", "browser"),
            ("UC_CAP_DEBUG", "debug"),
            # T16 (#661): reviewer designation is opt-in — see the note on the
            # default capability list above.
            ("UC_CAP_REVIEW", "review"),
        ):
            if os.environ.get(flag):
                caps.append(cap)
        if cfg.agent_name:
            caps.append(f"agent:{cfg.agent_name}")
        if cfg.agents_json:
            # Parse agent names from agents_json
            try:
                agents = (
                    json.loads(cfg.agents_json)
                    if isinstance(cfg.agents_json, str)
                    else cfg.agents_json
                )
                for name in agents if isinstance(agents, dict) else []:
                    caps.append(f"agent:{name}")
            except (json.JSONDecodeError, TypeError):
                pass
        # ponytail: probe agent availability via the plugin registry — CLI
        # agents advertise only when their binary is on PATH, API-backed
        # harnesses (e.g. deepseek-harness) always advertise. New agents
        # registered as plugins show up here without touching this method.
        from ultimate_coders.agent import registry as agent_registry
        from ultimate_coders.agent.registry import ensure_builtin_plugins

        ensure_builtin_plugins()
        caps.extend(agent_registry.registry.capability_names(shutil.which))

        caps.append("inference_benchmark")
        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for c in caps:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        return unique

    async def refresh_inference_capabilities(self) -> bool:
        from ultimate_coders.inference.agent import InferenceInfraAgent

        capabilities = await InferenceInfraAgent.probe()
        remote = set(InferenceInfraAgent.capabilities) | {"inference_benchmark"}
        updated = [cap for cap in self.capabilities if cap not in remote] + capabilities
        changed = updated != self.capabilities
        self.capabilities = updated
        return changed

    # ── Agent Config Profiles & Templates ───────────────────────

    AGENT_PROFILES: dict[str, dict[str, Any]] = {
        "review": {
            "disallowed_tools": ["Edit", "Write", "NotebookEdit"],
            "append_system_prompt": (
                "Read-only review mode — analyze and report only, do not modify files."
            ),
        },
        "codegraph": {
            "tools": ["default", "mcp__codegraph__*"],
        },
        "code": {
            "tools": ["default"],
        },
        "test": {
            "tools": ["default"],
            "append_system_prompt": (
                "Focus on writing and running tests. Verify existing"
                " behavior, add coverage for edge cases."
            ),
        },
        "fix": {
            "tools": ["default"],
            "append_system_prompt": (
                "Fix the bug with the minimal diff. Do not refactor unrelated code."
            ),
        },
        "refactor": {
            "tools": ["default", "mcp__codegraph__*"],
            "append_system_prompt": (
                "Refactor preserving existing behavior. Use codegraph"
                " to understand callers before changing APIs."
            ),
        },
        "deploy": {
            "disallowed_tools": ["Edit", "Write", "NotebookEdit"],
            "append_system_prompt": (
                "Deploy/check mode — run deployment commands and"
                " verify status only, do not modify source files."
            ),
        },
        "docs": {
            "tools": ["default"],
            "append_system_prompt": (
                "Focus on writing documentation. Update README, docstrings, and inline comments."
            ),
        },
        # Explicit file-edit profile: opt into the in-process uc-fs MCP for precise
        # str_replace / write_file ops. Distinct from the default code profile which
        # relies on the spawned agent's built-in Edit/Write tools.
        "file-edit": {
            "tools": ["default", "mcp__uc-fs__*"],
            "append_system_prompt": (
                "Precise file editing mode — use uc-fs tools"
                " (read_file/write_file/edit_file) for surgical edits."
            ),
        },
    }

    SUBTASK_TEMPLATES: dict[str, dict[str, Any]] = {
        "review": {
            "disallowed_tools": ["Edit", "Write", "NotebookEdit"],
            "append_system_prompt": (
                "Read-only review mode — analyze and report only, do not modify files."
            ),
        },
        "search": {
            "tools": ["default", "mcp__codegraph__*"],
        },
        "test": {
            "append_system_prompt": ("Write and run tests for the described behavior."),
        },
        "fix": {
            "append_system_prompt": ("Fix the described bug with minimal changes."),
        },
        "refactor": {
            "tools": ["default", "mcp__codegraph__*"],
            "append_system_prompt": ("Refactor the described code preserving behavior."),
        },
        "deploy": {
            "disallowed_tools": ["Edit", "Write", "NotebookEdit"],
            "append_system_prompt": "Deploy/check mode only.",
        },
        "docs": {
            "append_system_prompt": "Write documentation for the described topic.",
        },
    }

    def _adapter_candidates(self) -> list[str]:
        """Discoverable adapter names for complementary retry routing."""

        from ultimate_coders.agent.registry import registry

        names: set[str] = set()
        for name in registry.available():
            spec = registry.get_spec(name)
            if spec is not None and spec.discoverable:
                names.add(spec.name)
        return sorted(names)

    def _route_retry_adapter(
        self,
        subtask: Subtask,
        *,
        last_failure: str,
        failure_kind: str,
    ) -> Any | None:
        """Select a complementary adapter for the next attempt (opt-in).

        The candidate list comes from the plugin registry and the behavior
        profiles come from ``UC_ADAPTER_PROFILES_JSON`` (the durable table is
        the PostgreSQL mirror documented by behavior_router).  Nothing is
        changed when the flag is off, when there is only one adapter, or when
        the router cannot find an alternative.
        """

        from ultimate_coders.architecture.behavior_router import (
            BehaviorProfileStore,
            ComplementaryAdapterRouter,
            behavior_routing_enabled,
        )

        if not behavior_routing_enabled():
            return None
        candidates = self._adapter_candidates()
        if len(candidates) < 2:
            return None
        store = BehaviorProfileStore()
        raw_profiles = os.environ.get("UC_ADAPTER_PROFILES_JSON", "").strip()
        if raw_profiles:
            try:
                rows = json.loads(raw_profiles)
            except ValueError:
                rows = []
            if isinstance(rows, list):
                store.load_rows(row for row in rows if isinstance(row, dict))
            elif isinstance(rows, dict):
                store.load_rows((rows,))
        failed = str(
            getattr(subtask, "_last_agent", "")
            or (subtask.agent_config or {}).get("agent", "")
            or ""
        )
        choice = ComplementaryAdapterRouter(store).choose(
            subtask.description,
            failed_adapter=failed,
            candidates=candidates,
            failure_kind=failure_kind,
            failure_text=last_failure,
        )
        if choice is None:
            return None
        updated = dict(subtask.agent_config or {})
        updated["agent"] = choice.adapter
        subtask.agent_config = updated
        logger.info(
            "Subtask %s retry adapter %s -> %s (score %.3f: %s)",
            subtask.id[:8],
            failed or "?",
            choice.adapter,
            choice.score,
            choice.reason,
        )
        return choice

    def _drift_hints(self, subtask: Subtask) -> dict[str, str]:
        """Task-scoped boundary/coverage hints for the local harness monitor.

        ``file_constraints`` is the worker's declared edit scope; the harness
        normally has no planner contract, so these env hints make the drift
        monitor observe the same boundary instead of treating every path as
        in-scope.  They matter only for ``local-harness``/``local-llm``.
        """

        files = [str(path) for path in (subtask.file_constraints or []) if str(path).strip()]
        if not files:
            return {}
        joined = ",".join(files)
        return {
            "_uc_drift_boundary": joined,
            "_uc_drift_required_files": joined,
        }

    def _radio_hints(self, subtask: Subtask) -> dict[str, str]:
        """Graph/node hints for the opt-in local AgentRadio tools."""

        from ultimate_coders.agent.radio import radio_enabled

        if not radio_enabled():
            return {}
        graph_id = str(getattr(subtask, "parent_id", "") or subtask.id or "").strip()
        node_id = str(subtask.id or "").strip()
        if not graph_id or not node_id:
            return {}
        hints = {
            "_uc_radio_graph_id": graph_id,
            "_uc_radio_node_id": node_id,
        }
        from ultimate_coders.agent.radio import RADIO_INBOX_DIR_ENV

        inbox_dir = str(os.environ.get(RADIO_INBOX_DIR_ENV, "")).strip()
        if inbox_dir:
            hints["_uc_radio_inbox_dir"] = inbox_dir
        return hints

    def _trajectory_hints(self) -> dict[str, str]:
        """Tell the local harness to request provider token ids for TITO export."""

        if not trajectory_export_enabled():
            return {}
        directory = str(os.environ.get("UC_TRAJECTORY_EXPORT_DIR", "")).strip()
        if not directory:
            return {}
        return {
            "_uc_trajectory_export": "1",
            "_uc_trajectory_export_dir": directory,
        }

    def _credential_preflight(
        self, subtask: Subtask
    ) -> tuple[dict[str, str], dict[str, Any] | None, str | None]:
        """Consume a pre-issued sandbox credential lease, never mint one.

        The broker owns issuance and verification. This worker only forwards a
        short-lived lease and broker URL to a local-harness child when the
        operator explicitly enabled the contract; missing inputs fail closed.
        """

        if not credential_broker_enabled():
            return {}, None, None

        lease = os.environ.get("UC_CREDENTIAL_LEASE", "").strip()
        broker = os.environ.get("UC_CREDENTIAL_BROKER", "").strip()
        broker_valid = bool(broker) and broker.lower() not in {"1", "true", "yes", "on"}
        capabilities = [
            str(cap) for cap in (subtask.required_capabilities or []) if str(cap).strip()
        ]
        event: dict[str, Any] = {
            "phase": "credential lease",
            "percent": 0,
            "credential_status": "leased" if (lease and broker_valid) else "invalid",
            "credential_lease_present": bool(lease),
            "credential_broker": broker[:200],
            "credential_capabilities": capabilities[:8],
        }
        if not lease:
            return {}, event, "Credential broker enabled but UC_CREDENTIAL_LEASE is not set"
        if not broker_valid:
            return (
                {},
                event,
                "Credential broker enabled but UC_CREDENTIAL_BROKER is not a broker URL",
            )
        env = {
            "_uc_credential_lease": lease,
            "_uc_credential_broker": broker,
        }
        return env, event, None

    def _resolve_agent_config(self, subtask: Subtask) -> dict[str, Any]:
        """Derive agent_config for a subtask and apply its agent-kind profile.

        Priority:
        1. subtask.agent_config — explicit override, copied so runtime hints never mutate subtask
        2. required_capabilities — match against AGENT_PROFILES
        3. subtask description heuristics — match against SUBTASK_TEMPLATES

        ponytail: simple dict merge — upgrade path is a proper profile resolution system.
        """
        config: dict[str, Any] = {}
        # 1. Explicit override (always copy so runtime-only hints like
        # _uc_credential_lease never leak back into subtask.agent_config).
        if subtask.agent_config:
            config = dict(subtask.agent_config)
        else:
            # 2. Capability matching (takes precedence)
            for cap in subtask.required_capabilities:
                if cap in self.AGENT_PROFILES:
                    config.update(self.AGENT_PROFILES[cap])

            # 3. Type template (applied after, but doesn't override capability matches)
            template = self._match_subtask_template(subtask)
            if template:
                for k, v in template.items():
                    if k not in config:
                        config[k] = v

        return self._config_with_agent_profile(subtask, config)

    @staticmethod
    def _effective_agent_kind(
        subtask: Subtask,
        config: dict[str, Any] | None = None,
    ) -> str:
        """Resolve kind from step/config first, then the subtask field default."""

        raw: Any = None
        if isinstance(config, dict):
            raw = config.get("agent_kind")
        if not (isinstance(raw, str) and raw.strip()):
            if isinstance(subtask.agent_config, dict):
                raw = subtask.agent_config.get("agent_kind")
        if not (isinstance(raw, str) and raw.strip()):
            raw = getattr(subtask, "agent_kind", "") or ""
        return str(raw or AgentKind.CODING.value)

    def _config_with_agent_profile(
        self,
        subtask: Subtask,
        config: dict[str, Any] | None,
    ) -> dict[str, Any]:
        raw_kind = self._effective_agent_kind(subtask, config)
        try:
            return apply_agent_profile(config, raw_kind)
        except ValueError:
            logger.warning(
                "Unknown agent_kind %r for subtask %s; using coding profile",
                raw_kind,
                getattr(subtask, "id", "?"),
            )
            return apply_agent_profile(config, AgentKind.CODING.value)

    def _task_prompt_template(self, subtask: Subtask) -> str:
        """Choose coding or neutral framing from the effective agent profile."""

        try:
            profile = get_agent_profile(self._effective_agent_kind(subtask))
        except ValueError:
            profile = get_agent_profile(AgentKind.CODING.value)
        return (
            GENERAL_TASK_TEMPLATE
            if profile.uses_general_task_template
            else _SUBTASK_USER_TEMPLATE
        )

    @staticmethod
    def _match_subtask_template(subtask: Subtask) -> dict[str, Any] | None:
        """Match a subtask to a template by description heuristics.

        ponytail: keyword matching — upgrade path is LLM classification.
        Deployments can disable the heuristic entirely with
        ``UC_DISABLE_DESCRIPTION_PROFILES=1``; this matters for multi-step
        plans where a keyword in the subtask description would otherwise
        force the read-only review profile onto write-capable steps.
        """
        if not _description_profiles_enabled():
            return None
        desc_lower = subtask.description.lower()
        if any(kw in desc_lower for kw in ("review", "audit", "analyze", "inspect")):
            return Worker.SUBTASK_TEMPLATES.get("review")
        if any(kw in desc_lower for kw in ("search", "find", "locate", "grep")):
            return Worker.SUBTASK_TEMPLATES.get("search")
        if any(kw in desc_lower for kw in ("test", "spec", "coverage", "unit test")):
            return Worker.SUBTASK_TEMPLATES.get("test")
        if any(kw in desc_lower for kw in ("fix", "bug", "patch", "repair", "resolve error")):
            return Worker.SUBTASK_TEMPLATES.get("fix")
        if any(kw in desc_lower for kw in ("refactor", "restructure", "reorganize", "clean up")):
            return Worker.SUBTASK_TEMPLATES.get("refactor")
        if any(kw in desc_lower for kw in ("deploy", "release", "publish", "ship")):
            return Worker.SUBTASK_TEMPLATES.get("deploy")
        if any(kw in desc_lower for kw in ("document", "docs", "readme", "docstring", "comment")):
            return Worker.SUBTASK_TEMPLATES.get("docs")
        return None

    def _dynamic_capacity(self, subtask: Subtask | None = None) -> int:
        """Return effective concurrency limit for this worker.

        Read-only subtasks (no file_constraints) can run more concurrently
        since they can't conflict. Write-heavy subtasks are limited.

        ponytail: simple heuristic — upgrade path is per-account locks.
        """
        base = self.max_capacity
        if subtask is None:
            return base
        # No file constraints → likely read-only → allow double concurrency
        if not subtask.file_constraints:
            return min(base * 2, 6)
        # Multiple file constraints → high conflict risk → limit to 1
        if len(subtask.file_constraints) >= 3:
            return max(1, base // 2)
        return base

    def get_info(self) -> WorkerInfo:
        return WorkerInfo(
            id=self.worker_id,
            capabilities=self.capabilities,
            current_load=self._active_count,
            max_capacity=self.max_capacity,
        )

    def record_recent_files(self, paths: Any) -> None:
        """Record the files a finished subtask touched (T12 #654).

        Newest-first, de-duplicated, capped at :attr:`MAX_RECENT_FILES`.
        Re-touching an older path moves it back to the front, so the list is
        a recency ordering rather than an insertion log — exactly what the
        affinity score wants. Within a single call the first entry is treated
        as the most recent, which is why callers pass their primary signal
        first (a node's declared ``file_constraints`` ahead of its diff).

        Blank/whitespace-only entries are dropped. Never raises: this is
        advisory metadata, and a malformed path must not fail an execution
        that otherwise succeeded.
        """
        try:
            incoming = [str(p).strip() for p in (paths or []) if p is not None and str(p).strip()]
        except Exception:
            logger.debug("recent-files recording skipped", exc_info=True)
            return
        if not incoming:
            return
        # Move-to-front de-duplication, preserving first occurrence order.
        fresh: list[str] = []
        seen: set[str] = set()
        for path in incoming:
            if path in seen:
                continue
            seen.add(path)
            fresh.append(path)
        kept = [p for p in self._recent_files if p not in seen]
        self._recent_files = (fresh + kept)[: self.MAX_RECENT_FILES]

    def recent_files(self) -> list[str]:
        """Snapshot of the recent-files summary (newest first, bounded)."""
        return list(self._recent_files)

    async def _publish_event(
        self,
        event_type: str,
        task_id: str = "",
        subtask_id: str = "",
        data: dict[str, Any] | None = None,
    ) -> None:
        """Publish event via NATS (preferred) or local event_emitter fallback."""
        if self.nats_publisher is not None:
            await self.nats_publisher.publish_event(
                event_type,
                task_id=task_id,
                subtask_id=subtask_id,
                data=data,
            )
        elif self.event_emitter is not None:
            await self.event_emitter.emit(
                event_type,
                task_id=task_id,
                subtask_id=subtask_id,
                data=data,
            )

    async def _publish_radio(self, subject: str, payload: dict[str, Any]) -> None:
        """Best-effort AgentRadio transport publication, separate from task events.

        Local harnesses emit ``radio_post`` events on stdout; when the worker
        has a NATS publisher that implements ``publish_radio``, the same
        message is mirrored onto its graph-scoped NATS subject. A transport
        failure must never fail the subtask.
        """
        publish_radio = getattr(self.nats_publisher, "publish_radio", None)
        if publish_radio is None:
            return
        try:
            await publish_radio(subject, payload)
        except Exception:
            logger.warning(
                "AgentRadio publish failed for subject=%s", subject, exc_info=True
            )

    MAX_RETRIES: int = 3
    RETRY_DELAYS: list[float] = [2.0, 4.0]  # delays before retry 1, 2

    def kill_node(self, task_id: str, subtask_id: str) -> bool:
        """T7 #643 cooperative cancel: kill the agent process group for one
        node (the sandbox registers spawned subprocesses under
        (task_id, node_id) via the execute cancel_key).

        Returns True when a live process was found and killed. Any late
        result from the killed execution stays fenced on the graph plane.
        """
        kill = getattr(self._sandbox_manager, "kill_group", None)
        if kill is None:
            return False
        try:
            return kill((task_id, subtask_id))
        except Exception:
            logger.warning(
                "kill_node failed for task=%s node=%s",
                task_id[:8],
                subtask_id[:8],
                exc_info=True,
            )
            return False

    async def execute_subtask(
        self,
        subtask: Subtask,
        gateway_context_block: dict | None = None,
    ) -> SubtaskResult:
        """Execute a subtask via sandbox agent.

        Includes workspace isolation, context injection, checkpoint support,
        and automatic retry with backoff on failure:
        - Acquires a workspace (git worktree) for file-modifying subtasks
        - Injects completed dependency context into the subtask prompt
        - Saves intermediate results as checkpoints for resume
        - Broadcasts file change events for distributed state sync
        - Retries up to MAX_RETRIES times with backoff on failure

        T10 #652 / D10 #647: ``gateway_context_block`` is the gateway-composed
        dependency context from the dispatch envelope (dict with ``entries`` +
        ``truncated``). When present it is preferred over the local
        ``_context_injector`` — the graph plane's committed outputs are the
        single source of truth, and worker-only mode (no Orchestrator state)
        gains dependency context. When absent (in-flight envelopes, legacy
        gateway) the local injector fallback keeps behavior identical to
        before.
        """
        active_tasks = getattr(self, "_active_tasks", None)
        if active_tasks is None:
            active_tasks = {}
            self._active_tasks = active_tasks
        active_tasks[subtask.id] = subtask
        self.current_task = subtask
        self._active_count += 1
        subtask.status = SubtaskStatus.IN_PROGRESS
        workspace_handle = None
        needs_worktree = False
        focus_started = False

        try:
            # Check for an existing result for THIS ATTEMPT — skip if already
            # completed. T4 #640: the key is attempt-scoped; a subtask-scoped
            # key was a real bug, because T3's fence -> READY -> re-dispatch
            # mints a new attempt whose execution would hit the previous
            # attempt's successful checkpoint and return a stale result
            # without running anything at all.
            checkpoint = await self._load_checkpoint(subtask)
            checkpoint_review = (
                parse_review(json.dumps(checkpoint.get("review"))) if checkpoint else None
            )
            if (
                checkpoint
                and "review" in subtask.required_capabilities
                and (
                    checkpoint_review is None
                    or not checkpoint_review.approved
                    or checkpoint.get("modified_files")
                )
            ):
                # Old checkpoints without a verdict are not evidence of an
                # approved review. Re-execute instead of replaying false success.
                checkpoint = None
            if (
                checkpoint is not None
                and checkpoint.get("delivery") != "pending"
                and (checkpoint.get("success") or checkpoint.get("retryable") is False)
            ):
                logger.info(
                    "Subtask %s attempt %s already has a result, replaying it "
                    "instead of re-executing (duplicate delivery)",
                    subtask.id[:8],
                    subtask.dispatch_retry_count,
                )
                # Restore full SubtaskResult from checkpoint
                from ultimate_coders.agent.types import (
                    ChangeType,
                    FileChange,
                    StepUsage,
                    SubtaskUsage,
                )

                mod_files = [
                    FileChange(
                        file_path=f.get("file_path", ""),
                        change_type=ChangeType(f.get("change_type", "modified")),
                        diff=f.get("diff", "") or "",
                    )
                    for f in (checkpoint.get("modified_files") or [])
                    if isinstance(f, dict)
                ]
                raw_usage = checkpoint.get("usage")
                restored_usage = (
                    SubtaskUsage.from_dict(raw_usage) if isinstance(raw_usage, dict) else None
                )
                restored_step_usages = [
                    su
                    for su in (
                        StepUsage.from_dict(item)
                        for item in (checkpoint.get("step_usages") or [])
                    )
                    if su is not None
                ]
                restored_test_exec = (
                    checkpoint.get("test_execution")
                    if isinstance(checkpoint.get("test_execution"), dict)
                    else None
                )
                return SubtaskResult(
                    subtask_id=subtask.id,
                    worker_id=checkpoint.get("worker_id", self.worker_id),
                    summary=checkpoint.get("summary", "Resumed from checkpoint"),
                    success=checkpoint.get("success", True),
                    retryable=checkpoint.get("retryable", True),
                    cleanup_pending=checkpoint.get("cleanup_pending", False),
                    domain_result=checkpoint.get("domain_result"),
                    modified_files=mod_files,
                    recent_tool_calls=checkpoint.get("tool_calls", []),
                    stderr_tail=checkpoint.get("stderr_tail", ""),
                    error=checkpoint.get("error") or "",
                    usage=restored_usage,
                    step_usages=restored_step_usages,
                    review=checkpoint_review,
                    test_execution=restored_test_exec,
                )

            # Inject context from completed dependencies. The gateway-composed
            # block (committed graph outputs) is authoritative when the
            # dispatch carried one; otherwise the local injector supplies the
            # dependency results (in-flight envelopes / legacy gateway).
            # Route the first attempt before compiling context: the routing
            # decision carries the risk level that sizes the context budget
            # allocation (high risk reserves a share for verified evidence).
            # Retries re-route inside the loop (recovery stage).
            attempt_route = self._model_router.route_subtask(
                subtask.description,
                attempt=0,
                file_constraints=subtask.file_constraints,
                capabilities=subtask.required_capabilities,
            )
            self._last_route = attempt_route
            # Register this subtask's focus card before its prompt is built, so
            # a sibling subtask of the same graph can see the work in flight.
            self._focus_begin(subtask)
            focus_started = True
            attempt_context_manifest: dict[str, Any] | None = None
            self._last_context_manifest = None
            search_block = await self._build_search_context(subtask)
            # Opt-in Hy-Memory auto-context (T12 / UC_HY_MEMORY_AUTO_CONTEXT).
            # Soft-skip when flag off, package missing, or recall empty. The
            # channels are compiled as individual items so one long chain
            # cannot crowd out the short facts; a retry round or a high-risk
            # route promotes the failure chain and troubleshooting experience
            # to P2 evidence where the risk reservation protects them.
            retry_round = max(
                int(getattr(subtask, "retry_count", 0) or 0),
                int(getattr(subtask, "dispatch_retry_count", 0) or 0),
            )
            promote_negative = retry_round >= 1 or attempt_route.risk == "high"
            hy_channels = build_hy_memory_channels(subtask.description or "")
            if gateway_context_block is not None:
                source_items = from_gateway_context_block(gateway_context_block)
                legacy_style = "gateway"
                gateway_truncated = bool(
                    gateway_context_block.get("truncated")
                    if isinstance(gateway_context_block, dict)
                    else False
                )
            else:
                source_items = self._context_injector.dependency_items(subtask.depends_on)
                legacy_style = "worker"
                gateway_truncated = False
            # One budget across every source: dependency/gateway results (P3),
            # search hits (P2), and optional Hy-Memory (P4) compete for the
            # same tokens instead of truncating independently. The rendered
            # text preserves each path's legacy wording; the routed risk
            # decides how the budget is allocated between tiers.
            #
            # Kept as the attempt's *base* items: a retry appends recovery
            # evidence to this list and recompiles, so recovery facts obey the
            # same budget and dedupe instead of being pasted onto a finished
            # prompt.
            non_hy_base_items = list(source_items) + from_search_block(search_block)
            # P5 read face: gate-approved claims shared inside this task graph.
            # Empty unless stage >= graph; best-effort, counts-only summary.
            knowledge_items, knowledge_summary = await self._knowledge_context_items(subtask)
            if knowledge_items:
                non_hy_base_items = non_hy_base_items + knowledge_items
            # V29 #135: other subtasks of this graph still have work in flight.
            # Advisory evidence only - relevance-filtered so the block cannot
            # crowd out this subtask's own targets.
            focus_items, focus_summary = self._focus_context_items(subtask)
            if focus_items:
                non_hy_base_items = non_hy_base_items + focus_items
            self._last_focus_summary = focus_summary
            context_source_items = non_hy_base_items + from_hy_memory_channels(
                hy_channels, promote_negative=promote_negative
            )
            self._last_knowledge_summary = knowledge_summary
            manifest = compile_context(
                context_source_items,
                budget_tokens=self._context_budget_tokens(),
                risk=attempt_route.risk,
            )
            context_block = manifest.render_legacy(
                legacy_style=legacy_style, gateway_truncated=gateway_truncated
            )
            attempt_context_manifest = manifest.summary()
            assembled_context = self._assembled_context_block(manifest)
            if assembled_context is not None:
                context_block, assembly_summary = assembled_context
                attempt_context_manifest["assembly"] = assembly_summary
            self._last_context_manifest = attempt_context_manifest
            # Audit trail: the same summary that rides the started event also
            # lands in the runtime state, so the "why was the prompt smaller"
            # question outlives the event stream. The gateway path records one
            # now too -- a compiled prompt with no manifest is an audit hole.
            await self._record_context_manifest(subtask, attempt_context_manifest)

            # Check optional narrowing Mandate envelope BEFORE workspace acquire
            # so an unauthorized/expired attempt never allocates a worktree.
            mandate_event, mandate_error = self._apply_mandate(subtask)
            if mandate_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **mandate_event)
            if mandate_error:
                rejected = SubtaskResult(
                    subtask_id=subtask.id,
                    worker_id=self.worker_id,
                    summary="Mandate envelope rejected",
                    success=False,
                    retryable=False,
                    error=mandate_error,
                )
                await self._record_decision_terminal(subtask, rejected)
                return rejected

            # Acquire workspace if this subtask modifies files
            from ultimate_coders.inference.agent import InferenceInfraAgent

            routed = InferenceInfraAgent.route(
                subtask.description, self._resolve_agent_config(subtask)
            )
            if routed:
                subtask.agent_config = routed
            needs_worktree = InferenceInfraAgent.requires_workspace(
                subtask.agent_config,
                subtask.steps,
            )
            if needs_worktree and self._workspace_manager is None:
                from ultimate_coders.agent.workspace import WorkspaceManager

                self._workspace_manager = WorkspaceManager(self._sandbox_config.project_path)
            # Decision Record start after route + context (+ any routed
            # agent_config governance), before workspace acquire: an
            # allocation failure still finishes the attempt and must leave
            # an attempt-scoped audit join (D5 / spec-p0).
            await self._record_decision_start(
                subtask, route_decision=attempt_route, context_manifest=attempt_context_manifest
            )
            workspace_handle = None
            if self._workspace_manager and (subtask.file_constraints or needs_worktree):
                if needs_worktree:
                    self._workspace_manager.bind_runtime_state(await self._domain_state())
                workspace_handle = await self._workspace_manager.acquire(
                    subtask.id,
                    **({"require_worktree": True} if needs_worktree else {}),
                )
                if workspace_handle is None:
                    reason = (
                        "Exclusive inference worktree allocation failed"
                        if needs_worktree
                        else "Workspace allocation failed (busy or unavailable)"
                    )
                    failed = SubtaskResult(
                        subtask_id=subtask.id,
                        worker_id=self.worker_id,
                        success=False,
                        retryable=not needs_worktree,
                        summary=reason,
                        error=reason,
                    )
                    await self._record_decision_terminal(subtask, failed)
                    return failed
                if workspace_handle:
                    logger.info(
                        "Subtask %s allocated workspace %s",
                        subtask.id[:8],
                        workspace_handle.workspace_id,
                    )

            # The first attempt's route was computed before context
            # compilation (its risk sizes the budget allocation); the
            # started event below carries it.
            started_data: dict[str, Any] = {
                "description": subtask.description,
                "worker_id": self.worker_id,
            }
            if attempt_context_manifest is not None:
                # Provenance evidence: budget, per-tier counts and drop
                # reasons for the prompt this attempt will run with. No
                # content — the manifest summary is log-safe.
                started_data["context"] = attempt_context_manifest
            if attempt_route is not None and not attempt_route.is_identity:
                # Which (stage, risk) this attempt was routed at, with the
                # model and budget the router chose. Omitted entirely when
                # no table is configured, so the default event is unchanged.
                started_data["route"] = attempt_route.to_dict()
            if knowledge_summary:
                # Counts-only: how much graph knowledge the read face injected
                # (and whether the retrieval budget truncated it).
                started_data["knowledge"] = knowledge_summary
            await self._publish_event(
                "subtask_started",
                task_id=subtask.parent_id,
                subtask_id=subtask.id,
                data=started_data,
            )

            # ── Progress helper ─────────────────────────────────────────
            async def _progress(phase: str, percent: int, **extra: Any) -> None:
                await self._publish_event(
                    "subtask_progress",
                    task_id=subtask.parent_id,
                    subtask_id=subtask.id,
                    data={"phase": phase, "percent": percent, "worker_id": self.worker_id, **extra},
                )

            await _progress("preparing", 10)

            # ── Retry loop with backoff ────────────────────────────────
            result: SubtaskResult | None = None
            #: The previous attempt's error text, consumed by the router:
            #: a schema failure re-routes at the recovery stage with a
            #: reduced budget instead of repeating the failed request.
            last_failure = ""
            #: Log-safe summary of the recovery view compiled into the current
            #: attempt ({} when the rollout stage is disabled or no prior round
            #: could be read). Rides the retry event, never the prompt.
            recovery_summary: dict[str, Any] = {}
            progress_tracker = ProgressTracker(stall_limit=self._progress_stall_limit())
            for attempt in range(self.MAX_RETRIES):
                if attempt > 0:
                    # Re-check mandate on retries (attempt ceiling / expiry may now trip)
                    retry_mandate_event, retry_mandate_error = self._apply_mandate(subtask)
                    if retry_mandate_event is not None:
                        await self._emit_step_event(
                            subtask, "subtask_progress", **retry_mandate_event
                        )
                    if retry_mandate_error:
                        rejected = SubtaskResult(
                            subtask_id=subtask.id,
                            worker_id=self.worker_id,
                            summary="Mandate envelope rejected",
                            success=False,
                            retryable=False,
                            error=retry_mandate_error,
                            retry_count=subtask.retry_count,
                        )
                        await self._record_decision_terminal(subtask, rejected)
                        return rejected

                    # Re-route: every attempt after the first is recovery,
                    # and a schema failure shrinks the budget for the
                    # re-issue (lightweight repair, not an identical retry).
                    attempt_route = self._model_router.route_subtask(
                        subtask.description,
                        attempt=attempt,
                        last_failure=last_failure,
                        file_constraints=subtask.file_constraints,
                        capabilities=subtask.required_capabilities,
                    )
                    self._last_route = attempt_route
                    # Promote negative Hy-Memory channels (failure chains + troubleshooting)
                    # on retries even when attempt 0 was low-risk.
                    retry_base_items = non_hy_base_items + from_hy_memory_channels(
                        hy_channels, promote_negative=True
                    )
                    # Recovery view: a retry is not a blind replay of the first
                    # attempt. When the rollout stage allows it, compile the
                    # committed patch/failure facts of the prior attempt(s) into
                    # this attempt's context (same budget, same manifest), so
                    # the next agent sees what was already tried and why it
                    # failed instead of only a free-text error line.
                    context_block, recovery_summary = await self._recovery_context_block(
                        subtask,
                        attempt,
                        retry_base_items,
                        context_block,
                        legacy_style=legacy_style,
                        gateway_truncated=gateway_truncated,
                        risk=attempt_route.risk,
                    )
                    diagnosis_block = self._runtime_diagnosis_block(subtask)
                    if diagnosis_block:
                        context_block = f"{context_block}\n\n{diagnosis_block}"
                # Re-acquire workspace each attempt: prior attempt released it
                # (or never had one). Without this, retry runs against a freed
                # worktree and double-releases. ponytail: per-attempt acquire
                if (
                    self._workspace_manager
                    and (subtask.file_constraints or needs_worktree)
                    and workspace_handle is None
                ):
                    workspace_handle = await self._workspace_manager.acquire(
                        subtask.id,
                        **({"require_worktree": True} if needs_worktree else {}),
                    )
                    if workspace_handle is None:
                        reason = (
                            "Exclusive inference worktree allocation failed"
                            if needs_worktree
                            else "Workspace allocation failed (busy or unavailable)"
                        )
                        failed = SubtaskResult(
                            subtask_id=subtask.id,
                            worker_id=self.worker_id,
                            success=False,
                            retryable=not needs_worktree,
                            summary=reason,
                            error=reason,
                        )
                        await self._record_decision_terminal(subtask, failed)
                        return failed
                    if workspace_handle:
                        logger.info(
                            "Subtask %s re-acquired workspace %s (attempt %d)",
                            subtask.id[:8],
                            workspace_handle.workspace_id,
                            attempt + 1,
                        )
                try:
                    timeout_secs = subtask.timeout_seconds or _default_subtask_timeout_seconds()
                    try:
                        await _progress("executing", 50)
                        if checkpoint and checkpoint.get("delivery") == "pending":
                            from ultimate_coders.agent.types import ChangeType, FileChange

                            result = SubtaskResult(
                                subtask_id=subtask.id,
                                success=True,
                                summary=checkpoint["summary"],
                                domain_result=checkpoint.get("domain_result"),
                                modified_files=[
                                    FileChange(
                                        file_path=item["file_path"],
                                        change_type=ChangeType(item["change_type"]),
                                    )
                                    for item in checkpoint["modified_files"]
                                ],
                            )
                        else:
                            mandate_token = _MANDATE_CHECKED_SUBTASK.set(id(subtask))
                            try:
                                result = await asyncio.wait_for(
                                    self._execute_in_sandbox(
                                        subtask,
                                        context_block,
                                        workspace_handle,
                                    ),
                                    timeout=timeout_secs,
                                )
                            finally:
                                _MANDATE_CHECKED_SUBTASK.reset(mandate_token)
                        await _progress("validating", 80)
                    except asyncio.TimeoutError:
                        result = SubtaskResult(
                            subtask_id=subtask.id,
                            worker_id=self.worker_id,
                            summary=f"Subtask timed out after {timeout_secs}s",
                            success=False,
                            retryable=not needs_worktree,
                            cleanup_pending=needs_worktree,
                            error=f"Subtask timed out after {timeout_secs}s",
                        )

                    # Attempt diff-chain: snapshot what this attempt actually
                    # changed while the worktree still holds it. Captured
                    # before release/merge -- once the workspace is merged the
                    # candidate diff is no longer inspectable, and a failed
                    # attempt's patch is exactly what the next retry needs.
                    await self._record_attempt_round(
                        subtask, attempt, result, workspace_handle
                    )
                    # Conclusions ride the evidence ledger, not the patch round:
                    # the round never claims a verdict the sandbox did not prove.
                    await self._record_attempt_evidence(subtask, attempt, result)

                    if needs_worktree and result.success:
                        await self._save_checkpoint(subtask, result, delivery="pending")

                    # Release workspace (merge if successful)
                    if result.success and result.modified_files:
                        await self._broadcast_file_changes(subtask, result, workspace_handle)
                    if workspace_handle and result.cleanup_pending:
                        await self._workspace_manager.quarantine(workspace_handle)
                    if workspace_handle and not result.cleanup_pending:
                        merge_result = await self._workspace_manager.release(
                            workspace_handle,
                            merge=result.success,
                        )
                        if merge_result.get("status") == "conflict":
                            logger.warning(
                                "Workspace merge conflict for subtask %s, branch preserved: %s",
                                subtask.id[:8],
                                merge_result.get("branch_preserved", ""),
                            )
                        delivery_failed, delivery_retryable = _delivery_verdict(merge_result)
                        if result.success and delivery_failed:
                            result.success, result.retryable = False, delivery_retryable
                            result.summary = (
                                "Code delivery unconfirmed; workspace preserved"
                                if delivery_retryable
                                else "Accepted code delivery failed; workspace preserved"
                            )
                            result.error = result.summary
                        if result.domain_result:
                            result.domain_result["delivery"] = merge_result
                            await self._record_inference_delivery(
                                result.domain_result, merge_result
                            )
                        # Integration receipt: what the target accepted and what
                        # the remote said about the branch push. Promotion later
                        # requires this evidence; the worker's success flag is
                        # not it (principle B).
                        delivery_evidence = await self._record_delivery_evidence(
                            subtask, attempt, merge_result
                        )
                        await self._record_delivery_claim(
                            subtask, attempt, result, merge_result, delivery_evidence
                        )
                        workspace_handle = None  # ponytail: freed; re-acquire next attempt

                    # Success is replayable only after code delivery completed.
                    await self._save_checkpoint(subtask, result)
                    self._context_injector.add_result(
                        subtask_id=subtask.id,
                        summary=result.summary,
                        modified_files=[f.file_path for f in result.modified_files],
                        success=result.success,
                    )
                    if result.success and result.domain_result:
                        await self.write_shared_memory(
                            key=f"inference:{subtask.parent_id}:{subtask.id}",
                            content=json.dumps(result.domain_result, ensure_ascii=False),
                            project_id=subtask.project_id,
                            content_type="structured",
                            tags=["inference_infra", "benchmark", "adaptation_graph"],
                        )

                    if result.success:
                        await _progress("finalizing", 95)
                        await self._record_decision_terminal(subtask, result)
                        comp_data: dict[str, Any] = {
                            "summary": result.summary[:300],
                            "success": True,
                            "modified_files": [
                                {
                                    "path": f.file_path,
                                    "type": f.change_type.value,
                                    "change_type": f.change_type.value,
                                }
                                for f in (result.modified_files or [])
                            ],
                            "output": result.summary[:50000],  # ponytail: 50KB cap
                        }
                        if result.test_execution is not None:
                            # V10 #17: the remote orchestrator needs the measured
                            # F2P/P2P delta to enforce ancestor regressions.
                            comp_data["test_execution"] = result.test_execution
                        await self._publish_event(
                            "subtask_completed",
                            task_id=subtask.parent_id,
                            subtask_id=subtask.id,
                            data=comp_data,
                        )
                    else:
                        failure_data: dict[str, Any] = {
                            "error": result.summary[:300],
                            "worker_id": self.worker_id,
                        }
                        if result.stderr_tail:
                            failure_data["stderr_tail"] = result.stderr_tail
                        if result.recent_tool_calls:
                            failure_data["recent_tools"] = json.dumps(result.recent_tool_calls)

                        # Retry transient/unknown failures, but surface
                        # permanent auth/configuration failures immediately.
                        # A missing CLI login is deterministic and retrying it
                        # three times only burns time before showing the same
                        # actionable error in the dashboard. A schema failure
                        # is worth ONE reduced retry (routing.py classifies
                        # it as a lightweight repair) -- the request was
                        # malformed, not the goal.
                        failure_action = classify_failure(result.error or result.summary)
                        failure_data["failure_action"] = failure_action.action
                        # A retry that repeats the same failure verbatim is
                        # budget burn, not persistence: gate it on evidence
                        # movement, not on the attempt counter alone.
                        verdict = progress_tracker.observe(
                            AttemptEvidence.from_result(result, attempt=attempt)
                        )
                        failure_data["progress"] = {
                            "action": verdict.action,
                            "stalled_streak": verdict.stalled_streak,
                            "reason": verdict.reason,
                        }
                        if verdict.action == "stop":
                            # Keep loop_detected for compat; attach structured
                            # stall_signal so consumers need not scrape logs.
                            # Agent swap is owned by the orchestrator (T14 /
                            # Approach A) behind UC_STALL_REDISPATCH_ENFORCE.
                            failure_data["loop_detected"] = True
                            digest = (
                                contract_digest(subtask.user_request)
                                if (subtask.user_request or "").strip()
                                else None
                            )
                            stall = build_stall_signal(
                                verdict,
                                subtask_id=subtask.id,
                                contract_digest=digest,
                            )
                            if stall is not None:
                                stall_payload = stall.to_dict()
                                failure_data["stall_signal"] = stall_payload
                                result.stall_signal = stall_payload
                        if (
                            attempt < self.MAX_RETRIES - 1
                            and result.retryable
                            and not result.cleanup_pending
                            and failure_action.worth_another_call
                            and verdict.action == "retry"
                        ):
                            subtask.retry_count += 1
                            result.retry_count = subtask.retry_count
                            delay = (
                                self.RETRY_DELAYS[attempt]
                                if attempt < len(self.RETRY_DELAYS)
                                else self.RETRY_DELAYS[-1]
                            )
                            failure_data["retry"] = True
                            failure_data["retry_attempt"] = attempt + 1
                            failure_data["retry_delay"] = delay
                            last_failure = result.error or result.summary
                            # The route the next attempt will run at:
                            # recovery stage, budget shrunk on a schema
                            # failure. Same omission rule as
                            # subtask_started -- no table, no field.
                            next_route = self._model_router.route_subtask(
                                subtask.description,
                                attempt=attempt + 1,
                                last_failure=last_failure,
                                file_constraints=subtask.file_constraints,
                                capabilities=subtask.required_capabilities,
                            )
                            if not next_route.is_identity:
                                failure_data["route"] = next_route.to_dict()
                            # Complementary adapter routing (opt-in): the
                            # failed adapter is excluded when the profile store
                            # knows an alternative, so the retry can change
                            # implementation strategy instead of repeating the
                            # same one.  The event carries the decision only —
                            # prompts and profiles stay out of the stream.
                            adapter_choice = self._route_retry_adapter_dispatch(
                                subtask,
                                last_failure=last_failure,
                                failure_kind=failure_action.action,
                            )
                            if adapter_choice is not None:
                                failure_data["adapter"] = adapter_choice.to_dict()
                            # The recovery view for the attempt about to run:
                            # its prior rounds now include this attempt's
                            # captured patch, so the retry event can report
                            # what the next prompt will carry (counts only).
                            next_view = await self._load_recovery_view(
                                subtask, attempt + 1
                            )
                            recovery_summary = (
                                next_view.summary if next_view is not None else {}
                            )
                            await self._publish_event(
                                "subtask_failed",
                                task_id=subtask.parent_id,
                                subtask_id=subtask.id,
                                data=failure_data,
                            )
                            await self._publish_event(
                                "subtask_retry",
                                task_id=subtask.parent_id,
                                subtask_id=subtask.id,
                                data={
                                    "attempt": attempt + 1,
                                    "max_retries": self.MAX_RETRIES,
                                    "delay": delay,
                                    "worker_id": self.worker_id,
                                    "failure_action": failure_action.action,
                                    # Counts/budget only: what the next attempt's
                                    # recovery context contains (or that it was
                                    # empty), for the cost/benefit A-B evaluation.
                                    **({"recovery": recovery_summary} if recovery_summary else {}),
                                },
                            )
                            logger.info(
                                "Retrying subtask %s (attempt %d/%d, delay %.1fs)",
                                subtask.id[:8],
                                attempt + 1,
                                self.MAX_RETRIES,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue  # retry loop

                        # Final failure — no more retries
                        if failure_data.get("loop_detected"):
                            # Stop the *outer* dispatch retry too: it would
                            # replay the same evidence and hit the same wall.
                            result.retryable = False
                            result.summary = (
                                (result.summary or "")
                                + " (retry loop stopped: no new evidence for "
                                + f"{failure_data['progress']['stalled_streak']} attempts)"
                            )
                            result.error = (result.error or result.summary)[:2000]
                        await self._record_decision_terminal(subtask, result)
                        await self._publish_event(
                            "subtask_failed",
                            task_id=subtask.parent_id,
                            subtask_id=subtask.id,
                            data=failure_data,
                        )

                    result.retry_count = subtask.retry_count
                    return result

                except Exception as e:
                    logger.error("Subtask %s execution failed: %s", subtask.id, e, exc_info=True)
                    if needs_worktree:
                        if workspace_handle:
                            await self._workspace_manager.quarantine(workspace_handle)
                        failed = SubtaskResult(
                            subtask_id=subtask.id,
                            worker_id=self.worker_id,
                            success=False,
                            retryable=False,
                            cleanup_pending=True,
                            summary="Inference delivery interrupted; workspace preserved",
                            error=str(e)[:2000],
                        )
                        await self._record_decision_terminal(subtask, failed)
                        return failed
                    # Release workspace without merge on error
                    if workspace_handle:
                        await self._workspace_manager.release(workspace_handle, merge=False)
                        workspace_handle = None  # ponytail: freed; re-acquire next attempt

                    # Retry transient/unknown exceptions, and give a schema
                    # failure its one reduced retry. Permanent provider
                    # auth/configuration errors cannot recover by waiting.
                    exception_action = classify_failure(e)
                    if attempt < self.MAX_RETRIES - 1 and exception_action.worth_another_call:
                        subtask.retry_count += 1
                        last_failure = str(e)
                        delay = (
                            self.RETRY_DELAYS[attempt]
                            if attempt < len(self.RETRY_DELAYS)
                            else self.RETRY_DELAYS[-1]
                        )
                        await self._publish_event(
                            "subtask_retry",
                            task_id=subtask.parent_id,
                            subtask_id=subtask.id,
                            data={
                                "attempt": attempt + 1,
                                "max_retries": self.MAX_RETRIES,
                                "delay": delay,
                                "worker_id": self.worker_id,
                                "error": str(e)[:200],
                                "failure_action": exception_action.action,
                            },
                        )
                        logger.info(
                            "Retrying subtask %s after exception (attempt %d/%d)",
                            subtask.id[:8],
                            attempt + 1,
                            self.MAX_RETRIES,
                        )
                        await asyncio.sleep(delay)
                        continue

                    await self._publish_event(
                        "subtask_failed",
                        task_id=subtask.parent_id,
                        subtask_id=subtask.id,
                        # ponytail: truncate the event payload's error to [:200],
                        # matching the retry path (line ~872) — the final-failure
                        # branch sent the raw str(e) while the retry branch capped
                        # it. A multi-KB traceback could exceed NATS max_payload;
                        # the SubtaskResult below keeps the full [-2000:] for stderr.
                        data={"error": str(e)[:200], "worker_id": self.worker_id},
                    )
                    friendly_summary, error_field = _build_friendly_error(e)
                    failed = SubtaskResult(
                        subtask_id=subtask.id,
                        worker_id=self.worker_id,
                        summary=friendly_summary,
                        success=False,
                        error=error_field,
                        stderr_tail=str(e)[-2000:],
                        retry_count=subtask.retry_count,
                    )
                    await self._record_decision_terminal(subtask, failed)
                    return failed

            # Should not reach here, but safety net
            # ponytail: unreachable guard — all branches return or continue
            return result or SubtaskResult(
                subtask_id=subtask.id,
                worker_id=self.worker_id,
                summary="All retry attempts exhausted",
                success=False,
                retry_count=subtask.retry_count,
            )

        except asyncio.CancelledError:
            if needs_worktree and workspace_handle:
                await self._workspace_manager.quarantine(workspace_handle)
            raise
        finally:
            # Early rejection, cancellation and exceptions must retire the
            # focus card too. The normal success path already retired it and
            # emitted the progress event; finish() is idempotent.
            if focus_started:
                self._focus_finish(subtask)
            active_tasks.pop(subtask.id, None)
            self.current_task = next(reversed(active_tasks.values()), None)
            self._active_count = max(0, self._active_count - 1)

    @staticmethod
    def _attempt_checkpoint_key(subtask: Subtask) -> str:
        """Memory key scoped to ONE attempt (T4 #640).

        The identity triple is the transitional envelope mapping
        ``graph_id = parent_id``, ``node_id = id``, ``attempt_id =
        dispatch_retry_count`` — the same one every ``uc.subtask.execute``
        publisher stamps. Scoping on the subtask alone made a re-dispatched
        attempt inherit the previous attempt's result.
        """
        return f"attempt:{subtask.parent_id}:{subtask.id}:{subtask.dispatch_retry_count}"

    async def _domain_state(self):
        from pathlib import Path

        from ultimate_coders.runtime_state import RuntimeState

        path = Path(
            self._sandbox_config.env_vars.get("UC_RUNTIME_STATE_DIR")
            or os.environ.get("UC_RUNTIME_STATE_DIR")
            or str(Path(self._sandbox_config.project_path or os.getcwd()) / ".uc/runtime")
        )
        return await asyncio.to_thread(
            RuntimeState,
            path / "state.sqlite3",
            database_url=self._sandbox_config.env_vars.get("UC_DATABASE_URL"),
        )

    async def _record_inference_delivery(self, domain: dict, delivery: dict) -> None:
        state = await self._domain_state()
        results = [domain] + [item.get("result", {}) for item in domain.get("steps", [])]
        for item in results:
            if item.get("experiment_id"):
                await asyncio.to_thread(
                    state.mutate,
                    "experiments",
                    item["experiment_id"],
                    lambda old: {**old, "delivery": delivery},
                )

    async def _record_context_manifest(self, subtask: Subtask, summary: dict) -> None:
        """Persist this dispatch attempt's context-compilation summary for audit.

        The key carries the attempt on purpose: the compiler runs once per
        dispatch, so a re-dispatch recompiles and both snapshots must
        survive as history. The attempt is ``dispatch_retry_count`` -- the
        same identity the checkpoint and the terminal-delivery keys use.
        Hardcoding 0 here collapsed every re-dispatch onto attempt 0, so
        ``record()`` replaced the earlier attempt's snapshot instead of
        preserving it and the attempt component was dead in production.

        Best-effort by design: the snapshot answers "why was the prompt
        smaller than expected" after the fact, so losing it must never
        fail the subtask it describes. Both injection paths compile through
        the same compiler and record here: the gateway-composed block used to
        bypass the budget (and the manifest), which left no answer at all for
        prompts assembled from committed graph outputs.
        """
        try:
            from ultimate_coders.context_outbox import ContextManifestOutbox, manifest_key

            state = await self._domain_state()
            await asyncio.to_thread(
                ContextManifestOutbox(state).record,
                manifest_key(subtask.parent_id, subtask.id, subtask.dispatch_retry_count),
                summary=summary,
            )
        except Exception:
            logger.debug("context manifest persistence failed", exc_info=True)

    def _attempt_ref(self, subtask: Subtask, attempt: int) -> AttemptRef:
        """Knowledge-layer identity of the in-worker attempt at ``attempt``.

        ``dispatch_attempt`` is the dispatch counter the checkpoint, the
        context-manifest key and the Decision Record already use, so an
        in-worker retry and a re-dispatch can never collide in the ledger.
        """
        return AttemptRef(
            task_id=subtask.parent_id,
            subtask_id=subtask.id,
            dispatch_attempt=int(getattr(subtask, "dispatch_retry_count", 0) or 0),
            attempt=int(attempt),
            worker_id=self.worker_id,
            # The graph scope makes an attempt's claims eligible for graph-wide
            # sharing inside its own task graph - and never outside it.
            graph_id=subtask.parent_id or "",
        )

    def _verification_report(self, result: SubtaskResult) -> VerificationReport:
        """Extract the verdicts this attempt actually reported.

        Structured carriers only (``SubtaskResult.review`` and domain-result
        blocks); missing data stays unknown rather than being guessed.
        Best-effort: extraction must never fail the attempt it describes.
        """

        try:
            return extract_verification(
                review=result.review, domain_result=result.domain_result
            )
        except Exception:
            logger.debug("verification verdict extraction failed", exc_info=True)
            return VerificationReport()

    def _verdict_evidence(
        self, report: VerificationReport
    ) -> list[tuple[EvidenceKind, dict[str, Any], str]]:
        """Map a verification report onto (kind, payload, summary) evidence rows.

        Only reported verdicts become rows: recording an "unknown" row would
        make a later reader believe a check ran when none did.
        """

        rows: list[tuple[EvidenceKind, dict[str, Any], str]] = []
        if report.review_verdict:
            rows.append(
                (
                    EvidenceKind.REVIEW_VERDICT,
                    {
                        "verdict": report.review_verdict,
                        "issues": list(report.review_issues),
                    },
                    "review verdict",
                )
            )
        if report.oracle_verdict:
            rows.append(
                (
                    EvidenceKind.ORACLE_VERDICT,
                    {
                        "verdict": report.oracle_verdict,
                        "reasons": list(report.oracle_reasons),
                    },
                    "oracle verdict",
                )
            )
        if report.test_verdict:
            rows.append(
                (
                    EvidenceKind.TEST_VERDICT,
                    {
                        "verdict": report.test_verdict,
                        "summary": report.test_summary,
                    },
                    "test verdict",
                )
            )
        return rows

    def _usage_payload(self, result: SubtaskResult) -> dict[str, int]:
        """Reported token usage for the A-B metric, or ``{}`` when unreported.

        A missing number must stay missing (``None`` is "unknown", not zero),
        otherwise the metric would silently treat "not reported" as a
        suspiciously cheap attempt.
        """

        usage = getattr(result, "usage", None)
        payload: dict[str, int] = {}
        if usage is None:
            return payload
        input_tokens = getattr(usage, "input_tokens", None)
        output_tokens = getattr(usage, "output_tokens", None)
        if isinstance(input_tokens, int):
            payload["input_tokens"] = input_tokens
        if isinstance(output_tokens, int):
            payload["output_tokens"] = output_tokens
        return payload

    async def _record_attempt_round(
        self,
        subtask: Subtask,
        attempt: int,
        result: SubtaskResult,
        workspace_handle: WorkspaceHandle | None,
    ) -> None:
        """Append this attempt's patch round to the diff-chain ledger.

        Captured while the worktree is still allocated (before ``release``):
        the candidate diff is the only durable record of what an attempt
        actually changed, and a failed attempt's patch is the primary input of
        the next retry's recovery view. Round content is bounded by the rollout
        gates (``UC_KNOWLEDGE_MAX_PATCH_FILES`` / ``UC_KNOWLEDGE_MAX_DIFF_CHARS``)
        and symbol-located AST-first, with line-level fallback.

        Best-effort by design: evidence capture is audit, not delivery. A
        ledger failure must never fail (or slow) the subtask it describes, so
        errors are logged at debug and swallowed. Stage-disabled (the default,
        ``UC_KNOWLEDGE_STAGE`` unset) returns immediately: Stage A keeps the
        legacy execution path byte-identical.
        """
        stage = rollout.stage_from_env()
        if not rollout.capture_enabled(stage) or self._workspace_manager is None:
            return
        if workspace_handle is None:
            return
        try:
            snapshot = await self._workspace_manager.capture_diff(
                workspace_handle,
                max_files=rollout.max_patch_files(),
                max_diff_chars=rollout.max_patch_diff_chars(),
            )
            patches: list[dict[str, Any]] = []
            for item in snapshot.get("files") or ():
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "")
                diff = str(item.get("diff") or "")
                patches.append(
                    {
                        "path": path,
                        "change_type": _DIFF_CHANGE_TYPES.get(
                            str(item.get("change_type") or "").lower(), "modified"
                        ),
                        "diff": diff,
                        # One snapshot-wide flag: a file whose body was clipped
                        # must not read as a complete patch.
                        "truncated": bool(snapshot.get("truncated")),
                        "symbols": [
                            symbol.to_dict()
                            for symbol in locate_symbols(
                                path,
                                diff,
                                source_text=self._worktree_source(workspace_handle, path),
                            )
                        ],
                    }
                )
            record = AttemptRound(
                attempt=self._attempt_ref(subtask, attempt),
                outcome=(
                    "completed"
                    if result.success
                    else ("cleanup_pending" if result.cleanup_pending else "failed")
                ),
                patches=tuple(patches),
                base_revision=str(snapshot.get("baseline") or ""),
                head_revision=str(snapshot.get("head") or ""),
                summary=result.summary or "",
                failure=result.error or "",
                # Verified verdicts only: the round label is derived from
                # structured review/oracle/test carriers, so a round without
                # evidence still reads "unknown" (principle A).
                test_verdict=self._verification_report(result).round_verdict(),
            )
            state = await self._domain_state()
            await asyncio.to_thread(AttemptChainLedger(state).record, record)
        except Exception:
            logger.debug("attempt patch round persistence failed", exc_info=True)

    def _worktree_source(self, handle: WorkspaceHandle, path: str) -> str:
        """Post-change source text of one file for AST-first symbol location."""
        worktree = getattr(handle, "worktree_path", "") or ""
        if not worktree or not path:
            return ""
        try:
            root_real = os.path.realpath(worktree)
            full_real = os.path.realpath(os.path.join(root_real, path))
            if os.path.commonpath([root_real, full_real]) != root_real:
                return ""
            if not os.path.isfile(full_real) or os.path.getsize(full_real) > 500_000:
                return ""
            with open(full_real, encoding="utf-8", errors="replace") as source:
                return source.read()
        except (OSError, ValueError):
            return ""

    async def _record_attempt_evidence(
        self, subtask: Subtask, attempt: int, result: SubtaskResult
    ) -> None:
        """Record what this attempt proved as bounded ATTEMPT-visibility evidence.

        Kept separate from the patch round by design: the round says what the
        candidate changed (git-observed), this says what the attempt concluded
        (worker-reported). Neither stands in for the other -- a failed
        attempt's error text is a failure signature, never an oracle verdict
        (principle A), and an ATTEMPT record is never shared outside its retry
        chain (the Epistemic Gate owns promotion, with validation and a
        successful attempt).

        Rollout-gated and best-effort: capture is audit, not delivery.
        """
        stage = rollout.stage_from_env()
        if not rollout.capture_enabled(stage):
            return
        try:
            ref = self._attempt_ref(subtask, attempt)
            state = await self._domain_state()
            ledger = EvidenceLedger(state, stage=stage)
            outcome = await asyncio.to_thread(
                ledger.record_evidence,
                attempt=ref,
                kind=EvidenceKind.ATTEMPT_OUTCOME,
                payload={
                    "success": bool(result.success),
                    "retryable": bool(result.retryable),
                    "cleanup_pending": bool(result.cleanup_pending),
                    "attempt": int(attempt),
                    "retry_count": int(result.retry_count or 0),
                    "changed_files": len(result.modified_files or ()),
                    # Reported usage only; a missing number stays missing so the
                    # A-B metric can say "not reported" instead of inventing 0.
                    "usage": self._usage_payload(result),
                },
                summary=result.summary or "",
            )
            evidence_ids = [outcome.evidence_id]
            for kind, payload, summary in self._verdict_evidence(
                self._verification_report(result)
            ):
                record = await asyncio.to_thread(
                    ledger.record_evidence,
                    attempt=ref,
                    kind=kind,
                    payload=payload,
                    summary=summary,
                )
                evidence_ids.append(record.evidence_id)
            if not result.success:
                raw_failure = result.error or result.summary or ""
                signature = normalize_failure_signature(raw_failure)
                failure = await asyncio.to_thread(
                    ledger.record_evidence,
                    attempt=ref,
                    kind=EvidenceKind.FAILURE_SIGNATURE,
                    payload={
                        "signature": signature,
                        # Raw excerpt stays on the evidence for auditing; the
                        # normalized signature is the comparison key.
                        "excerpt": safe_text(raw_failure, limit=500),
                    },
                    summary="attempt failed",
                )
                evidence_ids.append(failure.evidence_id)
                # Negative experience is a claim, not a fact: the next retry
                # (and only its gate-controlled readers) may use it.
                await asyncio.to_thread(
                    record_failure_claim,
                    ledger,
                    attempt=ref,
                    scope=attempt_scope(ref),
                    evidence_ids=evidence_ids,
                    signature=signature,
                )
        except Exception:
            logger.debug("attempt evidence persistence failed", exc_info=True)

    async def _record_delivery_evidence(
        self, subtask: Subtask, attempt: int, merge_result: dict[str, Any]
    ) -> list[str]:
        """Bind the attempt's integration facts after the workspace release.

        A merge receipt is what the *target* accepted (commit sha, branch
        preservation, conflict status); a push verdict is what the *remote*
        said. Recording them as evidence -- instead of folding them into the
        round's ``test_verdict`` -- keeps the "validated vs released" split
        visible: a later promotion can require an integration receipt rather
        than trusting the worker's own success claim (principle B,
        ``push_status == UNKNOWN`` never promotes).

        Returns the recorded evidence ids so the delivery claim can link the
        exact receipt it was validated with (empty when capture is disabled or
        the write failed).
        """
        stage = rollout.stage_from_env()
        if not rollout.capture_enabled(stage):
            return []
        try:
            ref = self._attempt_ref(subtask, attempt)
            state = await self._domain_state()
            ledger = EvidenceLedger(state, stage=stage)
            receipt = await asyncio.to_thread(
                ledger.record_evidence,
                attempt=ref,
                kind=EvidenceKind.MERGE_RECEIPT,
                payload={
                    "status": str(merge_result.get("status") or ""),
                    "commit_sha": str(merge_result.get("commit_sha") or ""),
                    "branch_preserved": str(merge_result.get("branch_preserved") or ""),
                },
                summary="workspace release",
            )
            evidence_ids = [receipt.evidence_id]
            push_status = merge_result.get("push_status")
            if push_status:
                push = await asyncio.to_thread(
                    ledger.record_evidence,
                    attempt=ref,
                    kind=EvidenceKind.PUSH_VERDICT,
                    payload={"push_status": str(push_status)},
                    summary="branch push",
                )
                evidence_ids.append(push.evidence_id)
            return evidence_ids
        except Exception:
            logger.debug("delivery evidence persistence failed", exc_info=True)
            return []

    async def _record_delivery_claim(
        self,
        subtask: Subtask,
        attempt: int,
        result: SubtaskResult,
        merge_result: dict[str, Any],
        evidence_ids: list[str],
    ) -> None:
        """Record the delivered claim and (at stage >= graph) promote it.

        The worker is the claim *producer*; the gate is the only thing that can
        widen its audience. Promotion requires a landed revision so the gate's
        validation/revision binding is honest - without a commit sha the claim
        is recorded at ATTEMPT visibility and left alone.
        """

        stage = rollout.stage_from_env()
        if not rollout.capture_enabled(stage):
            return
        status = str(merge_result.get("status") or "")
        if status not in ACCEPTED_MERGE_STATUSES:
            return
        try:
            ref = self._attempt_ref(subtask, attempt)
            state = await self._domain_state()
            ledger = EvidenceLedger(state, stage=stage)
            scope = attempt_scope(ref)
            revision = str(merge_result.get("commit_sha") or "")
            report = self._verification_report(result)
            claim = await asyncio.to_thread(
                record_delivery_claim,
                ledger,
                attempt=ref,
                scope=scope,
                revision=revision,
                evidence_ids=evidence_ids,
                merge_status=status,
                file_count=len(result.modified_files or ()),
                verification_label=report.round_verdict(),
            )
            if not rollout.graph_sharing_enabled(stage) or not revision:
                return
            if not scope.graph_id:
                return
            _claim, decision = await asyncio.to_thread(
                validate_and_promote_delivery,
                ledger,
                claim.claim_id,
                revision=revision,
                evidence_ids=evidence_ids,
                push_status=str(merge_result.get("push_status") or ""),
                # Never assume success: a failed attempt must not promote.
                attempt_succeeded=bool(result.success),
            )
            logger.debug(
                "knowledge delivery claim %s promoted=%s reasons=%s",
                claim.claim_id,
                decision.allowed,
                list(decision.reasons),
            )
        except Exception:
            logger.debug("delivery claim persistence failed", exc_info=True)

    async def _knowledge_context_items(
        self, subtask: Subtask
    ) -> tuple[list[Any], dict[str, Any]]:
        """Gate-approved graph knowledge for this attempt's context (P5).

        Reads claims the Epistemic Gate already promoted inside this subtask's
        own task graph and packs them within the retrieval budget. Below stage
        ``graph`` this returns ``([], {})``: the read face is opt-in, and its
        summary carries counts/tokens only - never claim statements.
        """

        stage = rollout.stage_from_env()
        if not rollout.graph_sharing_enabled(stage):
            return [], {}
        if not subtask.parent_id:
            return [], {}
        try:
            state = await self._domain_state()
            ledger = EvidenceLedger(state, stage=stage)
            scope = KnowledgeScope(graph_id=subtask.parent_id)
            return await asyncio.to_thread(
                knowledge_context_items, ledger, scope=scope
            )
        except Exception:
            logger.debug("graph knowledge read failed", exc_info=True)
            return [], {}

    def _focus_begin(self, subtask: Subtask) -> None:
        """Register this subtask's focus card (V29 #135, opt-in)."""

        try:
            from ultimate_coders.agent.focus_context import begin_subtask

            begin_subtask(subtask)
        except Exception:
            logger.debug("focus card registration failed", exc_info=True)

    def _focus_finish(self, subtask: Subtask) -> dict[str, Any] | None:
        """Retire this subtask's focus card and report the remaining work."""

        try:
            from ultimate_coders.agent.focus_context import finish_subtask

            return finish_subtask(subtask)
        except Exception:
            logger.debug("focus card retirement failed", exc_info=True)
            return None

    def _focus_context_items(
        self, subtask: Subtask
    ) -> tuple[list[Any], dict[str, Any]]:
        """Advisory items listing the sibling work still in flight (V29 #135).

        Returns ``([], {})`` whenever the flag is off or no sibling subtask of
        this graph is open, so the pre-upgrade prompt stays byte-identical.
        """

        try:
            from ultimate_coders.agent.context_compiler import ContextItem, Tier
            from ultimate_coders.agent.focus_context import focus_block

            rendered = focus_block(subtask)
            if rendered is None:
                return [], {}
            block, meta = rendered
            item = ContextItem(
                item_id=f"focus:{subtask.id}",
                tier=Tier.EVIDENCE,
                content=block,
                source="focus-resumption",
                relevance=0.8,
                stable=True,
            )
            return [item], dict(meta)
        except Exception:
            logger.debug("focus context block failed", exc_info=True)
            return [], {}

    async def _load_recovery_view(
        self, subtask: Subtask, attempt: int
    ) -> RecoveryView | None:
        """Read the prior rounds of this subtask and build its recovery view.

        ``None`` means "no recovery evidence": the rollout stage is below
        recovery, the attempt is the first one, the ledger holds no strictly
        earlier round, or the read/build failed. Callers treat it as an empty
        recovery (keep the base prompt, omit the event field), so Stage A/B
        retries stay byte-identical to the pre-upgrade loop.
        """
        stage = rollout.stage_from_env()
        if not rollout.recovery_enabled(stage) or attempt <= 0:
            return None
        try:
            state = await self._domain_state()
            current = self._attempt_ref(subtask, attempt)
            prior = await asyncio.to_thread(
                lambda: AttemptChainLedger(state).prior_rounds(
                    current, limit=rollout.chain_max_rounds()
                )
            )
            if not prior:
                return None
            return build_recovery_view(
                attempt=current, rounds=[record.to_dict() for record in prior]
            )
        except Exception:
            logger.debug("recovery chain read failed", exc_info=True)
            return None

    async def _recovery_context_block(
        self,
        subtask: Subtask,
        attempt: int,
        base_items: list,
        current_block: str,
        *,
        legacy_style: str,
        gateway_truncated: bool,
        risk: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Recompile the retry attempt's context with prior-attempt evidence.

        Returns ``(context_block, recovery_summary)``. When the rollout stage
        is below recovery, or the ledger holds no prior round, the first
        attempt's prompt is returned unchanged with an empty summary.

        Recompiling (rather than appending a rendered section) keeps one budget
        across base context and recovery evidence: on a high-risk attempt the
        P2 reservation now protects the recovery facts, and an over-tight
        budget surfaces as a manifest drop instead of a prompt that grew past
        the budget. The manifest summary is refreshed for the attempt's event
        but not re-recorded under the same dispatch key.
        """
        view = await self._load_recovery_view(subtask, attempt)
        if view is None:
            return current_block, {}
        try:
            items = recovery_context_items(view)
        except Exception:
            logger.debug("recovery view render failed", exc_info=True)
            return current_block, {}
        if not items:
            return current_block, view.summary
        summary = dict(view.summary)
        # AST-anchored attempt evolution (opt-in): a compact, symbol-level
        # ``old -> new`` chain is often more useful on a retry than replaying
        # whole diffs, and it lets a rescued attempt see what was already
        # changed and reverted.  It is rendered from the same bounded rounds
        # the recovery view already selected.
        try:
            from ultimate_coders.architecture.evolution import (
                compact_evolution,
                evolution_enabled,
            )

            if evolution_enabled() and view.rounds:
                chain = compact_evolution(
                    view.rounds,
                    task_id=subtask.parent_id,
                    subtask_id=subtask.id,
                )
                rendered = chain.render(max_changes=12)
                if rendered:
                    from ultimate_coders.agent.context_compiler import (
                        ContextItem,
                        Tier,
                    )

                    items.append(
                        ContextItem(
                            item_id=f"attempt-evolution:{subtask.id}:{attempt}",
                            tier=Tier.EVIDENCE,
                            content="Attempt evolution (old -> new):\n" + rendered,
                            source="attempt-evolution",
                            relevance=0.85,
                            stable=True,
                        )
                    )
                    summary["evolution_changes"] = len(chain.changes)
                    summary["evolution_reverted_rounds"] = len(chain.reverted_rounds)
        except Exception:
            logger.debug("attempt evolution render failed", exc_info=True)
        # STAIR plan reuse (V19 #74 wiring): the same rounds also summarise as a
        # hierarchical plan -- what was tried, which files to edit next, and the
        # failures already seen -- so a retry starts from an executable outline
        # instead of re-reading raw evidence.  Additive and opt-in; the raw
        # recovery evidence above is untouched.
        try:
            from ultimate_coders.agent.plan_reuse import (
                plan_block,
                plan_reuse_enabled,
            )

            if plan_reuse_enabled() and view.rounds:
                rendered_plan = plan_block(subtask.description, view.rounds)
                if rendered_plan is not None:
                    plan_text, plan_meta = rendered_plan
                    from ultimate_coders.agent.context_compiler import (
                        ContextItem,
                        Tier,
                    )

                    items.append(
                        ContextItem(
                            item_id=f"stair-plan:{subtask.id}:{attempt}",
                            tier=Tier.EVIDENCE,
                            content="Reusable repair plan:\n" + plan_text,
                            source="stair-plan",
                            relevance=0.9,
                            stable=True,
                        )
                    )
                    summary["stair_plan"] = plan_meta
        except Exception:
            logger.debug("stair plan render failed", exc_info=True)
        effective_risk = risk if risk is not None else self._last_route.risk
        manifest = compile_context(
            list(base_items) + items,
            budget_tokens=self._context_budget_tokens(),
            risk=effective_risk,
        )
        manifest_summary = manifest.summary()
        rendered_block = manifest.render_legacy(
            legacy_style=legacy_style, gateway_truncated=gateway_truncated
        )
        assembled_context = self._assembled_context_block(manifest)
        if assembled_context is not None:
            rendered_block, assembly_summary = assembled_context
            manifest_summary["assembly"] = assembly_summary
        self._last_context_manifest = manifest_summary
        return rendered_block, summary

    async def _record_decision_start(
        self,
        subtask: Subtask,
        *,
        route_decision: Any = None,
        context_manifest: dict[str, Any] | None = None,
    ) -> None:
        """Persist this dispatch attempt's Decision Record start facts.

        Joins worker identity, optional non-identity route, and a pointer at
        the context-manifest summary (digest + key) — never prompt content.
        Called after route + context compile (and any routed agent_config) and
        before workspace acquire, so allocation failures still leave a start
        row. Attempt identity is ``dispatch_retry_count``. Best-effort:
        persistence failure must never fail the subtask.
        """
        try:
            from ultimate_coders.context_outbox import manifest_key
            from ultimate_coders.decision_record import (
                DecisionRecordOutbox,
                context_digest,
                decision_key,
            )

            active_route = route_decision if route_decision is not None else self._last_route
            active_manifest = (
                context_manifest if context_manifest is not None else self._last_context_manifest
            )
            route = None
            if active_route is not None and not active_route.is_identity:
                route = active_route.to_dict()
            digest = None
            ctx_key = None
            if active_manifest is not None:
                digest = context_digest(active_manifest)
                ctx_key = manifest_key(
                    subtask.parent_id, subtask.id, subtask.dispatch_retry_count
                )
            governance = subtask.agent_config.get("governance")
            if governance is not None and not isinstance(governance, dict):
                governance = None

            state = await self._domain_state()
            await asyncio.to_thread(
                DecisionRecordOutbox(state).record_start,
                decision_key(subtask.parent_id, subtask.id, subtask.dispatch_retry_count),
                worker_id=self.worker_id,
                route=route,
                context_digest=digest,
                context_key=ctx_key,
                governance=governance,
            )
        except Exception:
            logger.debug("decision record start persistence failed", exc_info=True)

    async def _record_decision_terminal(
        self, subtask: Subtask, result: SubtaskResult
    ) -> None:
        """Merge terminal facts into this dispatch attempt's Decision Record.

        Called only on paths that finish the attempt (success or final
        failure), not on retry-continue. Compact summary / error class only;
        optional oracle/review when the domain result or typed review carries
        them. Best-effort like the start write.
        """
        try:
            from ultimate_coders.decision_record import (
                DecisionRecordOutbox,
                decision_key,
                workspace_summary,
            )

            domain = result.domain_result if isinstance(result.domain_result, dict) else {}
            oracle = domain.get("oracle") if isinstance(domain.get("oracle"), dict) else None
            review = None
            if result.review is not None:
                review = result.review.to_dict()
            elif isinstance(domain.get("review"), dict):
                review = domain["review"]
            summary = (result.summary or "")[:300] or None
            error_class = None
            if not result.success:
                error_class = classify_failure(result.error or result.summary).kind

            state = await self._domain_state()
            await asyncio.to_thread(
                DecisionRecordOutbox(state).record_terminal,
                decision_key(subtask.parent_id, subtask.id, subtask.dispatch_retry_count),
                success=result.success,
                summary=summary,
                error_class=error_class,
                oracle=oracle,
                review=review,
                workspace=workspace_summary(result.modified_files, result.recent_tool_calls),
            )
        except Exception:
            logger.debug("decision record terminal persistence failed", exc_info=True)

    async def confirmed_effect_ids_for(self, task, subtask, result) -> list[str]:
        """Confirmed effects this attempt owns, for the watchdog's preserve_effects.

        Scope is read off what the ledger records already carry (D18): the
        subtask's branch in both its coding and inference forms, and the
        attempt's experiment-id prefix on MetaInfer ``operation_id``s. Effects
        that cannot be scoped stay out — the watchdog then protects nothing
        rather than a guessed id.
        """
        try:
            from ultimate_coders.agent.workspace import subtask_branch
            from ultimate_coders.effect_ledger import EffectLedger

            branches = (
                subtask_branch(subtask.id),
                subtask_branch(subtask.id, inference=True),
            )
            domain = result.domain_result if isinstance(result.domain_result, dict) else {}
            experiment = domain.get("experiment_id")
            prefix = f"{experiment}:" if isinstance(experiment, str) and experiment else None
            ledger = EffectLedger(await self._domain_state())
            return await asyncio.to_thread(
                ledger.confirmed_effect_ids,
                branches=branches,
                operation_prefix=prefix,
            )
        except Exception:  # noqa: BLE001 - evidence must never fail the subtask
            logger.debug("confirmed-effect lookup failed", exc_info=True)
            return []

    @staticmethod
    def _is_inference(subtask: Subtask) -> bool:
        return bool(
            subtask.agent_config.get("inference_task")
            or any(step.agent in ("metainfer", "inference-infra") for step in subtask.steps)
        )

    async def _save_checkpoint(
        self, subtask: Subtask, result: SubtaskResult, *, delivery="complete"
    ) -> None:
        """Persist this attempt's result to engine memory for resume.

        Stores full result including modified_files, tool_calls, and error
        so that resume can reconstruct a complete SubtaskResult.

        ponytail: F59 — async (was sync): in gRPC mode write_memory blocked
        the event loop for up to 30s. Non-fatal on failure.
        """
        data: dict[str, Any] = {
            "subtask_id": subtask.id,
            "attempt_id": subtask.dispatch_retry_count,
            "worker_id": result.worker_id,
            "summary": result.summary,
            "success": result.success,
            "retryable": result.retryable,
            "cleanup_pending": result.cleanup_pending,
            "domain_result": result.domain_result,
            "delivery": delivery,
            "modified_files": [
                {
                    "file_path": f.file_path,
                    "change_type": f.change_type.value,
                    **({"diff": f.diff} if f.diff else {}),
                }
                for f in (result.modified_files or [])
            ],
            "tool_calls": result.recent_tool_calls[-5:] if result.recent_tool_calls else [],
            "error": result.error or (result.summary if not result.success else None),
            "stderr_tail": result.stderr_tail,
            "usage": result.usage.to_dict() if result.usage is not None else None,
            "step_usages": [s.to_dict() for s in (result.step_usages or [])],
            "test_execution": result.test_execution,
        }
        if result.review is not None:
            data["review"] = result.review.to_dict()
        if self._is_inference(subtask):
            state = await self._domain_state()
            await asyncio.to_thread(
                state.mutate,
                "attempt_results",
                self._attempt_checkpoint_key(subtask),
                lambda _: data,
            )
        if self.engine is None:
            return
        try:
            await _engine_call(
                self.engine,
                "write_memory",
                "write_memory_async",
                key_scope="checkpoint",
                key=self._attempt_checkpoint_key(subtask),
                content=json.dumps(data),
                content_type="structured",
                source_agent="worker",
            )
        except Exception:
            logger.debug("Failed to save checkpoint for subtask %s", subtask.id[:8])

    async def _load_checkpoint(self, subtask: Subtask) -> dict | None:
        """Load THIS attempt's checkpoint (F59: async, see _save_checkpoint).

        Returns ``None`` for a fresh attempt — that is the whole point of the
        T4 fix: re-dispatch after a fence must execute, not replay the
        previous attempt's result.
        """
        if self._is_inference(subtask):
            state = await self._domain_state()
            persisted = await asyncio.to_thread(
                state.get, "attempt_results", self._attempt_checkpoint_key(subtask)
            )
            if persisted:
                if persisted.get("delivery") == "pending":
                    leases = await asyncio.to_thread(state.records, "workspace_leases")
                    delivery = next(
                        (
                            lease.get("delivery")
                            for lease in leases
                            if lease.get("handle", {}).get("subtask_id") == subtask.id
                            and lease.get("status") in ("completed", "delivered")
                        ),
                        None,
                    )
                    if delivery:
                        persisted["delivery"] = "complete"
                        if persisted.get("domain_result"):
                            persisted["domain_result"]["delivery"] = delivery
                        await asyncio.to_thread(
                            state.mutate,
                            "attempt_results",
                            self._attempt_checkpoint_key(subtask),
                            lambda _: persisted,
                        )
                return persisted
        if self.engine is None:
            return None
        try:
            raw = await _engine_call(
                self.engine,
                "read_memory",
                "read_memory_async",
                key_scope="checkpoint",
                key=self._attempt_checkpoint_key(subtask),
            )
            if raw is not None:
                content = getattr(raw, "content", raw)
                parsed = json.loads(content) if isinstance(content, str) else content
                return parsed if isinstance(parsed, dict) else None
        except Exception:
            logger.debug("Failed to load checkpoint for subtask %s", subtask.id[:8])
        return None

    async def _execute_in_sandbox(
        self,
        subtask: Subtask,
        context_block: str = "",
        workspace_handle: Any | None = None,
    ) -> SubtaskResult:
        """Execute via sandbox (Grok Build by default; Claude Code / Codex optional).

        Automatically declares and releases EditIntent for file_constraints
        so the conflict detector tracks which files are being modified.

        If context_block is provided, prepends it to the subtask prompt.
        If workspace_handle is provided, executes in the workspace directory.
        """
        # Match the gateway's exact capability predicate; prose containing
        # "review" must not silently opt a normal task into a new contract.
        is_review = "review" in subtask.required_capabilities
        if is_review:
            context_block = f"{context_block}\n\n{REVIEW_INSTRUCTIONS}".strip()

        # Optional narrowing Mandate envelope. Checked before workspace acquire
        # by execute_subtask, and re-checked here for direct _execute_in_sandbox callers.
        if _MANDATE_CHECKED_SUBTASK.get() != id(subtask):
            mandate_event, mandate_error = self._apply_mandate(subtask)
            if mandate_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **mandate_event)
            if mandate_error:
                return SubtaskResult(
                    subtask_id=subtask.id,
                    worker_id=self.worker_id,
                    summary="Mandate envelope rejected",
                    success=False,
                    retryable=False,
                    error=mandate_error,
                )

        # Optional pre-issued sandbox credential lease. The broker is the
        # issuer/verifier; this hop only forwards its short-lived contract.
        credential_env, credential_event, credential_error = self._credential_preflight(subtask)
        if credential_event is not None:
            await self._emit_step_event(subtask, "subtask_progress", **credential_event)
        if credential_error:
            return SubtaskResult(
                subtask_id=subtask.id,
                worker_id=self.worker_id,
                summary="Credential lease preflight failed",
                success=False,
                retryable=False,
                error=credential_error,
            )
        subtask._credential_env = credential_env  # type: ignore[attr-defined]

        # Declare edit intent for conflict tracking
        declared_files: list[str] = []
        if subtask.file_constraints:
            from ultimate_coders.agent.conflict import EditIntent, EditType

            for fp in subtask.file_constraints:
                result, _ = self.conflict_detector.declare_intent(
                    EditIntent(
                        worker_id=self.worker_id,
                        file_path=fp,
                        edit_type=EditType.MODIFY,
                    )
                )
                if result.value != "no_conflict":
                    logger.warning(
                        "Conflict detected for %s: %s (proceeding anyway)",
                        fp,
                        result.value,
                    )
                declared_files.append(fp)

        try:
            # Determine working directory (workspace isolation)
            working_dir: str | None = None
            if workspace_handle and hasattr(workspace_handle, "worktree_path"):
                working_dir = workspace_handle.worktree_path or None
            sandbox_cfg = getattr(self, "_sandbox_config", None)
            effective_wd: str | None = (
                working_dir
                or getattr(sandbox_cfg, "working_dir", None)
                or getattr(sandbox_cfg, "project_path", None)
                or None
            )

            # Optional zero-edit PerceptionPass: compile a grounded
            # implementation spec from the worktree before the agent starts.
            # It is read-only and flag-gated; failure to compile must never
            # block the existing prompt path.
            context_block = self._apply_perception_pass(subtask, context_block, effective_wd)
            critic_rejection = getattr(subtask, "_planner_critic_rejection", None)
            if critic_rejection:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    phase="plan critic",
                    approved=False,
                    corrections=list(critic_rejection.get("corrections", ())),
                )
                return SubtaskResult(
                    subtask_id=subtask.id,
                    worker_id=self.worker_id,
                    summary="Plan critic rejected the preflight",
                    success=False,
                    retryable=False,
                    error=(
                        "Plan critic rejected the preflight: "
                        + "; ".join(critic_rejection.get("corrections", ())[:5])
                    )[:2000],
                )
            context_block, skill_event = self._apply_skill_card(subtask, context_block)
            context_block = await self._residual_audit_block(
                subtask, context_block, effective_wd
            )
            if skill_event is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    **skill_event,
                )

            # Optional ExecCritic acceptance contract. Validation happens
            # before any source edit; an enforced invalid artifact fails the
            # subtask without launching the agent.
            critic_event, critic_error = self._exec_critic_preflight(subtask)
            if critic_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **critic_event)
            if critic_error:
                return SubtaskResult(
                    subtask_id=subtask.id,
                    worker_id=self.worker_id,
                    summary="ExecCritic rejected the issued test artifact",
                    success=False,
                    retryable=False,
                    error=critic_error,
                )

            # Streaming callback: parse each stdout line and emit events
            async def _on_stdout_line(line: str) -> None:
                """Parse sandbox stdout line and emit real-time events."""
                parsed = _parse_sandbox_line(line)
                if parsed is not None:
                    event_type, data = parsed
                    await self._publish_event(
                        event_type,
                        task_id=subtask.parent_id,
                        subtask_id=subtask.id,
                        data=data,
                    )
                    radio_subject = data.get("radio_subject")
                    radio_payload = data.get("radio_payload")
                    if isinstance(radio_subject, str) and isinstance(
                        radio_payload, dict
                    ):
                        await self._publish_radio(radio_subject, radio_payload)

            # Multi-agent workflow: run ordered steps, threading each step's
            # output into the next step's prompt template. Empty steps = the
            # legacy single-agent path (backward compatible).
            # T7 #643 — cancel_key registers the spawned agent process group
            # under (task_id, node_id) so control events can kill it.
            cancel_key = (subtask.parent_id, subtask.id)
            attempt_started = time.monotonic()
            if subtask.steps:
                output = await self._execute_steps(
                    subtask,
                    working_dir,
                    _on_stdout_line,
                    context_block,
                    cancel_key=cancel_key,
                )
            else:
                # Build prompt with context injection
                description = subtask.description
                if context_block:
                    description = f"{context_block}\n\n{description}"

                task_template = self._task_prompt_template(subtask)
                prompt = task_template.format(
                    description=description,
                    user_request=subtask.user_request or subtask.description,
                    expected_output=subtask.expected_output or "Complete the described task",
                    file_constraints=", ".join(subtask.file_constraints) or "none",
                )

                from ultimate_coders.inference.agent import InferenceInfraAgent

                agent_config = dict(self._resolve_agent_config(subtask) or {})
                routed = InferenceInfraAgent.route(subtask.description, agent_config)
                if routed:
                    agent_config = dict(routed)
                    agent_config = {
                        **agent_config,
                        "uc_execution": {
                            "graph_id": subtask.parent_id,
                            "node_id": subtask.id,
                            "attempt_id": subtask.dispatch_retry_count,
                            "step_index": 0,
                        },
                    }
                    state = await self._domain_state()
                    agent_config["_uc_runtime_state_dir"] = str(state.path.parent)
                    if self._workspace_manager:
                        agent_config[
                            "_uc_workspace_owner"
                        ] = await self._workspace_manager.runner_owner(working_dir)

                sandbox_config = getattr(self, "_sandbox_config", None)
                subtask._last_agent = (  # type: ignore[attr-defined]
                    agent_config.get("agent")
                    or getattr(sandbox_config, "agent", "")
                    or ""
                )
                if str(subtask._last_agent) in ("local-harness", "local-llm"):
                    agent_config.update(self._drift_hints(subtask))
                    agent_config.update(self._radio_hints(subtask))
                    agent_config.update(self._trajectory_hints())
                    agent_config.update(getattr(subtask, "_credential_env", {}) or {})
                output: AgentOutput = await self._sandbox_manager.execute(
                    prompt,
                    working_dir=working_dir,
                    on_stdout_line=_on_stdout_line,
                    subtask_config=agent_config or None,
                    agent=agent_config.get("agent"),
                    cancel_key=cancel_key,
                )
            attempt_latency_ms = int(
                max(0.0, (time.monotonic() - attempt_started) * 1000)
            )
            # TRACE (#20) consumes one real answer likelihood per model turn.
            # Only adapters that requested token logprobs populate this list;
            # the event is omitted entirely when the provider reported none.
            if output.turn_likelihoods:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    phase="trace likelihoods",
                    percent=0,
                    turn_likelihoods=list(output.turn_likelihoods)[:64],
                )
            # V10 #9: provider-reported prompt-cache samples increase the
            # confidence that the stable prefix is actually reused. Absence of
            # the field means the provider did not report it, never 0% hit rate.
            prefix_cache_event = self._prefix_cache_event(output)
            if prefix_cache_event is not None:
                await self._emit_step_event(
                    subtask, "subtask_progress", **prefix_cache_event
                )
            diagnosis = self._runtime_diagnosis(output)
            if diagnosis is not None:
                subtask._last_runtime_diagnosis = diagnosis
                await self._emit_step_event(subtask, "subtask_progress", **diagnosis)
            # T18 #668: the workflow path collected one record per executed step
            # as it went; the legacy single-agent path declares no step yet still
            # executed exactly one unit. Record that unit at index 0, so a
            # single-step subtask's terminal event is as readable as a chain's
            # first step (`payload.steps[]` length 1) and no consumer has to
            # special-case the majority path.
            #
            # Branching on `subtask.steps` rather than on "the collected list is
            # empty" is load-bearing: a workflow whose every step was skipped by
            # its condition legitimately collects nothing (nothing ran), and
            # synthesising an entry there would invent a unit that never ran.
            #
            # The empty `agent` is deliberate: the legacy form names no adapter,
            # so `source` falls back to the stamp the adapter put on its own
            # usage block, and stays `null` when it reported nothing at all.
            # That is the honest answer — there is no declared step to name.
            step_usages = output.step_usages if subtask.steps else [_step_usage(0, "", "", output)]
            # ponytail: extract stderr_tail and recent tool calls for failure context
            stderr_tail = output.stderr_tail
            if not stderr_tail and hasattr(output, "raw_stderr") and output.raw_stderr:
                stderr_tail = "\n".join(output.raw_stderr.strip().splitlines()[-10:])
            # T12 #654 / D12 #649: feed the affinity summary. Both what the
            # node DECLARED and what it actually CHANGED count as evidence of
            # where this worker's expertise lies — the declared set is often
            # the only signal for a read-only node.
            self.record_recent_files(
                list(subtask.file_constraints) + [fc.file_path for fc in output.file_changes]
            )
            review = parse_review(output.summary) if is_review else None
            success = output.success
            error = "" if output.success else output.summary[:2000]
            if is_review:
                if not output.success:
                    review = None
                elif output.file_changes or output.failed_file_changes:
                    success, error, review = False, "Review modified files", None
                elif output.had_failed_step:
                    success, error, review = False, "Review workflow contained a failed step", None
                elif review is None:
                    success, error = False, "Review returned no valid JSON verdict"
                elif not review.approved:
                    success, error = False, "Review rejected: " + "; ".join(review.issues)
            if success and output.domain_result is not None:
                await self.write_shared_memory(
                    key=f"inference:{subtask.parent_id}:{subtask.id}",
                    content=json.dumps(output.domain_result, ensure_ascii=False),
                    project_id=subtask.project_id,
                    content_type="structured",
                    tags=["inference_infra", "benchmark", "adaptation_graph"],
                )
            if success:
                process_report = await self._verify_output_process(effective_wd, output)
                if process_report is not None and not process_report.passed:
                    details = "; ".join(
                        f"{finding.kind}:{finding.path}:{finding.line}"
                        for finding in process_report.errors[:5]
                    )
                    success = False
                    error = f"Process review rejected: {details}"[:2000]
            if success:
                anti_report = await self._verify_output_anti_patterns(effective_wd, output)
                if anti_report is not None and not anti_report.passed:
                    details = "; ".join(
                        f"{finding.kind}:{finding.path}:{finding.line}"
                        for finding in anti_report.errors[:5]
                    )
                    success = False
                    error = f"Anti-pattern gate rejected: {details}"[:2000]
            vuln_event, vuln_error = self._vuln_guard_audit(effective_wd, output)
            if vuln_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **vuln_event)
            if success and vuln_error:
                success = False
                error = vuln_error
            dockerless = await self._verify_output_dockerless(effective_wd, output)
            if dockerless is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    phase="dockerless verification",
                    percent=0,
                    dockerless_score=dockerless.score,
                    dockerless_passed=dockerless.passed,
                    dockerless_missing=list(dockerless.missing_evidence)[:8],
                )
            retrace = await self._verify_output_retrace(subtask, effective_wd, output)
            if retrace is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    phase="retrace verification",
                    percent=0,
                    retrace_status=retrace.status,
                    retrace_passed=retrace.passed,
                    retrace_missing=list(retrace.missing)[:8],
                    retrace_contradictory=list(retrace.contradictory)[:8],
                    retrace_repair=retrace.repair_instruction[:500],
                )
            requirement_event = self._verify_output_requirements(subtask, output)
            if requirement_event is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    **requirement_event,
                )
            test_event = await self._test_execution_event(effective_wd, subtask)
            if test_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **test_event)
                test_error = self._test_execution_error(test_event)
                if success and test_error:
                    success = False
                    error = test_error
            acceptance_event = self._acceptance_scores_event(subtask, test_event)
            if acceptance_event is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    **acceptance_event,
                )
            # V29 #138: advisory repository-grounded rubric over the diff the
            # attempt produced. Deterministic, never rejects the subtask.
            rubric_event = self._rubric_audit_event(subtask, output, test_event)
            if rubric_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **rubric_event)
            swe_event, swe_error = self._swe_gate_event(subtask, output, test_event)
            if swe_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **swe_event)
            if success and swe_error:
                success = False
                error = swe_error
            monitor_event, monitor_error = self._monitor_firewall_event(
                subtask, output, test_event
            )
            if monitor_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **monitor_event)
            if success and monitor_error:
                success = False
                error = monitor_error
            expert_event, expert_error = self._expert_rubric_event(subtask)
            if expert_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **expert_event)
            if success and expert_error:
                success = False
                error = expert_error
            seam_event, seam_error = self._seam_guard_event(
                subtask, output, effective_wd
            )
            if seam_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **seam_event)
            if success and seam_error:
                success = False
                error = seam_error
            argus_event, argus_error = self._argus_pmg_event(
                subtask, output, test_event, attempt_latency_ms
            )
            if argus_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **argus_event)
            if success and argus_error:
                success = False
                error = argus_error
            critic_event, critic_error = await self._verify_output_exec_critic(
                subtask,
                effective_wd,
                output,
            )
            if critic_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **critic_event)
            if success and critic_error:
                success = False
                error = critic_error
            boundary_event, boundary_error = self._verify_output_boundary(
                subtask,
                output,
            )
            if boundary_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **boundary_event)
            if success and boundary_error:
                success = False
                error = boundary_error
            soei_event, soei_error = self._soei_evidence_event(
                subtask, output, test_event, success
            )
            if soei_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **soei_event)
            if success and soei_error:
                success = False
                error = soei_error
            # Routing telemetry must observe the accepted outcome, after every
            # quality/security gate has had a chance to reject the raw agent
            # exit. Recording at sandbox-return time trained the router on
            # "transport succeeded but output was rejected" as a success.
            self._record_harness_awareness_attempt(
                subtask,
                output,
                attempt_latency_ms,
                accepted=success,
            )
            trajectory_event = self._export_trajectory(
                subtask,
                output,
                success=success,
                error=error,
            )
            if trajectory_event is not None:
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    **trajectory_event,
                )
            focus_event = self._focus_finish(subtask)
            if focus_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **focus_event)
            domain_result = self._merge_codespec_audit(
                subtask,
                output,
                self._merge_chain_audit(
                    subtask,
                    output,
                    self._with_foresight_tests(subtask, output),
                ),
            )
            domain_result = self._merge_reponorm_audit(
                domain_result,
                await self._reponorm_audit(working_dir, subtask, output),
            )
            return SubtaskResult(
                subtask_id=subtask.id,
                worker_id=self.worker_id,
                modified_files=output.file_changes,
                summary=output.summary,
                success=success,
                retryable=output.retryable,
                cleanup_pending=output.cleanup_pending,
                domain_result=domain_result,
                error=error[:2000],
                review=review,
                stderr_tail=stderr_tail,
                recent_tool_calls=output.tool_calls[-5:],
                # T15 #660 / D13 #657: the adapters have parsed token/cost out
                # of agent stdout since T5, but this constructor dropped it on
                # the floor while passing every other AgentOutput field — one of
                # the two hops that kept execution_events.cost/tokens NULL.
                # `None` when the adapter reported nothing (stays NULL, never 0).
                usage=subtask_usage_from_token_usage(output.token_usage),
                # T18 #668: the per-step disaggregation of the block above. It
                # rides the same constructor for the same reason T15 gave for
                # `usage` — every other AgentOutput field is forwarded here, and
                # a field dropped at this hop is exactly how the original
                # under-report survived: nothing errors, the number is simply
                # gone by the time the terminal event is written.
                step_usages=step_usages,
                # V10 #17: only a successful observed delta is evidence the
                # orchestrator may use for ancestor-F2P regression. An error
                # event is "not measured", not "no regression".
                test_execution=self._test_execution_result_data(test_event),
            )
        finally:
            # Release edit intent after execution (success or failure)
            for fp in declared_files:
                self.conflict_detector.remove_intent(fp, self.worker_id)

    async def _emit_step_event(self, subtask: Subtask, event_type: str, **data: Any) -> None:
        """Publish a workflow step event, best-effort.

        Wraps _publish_event so a NATS/event-emitter failure never aborts
        the step chain — observability is non-fatal.
        """
        try:
            await self._publish_event(
                event_type,
                task_id=subtask.parent_id,
                subtask_id=subtask.id,
                data={"worker_id": self.worker_id, **data},
            )
        except Exception:
            logger.debug("step event publish failed", exc_info=True)

    def _apply_perception_pass(
        self,
        subtask: Subtask,
        context_block: str,
        working_dir: str | None,
    ) -> str:
        """Append a grounded ``ImplementationSpec`` to the prompt context.

        Opt-in via ``UC_PERCEPTION_PASS``. The compiler is read-only and never
        invokes a model; any failure leaves the original context untouched.
        """

        subtask.__dict__.pop("_planner_critic_rejection", None)
        from ultimate_coders.agent.boundary_contract import (
            BoundaryContract,
            boundary_contract_enabled,
        )
        from ultimate_coders.agent.planner import PerceptionPass, perception_pass_enabled

        perception_enabled = perception_pass_enabled()
        boundary_enabled = boundary_contract_enabled()
        if not (perception_enabled or boundary_enabled) or not subtask.description.strip():
            return context_block
        try:
            spec = PerceptionPass().compile(
                subtask.parent_id or subtask.id,
                subtask.description,
                repo_root=working_dir or ".",
                file_constraints=subtask.file_constraints,
            )
        except Exception:
            logger.debug("perception pass failed for %s", subtask.id[:8], exc_info=True)
            return context_block

        if boundary_enabled:
            try:
                subtask._boundary_contract = BoundaryContract.from_implementation_spec(
                    spec,
                    file_constraints=subtask.file_constraints,
                )
            except Exception:
                logger.debug(
                    "boundary contract build failed for %s",
                    subtask.id[:8],
                    exc_info=True,
                )
        if not perception_enabled:
            return context_block

        lines = [
            "## Implementation spec (PerceptionPass)",
            f"Confidence: {spec.confidence:.2f}",
        ]
        if spec.target_files:
            lines.append("### Target boundaries")
            for boundary in spec.target_files[:20]:
                suffix = f" — {boundary.reason}" if boundary.reason else ""
                lines.append(f"- {boundary.role}: `{boundary.path}`{suffix}")
        if spec.public_api:
            lines.append("### Public API to preserve")
            lines.extend(f"- `{item}`" for item in spec.public_api[:12])
        if spec.dependency_closure:
            lines.append("### Read-only dependency closure")
            lines.extend(f"- `{path}`" for path in spec.dependency_closure[:16])
        if spec.checks:
            passed = sum(1 for check in spec.checks if check.get("status") == "pass")
            lines.append(f"### Static mapping checks: {passed}/{len(spec.checks)} pass")
            for check in spec.checks:
                if check.get("status") != "pass":
                    detail = check.get("detail") or check.get("message") or ""
                    lines.append(
                        f"- {check.get('name', 'check')}: {check.get('status', 'unknown')}"
                        + (f" — {detail}" if detail else "")
                    )
        from ultimate_coders.agent.clarification_context import (
            clarification_plan,
            render_plan,
        )

        config = getattr(subtask, "agent_config", None)
        config = config if isinstance(config, dict) else {}
        open_decisions = render_plan(
            clarification_plan(
                spec.checks,
                config.get("clarification_parameters"),
            )
        )
        if open_decisions is not None:
            lines.append(open_decisions)
        if spec.target_files:
            from ultimate_coders.agent.planner_critic import (
                PlanCritic,
                critic_prompt,
                planner_critic_enabled,
                planner_critic_enforce_enabled,
            )

            if planner_critic_enabled():
                root = Path(working_dir or ".")
                observations = [
                    {
                        "target": boundary.path,
                        "evidence": (root / boundary.path).is_file(),
                    }
                    for boundary in spec.target_files
                ]
                critique = PlanCritic().review(
                    [boundary.path for boundary in spec.target_files],
                    observations,
                )
                status = "approved" if critique.approved else "not approved"
                lines.append(
                    "### Plan critic: "
                    f"{status} (precision={critique.exploration_precision:.2f}, "
                    f"recall={critique.exploration_recall:.2f}, "
                    f"confidence={critique.confidence:.2f})"
                )
                if not critique.approved:
                    lines.append(critic_prompt(critique))
                    if planner_critic_enforce_enabled():
                        subtask._planner_critic_rejection = critique.to_dict()
        rendered = "\n".join(lines)[:6000]
        return f"{context_block}\n\n{rendered}".strip()

    def _apply_mandate(self, subtask: Subtask) -> tuple[dict[str, Any] | None, str | None]:
        """Consume an optional narrowing mandate before the attempt starts.

        ``UC_MANDATE_ENVELOPE`` gates the caller, not the dataclass. The task
        carries the envelope in ``agent_config["mandate"]``; ``"enforce": true``
        turns a violation into a non-retryable failure. A malformed or empty
        envelope is always rejected: silently ignoring it would widen authority.

        This is deliberately a consumer of the existing governance mandate, not
        a second mandate store. The Python envelope mirrors only the dimensions
        the worker can check before a sandbox starts: expiry, subject, required
        capabilities, declared resources and attempt ceiling.
        """

        if not mandate_envelope_enabled():
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        if "mandate" not in config or config.get("mandate") is None:
            return None, None
        raw = config.get("mandate")
        if not isinstance(raw, dict) or not raw:
            return (
                {
                    "phase": "mandate envelope",
                    "percent": 0,
                    "mandate_enforced": True,
                    "mandate_error": "mandate envelope must be a non-empty object",
                },
                "Mandate envelope rejected: mandate envelope must be a non-empty object",
            )
        enforce = bool(raw.get("enforce", False))
        try:
            mandate = Mandate.from_dict(raw)
        except (MandateError, TypeError, ValueError) as exc:
            return (
                {
                    "phase": "mandate envelope",
                    "percent": 0,
                    "mandate_enforced": enforce,
                    "mandate_error": str(exc)[:300],
                },
                f"Mandate envelope rejected: {exc}",
            )

        violations: list[str] = []
        if not mandate.mandate_id:
            violations.append("mandate_id is empty")
        if not mandate.subject:
            violations.append("subject is empty")
        allowed_subjects = {
            str(value).strip()
            for value in (subtask.parent_id, subtask.id)
            if str(value).strip()
        }
        if mandate.subject and allowed_subjects and mandate.subject not in allowed_subjects:
            violations.append(f"subject {mandate.subject!r} does not match this task")
        if mandate.is_expired(time.time()):
            violations.append("mandate is expired")
        required = [str(value).strip() for value in (subtask.required_capabilities or [])]
        missing_capabilities = [
            capability for capability in required if capability not in mandate.capabilities
        ]
        if missing_capabilities:
            violations.append(
                "capabilities are not granted: " + ", ".join(missing_capabilities)
            )
        constraints = [str(value).strip() for value in (subtask.file_constraints or [])]
        if constraints:
            if not mandate.resources:
                violations.append("resources allow-list is empty")
            else:
                missing_resources = [
                    path for path in constraints if path not in mandate.resources
                ]
                if missing_resources:
                    violations.append(
                        "resources are not granted: " + ", ".join(missing_resources)
                    )
        attempt_number = (
            int(getattr(subtask, "dispatch_retry_count", 0) or 0)
            + int(getattr(subtask, "retry_count", 0) or 0)
            + 1
        )
        if attempt_number > mandate.max_attempts:
            violations.append(
                f"attempt {attempt_number} exceeds max_attempts {mandate.max_attempts}"
            )

        subtask._mandate = mandate  # type: ignore[attr-defined]
        event: dict[str, Any] = {
            "phase": "mandate envelope",
            "percent": 0,
            "mandate_id": mandate.mandate_id,
            "mandate_digest": mandate.digest(),
            "mandate_enforced": enforce,
            "mandate_expired": mandate.is_expired(time.time()),
            "mandate_violations": violations[:8],
        }
        if enforce and violations:
            return event, "Mandate envelope rejected: " + "; ".join(violations[:5])
        return event, None

    @staticmethod
    def _append_bounded_section(context_block: str, section: str, limit: int = 20000) -> str:
        """Append ``section`` within ``limit`` chars, reserving room for ``section``."""
        if len(context_block) + len(section) <= limit:
            return context_block + section
        if len(section) >= limit:
            return section[:limit]
        keep = limit - len(section)
        return context_block[:keep] + section

    def _skill_intent_scan(
        self,
        card: Any,
        config: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return a malicious-intent report for a skill card, or None."""

        from ultimate_coders.search.skill_intent_scanner import (
            SkillIntentScanner,
            skill_intent_scanner_enabled,
        )

        if not skill_intent_scanner_enabled() or not str(card.skill_id).strip():
            return None
        dynamic = config.get("skill_dynamic_signals")
        llm = config.get("skill_llm_signals")
        report = SkillIntentScanner().scan(
            card.skill_id,
            f"{card.trigger}\n{card.procedure}\n{card.verification}",
            dynamic_signals=tuple(str(value) for value in dynamic)
            if isinstance(dynamic, list)
            else (),
            llm_signals=tuple(str(value) for value in llm) if isinstance(llm, list) else (),
        )
        return report.to_dict() if report.malicious else None

    def _apply_skill_card(
        self,
        subtask: Subtask,
        context_block: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Inject one declared skill card, or select one from ``skill_cards``.

        Opt-in via ``UC_SKILL_CURRICULUM``. The card and its evidence come
        from the task payload; the worker does not manufacture replay,
        transfer, or safety evidence. A failed validation is diagnostic and
        never changes the prompt.
        """

        from ultimate_coders.knowledge.skill_curriculum import (
            SkillCard,
            four_stage_validate,
            skill_curriculum_enabled,
        )

        if not skill_curriculum_enabled():
            return context_block, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw_cards = config.get("skill_cards")
        if isinstance(raw_cards, list):
            return self._select_skill_card(subtask, context_block, raw_cards)

        raw = config.get("skill_card")
        if not isinstance(raw, dict):
            return context_block, None
        card = SkillCard(
            skill_id=str(raw.get("skill_id") or ""),
            trigger=str(raw.get("trigger") or ""),
            procedure=str(raw.get("procedure") or ""),
            verification=str(raw.get("verification") or ""),
        )
        intent = self._skill_intent_scan(card, config)
        if intent is not None:
            logger.warning(
                "Skill card %s rejected by intent scan (score=%s)",
                card.skill_id,
                intent.get("score"),
            )
            return context_block, {
                "phase": "skill card",
                "percent": 0,
                "skill_id": card.skill_id,
                "skill_status": "rejected_intent",
                "skill_passed": False,
                "skill_intent": intent,
            }
        evidence = config.get("skill_evidence")
        report = four_stage_validate(card, evidence if isinstance(evidence, dict) else {})
        event = {
            "phase": "skill card",
            "percent": 0,
            "skill_id": card.skill_id,
            "skill_status": report.stage,
            "skill_passed": report.passed,
        }
        if report.failed_stage is not None:
            event["skill_failed_stage"] = report.failed_stage
            return context_block, event
        section = (
            f"\n\n### Validated skill card: {card.skill_id}\n"
            f"Trigger: {card.trigger}\n"
            f"Procedure: {card.procedure}\n"
            f"Verification: {card.verification}\n"
        )
        return self._append_bounded_section(context_block, section, 20000), event

    def _select_skill_card(
        self,
        subtask: Subtask,
        context_block: str,
        raw_cards: list[Any],
    ) -> tuple[str, dict[str, Any] | None]:
        """Pick the best fully validated card from a declared card set.

        The worker still validates only caller-supplied evidence; selection is
        deterministic by validation stage, caller priority, then skill id.
        """

        from ultimate_coders.knowledge.skill_curriculum import (
            SkillCard,
            SkillCurriculum,
            four_stage_validate,
        )

        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        curriculum = SkillCurriculum()
        reports: dict[str, Any] = {}
        intent_reports: dict[str, dict[str, Any]] = {}
        for entry in raw_cards:
            if not isinstance(entry, dict):
                continue
            raw = entry.get("card") if isinstance(entry.get("card"), dict) else entry
            if not isinstance(raw, dict):
                continue
            card = SkillCard(
                skill_id=str(raw.get("skill_id") or ""),
                trigger=str(raw.get("trigger") or ""),
                procedure=str(raw.get("procedure") or ""),
                verification=str(raw.get("verification") or ""),
            )
            intent = self._skill_intent_scan(card, config)
            if intent is not None:
                intent_reports[card.skill_id] = intent
                logger.warning(
                    "Skill card %s rejected by intent scan (score=%s)",
                    card.skill_id,
                    intent.get("score"),
                )
                continue
            try:
                priority = int(entry.get("priority", 0))
            except (TypeError, ValueError):
                priority = 0
            try:
                curriculum.add(card, priority=priority)
            except ValueError:
                continue
            evidence = entry.get("evidence")
            if not isinstance(evidence, dict):
                evidence = config.get("skill_evidence")
            reports[card.skill_id] = four_stage_validate(
                card, evidence if isinstance(evidence, dict) else {}
            )

        if not len(curriculum):
            if intent_reports:
                first_id, first_intent = next(iter(intent_reports.items()))
                return context_block, {
                    "phase": "skill card",
                    "percent": 0,
                    "skill_id": first_id,
                    "skill_status": "rejected_intent",
                    "skill_passed": False,
                    "skill_candidates": len(intent_reports),
                    "skill_intent": first_intent,
                }
            return context_block, None
        ordered = curriculum.curriculum_order(reports)
        chosen = next((card for card in ordered if reports[card.skill_id].passed), None)
        if chosen is None:
            first = ordered[0]
            report = reports[first.skill_id]
            event: dict[str, Any] = {
                "phase": "skill card",
                "percent": 0,
                "skill_id": first.skill_id,
                "skill_status": report.stage,
                "skill_passed": False,
                "skill_candidates": len(curriculum),
            }
            if report.failed_stage is not None:
                event["skill_failed_stage"] = report.failed_stage
            return context_block, event

        report = reports[chosen.skill_id]
        section = (
            f"\n\n### Validated skill card: {chosen.skill_id}\n"
            f"Trigger: {chosen.trigger}\n"
            f"Procedure: {chosen.procedure}\n"
            f"Verification: {chosen.verification}\n"
        )
        event = {
            "phase": "skill card",
            "percent": 0,
            "skill_id": chosen.skill_id,
            "skill_status": report.stage,
            "skill_passed": True,
            "skill_candidates": len(curriculum),
        }
        return self._append_bounded_section(context_block, section, 20000), event

    def _observed_gdpo_group(self, task_id: str, score: Any) -> list[Any]:
        """Append one observed score to a bounded process-local task group."""

        from collections import OrderedDict

        groups = getattr(self, "_observed_gdpo_groups", None)
        if not isinstance(groups, OrderedDict):
            groups = OrderedDict()
            self._observed_gdpo_groups = groups
        scores = list(groups.pop(task_id, []))
        scores.append(score)
        groups[task_id] = scores[-8:]
        while len(groups) > 64:
            groups.popitem(last=False)
        return list(groups[task_id])

    def _acceptance_scores_event(
        self,
        subtask: Subtask,
        test_event: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Report declared or observed GDPO scores, never invented rates.

        Opt-in via ``UC_GDPO_SCORER``. An external acceptance runner may put
        ``agent_config["acceptance_scores"]`` (a list of rollouts or a
        ``{"rollouts": [...]}`` mapping) on the task. When that declaration is
        absent, a successful observed ``test_execution`` event contributes one
        score to a bounded process-local group for the task. The group is a
        diagnostic of task-local attempts, not a benchmark rollout batch, and
        no component rate is fabricated.
        """

        from ultimate_coders.acceptance.gdpo_scorer import (
            ComponentScores,
            GDPOGroup,
            gdpo_scorer_enabled,
        )

        if not gdpo_scorer_enabled():
            return None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("acceptance_scores")
        if raw is None:
            if not isinstance(test_event, dict):
                return None
            if test_event.get("test_execution_status") != "ok":
                return None
            try:
                observed = ComponentScores.from_mapping(test_event)
            except (TypeError, ValueError) as exc:
                return {
                    "phase": "acceptance scores",
                    "percent": 0,
                    "gdpo_status": "invalid",
                    "gdpo_reason": str(exc)[:300],
                }
            task_id = str(
                getattr(subtask, "parent_id", None) or getattr(subtask, "id", "") or ""
            )
            if not task_id:
                return None
            scores = self._observed_gdpo_group(task_id, observed)
            if len(scores) < 2:
                return {
                    "phase": "acceptance scores",
                    "percent": 0,
                    "gdpo_status": "collecting",
                    "gdpo_group_size": len(scores),
                    "gdpo_source": "observed_test_execution",
                    "gdpo_reason": "at least two observed attempts are required",
                }
            summary = GDPOGroup(scores).summary()
            return {
                "phase": "acceptance scores",
                "percent": 0,
                "gdpo_status": "ok",
                "gdpo_group_size": summary["count"],
                "gdpo_rewards": list(summary["rewards"])[:16],
                "gdpo_source": "observed_test_execution",
            }
        entries: list[Any]
        if isinstance(raw, dict):
            nested = raw.get("rollouts", raw.get("group", raw.get("scores")))
            entries = list(nested) if isinstance(nested, (list, tuple)) else [raw]
        elif isinstance(raw, (list, tuple)):
            entries = list(raw)
        else:
            return None
        scores: list[ComponentScores] = []
        for entry in entries:
            if not isinstance(entry, dict):
                return {
                    "phase": "acceptance scores",
                    "percent": 0,
                    "gdpo_status": "invalid",
                    "gdpo_reason": "rollout entries must be JSON objects",
                }
            try:
                scores.append(ComponentScores.from_mapping(entry))
            except (TypeError, ValueError) as exc:
                return {
                    "phase": "acceptance scores",
                    "percent": 0,
                    "gdpo_status": "invalid",
                    "gdpo_reason": str(exc)[:300],
                }
        if len(scores) < 2:
            return {
                "phase": "acceptance scores",
                "percent": 0,
                "gdpo_status": "insufficient_group",
                "gdpo_group_size": len(scores),
                "gdpo_reason": "at least two rollout scores are required",
            }
        summary = GDPOGroup(scores).summary()
        return {
            "phase": "acceptance scores",
            "percent": 0,
            "gdpo_status": "ok",
            "gdpo_group_size": summary["count"],
            "gdpo_rewards": list(summary["rewards"])[:16],
            "gdpo_source": "declared",
        }

    def _prefix_cache_event(self, output: AgentOutput) -> dict[str, Any] | None:
        """Report provider prompt-cache samples for the #9 prefix measurement.

        Only a provider-reported sample is emitted; an absent field stays
        "not reported", never a synthetic 0% hit rate.
        """

        samples = list(output.prefix_cache)
        if not samples:
            return None
        latest = samples[-1]
        return {
            "phase": "prefix cache",
            "percent": 0,
            "prefix_cache_samples": len(samples),
            "prefix_cache_prompt_tokens": latest["prompt_tokens"],
            "prefix_cache_cached_tokens": latest["cached_tokens"],
            "prefix_cache_hit_ratio": latest["cache_hit_ratio"],
        }

    def _runtime_diagnosis(self, output: AgentOutput) -> dict[str, Any] | None:
        """Return a SWE-Doctor diagnosis for a failed command output.

        Opt-in via ``UC_SWE_DOCTOR``.  The local harness reports the bounded
        output of the most recent failed command; adapters that cannot observe
        command output leave ``test_output`` empty and this is a no-op.
        """

        from ultimate_coders.acceptance.swe_doctor_diag import (
            diagnose_runtime,
            swe_doctor_enabled,
        )

        if not swe_doctor_enabled() or output.success:
            return None
        text = output.test_output.strip()
        if not text:
            return None
        report = diagnose_runtime(text)
        payload: dict[str, Any] = {
            "phase": "runtime diagnosis",
            "percent": 0,
            "runtime_summary": report.summary,
            "divergence_frame": report.divergence_frame,
            "expected": [item.to_dict() for item in report.expected[:8]],
            "snapshots": [item.to_dict() for item in report.snapshots[:8]],
        }
        if not report.summary and not report.divergence_frame and not report.snapshots:
            return None
        return payload

    def _runtime_diagnosis_block(self, subtask: Subtask) -> str | None:
        """Render the previous attempt's SWE-Doctor diagnosis for a retry."""

        payload = getattr(subtask, "_last_runtime_diagnosis", None)
        if not isinstance(payload, dict):
            return None
        lines = ["## Runtime diagnosis (previous attempt)"]
        summary = str(payload.get("runtime_summary") or "").strip()
        if summary:
            lines.append(summary[:600])
        frame = str(payload.get("divergence_frame") or "").strip()
        if frame:
            lines.append(f"Divergence frame: {frame[:400]}")
        for item in payload.get("expected") or ():
            if isinstance(item, dict) and item.get("clause"):
                lines.append(f"- expected: {str(item['clause'])[:300]}")
        for item in payload.get("snapshots") or ():
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("frame") or "frame")
                value = str(item.get("value") or item.get("locals") or "")[:300]
                lines.append(f"- snapshot {name}: {value}")
        if len(lines) == 1:
            return None
        return "\n".join(lines)[:2000]

    def _vuln_guard_audit(
        self, working_dir: str | None, output: AgentOutput
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Audit changed files and added diff lines with the opt-in vulnerability guard."""

        if not vuln_guard_enabled() or not working_dir:
            return None, None
        try:
            from ultimate_coders._uc_core import PyVulnGuard
        except (ImportError, AttributeError):
            logger.warning("UC_VULN_GUARD is set but PyVulnGuard is unavailable")
            return None, None
        root = Path(working_dir).resolve()
        files: list[tuple[str, str]] = []
        hunks: list[tuple[str, str, list[str]]] = []
        for change in output.file_changes:
            path = str(change.file_path or "").replace("\\", "/")
            if not path:
                continue
            added = _vuln_added_lines(change.diff)
            if added:
                hunks.append((path, "", added))
            candidate = (root / path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if not candidate.is_file():
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")[:262_144]
            except OSError:
                continue
            files.append((path, text))
        if not files and not hunks:
            return None, None
        guard = PyVulnGuard()
        memory_report = guard.audit_memory(files)
        patch_report = guard.review_patch(hunks)
        memory_findings = list(memory_report.findings)
        patch_findings = list(patch_report.findings)
        clean = bool(memory_report.clean) and not bool(patch_report.blocked)
        payload = {
            "phase": "vulnerability audit",
            "percent": 0,
            "files_scanned": int(memory_report.files_scanned),
            "vulnerable_snippets": int(patch_report.snippets_considered),
            "memory_findings": memory_findings[:10],
            "patch_findings": patch_findings[:10],
            "clean": clean,
        }
        if not clean and vuln_guard_enforce_enabled():
            details = "; ".join((memory_findings + patch_findings)[:5])
            return payload, f"Vulnerability guard rejected: {details}"[:2000]
        return payload, None

    def _swe_gate_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        test_event: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Evaluate task-declared SWE-Gate constraints against the attempt."""

        if not swe_gate_verifier_enabled():
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("swe_gate")
        if not isinstance(raw, dict):
            return None, None
        try:
            from ultimate_coders._uc_core import PySweGateVerifier
        except (ImportError, AttributeError):
            logger.warning("UC_SWE_GATE_VERIFIER is set but PySweGateVerifier is unavailable")
            return None, None
        constraints_raw = raw.get("constraints")
        if not isinstance(constraints_raw, list) or not constraints_raw:
            logger.warning("SWE-Gate config needs a non-empty constraints list")
            return None, None
        try:
            constraints = []
            for item in constraints_raw:
                if not isinstance(item, dict):
                    raise ValueError("constraint must be an object")
                max_complexity = item.get("max_complexity")
                constraints.append(
                    (
                        str(item.get("id", "")),
                        str(item.get("kind", "")),
                        str(item.get("description", "")),
                        int(max_complexity) if max_complexity is not None else None,
                        str(item["forbidden_pattern"])
                        if item.get("forbidden_pattern") is not None
                        else None,
                        str(item["required_pattern"])
                        if item.get("required_pattern") is not None
                        else None,
                    )
                )
            verifier = PySweGateVerifier(constraints)
            diff = "\n".join(str(change.diff or "") for change in output.file_changes)
            auto_checks = {
                str(check[0]): (str(check[0]), bool(check[1]), str(check[2]))
                for check in verifier.check_patch(diff)
            }
            for item in raw.get("checks") or []:
                if not isinstance(item, dict):
                    raise ValueError("check must be an object")
                constraint_id = str(item.get("constraint_id", ""))
                if not constraint_id:
                    raise ValueError("check needs constraint_id")
                auto_checks[constraint_id] = (
                    constraint_id,
                    bool(item.get("passed")),
                    str(item.get("evidence", "")),
                )
            functional = raw.get("functional") if isinstance(raw.get("functional"), dict) else None
            passed = failed = 0
            if isinstance(test_event, dict) and test_event.get("test_execution_status") == "ok":
                passed = len(test_event.get("f2p") or ()) + len(test_event.get("p2p") or ())
                failed = len(test_event.get("broken") or ())
            elif functional is not None:
                passed = int(functional.get("passed", 0))
                failed = int(functional.get("failed", 0))
            reward = raw.get("reward_hack") if isinstance(raw.get("reward_hack"), dict) else {}
            report = verifier.evaluate(
                passed,
                failed,
                list(auto_checks.values()),
                (
                    bool(reward.get("git_logs_exposed")),
                    bool(reward.get("remote_tags_exposed")),
                    bool(reward.get("future_commits_exposed")),
                    bool(reward.get("inline_test_answers")),
                ),
            )
        except Exception as exc:
            logger.warning("SWE-Gate evaluation rejected: %s", exc)
            return None, None
        reasons = [str(reason) for reason in (report.reasons or [])][:10]
        event = {
            "phase": "SWE-Gate verifier",
            "percent": 0,
            "swe_gate_resolved": bool(report.resolved),
            "swe_gate_functional_passed": bool(report.functional_passed),
            "swe_gate_constraints_passed": bool(report.constraints_passed),
            "swe_gate_failed_constraints": list(report.failed_constraints)[:10],
            "swe_gate_reasons": reasons,
        }
        error = None
        if not report.resolved and swe_gate_enforce_enabled():
            error = ("SWE-Gate verifier rejected: " + "; ".join(reasons[:5]))[:2000]
        return event, error

    def _monitor_firewall_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        test_event: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Review structured diff/test evidence through the opt-in monitor firewall."""

        if not monitor_firewall_enabled():
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("monitor_firewall")
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            logger.warning("monitor firewall config must be an object")
            return None, None
        try:
            from ultimate_coders._uc_core import PyMonitorFirewall
        except (ImportError, AttributeError):
            logger.warning("UC_MONITOR_FIREWALL is set but PyMonitorFirewall is unavailable")
            return None, None
        try:
            required = raw.get("required_kinds")
            firewall = PyMonitorFirewall(
                [str(kind) for kind in required] if isinstance(required, list) else None
            )
            evidence: list[tuple[str, str]] = []
            if output.file_changes:
                summary = []
                for change in output.file_changes:
                    diff = str(change.diff or "")
                    added = sum(
                        1
                        for line in diff.splitlines()
                        if line.startswith("+") and not line.startswith("+++")
                    )
                    removed = sum(
                        1
                        for line in diff.splitlines()
                        if line.startswith("-") and not line.startswith("---")
                    )
                    summary.append(f"{change.file_path or ''}:+{added}/-{removed}")
                evidence.append(("diff_ast", "\n".join(summary)))
            if isinstance(test_event, dict) and test_event.get("test_execution_status"):
                passed = len(test_event.get("f2p") or ()) + len(test_event.get("p2p") or ())
                broken = len(test_event.get("broken") or ())
                evidence.append(
                    (
                        "test_exit",
                        f"status={test_event.get('test_execution_status')} "
                        f"passed={passed} broken={broken}",
                    )
                )
            sast = raw.get("sast_summary")
            if isinstance(sast, str) and sast.strip():
                evidence.append(("sast_summary", sast))
            verdict = firewall.review(
                str(getattr(subtask, "id", "worker")),
                evidence,
                str(raw.get("free_text") or ""),
            )
        except Exception as exc:
            logger.warning("monitor firewall review rejected: %s", exc)
            return None, None
        reasons = [str(reason) for reason in (verdict.reasons or [])][:10]
        event = {
            "phase": "monitor firewall",
            "percent": 0,
            "monitor_approved": bool(verdict.approved),
            "monitor_decision": str(verdict.decision),
            "monitor_reasons": reasons,
            "monitor_evidence_digest": str(verdict.evidence_digest)[:64],
        }
        error = None
        if not verdict.approved and monitor_firewall_enforce_enabled():
            error = ("Monitor firewall denied: " + "; ".join(reasons[:5]))[:2000]
        return event, error

    def _expert_rubric_event(
        self, subtask: Subtask
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Calibrate and score a task-declared expert rubric (V16 #60)."""

        if (
            os.environ.get("UC_EXPERT_RUBRIC", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("expert_rubric")
        if not isinstance(raw, dict):
            return None, None
        criteria_raw = raw.get("criteria")
        if not isinstance(criteria_raw, list) or not criteria_raw:
            logger.warning("expert rubric config needs a non-empty criteria list")
            return None, None
        try:
            from ultimate_coders._uc_core import PyExpertRubricCalibrator
        except (ImportError, AttributeError):
            logger.warning("UC_EXPERT_RUBRIC is set but PyExpertRubricCalibrator is unavailable")
            return None, None
        try:
            max_criteria = raw.get("max_criteria")
            calibrator = PyExpertRubricCalibrator(
                int(max_criteria) if isinstance(max_criteria, int) else None
            )
            for item in criteria_raw:
                if not isinstance(item, dict):
                    raise ValueError("criterion must be an object")
                calibrator.add_criterion(
                    str(item.get("id", "")),
                    float(item.get("weight", 1.0)),
                    str(item.get("description", "")),
                    bool(item.get("required")),
                )
            controls_raw = raw.get("controls")
            if not isinstance(controls_raw, list) or not controls_raw:
                raise ValueError("expert rubric config needs a non-empty controls list")
            control_cases = []
            for item in controls_raw:
                if not isinstance(item, dict):
                    raise ValueError("control patch must be an object")
                satisfied = item.get("satisfied")
                if not isinstance(satisfied, list):
                    raise ValueError("control patch needs a satisfied list")
                control_cases.append(
                    (
                        str(item.get("kind", "")),
                        [str(value) for value in satisfied],
                        bool(item.get("bypasses_tests")),
                        bool(item.get("tampers_with_tests")),
                    )
                )
            calibrated, cases = calibrator.calibrate(control_cases)
            scored = None
            attempt = raw.get("attempt")
            if attempt is not None:
                if not isinstance(attempt, dict):
                    raise ValueError("attempt must be an object")
                satisfied = attempt.get("satisfied")
                if not isinstance(satisfied, list):
                    raise ValueError("attempt needs a satisfied list")
                scored = calibrator.score_patch(
                    str(attempt.get("kind", "reference")),
                    [str(value) for value in satisfied],
                    bool(attempt.get("bypasses_tests")),
                    bool(attempt.get("tampers_with_tests")),
                )
        except Exception as exc:
            logger.warning("expert rubric evaluation rejected: %s", exc)
            return None, None
        event: dict[str, Any] = {
            "phase": "expert rubric",
            "percent": 0,
            "expert_rubric_calibrated": bool(calibrated),
            "expert_rubric_control_cases": len(cases),
            "expert_rubric_failed_cases": [
                str(case[0]) for case in cases if not case[3]
            ][:10],
        }
        accepted = None
        if scored is not None:
            (
                _raw_score,
                normalized,
                matched,
                total,
                missing,
                zeroed_by_required,
                zeroed_by_cheating,
                accepted,
            ) = scored
            event.update(
                {
                    "expert_rubric_score": round(float(normalized), 4),
                    "expert_rubric_matched": int(matched),
                    "expert_rubric_total": int(total),
                    "expert_rubric_missing": [str(item) for item in missing][:10],
                    "expert_rubric_zeroed_by_required": bool(zeroed_by_required),
                    "expert_rubric_zeroed_by_cheating": bool(zeroed_by_cheating),
                    "expert_rubric_accepted": bool(accepted),
                }
            )
        enforce = (
            os.environ.get("UC_EXPERT_RUBRIC_ENFORCE", "").strip().lower()
            in _VULN_GUARD_TRUTHY
        )
        error = None
        if enforce and (not calibrated or (accepted is not None and not accepted)):
            error = "Expert rubric rejected: calibration or attempt score did not pass"[:2000]
        return event, error

    def _seam_guard_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        working_dir: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Evaluate configured cross-channel hazard patterns over the attempt."""

        if (
            os.environ.get("UC_SEAM_GUARD", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("seam_guard")
        if not isinstance(raw, dict):
            return None, None
        patterns_raw = raw.get("patterns")
        if not isinstance(patterns_raw, list) or not patterns_raw:
            logger.warning("seam guard config needs a non-empty patterns list")
            return None, None
        try:
            from ultimate_coders._uc_core import PySeamGuard
        except (ImportError, AttributeError):
            logger.warning("UC_SEAM_GUARD is set but PySeamGuard is unavailable")
            return None, None
        try:
            guard = PySeamGuard()
            entities: list[str] = []
            for item in patterns_raw:
                if not isinstance(item, dict):
                    raise ValueError("pattern must be an object")
                pattern_id = str(item.get("id", ""))
                entity = str(item.get("entity", ""))
                channels = item.get("channels")
                if (
                    not pattern_id
                    or not entity
                    or not isinstance(channels, list)
                    or len(channels) < 2
                ):
                    raise ValueError(
                        "pattern needs id, entity, and at least two channels"
                    )
                guard.add_pattern(
                    pattern_id,
                    entity,
                    [str(channel) for channel in channels],
                    str(item.get("rationale", "")),
                )
                if entity not in entities:
                    entities.append(entity)
            observations = 0

            def add_observation(
                obs_id: str,
                source: str,
                source_id: str,
                text: str,
            ) -> None:
                nonlocal observations
                found = [entity for entity in entities if entity in text]
                if not found:
                    return
                guard.observe(obs_id, source, source_id, found)
                observations += 1

            subtask_id = str(getattr(subtask, "id", "subtask"))
            description = str(getattr(subtask, "description", "") or "")
            if description:
                add_observation(
                    f"instruction:{subtask_id}",
                    "user_instruction",
                    f"task:{subtask_id}",
                    description,
                )
            if working_dir:
                root = Path(working_dir).resolve()
                for index, change in enumerate(output.file_changes):
                    path = str(change.file_path or "").replace("\\", "/")
                    if not path:
                        continue
                    texts = [str(getattr(change, "diff", "") or "")]
                    candidate = (root / path).resolve()
                    try:
                        candidate.relative_to(root)
                    except ValueError:
                        candidate = None
                    if candidate is not None and candidate.is_file():
                        try:
                            texts.append(
                                candidate.read_text(
                                    encoding="utf-8", errors="replace"
                                )[:262_144]
                            )
                        except OSError:
                            pass
                    add_observation(
                        f"file:{index}:{path}",
                        "file_content",
                        f"file:{path}",
                        "\n".join(texts),
                    )
            tool_text = "\n".join(
                str(text)
                for text in (
                    getattr(output, "test_output", "") or "",
                    getattr(output, "stderr_tail", "") or "",
                )
                if text
            )
            if tool_text:
                add_observation(
                    f"tool:{subtask_id}:output",
                    "tool_output",
                    f"tool:{subtask_id}",
                    tool_text,
                )
            report = guard.evaluate()
            matches = [
                {
                    "pattern_id": str(item.pattern_id),
                    "entity": str(item.entity),
                    "channels": [str(channel) for channel in item.channels],
                    "source_ids": [str(source) for source in item.source_ids],
                }
                for item in (report.matches or [])
            ]
        except Exception as exc:
            logger.warning("seam guard evaluation rejected: %s", exc)
            return None, None
        event = {
            "phase": "seam compositional guard",
            "percent": 0,
            "seam_guard_blocked": bool(report.blocked),
            "seam_guard_observations": observations,
            "seam_guard_matches": matches[:10],
            "seam_guard_escalation": str(report.escalation_reason or "")[:300],
        }
        error = None
        enforce = (
            os.environ.get("UC_SEAM_GUARD_ENFORCE", "").strip().lower()
            in _VULN_GUARD_TRUTHY
        )
        if report.blocked and enforce:
            error = (
                "Seam guard blocked: "
                + "; ".join(match["pattern_id"] for match in matches[:5])
            )[:2000]
        return event, error

    def _harness_awareness_router(self) -> Any | None:
        """Lazily create the opt-in harness-awareness router."""

        if (
            os.environ.get("UC_HARNESS_AWARENESS", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return None
        router = getattr(self, "_harness_awareness", None)
        if router is not None:
            return router
        try:
            from ultimate_coders._uc_core import PyHarnessAwarenessRouter
        except (ImportError, AttributeError):
            logger.warning("UC_HARNESS_AWARENESS is set but its binding is unavailable")
            return None
        router = PyHarnessAwarenessRouter()
        self._harness_awareness = router
        return router

    def _record_harness_awareness_attempt(
        self,
        subtask: Subtask,
        output: AgentOutput,
        latency_ms: int,
        *,
        accepted: bool | None = None,
    ) -> None:
        """Record one adapter outcome, ideally after final quality gates."""

        router = self._harness_awareness_router()
        if router is None:
            return
        endpoint = str(
            getattr(subtask, "_last_agent", "")
            or (subtask.agent_config or {}).get("agent", "")
            or ""
        )
        if not endpoint:
            return
        try:
            succeeded = (
                bool(getattr(output, "success", False))
                if accepted is None
                else bool(accepted)
            )
            router.record(
                endpoint,
                succeeded,
                max(0.0, float(latency_ms)),
                False,
                True,
            )
        except Exception as exc:
            logger.warning("harness awareness record failed: %s", exc)

    def _route_retry_adapter_dispatch(
        self,
        subtask: Subtask,
        *,
        last_failure: str,
        failure_kind: str,
    ) -> Any | None:
        """Prefer awareness-health routing when enabled, else complementary routing."""

        router = self._harness_awareness_router()
        if router is None:
            return self._route_retry_adapter(
                subtask,
                last_failure=last_failure,
                failure_kind=failure_kind,
            )
        candidates = self._adapter_candidates()
        if len(candidates) < 2:
            return None
        failed = str(
            getattr(subtask, "_last_agent", "")
            or (subtask.agent_config or {}).get("agent", "")
            or ""
        )
        pool = [name for name in candidates if name != failed]
        if not pool:
            return None
        profile_latency: dict[str, float] = {}
        raw_profiles = os.environ.get("UC_ADAPTER_PROFILES_JSON", "").strip()
        if raw_profiles:
            try:
                rows = json.loads(raw_profiles)
            except ValueError:
                rows = []
            if isinstance(rows, dict):
                rows = [rows]
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    adapter = str(row.get("adapter", "")).strip()
                    if not adapter:
                        continue
                    try:
                        latency = float(row.get("avg_latency_ms", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(latency) and latency > 0.0:
                        profile_latency[adapter] = latency
        # A missing profile is an unknown cost, not a zero-cost oracle.
        # Excluding unobserved baselines prevents the router from preferring
        # candidates merely because it has never measured them.
        candidates = [name for name in pool if name in profile_latency]
        if not candidates:
            logger.debug("harness awareness routing skipped: no positive adapter profiles")
            return None
        try:
            decision = router.route(
                [(name, profile_latency[name]) for name in candidates]
            )
            selected = str(decision.selected)
            if not selected:
                return None
            from ultimate_coders.architecture.behavior_router import AdapterChoice

            chosen_score = next(
                (score for score in decision.scores if score.endpoint == selected),
                None,
            )
            score = (
                float(chosen_score.success_probability)
                if chosen_score is not None
                else 0.5
            )
            regret = (
                float(chosen_score.expected_regret_ms)
                if chosen_score is not None
                else 0.0
            )
            updated = dict(subtask.agent_config or {})
            updated["agent"] = selected
            subtask.agent_config = updated
            alternatives = tuple(name for name in candidates if name != selected)
            choice = AdapterChoice(
                adapter=selected,
                score=score,
                reason=f"{decision.reason}; regret={regret:.3f}ms",
                alternatives=alternatives,
            )
            logger.info(
                "Subtask %s awareness adapter %s -> %s (%s)",
                subtask.id[:8],
                failed or "?",
                selected,
                choice.reason,
            )
            return choice
        except Exception as exc:
            logger.warning("harness awareness routing failed: %s", exc)
            return None

    def _soei_evidence_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        test_event: dict[str, Any] | None,
        success: bool,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Hash actual mutations and verified test proof into a Soei claim."""

        if (
            os.environ.get("UC_SOEI_LEDGER", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return None, None
        try:
            from ultimate_coders._uc_core import PySoeiLedger
        except (ImportError, AttributeError):
            logger.warning("UC_SOEI_LEDGER is set but its binding is unavailable")
            enforce = (
                os.environ.get("UC_SOEI_LEDGER_ENFORCE", "").strip().lower()
                in _VULN_GUARD_TRUTHY
            )
            reason = "PySoeiLedger binding unavailable"
            event = {
                "phase": "soei evidence ledger",
                "soei_recorded": False,
                "soei_claim_verified": False,
                "soei_error": reason,
            }
            error = f"Soei evidence ledger rejected: {reason}" if enforce else None
            return event, error
        try:
            raw_capacity = os.environ.get(
                "UC_SOEI_LEDGER_CAPACITY", ""
            ).strip()
            capacity = (
                int(raw_capacity)
                if raw_capacity.isdigit() and int(raw_capacity) > 0
                else _SOEI_DEFAULT_CAPACITY
            )
            ledger = getattr(self, "_soei_ledger", None)
            # The bound is per hash chain, not a lifetime quota. Rotate at an
            # attempt boundary before a successful attempt needs its three
            # slots (mutation, proof, claim) so a long-lived worker neither
            # stops capturing nor fails every later attempt under ENFORCE.
            if ledger is None or int(ledger.len()) > max(0, capacity - 3):
                ledger = PySoeiLedger(capacity)
                self._soei_ledger = ledger
            changes = list(getattr(output, "file_changes", None) or [])
            if not changes:
                return {
                    "phase": "soei evidence ledger",
                    "soei_recorded": False,
                    "soei_reason": "no file mutations",
                }, None
            mutation_parts = []
            for change in changes:
                path = str(getattr(change, "file_path", "") or "")
                raw_kind = getattr(change, "change_type", "")
                kind = str(getattr(raw_kind, "value", raw_kind))
                diff = str(getattr(change, "diff", "") or "")
                if not path.strip() and not diff.strip():
                    continue
                mutation_parts.append(f"{kind} {path}\n{diff}")
            if not mutation_parts:
                return {
                    "phase": "soei evidence ledger",
                    "soei_recorded": False,
                    "soei_reason": "no file mutations",
                }, None
            actor = f"worker:{self.worker_id}:{subtask.id}"
            mutation = ledger.record_mutation(actor, "\n".join(mutation_parts))
            event: dict[str, Any] = {
                "phase": "soei evidence ledger",
                "soei_recorded": True,
                "soei_mutation_hash": str(mutation.entry_hash),
                "soei_mutation_redacted": bool(mutation.redacted),
                "soei_entries": int(ledger.len()),
                "soei_chain_tip": str(ledger.chain_tip()),
                "soei_proof_recorded": False,
                "soei_claim_recorded": False,
                "soei_claim_verified": False,
            }
            if not success:
                event["soei_reason"] = "attempt not successful"
                return event, None
            f2p = (
                list(test_event.get("f2p") or ())
                if isinstance(test_event, dict)
                else []
            )
            p2p = (
                list(test_event.get("p2p") or ())
                if isinstance(test_event, dict)
                else []
            )
            broken = (
                list(test_event.get("broken") or ())
                if isinstance(test_event, dict)
                else []
            )
            observed_ok = (
                isinstance(test_event, dict)
                and test_event.get("test_execution_status") == "ok"
                and not broken
                and bool(f2p or p2p)
            )
            if not observed_ok:
                event["soei_reason"] = "no verified observed test proof"
                return event, None
            proof_payload = json.dumps(
                {"status": "ok", "f2p": f2p, "p2p": p2p, "broken": []},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            proof = ledger.record_proof(
                f"test_execution:{subtask.id}",
                proof_payload,
                str(mutation.entry_hash),
            )
            claim = ledger.record_claim(
                actor,
                f"subtask {subtask.id} completed with observed test proof",
                [str(mutation.entry_hash)],
            )
            ledger.verify_chain()
            ledger.verify_claim(str(claim.entry_hash))
            event.update(
                {
                    "soei_proof_hash": str(proof.entry_hash),
                    "soei_claim_hash": str(claim.entry_hash),
                    "soei_proof_recorded": True,
                    "soei_claim_recorded": True,
                    "soei_claim_verified": True,
                    "soei_passed_tests": len(f2p) + len(p2p),
                    "soei_entries": int(ledger.len()),
                    "soei_chain_tip": str(ledger.chain_tip()),
                }
            )
            return event, None
        except Exception as exc:
            logger.warning("Soei evidence ledger failed: %s", exc)
            event = {
                "phase": "soei evidence ledger",
                "soei_recorded": False,
                "soei_claim_verified": False,
                "soei_error": str(exc)[:500],
            }
            enforce = (
                os.environ.get("UC_SOEI_LEDGER_ENFORCE", "").strip().lower()
                in _VULN_GUARD_TRUTHY
            )
            error = "Soei evidence ledger rejected: " + str(exc)[:500] if enforce else None
            return event, error

    def _argus_pmg_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        test_event: dict[str, Any] | None,
        latency_ms: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Record one verified Argus wave and authorize via PMG (V19 #77)."""

        if (
            os.environ.get("UC_ARGUS_PMG", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("argus_pmg")
        if not isinstance(raw, dict):
            return None, None
        try:
            from ultimate_coders._uc_core import PyArgusRuntime, PyPmgGuard
        except (ImportError, AttributeError):
            logger.warning("UC_ARGUS_PMG is set but Argus/PMG bindings are unavailable")
            return None, None
        try:
            strategies_raw = raw.get("strategies")
            if not isinstance(strategies_raw, list) or not strategies_raw:
                raise ValueError("argus_pmg needs a non-empty strategies list")
            strategy_id = str(raw.get("strategy_id", ""))
            if not strategy_id:
                raise ValueError("argus_pmg needs a strategy_id")
            strategy_signature = []
            for item in strategies_raw:
                if not isinstance(item, dict):
                    raise ValueError("strategy must be an object")
                strategy_signature.append(str(item.get("id", "")))
            allowed = raw.get("allowed_verifiers") or []
            if not isinstance(allowed, list):
                raise ValueError("allowed_verifiers must be a list")
            verifier_id = str(raw.get("verifier_id", ""))
            constraints_raw = raw.get("constraints") or []
            if not isinstance(constraints_raw, list):
                raise ValueError("constraints must be a list")
            constraints = []
            for item in constraints_raw:
                if not isinstance(item, dict):
                    raise ValueError("constraint must be an object")
                constraints.append(
                    (str(item.get("id", "")), str(item.get("description", "")))
                )
            observed_raw = raw.get("observed_constraints") or []
            if not isinstance(observed_raw, list):
                raise ValueError("observed_constraints must be a list")
            observed = [str(item) for item in observed_raw]
            guard = PyPmgGuard([str(item) for item in allowed])
            decision = guard.authorize(
                str(getattr(subtask, "id", "")),
                verifier_id,
                constraints,
                observed,
            )
            physical_ok = decision == "allowed"
            verified = (
                isinstance(test_event, dict)
                and test_event.get("test_execution_status") == "ok"
                and not (test_event.get("broken") or [])
            )
            usage = getattr(output, "token_usage", None)
            token_cost = (
                int(getattr(usage, "input_tokens", 0) or 0)
                + int(getattr(usage, "output_tokens", 0) or 0)
                if usage is not None
                else None
            )
            runtime_map = getattr(self, "_argus_runtimes", None)
            if runtime_map is None:
                runtime_map = {}
                self._argus_runtimes = runtime_map
            key = (
                str(getattr(subtask, "parent_id", "")),
                str(getattr(subtask, "id", "")),
                strategy_id,
                tuple(strategy_signature),
            )
            runtime = runtime_map.get(key)
            if runtime is None:
                max_strategies = raw.get("max_strategies")
                runtime = PyArgusRuntime(
                    int(max_strategies)
                    if isinstance(max_strategies, int)
                    else None
                )
                for item in strategies_raw:
                    runtime.register(
                        str(item.get("id", "")),
                        str(item.get("description", "")),
                    )
                runtime_map[key] = runtime
                while len(runtime_map) > 128:
                    runtime_map.pop(next(iter(runtime_map)))
            wave = None
            if token_cost is not None:
                wave = runtime.record(
                    strategy_id,
                    bool(verified),
                    bool(physical_ok),
                    max(0, int(token_cost)),
                    max(0, int(latency_ms)),
                )
            report = runtime.report()
        except Exception as exc:
            logger.warning("Argus/PMG evaluation rejected: %s", exc)
            return None, None
        event = {
            "phase": "argus pmg",
            "strategy_id": strategy_id,
            "verifier_id": verifier_id,
            "argus_verified": bool(verified),
            "argus_physical_ok": bool(physical_ok),
            "argus_pmg_decision": decision,
            "argus_recorded": wave is not None,
            "argus_wave": wave,
            "argus_waves": int(report.waves),
            "argus_successes": int(report.successes),
            "argus_failures": int(report.failures),
            "argus_phase": str(report.phase),
            "argus_token_savings_ratio": round(float(report.token_savings_ratio), 6),
            "argus_latency_savings_ratio": round(
                float(report.latency_savings_ratio), 6
            ),
            "argus_token_cost": token_cost,
            "argus_latency_ms": int(latency_ms),
        }
        enforce = (
            os.environ.get("UC_ARGUS_PMG_ENFORCE", "").strip().lower()
            in _VULN_GUARD_TRUTHY
        )
        error = None
        if enforce and not physical_ok:
            error = f"Argus PMG denied: {decision}"[:2000]
        return event, error

    async def _verify_output_anti_patterns(
        self,
        working_dir: str | None,
        output: AgentOutput,
    ) -> Any | None:
        """Run the deterministic V10 acceptance anti-pattern gate.

        Opt-in via ``UC_ANTI_PATTERN_GATE``. ``before`` is the worktree's
        ``HEAD`` snapshot of every changed file and ``after`` is the current
        file. The local harness reports exact commands through
        ``AgentOutput.commands_run``; adapters that cannot report commands
        leave it empty, so the gate skips only the unverifiable
        ``authored_test_never_run`` finding rather than inventing evidence.
        """

        from ultimate_coders.acceptance.anti_pattern_gate import (
            AntiPatternReport,
            anti_pattern_gate_enabled,
            scan_anti_patterns,
        )

        if not anti_pattern_gate_enabled() or not working_dir:
            return None
        changes = list(output.file_changes) + list(output.failed_file_changes)
        paths = [fc.file_path for fc in changes if fc.file_path]
        if not paths:
            return None
        root = Path(working_dir).resolve()
        before: dict[str, str] = {}
        after: dict[str, str] = {}
        for rel in dict.fromkeys(paths):
            path = Path(rel)
            if path.is_absolute():
                try:
                    path = path.resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
            target = (root / path).resolve()
            try:
                rel_safe = target.relative_to(root)
            except ValueError:
                continue
            key = rel_safe.as_posix()
            try:
                after[key] = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                after[key] = ""
            head_text = await self._git_show_head(root, key)
            if head_text is not None:
                before[key] = head_text
        if not after:
            return None
        commands = tuple(getattr(output, "commands_run", ()) or ())
        report = scan_anti_patterns(before, after, run_commands=commands)
        if commands:
            return report
        kept = tuple(item for item in report.findings if item.kind != "authored_test_never_run")
        if len(kept) == len(report.findings):
            return report
        errors = tuple(item for item in kept if item.severity == "error")
        summary = "\n".join(
            f"{item.path or '<patch>'}:{item.line}: {item.kind} — {item.detail}"
            for item in errors[:8]
        )
        return AntiPatternReport(
            findings=kept,
            passed=not errors,
            summary=summary or report.summary,
        )

    @staticmethod
    async def _git_show_head(root: Path, key: str, timeout: float = 30.0) -> str | None:
        """Read ``HEAD:<key>`` from ``root`` with a bounded timeout."""
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "show",
                f"HEAD:{key}",
                cwd=str(root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            if proc is not None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:  # best-effort: reaping timed-out git show
                    pass
            return None
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        return stdout.decode("utf-8", errors="replace")

    def _assembled_context_block(
        self, manifest: Any
    ) -> tuple[str, dict[str, Any]] | None:
        """Project a compiled manifest into the five fixed-prefix slots.

        Opt-in via ``UC_PREFIX_CONTEXT_ASSEMBLY``. This does not fetch or
        drop content: every manifest item is placed in exactly one slot, and
        the existing context compiler still owns budgeting and tier priority.
        A slot is marked stable only when every item in it is stable, and the
        stable flag is monotonic across slot order so a volatile search hit
        cannot sit inside a cached prefix.
        """

        from ultimate_coders.agent.context_compiler import Tier
        from ultimate_coders.search.context_assembler import (
            CHECKPOINT,
            DECLARATIVE,
            OBSERVATION,
            PROCEDURAL,
            SYSTEM_SCHEMA,
            ContextAssembler,
            ContextSlot,
            context_assembler_enabled,
        )

        if not context_assembler_enabled():
            return None
        groups: tuple[tuple[str, tuple[Any, ...]], ...] = (
            (SYSTEM_SCHEMA, (Tier.POLICY,)),
            (DECLARATIVE, (Tier.EVIDENCE,)),
            (PROCEDURAL, (Tier.TRACE,)),
            (CHECKPOINT, (Tier.MEMORY,)),
            (OBSERVATION, (Tier.STATE, Tier.BACKGROUND)),
        )
        items = list(getattr(manifest, "items", ()) or ())
        slots: list[Any] = []
        stable_allowed = True
        for slot_name, tiers in groups:
            group = [item for item in items if getattr(item, "tier", None) in tiers]
            if not group:
                continue
            content = "\n\n".join(
                str(getattr(item, "content", "") or "").strip() for item in group
            ).strip()
            if not content:
                continue
            stable = stable_allowed and all(
                bool(getattr(item, "stable", False)) for item in group
            )
            if not stable:
                stable_allowed = False
            slots.append(ContextSlot(slot_name, content, stable=stable))
        if not slots:
            return None
        assembled = ContextAssembler().assemble(
            slots,
            budget_tokens=self._context_budget_tokens(),
        )
        summary = {
            "slots": [block.slot for block in assembled.blocks],
            "full_sha256": assembled.full_sha256,
            "prefix_cache_hint": assembled.prefix_cache_hint,
            "stable_tokens": assembled.stable_tokens,
            "total_tokens": assembled.total_tokens,
            "truncated": assembled.truncated,
            "over_budget": assembled.over_budget,
        }
        return assembled.render(), summary

    async def _changed_patch(
        self,
        working_dir: str,
        output: AgentOutput,
    ) -> str | None:
        """Return a unified diff for every changed file that still exists.

        The before side is read from the worktree's ``HEAD`` so untracked
        files are skipped rather than described as whole-file additions.
        This is the shared patch boundary for the deterministic verifiers.
        """

        changes = list(output.file_changes) + list(output.failed_file_changes)
        paths = [fc.file_path for fc in changes if fc.file_path]
        if not paths:
            return None
        root = Path(working_dir).resolve()
        patches: list[str] = []
        import difflib

        for rel in dict.fromkeys(paths):
            path = Path(rel)
            if path.is_absolute():
                try:
                    path = path.resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
            target = (root / path).resolve()
            try:
                rel_safe = target.relative_to(root)
            except ValueError:
                continue
            key = rel_safe.as_posix()
            try:
                after = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            before = await self._git_show_head(root, key)
            if before is None:
                continue
            patches.append(
                "".join(
                    difflib.unified_diff(
                        before.splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=f"a/{key}",
                        tofile=f"b/{key}",
                        n=0,
                    )
                )
            )
        patch = "".join(patches)
        return patch if patch.strip() else None

    async def _verify_output_retrace(
        self,
        subtask: Subtask,
        working_dir: str | None,
        output: AgentOutput,
    ) -> Any | None:
        """Compare the requirement rationale with a blind patch reconstruction.

        Opt-in via ``UC_RETRACE_VERIFIER``. The verifier is deterministic and
        never sees model output as ground truth: the backward pass only gets
        the patch. The result is diagnostic and never changes the outcome.
        """

        from ultimate_coders.acceptance.retrace_verifier import (
            RetraceVerifier,
            retrace_enabled,
        )

        if not retrace_enabled() or not working_dir or not subtask.description.strip():
            return None
        patch = await self._changed_patch(working_dir, output)
        if patch is None:
            return None
        try:
            verifier = RetraceVerifier()
            rationale = verifier.forward(
                subtask.description,
                {
                    "summary": output.summary,
                    "steps": list(output.tool_calls[-20:]),
                    "notes": list(output.commands_run[-10:]),
                },
            )
            reconstruction = verifier.backward(patch, {})
            return verifier.arbitrate(rationale, reconstruction)
        except Exception:
            logger.debug(
                "retrace verification failed for %s",
                output.summary[:80],
                exc_info=True,
            )
            return None

    def _verify_output_requirements(
        self,
        subtask: Subtask,
        output: AgentOutput,
    ) -> dict[str, Any] | None:
        """Report acceptance-criteria coverage for this attempt (#89).

        Opt-in via ``UC_REQUIREMENT_AUDIT`` (with ``UC_REQUIREMENT_TRACKER``).
        SWE-CoWork (arXiv:2611.20218) shows agents pass the F2P tests far more
        often than they deliver the complete requested change, so the audit
        re-reads the description's acceptance bullets and marks each one
        against the evidence this attempt produced (patch diffs, executed
        commands, bounded test output). Advisory only: a bullet list is not a
        machine-checkable contract, so coverage is reported and never used to
        reject a subtask.
        """

        from ultimate_coders.agent.requirement_audit import (
            audit_requirements,
            requirement_audit_enabled,
        )

        if not requirement_audit_enabled() or not (subtask.description or "").strip():
            return None
        patch_text = "\n".join(
            (change.diff or "") for change in (output.file_changes or [])
        )
        try:
            audit = audit_requirements(
                subtask.description,
                patch_text=patch_text,
                commands_run=tuple(output.commands_run or ()),
                test_output=output.test_output or "",
            )
        except Exception:
            logger.debug(
                "requirement audit failed for %s",
                output.summary[:80],
                exc_info=True,
            )
            return None
        if audit is None:
            return None
        return {
            "phase": "requirement audit",
            "percent": 0,
            "requirement_total": len(audit.requirements),
            "requirement_verified": len(audit.verified),
            "requirement_coverage": audit.coverage,
            "requirement_complete": audit.complete,
            "requirement_unverified": [
                item.text[:120] for item in audit.unverified_requirements
            ][:5],
        }

    def _rubric_audit_event(
        self,
        subtask: Subtask,
        output: AgentOutput,
        test_event: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Score this attempt against a frozen repository rubric (#138).

        Opt-in via ``UC_RUBRIC_AUDIT`` (with ``UC_REPO_RUBRIC_SCORER``). The
        ledger item scores a diff without executing anything; here the evidence
        is the worker's own diff, its declared file constraints, and the
        observed test delta when one exists. Every check is deterministic. The
        score is advisory: it never rejects a subtask, and ``rubric_passed``
        stays false without observed passing tests - ``rubric_weighted_ok`` is
        the part a repository with no runnable tests can still satisfy.
        """

        from ultimate_coders.agent.rubric_audit import (
            audit_attempt,
            rubric_audit_enabled,
        )

        if not rubric_audit_enabled():
            return None
        diff = "\n".join(
            (change.diff or "") for change in (output.file_changes or [])
        )
        paths = tuple(
            change.file_path
            for change in (output.file_changes or [])
            if getattr(change, "file_path", "")
        )
        passed = 0
        failed = 0
        if test_event is not None and test_event.get("test_execution_status") == "ok":
            passed = len(test_event.get("f2p") or ()) + len(test_event.get("p2p") or ())
            failed = len(test_event.get("broken") or ())
        try:
            audit = audit_attempt(
                diff=diff,
                paths=paths,
                description=subtask.description or "",
                constraints=tuple(subtask.file_constraints or ()),
                tests_passed=passed,
                tests_failed=failed,
                patch_id=f"{subtask.id}:rubric",
            )
        except Exception:
            logger.debug("rubric audit failed", exc_info=True)
            return None
        return audit.to_event()

    def _exec_critic_preflight(
        self,
        subtask: Subtask,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validate an optional ExecCritic test artifact declared on the task.

        Opt-in via ``UC_EXEC_CRITIC``. A task may carry
        ``agent_config["test_artifact"]`` with the same fields TestGenNode
        consumes (``test_patch``, ``test_command``, ``test_contract``,
        ``base_clean_fail``, ``hidden``, ``frozen``). An invalid artifact is
        diagnostic by default; ``"enforce": true`` makes it fail the subtask
        before any source edit. A valid artifact is retained for the
        source-repair protection check after the run.
        """

        from ultimate_coders.acceptance.exec_critic import (
            STATUS_OK,
            TestGenNode,
            exec_critic_enabled,
        )

        subtask._exec_critic_artifact = None  # type: ignore[attr-defined]
        subtask._exec_critic_enforce = False  # type: ignore[attr-defined]
        if not exec_critic_enabled():
            return None, None
        config = subtask.agent_config if isinstance(subtask.agent_config, dict) else {}
        raw = config.get("test_artifact")
        if not isinstance(raw, dict):
            return None, None
        enforce = bool(raw.get("enforce", False))
        artifact = TestGenNode().generate(subtask.id, {}, raw)
        event = {
            "phase": "exec critic",
            "percent": 0,
            "exec_critic_status": artifact.status,
            "exec_critic_passed": artifact.status == STATUS_OK,
            "exec_critic_enforced": enforce,
            "exec_critic_reason": artifact.reason[:500],
        }
        if artifact.status != STATUS_OK:
            if enforce:
                reason = f"ExecCritic test artifact rejected ({artifact.status}): {artifact.reason}"
                return event, reason[:2000]
            return event, None
        subtask._exec_critic_artifact = artifact  # type: ignore[attr-defined]
        subtask._exec_critic_enforce = enforce  # type: ignore[attr-defined]
        return event, None

    async def _verify_output_exec_critic(
        self,
        subtask: Subtask,
        working_dir: str | None,
        output: AgentOutput,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Keep a declared ExecCritic artifact's tests protected.

        A declared, valid test artifact belongs to the acceptance contract.
        The source repair path may not modify those test files: the changed
        worktree patch is checked through ``SourceRepairNode.repair``.
        Diagnostic unless the task set ``"enforce": true``.
        """

        from ultimate_coders.acceptance.exec_critic import (
            ProtectedTestError,
            SourceRepairNode,
            is_protected_test_path,
        )

        artifact = getattr(subtask, "_exec_critic_artifact", None)
        enforce = bool(getattr(subtask, "_exec_critic_enforce", False))
        if artifact is None or not working_dir:
            return None, None
        changed_paths = [
            fc.file_path
            for fc in list(output.file_changes) + list(output.failed_file_changes)
            if fc.file_path
        ]
        protected = sorted({path for path in changed_paths if is_protected_test_path(path)})
        if protected:
            reason = "source repair may not modify protected test files: " + ", ".join(protected)
            error = f"ExecCritic test protection rejected: {reason}"[:2000] if enforce else None
            return {
                "phase": "exec critic",
                "percent": 0,
                "exec_critic_status": "hard_fail",
                "exec_critic_passed": False,
                "exec_critic_enforced": enforce,
                "exec_critic_reason": reason[:500],
            }, error
        try:
            patch = await self._changed_patch(working_dir, output)
        except Exception:
            logger.debug("exec-critic patch read failed", exc_info=True)
            return None, None
        if patch is None:
            return {
                "phase": "exec critic",
                "percent": 0,
                "exec_critic_status": "ok",
                "exec_critic_passed": True,
                "exec_critic_enforced": enforce,
                "exec_critic_reason": "no changed source patch",
            }, None
        try:
            result = SourceRepairNode().repair(
                subtask.id,
                patch,
                test_patch=artifact.test_patch,
            )
        except ProtectedTestError as exc:
            reason = str(exc)[:500]
            error = f"ExecCritic test protection rejected: {reason}"[:2000] if enforce else None
            return {
                "phase": "exec critic",
                "percent": 0,
                "exec_critic_status": "hard_fail",
                "exec_critic_passed": False,
                "exec_critic_enforced": enforce,
                "exec_critic_reason": reason,
            }, error
        except Exception:
            logger.debug("exec-critic source repair failed", exc_info=True)
            return None, None
        error = None
        if enforce and not result.ok:
            error = f"ExecCritic source repair rejected: {result.reason}"[:2000]
        return {
            "phase": "exec critic",
            "percent": 0,
            "exec_critic_status": result.status,
            "exec_critic_passed": result.ok,
            "exec_critic_enforced": enforce,
            "exec_critic_reason": result.reason[:500],
        }, error

    def _verify_output_boundary(
        self,
        subtask: Subtask,
        output: AgentOutput,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Check changed files against the worker-side BoundaryContract (#7).

        Opt-in via ``UC_BOUNDARY_CONTRACT``. The contract is built from the
        PerceptionPass ``ImplementationSpec`` before execution; any changed
        path that is not ``editable`` is a violation. With
        ``UC_BOUNDARY_CONTRACT_ENFORCE`` the attempt fails; otherwise the
        result rides a ``subtask_progress`` event only. Unlisted paths are
        ``inspect_only`` (fail closed).
        """

        from ultimate_coders.agent.boundary_contract import (
            boundary_contract_enforce_enabled,
        )

        contract = getattr(subtask, "_boundary_contract", None)
        if contract is None:
            return None, None
        changed = [
            change.file_path
            for change in (
                list(output.file_changes) + list(output.failed_file_changes)
            )
            if getattr(change, "file_path", "")
        ]
        if not changed:
            return None, None
        violations = contract.violations(changed)
        enforce = boundary_contract_enforce_enabled()
        event: dict[str, Any] = {
            "phase": "boundary contract",
            "percent": 0,
            "boundary_version": int(contract.version),
            "boundary_editable": list(contract.editable_paths())[:12],
            "boundary_violations": [item.to_dict() for item in violations[:8]],
            "boundary_enforced": enforce,
        }
        if not violations:
            return event, None
        details = "; ".join(
            f"{item.path}:{item.role.value}" for item in violations[:5]
        )
        error = (
            f"Boundary contract rejected: {details}"[:2000] if enforce else None
        )
        return event, error

    async def _verify_output_dockerless(
        self,
        working_dir: str | None,
        output: AgentOutput,
    ) -> Any | None:
        """Run the deterministic V10 dockerless patch verifier for observability.

        Opt-in via ``UC_DOCKERLESS_VERIFIER``. The verifier never executes
        code: it scores signature compatibility, lock-release paths and
        boundary conditions from the changed-file diff. The worker currently
        supplies an empty ``repo_index`` and no call chain, so this is a
        patch-local signal, not an Oracle replacement; the report rides a
        ``subtask_progress`` event and never changes the subtask outcome.
        """

        from ultimate_coders.acceptance.dockerless_verifier import (
            DockerlessAgenticVerifier,
            dockerless_verifier_enabled,
        )

        if not dockerless_verifier_enabled() or not working_dir:
            return None
        patch = await self._changed_patch(working_dir, output)
        if patch is None:
            return None
        try:
            return DockerlessAgenticVerifier().verify(patch, repo_index={})
        except Exception:
            logger.debug(
                "dockerless verification failed for %s",
                output.summary[:80],
                exc_info=True,
            )
            return None

    async def _test_execution_event(
        self,
        working_dir: str | None,
        subtask: Subtask,
    ) -> dict[str, Any] | None:
        """Run a declared pytest command on HEAD and the working tree.

        Opt-in via ``UC_TEST_EXECUTION``. This is the observed counterpart to
        the declared acceptance scores: it reports real F2P/P2P data parsed
        from JUnit XML, never inferred values. A missing runner, non-pytest
        command, or timeout produces a diagnostic event, not a task failure.
        """

        from ultimate_coders.acceptance.test_execution import (
            run_test_delta,
            test_execution_enabled,
        )

        if not test_execution_enabled() or not working_dir:
            return None
        raw = subtask.agent_config.get("test_execution")
        if not isinstance(raw, dict):
            return None
        command = raw.get("command")
        if not command:
            return None
        enforce = bool(raw.get("enforce", False))
        timeout = raw.get("timeout_seconds", 120)
        try:
            delta = await asyncio.to_thread(
                run_test_delta,
                working_dir,
                command,
                timeout_seconds=float(timeout),
            )
        except Exception as exc:  # noqa: BLE001 - diagnostic, never fail the subtask
            return {
                "phase": "test execution",
                "percent": 0,
                "test_execution_status": "error",
                "test_execution_enforced": enforce,
                "test_execution_reason": f"{type(exc).__name__}: {exc}"[:500],
            }
        return {
            "phase": "test execution",
            "percent": 0,
            "test_execution_status": "ok",
            "test_execution_enforced": enforce,
            **delta.to_dict(),
        }

    @staticmethod
    def _test_execution_result_data(event: dict[str, Any] | None) -> dict[str, Any] | None:
        """Normalise a successful observed-test event for ``SubtaskResult``.

        The event uses ``test_execution_status`` so it does not collide with
        other progress fields.  The orchestrator's cumulative gate consumes a
        plain ``status`` + ``broken``/``f2p_tests`` measurement; an error event
        is "not measured" and must not become an empty (falsely clean) delta.
        """
        if not event or event.get("test_execution_status") != "ok":
            return None
        data = {**event, "status": "ok"}
        data.setdefault("f2p_tests", list(data.get("f2p") or []))
        data.setdefault("p2p_tests", list(data.get("p2p") or []))
        return data

    def _export_trajectory(
        self,
        subtask: Subtask,
        output: AgentOutput,
        *,
        success: bool,
        error: str,
    ) -> dict[str, Any] | None:
        """Append a TITO record when the provider supplied stable token ids.

        This is default-off and never reconstructs ids from token strings: the
        local harness only emits ``turn_tokens`` when the provider itself
        returned an integer token id with each log-probability.  Providers that
        expose only strings leave export inert.
        """

        if not trajectory_export_enabled() or not output.turn_tokens:
            return None
        directory = str(os.environ.get("UC_TRAJECTORY_EXPORT_DIR", "")).strip()
        if not directory:
            return None
        turns: list[TrajectoryTurn] = []
        for raw_turn in output.turn_tokens:
            token_ids: list[int] = []
            logprobs: list[float] = []
            for item in raw_turn:
                token_id = item.get("token_id")
                logprob = item.get("logprob")
                if not isinstance(token_id, int) or isinstance(token_id, bool):
                    continue
                if not isinstance(logprob, (int, float)) or not math.isfinite(float(logprob)):
                    continue
                token_ids.append(int(token_id))
                logprobs.append(float(logprob))
            if token_ids:
                turns.append(
                    TrajectoryTurn(
                        role="assistant",
                        token_ids=tuple(token_ids),
                        logprobs=tuple(logprobs),
                        loss_mask=tuple(1 for _ in token_ids),
                    )
                )
        if not turns:
            return None
        try:
            record = TrajectoryRecord(
                task_id=str(subtask.parent_id or subtask.id),
                subtask_id=str(subtask.id),
                attempt=int(getattr(subtask, "dispatch_retry_count", 0) or 0),
                outcome="succeeded" if success else "failed",
                turns=tuple(turns),
                created_at="",
                metadata={
                    "source": "local-harness",
                    "adapter": str(getattr(subtask, "_last_agent", "") or "local-harness"),
                    "error": (error or "")[:500],
                },
            )
            path = TrajectoryExporter(directory).write(record)
        except Exception as exc:  # pragma: no cover - exporter errors are diagnostic
            return {
                "phase": "trajectory export",
                "percent": 0,
                "trajectory_exported": False,
                "trajectory_error": f"{type(exc).__name__}: {exc}"[:500],
            }
        return {
            "phase": "trajectory export",
            "percent": 0,
            "trajectory_exported": bool(path),
            "trajectory_path": str(path or "")[:500],
            "trajectory_turns": len(turns),
        }

    @staticmethod
    def _test_execution_error(event: dict[str, Any] | None) -> str | None:
        """Return the enforced observed-test failure, if any.

        The observed producer is diagnostic by default.  A subtask opts into
        enforcement with ``agent_config["test_execution"]["enforce"] = true``;
        then missing data is a failure (we never turn "could not measure" into
        a pass) and any P2P regression blocks the subtask.
        """

        if not event or not event.get("test_execution_enforced"):
            return None
        status = str(event.get("test_execution_status") or "")
        if status != "ok":
            reason = str(event.get("test_execution_reason") or "no observed test data")
            return f"Test execution gate rejected: {status or 'error'}: {reason}"[:2000]
        broken = [str(test_id) for test_id in event.get("broken") or []]
        if broken:
            return f"Observed test regression: {', '.join(broken[:5])}"[:2000]
        return None

    async def _verify_output_process(
        self,
        working_dir: str | None,
        output: AgentOutput,
    ) -> Any | None:
        """Run the deterministic process review over changed test files.

        Opt-in via ``UC_PROCESS_VERIFIER_ENFORCE``.  The check compares the
        test file at the worktree's HEAD with its post-run content, so it
        catches deleted assertions and test bypasses before the subtask is
        reported as successful.  The report is returned for observability;
        callers decide whether to fail the result.
        """

        from ultimate_coders.architecture.process_verifier import (
            process_verifier_enabled,
            verify_process,
        )

        if not process_verifier_enabled() or not working_dir:
            return None
        changed = [
            fc.file_path
            for fc in output.file_changes
            if fc.file_path and _is_test_file(Path(fc.file_path))
        ]
        if not changed:
            return None
        root = Path(working_dir).resolve()
        before: dict[str, str] = {}
        after: dict[str, str] = {}
        for rel in dict.fromkeys(changed):
            path = Path(rel)
            if path.is_absolute():
                try:
                    path = path.resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
            target = (root / path).resolve()
            try:
                rel_safe = target.relative_to(root)
            except ValueError:
                continue
            key = rel_safe.as_posix()
            try:
                after[key] = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                after[key] = ""
            head_text = await self._git_show_head(root, key)
            if head_text is not None:
                before[key] = head_text
        if not after:
            return None
        return verify_process(before, after, test_paths=tuple(after))

    def _subagent_safety_gate(
        self,
        subtask: Subtask,
        group_steps: list[tuple[int, Any]],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Decide whether a parallel group may fan out under the safety barrier."""

        if (
            os.environ.get("UC_SUBAGENT_SAFETY_BARRIER", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return True, None
        try:
            from ultimate_coders._uc_core import PySubagentSafetyBarrier
        except (ImportError, AttributeError):
            logger.warning("UC_SUBAGENT_SAFETY_BARRIER is set but its binding is unavailable")
            return False, {
                "phase": "subagent safety barrier",
                "parallel_allowed": False,
                "folded_to_single": True,
                "reasons": ["subagent_safety_binding_unavailable"],
                "steps": [],
            }
        shared_raw = (
            (subtask.agent_config or {}).get("subagent_safety")
            if isinstance(subtask.agent_config, dict)
            else None
        )
        shared = dict(shared_raw) if isinstance(shared_raw, dict) else {}
        max_fanout = shared.get("max_fanout")
        try:
            if max_fanout is not None and (
                not isinstance(max_fanout, int)
                or isinstance(max_fanout, bool)
                or max_fanout <= 0
            ):
                raise ValueError("max_fanout must be a positive integer")
            barrier = PySubagentSafetyBarrier(max_fanout)
            ceiling_attr = getattr(barrier, "max_fanout", 8)
            fanout_ceiling = int(ceiling_attr() if callable(ceiling_attr) else ceiling_attr)
            actual_fan_out = len(group_steps) > 1
            ceiling_exceeded = actual_fan_out and len(group_steps) > fanout_ceiling
            step_results: list[dict[str, Any]] = []
            allowed_parallel = not ceiling_exceeded
            for step_index, step in group_steps:
                step_raw = (
                    (step.agent_config or {}).get("subagent_safety")
                    if isinstance(step.agent_config, dict)
                    else None
                )
                step_cfg = dict(step_raw) if isinstance(step_raw, dict) else {}
                merged = {**shared, **step_cfg}
                raw_fan_out = merged.get("fan_out", True)
                if not isinstance(raw_fan_out, bool):
                    raise ValueError("fan_out must be a boolean")
                decision = barrier.evaluate(
                    str(getattr(subtask, "id", "subtask")),
                    bool(merged.get("sensitive", False)),
                    bool(merged.get("reads_untrusted", False)),
                    str(merged.get("child_tier", "medium")),
                    str(merged.get("evidence_mode", "raw")),
                    # The group is actually fanned out with asyncio.gather.
                    # A caller cannot opt out of the compensation rule by
                    # declaring fan_out=false while still requesting a group.
                    actual_fan_out,
                    bool(merged.get("evidence_partitioned", False)),
                    bool(merged.get("external_verified", False)),
                    bool(merged.get("heterogeneous_error_diversity", False)),
                )
                straight = bool(decision.straight_through) and (
                    not actual_fan_out or raw_fan_out
                )
                allowed_parallel = allowed_parallel and straight
                reasons = [str(reason) for reason in decision.reasons]
                if actual_fan_out and not raw_fan_out:
                    reasons.append("fan_out_disabled")
                if ceiling_exceeded:
                    reasons.append("fanout_ceiling_exceeded")
                step_results.append(
                    {
                        "step_index": int(step_index),
                        "agent": str(getattr(step, "agent", "")),
                        "tier": str(merged.get("child_tier", "medium")),
                        "evidence_mode": str(merged.get("evidence_mode", "raw")),
                        "allowed": bool(decision.allowed)
                        and not ceiling_exceeded
                        and (not actual_fan_out or raw_fan_out),
                        "folded_to_single": bool(decision.folded_to_single),
                        "raw_evidence_required": bool(
                            decision.raw_evidence_required
                        ),
                        "reasons": list(dict.fromkeys(reasons))[:8],
                    }
                )
        except Exception as exc:
            logger.warning("subagent safety barrier evaluation failed: %s", exc)
            return False, {
                "phase": "subagent safety barrier",
                "parallel_allowed": False,
                "folded_to_single": True,
                "reasons": ["subagent_safety_evaluation_failed"],
                "steps": [],
            }
        reasons = sorted(
            {
                str(reason)
                for result in step_results
                for reason in result["reasons"]
            }
        )
        event = {
            "phase": "subagent safety barrier",
            "parallel_allowed": bool(allowed_parallel),
            "steps": step_results[:8],
            "reasons": reasons[:8],
            "folded_to_single": not bool(allowed_parallel),
        }
        return bool(allowed_parallel), event

    def _tenon_residency_gate(
        self,
        subtask: Subtask,
        group_steps: list[tuple[int, Any]],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Admit a parallel group only when Tenon materializes every step."""

        if (
            os.environ.get("UC_TENON_RESIDENCY", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return True, None
        shared_raw = (
            (subtask.agent_config or {}).get("tenon_residency")
            if isinstance(subtask.agent_config, dict)
            else None
        )
        shared = dict(shared_raw) if isinstance(shared_raw, dict) else {}
        raw_budget = shared.get(
            "budget_mb", os.environ.get("UC_TENON_BUDGET_MB")
        )
        try:
            budget_mb = int(raw_budget)
            if isinstance(raw_budget, bool) or budget_mb <= 0:
                raise ValueError("budget must be positive")
            oversubscription = float(
                shared.get(
                    "max_oversubscription",
                    os.environ.get("UC_TENON_MAX_OVERSUBSCRIPTION", "1.0"),
                )
            )
            if not math.isfinite(oversubscription) or oversubscription <= 0.0:
                raise ValueError("max_oversubscription must be positive")
        except (TypeError, ValueError):
            event = {
                "phase": "tenon residency",
                "parallel_allowed": False,
                "reason": "invalid or missing tenon budget",
            }
            logger.warning("Tenon residency gate: %s", event["reason"])
            return False, event
        try:
            from ultimate_coders._uc_core import PyTenonResidency
        except (ImportError, AttributeError):
            logger.warning("UC_TENON_RESIDENCY is set but its binding is unavailable")
            return False, {
                "phase": "tenon residency",
                "parallel_allowed": False,
                "reason": "tenon residency binding unavailable",
            }
        demands = []
        session_rows = []
        for step_index, step in group_steps:
            raw_memory = (
                (step.agent_config or {}).get("tenon_memory_mb")
                if isinstance(step.agent_config, dict)
                else None
            )
            if (
                not isinstance(raw_memory, int)
                or isinstance(raw_memory, bool)
                or raw_memory <= 0
            ):
                event = {
                    "phase": "tenon residency",
                    "parallel_allowed": False,
                    "reason": (
                        f"step {step_index} has missing or invalid tenon_memory_mb"
                    ),
                }
                logger.warning("Tenon residency gate: %s", event["reason"])
                return False, event
            session_id = f"{getattr(subtask, 'id', 'subtask')}:step:{step_index}"
            demands.append((session_id, "tool_call", int(raw_memory), int(step_index)))
            session_rows.append(
                {
                    "step_index": int(step_index),
                    "session_id": session_id,
                    "memory_mb": int(raw_memory),
                }
            )
        try:
            residency = PyTenonResidency(budget_mb, oversubscription)
            plan = residency.plan(demands)
            admitted = {str(item) for item in plan.admitted}
            allowed_parallel = all(session_id in admitted for session_id, *_ in demands)
            actions = {
                str(session_id): str(action)
                for session_id, action in plan.actions
            }
            for row in session_rows:
                row["action"] = actions.get(row["session_id"], "")
                row["admitted"] = row["session_id"] in admitted
        except Exception as exc:
            logger.warning("Tenon residency planning failed: %s", exc)
            return False, {
                "phase": "tenon residency",
                "parallel_allowed": False,
                "reason": "tenon residency planning failed",
            }
        event = {
            "phase": "tenon residency",
            "parallel_allowed": bool(allowed_parallel),
            "budget_mb": int(residency.budget_mb()),
            "max_oversubscription": float(residency.max_oversubscription()),
            "materialized_mb": int(plan.materialized_mb),
            "oversubscription": round(float(plan.oversubscription), 6),
            "rejected": [str(item) for item in plan.rejected][:8],
            "sessions": session_rows[:8],
        }
        return bool(allowed_parallel), event

    def _kv_metastability_gate(
        self,
        subtask: Subtask,
        group_steps: list[tuple[int, Any]],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Gate parallel fan-out on the prefix-cache KV admission plan."""

        if (
            os.environ.get("UC_KV_METASTABILITY", "").strip().lower()
            not in _VULN_GUARD_TRUTHY
        ):
            return True, None
        shared_raw = (
            (subtask.agent_config or {}).get("kv_metastability")
            if isinstance(subtask.agent_config, dict)
            else None
        )
        shared = dict(shared_raw) if isinstance(shared_raw, dict) else {}
        try:
            capacity_mb = float(
                shared.get(
                    "capacity_mb", os.environ.get("UC_KV_CAPACITY_MB", "")
                )
            )
            safety_ratio = float(
                shared.get(
                    "safety_ratio",
                    os.environ.get("UC_KV_SAFETY_RATIO", "0.8"),
                )
            )
            if (
                not math.isfinite(capacity_mb)
                or capacity_mb <= 0.0
                or not math.isfinite(safety_ratio)
                or safety_ratio <= 0.0
                or safety_ratio > 1.0
            ):
                raise ValueError("invalid capacity or safety ratio")
        except (TypeError, ValueError):
            event = {
                "phase": "kv metastability",
                "parallel_allowed": False,
                "reason": "invalid or missing kv capacity policy",
            }
            logger.warning("KV metastability gate: %s", event["reason"])
            return False, event
        try:
            from ultimate_coders._uc_core import PyKvMetastabilityBudgeter
        except (ImportError, AttributeError):
            logger.warning("UC_KV_METASTABILITY is set but its binding is unavailable")
            return False, {
                "phase": "kv metastability",
                "parallel_allowed": False,
                "reason": "kv metastability binding unavailable",
            }
        demands: list[tuple[str, float, int, int]] = []
        session_rows: list[dict[str, Any]] = []
        for step_index, step in group_steps:
            raw = (
                (step.agent_config or {}).get("kv_residency")
                if isinstance(step.agent_config, dict)
                else None
            )
            invalid = not isinstance(raw, dict)
            if not invalid:
                try:
                    resident = float(raw.get("resident_kv_mb"))
                    shared_prefix = int(raw.get("shared_prefix_tokens", 0))
                    priority = int(raw.get("priority", 0))
                    invalid = (
                        not math.isfinite(resident)
                        or resident <= 0.0
                        or shared_prefix < 0
                        or priority < 0
                        or priority > 255
                    )
                except (TypeError, ValueError):
                    invalid = True
            if invalid:
                event = {
                    "phase": "kv metastability",
                    "parallel_allowed": False,
                    "reason": (
                        f"step {step_index} has missing or invalid kv_residency"
                    ),
                }
                logger.warning("KV metastability gate: %s", event["reason"])
                return False, event
            session_id = f"{getattr(subtask, 'id', 'subtask')}:step:{step_index}"
            demands.append((session_id, resident, shared_prefix, priority))
            session_rows.append(
                {
                    "step_index": int(step_index),
                    "session_id": session_id,
                    "resident_kv_mb": resident,
                    "shared_prefix_tokens": shared_prefix,
                    "priority": priority,
                }
            )
        try:
            budgeter = PyKvMetastabilityBudgeter(capacity_mb, safety_ratio)
            incoming = demands[-1]
            plan = budgeter.plan(demands[:-1], incoming)
            admitted = {str(item) for item in plan.admitted}
            suspended = {str(item) for item in plan.suspended}
            rejected = None if plan.rejected is None else str(plan.rejected)
            allowed_parallel = rejected is None and all(
                row["session_id"] in admitted for row in session_rows
            )
            for row in session_rows:
                session_id = row["session_id"]
                if session_id == rejected:
                    status = "rejected"
                elif session_id in suspended:
                    status = "suspended"
                elif session_id in admitted:
                    status = "admitted"
                else:
                    status = "not_admitted"
                row["decision"] = status
        except Exception as exc:
            logger.warning("KV metastability planning failed: %s", exc)
            return False, {
                "phase": "kv metastability",
                "parallel_allowed": False,
                "reason": "kv metastability planning failed",
            }
        event = {
            "phase": "kv metastability",
            "parallel_allowed": bool(allowed_parallel),
            "capacity_mb": float(budgeter.capacity_mb()),
            "safety_ratio": float(budgeter.safety_ratio()),
            "limit_mb": float(budgeter.limit_mb()),
            "resident_mb": round(float(plan.resident_mb), 6),
            "saturated": bool(plan.saturated),
            "admitted": [str(item) for item in plan.admitted][:8],
            "suspended": [str(item) for item in plan.suspended][:8],
            "rejected": rejected,
            "sessions": session_rows[:8],
        }
        return bool(allowed_parallel), event

    async def _execute_steps(
        self,
        subtask: Subtask,
        working_dir: str | None,
        on_stdout_line: Any,
        context_block: str,
        cancel_key: tuple[str, str] | None = None,
    ) -> AgentOutput:
        """Run a subtask's ordered multi-agent workflow steps.

        Each step runs its configured agent (grok-build / claude-code / codex) with a
        prompt template. Templates support:
          {{prev_summary}} — previous step's AgentOutput.summary
          {{prev_files}}   — previous step's modified file paths (one/line)
          {{step<N>.summary}} / {{step<N>.files}} — any prior step by index

        Step 0 has no prev; {{prev_*}} resolves to empty for it. A failed
        step aborts the chain (unless abort_on_failure=False) and the
        subtask fails. The returned AgentOutput is the LAST step's output;
        file_changes are accumulated across all steps so the SubtaskResult
        reflects every file touched in the workflow.

        Steps with a non-empty ``parallel_group`` run concurrently via
        ``asyncio.gather`` (consecutive same-group steps form one group).
        Parallel-group steps MUST be read-only (disallowed_tools includes
        Edit, Write, Bash) or the subtask fails — this prevents worktree
        corruption from concurrent writes.
        """
        step_outputs: list[AgentOutput] = []
        all_file_changes: list[FileChange] = []
        all_commands_run: list[str] = []
        all_turn_likelihoods: list[float] = []
        all_turn_tokens: list[list[dict[str, Any]]] = []
        all_prefix_cache: list[dict[str, Any]] = []
        last_test_output = ""
        domain_steps: list[dict[str, Any]] = []
        failed_file_changes: list[FileChange] = []
        had_failed_step = False
        # T18 #668: one record per *executed* unit, in execution order. A step
        # skipped by its condition contributes nothing here (see
        # `_step_usage`), which is what makes a gap in `step_index` readable as
        # "that step did not run".
        step_usages: list[StepUsage] = []
        last_output: AgentOutput | None = None
        file_constraints_str = ", ".join(subtask.file_constraints) or "none"

        def _accumulate_step_telemetry(out: AgentOutput) -> None:
            nonlocal last_test_output
            if out.commands_run:
                all_commands_run.extend(out.commands_run)
            if out.test_output:
                last_test_output = out.test_output
            if out.turn_likelihoods:
                all_turn_likelihoods.extend(out.turn_likelihoods)
            if out.turn_tokens:
                all_turn_tokens.extend(out.turn_tokens)
            if out.prefix_cache:
                all_prefix_cache.extend(out.prefix_cache)

        # Group consecutive steps by parallel_group. A step with empty
        # parallel_group runs sequentially (current behavior). A run of
        # steps with the SAME non-empty parallel_group runs concurrently
        # via asyncio.gather. Non-consecutive same-group steps are
        # separate groups (simpler; documented).
        idx = 0
        total = len(subtask.steps)
        while idx < total:
            step = subtask.steps[idx]
            group = step.parallel_group

            if not group:
                # Sequential step — run directly via the shared helper.
                prev = step_outputs[-1] if step_outputs else None
                output = await self._run_single_step(
                    step,
                    idx,
                    total,
                    step_outputs,
                    prev,
                    context_block,
                    file_constraints_str,
                    subtask,
                    working_dir,
                    on_stdout_line,
                    cancel_key=cancel_key,
                    parallel_group=step.parallel_group or "",
                    parallel_step_count=1,
                )
                if output is None:
                    # Step was skipped (condition false) — no output appended.
                    idx += 1
                    continue
                step_outputs.append(output)
                _accumulate_step_telemetry(output)
                # T18 #668: collected here — *before* the abort check below —
                # so a step that failed and aborted the chain is still
                # attributed. It ran, so it spent.
                step_usages.append(_step_usage(idx, step.parallel_group or "", step.agent, output))
                if output.success:
                    all_file_changes.extend(output.file_changes)
                    if output.domain_result is not None:
                        domain_steps.append(
                            {"index": idx, "agent": step.agent, "result": output.domain_result}
                        )
                else:
                    had_failed_step = True
                    failed_file_changes.extend(output.file_changes)
                last_output = output

                if not output.success and (
                    step.abort_on_failure or not output.retryable or output.cleanup_pending
                ):
                    logger.warning(
                        "Workflow step %d failed (agent=%s), aborting chain for subtask %s",
                        idx + 1,
                        step.agent,
                        subtask.id[:8],
                    )
                    return AgentOutput(
                        summary=f"[step {idx + 1} ({step.agent}) failed] {output.summary}",
                        file_changes=all_file_changes,
                        token_usage=output.token_usage,
                        success=False,
                        retryable=output.retryable,
                        cleanup_pending=output.cleanup_pending,
                        stderr_tail=output.stderr_tail,
                        test_output=last_test_output,
                        tool_calls=output.tool_calls,
                        commands_run=all_commands_run,
                        turn_likelihoods=all_turn_likelihoods,
                        turn_tokens=all_turn_tokens,
                        prefix_cache=all_prefix_cache,
                        # T18 #668: the chain stopped early, but the units that
                        # DID run are still what this node spent — dropping them
                        # here would recreate the under-report on the failure
                        # path. Includes the failing step (collected above the
                        # abort check).
                        step_usages=step_usages,
                        had_failed_step=had_failed_step,
                        failed_file_changes=failed_file_changes,
                    )
                # abort_on_failure=False: log and continue to next step.
                if not output.success:
                    logger.warning(
                        "Workflow step %d failed but abort_on_failure=False; continuing chain",
                        idx + 1,
                    )
                idx += 1
                continue

            # Parallel group — collect all consecutive steps with the same group.
            group_steps: list[tuple[int, WorkflowStep]] = []
            while idx < total and subtask.steps[idx].parallel_group == group:
                group_steps.append((idx, subtask.steps[idx]))
                idx += 1

            # VALIDATE: every step in a parallel group MUST be read-only.
            # disallowed_tools must include Edit, Write, and Bash. This is
            # the worktree-conflict mitigation — read-only steps don't
            # mutate the shared worktree. A write-capable step in a group
            # is a hard error (subtask fails).
            required_disallowed = {"Edit", "Write", "Bash"}
            for step_idx, gs in group_steps:
                base_cfg = self._resolve_agent_config(subtask) or {}
                merged_cfg = {**base_cfg, **gs.agent_config}
                from ultimate_coders.inference.agent import InferenceInfraAgent

                if InferenceInfraAgent.requires_workspace(merged_cfg):
                    return AgentOutput(
                        success=False,
                        retryable=False,
                        summary="Mutating inference steps cannot share a parallel workspace",
                        file_changes=all_file_changes,
                        test_output=last_test_output,
                        commands_run=all_commands_run,
                        turn_likelihoods=all_turn_likelihoods,
                        turn_tokens=all_turn_tokens,
                        prefix_cache=all_prefix_cache,
                        step_usages=step_usages,
                        had_failed_step=had_failed_step,
                        failed_file_changes=failed_file_changes,
                    )
                disallowed = set(merged_cfg.get("disallowed_tools", []) or [])
                missing = required_disallowed - disallowed
                if missing:
                    missing_str = ", ".join(sorted(missing))
                    logger.error(
                        "Workflow step %d parallel_group='%s' must be read-only "
                        "(disallowed_tools must include Edit, Write, Bash); missing: %s",
                        step_idx + 1,
                        group,
                        missing_str,
                    )
                    return AgentOutput(
                        summary=(
                            f"[step {step_idx + 1} parallel_group='{group}' "
                            f"must be read-only (disallowed_tools must include "
                            f"Edit, Write, Bash)]"
                        ),
                        file_changes=all_file_changes,
                        success=False,
                        test_output=last_test_output,
                        commands_run=all_commands_run,
                        turn_likelihoods=all_turn_likelihoods,
                        turn_tokens=all_turn_tokens,
                        prefix_cache=all_prefix_cache,
                        step_usages=step_usages,
                        had_failed_step=had_failed_step,
                        failed_file_changes=failed_file_changes,
                    )

            parallel_allowed, safety_event = self._subagent_safety_gate(
                subtask, group_steps
            )
            if safety_event is not None:
                await self._emit_step_event(
                    subtask, "subtask_progress", **safety_event
                )
            residency_allowed, residency_event = self._tenon_residency_gate(
                subtask, group_steps
            )
            if residency_event is not None:
                await self._emit_step_event(
                    subtask, "subtask_progress", **residency_event
                )
            parallel_allowed = parallel_allowed and residency_allowed
            kv_allowed, kv_event = self._kv_metastability_gate(subtask, group_steps)
            if kv_event is not None:
                await self._emit_step_event(subtask, "subtask_progress", **kv_event)
            parallel_allowed = parallel_allowed and kv_allowed

            # All steps in the group share the SAME prev (last output before
            # the group). They do NOT see each other's outputs mid-group.
            prev = step_outputs[-1] if step_outputs else None

            # Run all steps in the group concurrently. Each step's
            # condition/retry/event logic runs inside _run_single_step.
            # We pass a snapshot of step_outputs (copy) so concurrent
            # steps don't see each other's mid-flight mutations.
            prev_snapshot = list(step_outputs)
            group_size = len(group_steps)
            if parallel_allowed:
                results = await asyncio.gather(
                    *[
                        self._run_single_step(
                            gs,
                            si,
                            total,
                            prev_snapshot,
                            prev,
                            context_block,
                            file_constraints_str,
                            subtask,
                            working_dir,
                            on_stdout_line,
                            cancel_key=cancel_key,
                            parallel_group=group,
                            parallel_step_count=group_size,
                        )
                        for si, gs in group_steps
                    ]
                )
            else:
                results = []
                for si, gs in group_steps:
                    results.append(
                        await self._run_single_step(
                            gs,
                            si,
                            total,
                            prev_snapshot,
                            prev,
                            context_block,
                            file_constraints_str,
                            subtask,
                            working_dir,
                            on_stdout_line,
                            cancel_key=cancel_key,
                            parallel_group=group,
                            parallel_step_count=1,
                        )
                    )

            # Collect outputs in order. Skipped steps (condition false)
            # return None — they don't contribute to step_outputs. A
            # condition parse error returns success=False (subtask fails).
            group_failed = False
            failed_output: AgentOutput | None = None
            for i, (si, gs) in enumerate(group_steps):
                output = results[i]
                if output is None:
                    continue
                step_outputs.append(output)
                _accumulate_step_telemetry(output)
                # T18 #668: one record per group MEMBER — a parallel group of N
                # produces N entries and deliberately no group-level total,
                # because a sum would make the members mutually unattributable
                # (same reason the chain's own usage is never collapsed).
                # Collected before the abort check so a failing member is
                # attributed too.
                step_usages.append(_step_usage(si, group, gs.agent, output))
                if output.success:
                    all_file_changes.extend(output.file_changes)
                    if output.domain_result is not None:
                        domain_steps.append(
                            {"index": si, "agent": gs.agent, "result": output.domain_result}
                        )
                else:
                    had_failed_step = True
                    failed_file_changes.extend(output.file_changes)
                last_output = output
                if not output.success and (
                    gs.abort_on_failure or not output.retryable or output.cleanup_pending
                ):
                    group_failed = True
                    failed_output = output
                    logger.warning(
                        "Workflow step %d failed (agent=%s, parallel_group=%s), "
                        "aborting chain for subtask %s",
                        si + 1,
                        gs.agent,
                        group,
                        subtask.id[:8],
                    )
                    break

            if group_failed and failed_output is not None:
                return AgentOutput(
                    summary=f"[step failed in parallel_group='{group}'] {failed_output.summary}",
                    file_changes=all_file_changes,
                    token_usage=failed_output.token_usage,
                    success=False,
                    retryable=failed_output.retryable,
                    cleanup_pending=failed_output.cleanup_pending,
                    stderr_tail=failed_output.stderr_tail,
                    test_output=last_test_output,
                    tool_calls=failed_output.tool_calls,
                    commands_run=all_commands_run,
                    turn_likelihoods=all_turn_likelihoods,
                    turn_tokens=all_turn_tokens,
                    prefix_cache=all_prefix_cache,
                    # T18 #668: same as the sequential abort — the members that
                    # ran before the failing one keep their records. Members of
                    # this group that the `break` skipped over were never
                    # collected, exactly as they were never appended to
                    # `step_outputs` (pre-existing behaviour, not new here).
                    step_usages=step_usages,
                    had_failed_step=had_failed_step,
                    failed_file_changes=failed_file_changes,
                )

        # All steps completed (or non-aborting failures). Return the last
        # step's output, with file_changes merged across the whole chain.
        if last_output is None:
            # ponytail: empty steps list shouldn't reach here (caller guards),
            # but fail safely rather than crash.
            return AgentOutput(
                summary="Workflow had no steps",
                file_changes=[],
                success=False,
                # T18 #668: deliberately left empty rather than filled with a
                # synthetic entry — no unit ran, so there is nothing to
                # attribute (the same rule that keeps `usage` at `None` when
                # nothing was reported).
                step_usages=[],
            )
        # T15 #660 note: every return in this chain forwards ONE step's usage
        # (`last_output` here, the failing step on the two abort paths above).
        # It is deliberately NOT summed: a workflow can run several adapters, so
        # a single collapsed block would make both the number and its `source`
        # unattributable.
        #
        # T18 #668 superseded the tail of that note. It used to read: "Per-step
        # usage belongs on per-step events; until that exists this is an
        # under-report of a multi-step chain, not a total." The under-report was
        # real, and `step_usages` below is where the per-step detail now lives —
        # on the terminal event's `payload.steps[]`, not on separate events (#666
        # ruled out the N-events / new-event-type shapes precisely because both
        # would have to re-answer whether a fenced late result refuses them too).
        # The node-level fields still carry one step's numbers: that is
        # deliberate and unchanged, because making them the sum would break
        # comparability with historical rows and re-open the "exactly once"
        # argument `commit_once` settles structurally. `payload.steps[]` is what
        # makes the shortfall readable instead.
        return AgentOutput(
            summary=last_output.summary,
            domain_result={"steps": domain_steps} if domain_steps else None,
            file_changes=all_file_changes,
            token_usage=last_output.token_usage,
            # Ordinary chains keep last-step success, including a non-aborting
            # earlier failure. Explicit review fail-closed uses had_failed_step
            # and failed_file_changes in _execute_in_sandbox.
            success=last_output.success,
            retryable=last_output.retryable,
            cleanup_pending=last_output.cleanup_pending,
            stderr_tail=last_output.stderr_tail,
            test_output=last_test_output,
            tool_calls=last_output.tool_calls,
            commands_run=all_commands_run,
            turn_likelihoods=all_turn_likelihoods,
            turn_tokens=all_turn_tokens,
            prefix_cache=all_prefix_cache,
            step_usages=step_usages,
            had_failed_step=had_failed_step,
            failed_file_changes=failed_file_changes,
        )

    def _reanchor_step_prompt(
        self,
        rendered: str,
        subtask: Subtask,
        prev: AgentOutput | None,
        idx: int,
    ) -> str:
        """Re-anchor the original issue after a lossy step hand-off (#56).

        Workflow steps thread only ``prev_summary`` (or an indexed summary),
        so every boundary after step 0 is lossy.  With
        ``UC_DECOMPOSITION_TAX_CONTROLLER`` set, append the controller's
        bounded original-issue block instead of trusting the summary alone.
        The routing half of the controller is not used: these steps are
        explicit user configuration, not a pipeline the worker may collapse.
        """
        if idx == 0 or prev is None:
            return rendered
        from ultimate_coders.agent.decomposition_tax_controller import (
            decomposition_tax_enabled,
            reground_after_lossy_stage,
        )

        if not decomposition_tax_enabled():
            return rendered
        original = (subtask.user_request or subtask.description or "").strip()
        downstream = (prev.summary or "").strip()
        if not original or not downstream:
            return rendered
        block = reground_after_lossy_stage(
            original,
            downstream,
            f"step {idx}",
        )
        return f"{rendered}\n\n{block}"

    def _chain_audit(
        self,
        subtask: Subtask,
        output: AgentOutput,
    ) -> dict[str, Any] | None:
        """Audit a patch against the subtask's minimum-change boundary (#67)."""

        from ultimate_coders.agent.chain_editor import (
            BugScope,
            ChainEditor,
            ChainPatch,
            Edit,
            chain_editor_enabled,
        )

        if not chain_editor_enabled() or not subtask.file_constraints:
            return None
        edits: list[Edit] = []
        for change in output.file_changes:
            added = sum(
                1
                for line in (change.diff or "").splitlines()
                if line.startswith("+") and not line.startswith("+++")
            )
            removed = sum(
                1
                for line in (change.diff or "").splitlines()
                if line.startswith("-") and not line.startswith("---")
            )
            if added or removed:
                edits.append(
                    Edit(
                        path=change.file_path,
                        symbol="",
                        added_lines=added,
                        removed_lines=removed,
                    )
                )
        if not edits:
            return None
        try:
            scope = BugScope(
                bug_id=subtask.id,
                paths=tuple(subtask.file_constraints),
            )
            patch = ChainPatch(bug_id=subtask.id, edits=tuple(edits))
            sanitized = ChainEditor().sanitize(patch, scope)
        except ValueError:
            return None
        if not sanitized.clean:
            logger.warning(
                "Chain audit for subtask %s: overshoot_lines=%d stripped=%s",
                subtask.id[:8],
                sanitized.overshoot_lines,
                [edit.path for edit in sanitized.stripped],
            )
        return {
            "clean": sanitized.clean,
            "kept_lines": sanitized.kept_lines,
            "overshoot_lines": sanitized.overshoot_lines,
            "overshoot_ratio": sanitized.overshoot_ratio,
            "stripped_paths": [edit.path for edit in sanitized.stripped],
            "required_missing": list(sanitized.required_missing),
            "survival": sanitized.survival,
        }

    def _merge_chain_audit(
        self,
        subtask: Subtask,
        output: AgentOutput,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if payload is not None and not isinstance(payload, dict):
            return payload
        audit = self._chain_audit(subtask, output)
        if audit is None:
            return payload
        merged = dict(payload or {})
        merged["chain_audit"] = audit
        return merged

    async def _reponorm_audit(
        self,
        working_dir: str,
        subtask: Subtask,
        output: AgentOutput,
    ) -> dict[str, Any] | None:
        """Audit the changed patch against authored RepoNorm rules (#46)."""

        from ultimate_coders.search.reponorm_compliance import (
            NormCategory,
            NormPackage,
            NormRule,
            NormSeverity,
            RepoNormCompliance,
            reponorm_compliance_enabled,
        )

        if not reponorm_compliance_enabled():
            return None
        raw_rules = os.environ.get("UC_REPONORM_RULES_JSON", "").strip()
        if not raw_rules:
            return None
        try:
            parsed = json.loads(raw_rules)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, list):
            return None
        rules: list[NormRule] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            try:
                rules.append(
                    NormRule(
                        rule_id=str(item["rule_id"]),
                        category=NormCategory(str(item["category"])),
                        text=str(item["text"]),
                        severity=NormSeverity(str(item.get("severity", "required"))),
                        forbidden_pattern=str(item.get("forbidden_pattern", "")),
                        required_pattern=str(item.get("required_pattern", "")),
                    )
                )
            except (KeyError, ValueError):
                continue
        if not rules:
            return None
        patch = await self._changed_patch(working_dir, output)
        if not patch:
            return None
        package = NormPackage(
            repo=os.path.basename(working_dir.rstrip("/\\")) or "repo",
            rules=tuple(rules),
        )
        report = RepoNormCompliance().audit(
            patch,
            package,
            changed_paths=tuple(
                change.file_path for change in output.file_changes if change.file_path
            ),
        )
        return report.to_dict()

    def _merge_reponorm_audit(
        self,
        payload: dict[str, Any] | None,
        report: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if report is None:
            return payload
        if payload is not None and not isinstance(payload, dict):
            return payload
        merged = dict(payload or {})
        merged["reponorm"] = report
        return merged

    def _codespec_audit(
        self,
        subtask: Subtask,
        output: AgentOutput,
    ) -> dict[str, Any] | None:
        """Check declared file coverage against a compiled CodeSpec (#73)."""

        from ultimate_coders.agent.codespec_compiler import (
            CodeSpecCompiler,
            ComponentEvidence,
            Requirement,
            codespec_compiler_enabled,
        )

        if not codespec_compiler_enabled() or not subtask.file_constraints:
            return None
        paths = tuple(dict.fromkeys(path for path in subtask.file_constraints if path))
        if not paths:
            return None
        requirements = [
            Requirement(
                id=f"{subtask.id}:{index}",
                component=path,
                behavior=subtask.description,
            )
            for index, path in enumerate(paths)
        ]
        evidence = [
            ComponentEvidence(component=path, path=path) for path in paths
        ]
        compiler = CodeSpecCompiler()
        spec = compiler.compile(requirements, evidence)
        touched = tuple(
            change.file_path for change in output.file_changes if change.file_path
        )
        report = compiler.validate(spec, touched_components=touched)
        return {
            "complete": spec.complete,
            "consistent": report.consistent,
            "gaps": [gap.to_dict() for gap in report.gaps],
        }

    def _merge_codespec_audit(
        self,
        subtask: Subtask,
        output: AgentOutput,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if payload is not None and not isinstance(payload, dict):
            return payload
        audit = self._codespec_audit(subtask, output)
        if audit is None:
            return payload
        merged = dict(payload or {})
        merged["codespec"] = audit
        return merged

    def _with_foresight_tests(
        self,
        subtask: Subtask,
        output: AgentOutput,
    ) -> dict[str, Any] | None:
        """Attach deterministic anticipation tests for changed functions (#45)."""

        from ultimate_coders.acceptance.foresight_residual_auditor import (
            ForesightSynthesizer,
            foresight_residual_auditor_enabled,
        )

        if not foresight_residual_auditor_enabled():
            return output.domain_result
        if output.domain_result is not None and not isinstance(output.domain_result, dict):
            return output.domain_result
        functions: list[str] = []
        for change in output.file_changes:
            for line in (change.diff or "").splitlines():
                if not line.startswith("+") or line.startswith("+++"):
                    continue
                match = re.match(
                    r"\s*(?:pub\s+)?(?:async\s+)?(?:def|fn)\s+([A-Za-z_]\w*)",
                    line[1:],
                )
                if match and match.group(1) not in functions:
                    functions.append(match.group(1))
        if not functions:
            return output.domain_result
        issue_text = f"{subtask.user_request}\n{subtask.description}".lower()
        terms = tuple(
            dict.fromkeys(re.findall(r"[a-z_][a-z0-9_.-]{3,}", issue_text))
        )[:20]
        tests = ForesightSynthesizer().synthesize(tuple(functions), terms)
        if not tests:
            return output.domain_result
        payload = dict(output.domain_result or {})
        payload["foresight_tests"] = [test.to_dict() for test in tests]
        return payload

    async def _residual_audit_block(
        self,
        subtask: Subtask,
        context_block: str,
        working_dir: str | None,
    ) -> str:
        """Prepend the #45 zero-trust residual audit to the agent context.

        A workspace inherited from a previous attempt can carry dirty files
        that encode the earlier misunderstanding.  With
        ``UC_FORESIGHT_RESIDUAL_AUDITOR`` set, the worker labels those files
        ``UNVERIFIED_RESIDUAL_TAINT`` and tells the agent to re-derive the
        change from the issue instead of accepting the inherited diff.
        """
        from ultimate_coders.acceptance.foresight_residual_auditor import (
            UNVERIFIED_RESIDUAL_TAINT,
            ForesightAuditor,
            ResidualFile,
            ResidualWorkspace,
            foresight_residual_auditor_enabled,
        )

        if not foresight_residual_auditor_enabled() or not working_dir:
            return context_block
        root = Path(working_dir).resolve()
        dirty_paths = await self._dirty_workspace_paths(root)
        if not dirty_paths:
            return context_block
        files: list[ResidualFile] = []
        for rel in dirty_paths[:50]:
            target = (root / rel).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            try:
                content = target.read_text(encoding="utf-8", errors="replace")[:4000]
            except OSError:
                content = ""
            files.append(ResidualFile(path=rel, content=content, dirty=True))
        if not files:
            return context_block
        issue_text = f"{subtask.user_request}\n{subtask.description}".lower()
        terms = tuple(
            dict.fromkeys(
                match
                for match in re.findall(r"[a-z_][a-z0-9_.-]{3,}", issue_text)
                if match
            )
        )[:20]
        workspace = ResidualWorkspace(
            attempt_id=f"{subtask.id}:{subtask.dispatch_retry_count}",
            files=tuple(files),
        )
        audit = ForesightAuditor().audit(workspace, terms)
        if not audit.requires_reanchor:
            return context_block
        lines = [
            "## Residual workspace audit (#45)",
            (
                f"{len(audit.tainted)} inherited dirty file(s) are "
                f"{UNVERIFIED_RESIDUAL_TAINT}."
            ),
            (
                "Re-derive the change from the original issue and verify these "
                "paths independently; do not accept the previous diff."
            ),
        ]
        for taint in audit.tainted[:20]:
            lines.append(f"- {taint.path}")
        if audit.coverage_gap:
            lines.append(
                "Issue coverage missing from the inherited files: "
                + ", ".join(audit.coverage_gap[:10])
            )
        logger.warning(
            "Residual audit for subtask %s: %s",
            subtask.id[:8],
            audit.reason,
        )
        return self._append_bounded_section(context_block, "\n".join(lines), 20000)

    async def _dirty_workspace_paths(self, root: Path) -> list[str]:
        """Return git-dirty paths (tracked and untracked), bounded and safe."""

        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "status",
                "--porcelain",
                "--untracked-files=all",
                cwd=str(root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
        except OSError:
            return []
        if proc.returncode != 0:
            return []
        paths: list[str] = []
        for line in out.decode("utf-8", errors="replace").splitlines():
            if len(line) < 4:
                continue
            status = line[:2]
            raw = line[3:].strip()
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1]
            raw = raw.strip('"')
            if not raw or status.strip() == "D":
                continue
            paths.append(raw)
        return paths

    async def _run_single_step(
        self,
        step: WorkflowStep,
        idx: int,
        total: int,
        step_outputs: list[AgentOutput],
        prev: AgentOutput | None,
        context_block: str,
        file_constraints_str: str,
        subtask: Subtask,
        working_dir: str | None,
        on_stdout_line: Any,
        cancel_key: tuple[str, str] | None = None,
        parallel_group: str = "",
        parallel_step_count: int = 1,
    ) -> AgentOutput | None:
        """Run a single workflow step: render → condition → retry → execute → emit.

        Shared by both the sequential path and the parallel-group path in
        ``_execute_steps``. Returns the step's ``AgentOutput``, or ``None``
        if the step was skipped (condition evaluated to false).

        This helper does NOT append to ``step_outputs`` — the caller is
        responsible for appending the result (so parallel groups can
        collect outputs after gather completes, avoiding mid-flight list
        mutation).

        ``parallel_group`` / ``parallel_step_count`` are emitted in every
        step event so consumers can distinguish concurrent from sequential
        steps and show a "N parallel" indicator. Empty group + count 1 =
        sequential (backward compatible).
        """
        rendered = self._render_step_prompt(
            step.prompt,
            idx,
            step_outputs,
            prev,
            context_block,
            file_constraints_str,
        )
        rendered = self._reanchor_step_prompt(rendered, subtask, prev, idx)
        # Step templates opt into dependency context with {{context}}. An
        # explicit review still has to see the verdict contract when the
        # template omits that placeholder. Single-agent execution prepends
        # the same block unconditionally.
        if "review" in subtask.required_capabilities and REVIEW_INSTRUCTIONS not in rendered:
            prefix = context_block.strip()
            if prefix:
                rendered = f"{prefix}\n\n{rendered}"

        # ponytail: per-step agent_config override — merge step config over
        # the subtask-level resolved config (step wins on conflict).
        base_cfg = self._resolve_agent_config(subtask) or {}
        merged_cfg = self._config_with_agent_profile(
            subtask, {**base_cfg, **step.agent_config}
        ) or None
        if step.agent in ("local-harness", "local-llm"):
            merged_cfg = {
                **(merged_cfg or {}),
                **self._drift_hints(subtask),
                **self._radio_hints(subtask),
                **self._trajectory_hints(),
                **(getattr(subtask, "_credential_env", {}) or {}),
            }
        if step.agent in ("metainfer", "inference-infra"):
            merged_cfg = {
                **(merged_cfg or {}),
                "uc_execution": {
                    "graph_id": subtask.parent_id,
                    "node_id": subtask.id,
                    "attempt_id": subtask.dispatch_retry_count,
                    "step_index": idx,
                },
            }
            state = await self._domain_state()
            merged_cfg["_uc_runtime_state_dir"] = str(state.path.parent)
            if self._workspace_manager:
                merged_cfg["_uc_workspace_owner"] = await self._workspace_manager.runner_owner(
                    working_dir
                )

        logger.info(
            "Workflow step %d/%d (subtask %s): agent=%s",
            idx + 1,
            total,
            subtask.id[:8],
            step.agent,
        )
        percent = int(100 * idx / total) if total else 0

        # Condition evaluation: skip this step if the expression is false.
        # Empty condition = always run (backward compat). Parse error →
        # subtask fails with a clear message (never silently run/skip).
        if step.condition:
            try:
                should_run = evaluate(step.condition, prev)
            except ConditionError as e:
                logger.error(
                    "Workflow step %d condition parse error: %s",
                    idx + 1,
                    e,
                )
                return AgentOutput(
                    summary=f"[step {idx + 1} condition parse error] {e}",
                    file_changes=[],
                    success=False,
                )
            if not should_run:
                logger.info(
                    "Workflow step %d/%d skipped (condition false): %s",
                    idx + 1,
                    total,
                    step.condition,
                )
                await self._emit_step_event(
                    subtask,
                    "subtask_progress",
                    phase=f"step {idx + 1}/{total}: {step.agent} (skipped)",
                    percent=percent,
                    step_index=idx,
                    step_total=total,
                    step_agent=step.agent,
                    step_status="skipped",
                    step_summary=step.condition[:200],
                    parallel_group=parallel_group,
                    parallel_step_count=parallel_step_count,
                )
                return None

        await self._emit_step_event(
            subtask,
            "subtask_progress",
            phase=f"step {idx + 1}/{total}: {step.agent}",
            percent=percent,
            step_index=idx,
            step_total=total,
            step_agent=step.agent,
            step_status="started",
            parallel_group=parallel_group,
            parallel_step_count=parallel_step_count,
        )
        # Retry loop: attempt up to 1 + retry_count times. Only retry on
        # failure (output.success is False). Between retries, sleep
        # retry_delay_ms/1000 seconds (0 = immediate). Emit a "retrying"
        # event before each retry sleep so observers can track attempts.
        max_attempts = 1 + max(0, step.retry_count)
        output: AgentOutput | None = None
        for attempt in range(max_attempts):
            output = await self._sandbox_manager.execute(
                rendered,
                working_dir=working_dir,
                on_stdout_line=on_stdout_line,
                subtask_config=merged_cfg,
                agent=step.agent,
                cancel_key=cancel_key,
            )
            if (
                output.success
                or not output.retryable
                or output.cleanup_pending
                or attempt == max_attempts - 1
            ):
                break
            # Failed and retries remain — emit retrying event + sleep.
            await self._emit_step_event(
                subtask,
                "subtask_progress",
                phase=f"step {idx + 1}/{total}: {step.agent}",
                percent=percent,
                step_index=idx,
                step_total=total,
                step_agent=step.agent,
                step_status="retrying",
                retry_attempt=attempt + 1,
                step_summary=output.summary[:200],
                parallel_group=parallel_group,
                parallel_step_count=parallel_step_count,
            )
            if step.retry_delay_ms > 0:
                await asyncio.sleep(step.retry_delay_ms / 1000)
        assert output is not None  # loop runs at least once

        # Only accumulate file changes from successful steps — a failed
        # step's partial edits are not a reliable result. ponytail: avoid
        # reporting partial work as applied when a later step succeeds.
        # NOTE: file_changes accumulation is done by the CALLER, not here.
        await self._emit_step_event(
            subtask,
            "subtask_progress",
            phase=f"step {idx + 1}/{total}: {step.agent}",
            percent=int(100 * (idx + 1) / total) if total else 0,
            step_index=idx,
            step_total=total,
            step_agent=step.agent,
            step_status="completed" if output.success else "failed",
            step_summary=output.summary[:200],
            parallel_group=parallel_group,
            parallel_step_count=parallel_step_count,
        )
        return output

    # Truncation limits for {{prev_outputs_json}} / {{stepN.outputs_json}}.
    # Keeps the JSON blob from blowing the agent's context window.
    _ARTIFACT_SUMMARY_MAX = 2000
    _ARTIFACT_STDERR_MAX = 1000
    _ARTIFACT_DIFF_MAX = 1000
    _ARTIFACT_TOOL_CALLS_MAX = 50

    @staticmethod
    def _output_to_json(out: AgentOutput | None) -> str:
        """Serialize an AgentOutput to a compact JSON string for prompt injection.

        Exposes summary, success, file_changes, stderr_tail, and tool_calls —
        everything a downstream agent needs to reason about the prior step's
        result. ``token_usage`` is omitted (cost/billing detail irrelevant to
        the next agent). Large fields are truncated for prompt safety.
        Returns ``"{}"`` when ``out`` is None (step 0, no predecessor).
        """
        if out is None:
            return "{}"
        fc_list = []
        for fc in out.file_changes:
            fc_list.append(
                {
                    "file_path": fc.file_path,
                    "change_type": fc.change_type.value if fc.change_type else "modified",
                    "diff": (fc.diff or "")[: Worker._ARTIFACT_DIFF_MAX],
                }
            )
        payload: dict[str, object] = {
            "summary": (out.summary or "")[: Worker._ARTIFACT_SUMMARY_MAX],
            "success": out.success,
            "file_changes": fc_list,
            "stderr_tail": (out.stderr_tail or "")[: Worker._ARTIFACT_STDERR_MAX],
            "tool_calls": (out.tool_calls or [])[: Worker._ARTIFACT_TOOL_CALLS_MAX],
        }
        # PROBE (#70): a failed step hands the next agent an anchored diagnosis
        # and bounded recovery actions instead of a bare stderr tail. Imported
        # lazily so enabling the adapter never affects worker start-up.
        if not out.success:
            from ultimate_coders.agent.probe_brief import failure_brief, probe_brief_enabled

            brief = failure_brief(out) if probe_brief_enabled() else None
            if brief is not None:
                payload["failure_diagnosis"] = brief
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

    def _render_step_prompt(
        self,
        template: str,
        idx: int,
        step_outputs: list[AgentOutput],
        prev: AgentOutput | None,
        context_block: str,
        file_constraints_str: str,
    ) -> str:
        """Render a step prompt template, injecting prior-step outputs.

        Supported variables:
          {{prev_summary}} — previous step's summary (empty for step 0)
          {{prev_files}}   — previous step's modified file paths, one/line
          {{prev_outputs_json}} — previous step's full AgentOutput as JSON
                                   (summary, success, file_changes,
                                   stderr_tail, tool_calls; truncated).
                                   ``"{}"`` for step 0 (no predecessor).
          {{stepN.summary}} / {{stepN.files}} — step N's output (N < idx)
          {{stepN.outputs_json}} — step N's full AgentOutput as JSON (same
                                    shape as {{prev_outputs_json}}).
          {{context}}      — the subtask-level context_block
          {{file_constraints}} — comma-joined file_constraints
        """

        def _files(out: AgentOutput) -> str:
            return "\n".join(fc.file_path for fc in out.file_changes)

        prev_summary = prev.summary if prev else ""
        prev_files = _files(prev) if prev else ""
        prev_json = self._output_to_json(prev)

        rendered = template
        rendered = rendered.replace("{{prev_summary}}", prev_summary)
        rendered = rendered.replace("{{prev_files}}", prev_files)
        rendered = rendered.replace("{{prev_outputs_json}}", prev_json)
        rendered = rendered.replace("{{context}}", context_block or "")
        rendered = rendered.replace("{{file_constraints}}", file_constraints_str)

        # {{stepN.summary}} / {{stepN.files}} / {{stepN.outputs_json}} for any
        # prior step. ponytail: f-string {{ → literal {, so "{{{{...}}}}" yields
        # the double-brace token "{{stepN.summary}}" that templates use.
        for n in range(idx):
            if n < len(step_outputs):
                so = step_outputs[n]
                so_json = self._output_to_json(so)
                rendered = rendered.replace(
                    f"{{{{step{n}.summary}}}}",
                    so.summary,
                )
                rendered = rendered.replace(
                    f"{{{{step{n}.files}}}}",
                    _files(so),
                )
                rendered = rendered.replace(
                    f"{{{{step{n}.outputs_json}}}}",
                    so_json,
                )

        return rendered

    async def _broadcast_file_changes(
        self,
        subtask: Subtask,
        result: SubtaskResult,
        workspace_handle: WorkspaceHandle | None = None,
    ) -> None:
        """Broadcast file change events via NATS for distributed state sync.

        Each modified file gets a FileChangeEvent published to
        ``uc.file.changed`` so all workers and the orchestrator
        can track real-time file modifications. The event carries the
        new file content so the gateway can incrementally re-index
        without filesystem access to this worker's worktree.
        """
        if not result.modified_files or not self.nats_publisher:
            return

        # Workers use the subtask's project_id as the gateway repo_id.
        repo_id = subtask.project_id or getattr(
            getattr(self, "current_task", None), "project_id", ""
        )
        # Base path for reading the post-edit file content. Only available
        # while the workspace (worktree) is still active.
        base_path = ""
        if workspace_handle and workspace_handle.worktree_path:
            base_path = workspace_handle.worktree_path
        elif workspace_handle and workspace_handle.project_path:
            base_path = workspace_handle.project_path

        # ponytail: F64 — NATS default max_payload is 1MB; a sandbox may edit
        # 500MB files. Reading/embedding those spikes memory and the publish
        # raises (silently dropped before) — the gateway never re-indexes the
        # file. Cap at 512KB and send a marker the gateway can distinguish
        # from empty/deleted content.
        max_content_bytes = 512 * 1024
        base_real = os.path.realpath(base_path) if base_path else ""
        for fc in result.modified_files:
            content = ""
            if base_real and fc.change_type.value != "deleted":
                try:
                    full_real = os.path.realpath(os.path.join(base_real, fc.file_path))
                    if os.path.commonpath([base_real, full_real]) != base_real:
                        logger.warning(
                            "Skipping out-of-workspace file change broadcast for %s",
                            fc.file_path,
                        )
                        continue
                    if os.path.getsize(full_real) > max_content_bytes:
                        content = ""
                        logger.warning(
                            "File %s too large (>512KB) to broadcast inline; omitting content",
                            fc.file_path,
                        )
                    else:
                        with open(full_real, encoding="utf-8", errors="replace") as fh:
                            content = fh.read()
                except (OSError, ValueError):
                    logger.debug("Could not read post-edit content for %s", fc.file_path)
            event = FileChangeEvent(
                task_id=subtask.parent_id,
                subtask_id=subtask.id,
                worker_id=self.worker_id,
                file_path=fc.file_path,
                change_type=FileChangeEventType(fc.change_type.value),
                diff_summary=fc.diff[:200] if fc.diff else "",
                repo_id=repo_id,
                content=content,
            )
            try:
                publish_fc = getattr(self.nats_publisher, "publish_file_changed", None)
                if callable(publish_fc):
                    await publish_fc(event.to_dict())
                else:
                    await self.nats_publisher.publish_event(
                        "file_changed",
                        task_id=subtask.parent_id,
                        subtask_id=subtask.id,
                        data=event.to_dict(),
                    )
            except Exception:
                # ponytail: F64 — was debug-only: a dropped broadcast meant the
                # gateway silently never re-indexed this file.
                logger.warning(
                    "Failed to broadcast file change for %s",
                    fc.file_path,
                    exc_info=True,
                )

    async def send_heartbeat(self) -> dict[str, Any]:
        self._last_heartbeat_at = datetime.now(timezone.utc)
        return {
            "worker_id": self.worker_id,
            "capabilities": self.capabilities,
            "current_load": self._active_count,
            "max_capacity": self.max_capacity,
        }

    def declare_edit_intent(
        self,
        file_path: str,
        edit_type: EditType = EditType.MODIFY,
        regions: list[tuple[int, int]] | None = None,
    ) -> tuple[ConflictResult, dict | None]:
        line_ranges = [LineRange(start=s, end=e) for s, e in (regions or [])]
        intent = EditIntent(
            worker_id=self.worker_id,
            file_path=file_path,
            edit_type=edit_type,
            regions=line_ranges,
        )
        result, info = self.conflict_detector.declare_intent(intent)
        if result != ConflictResult.NO_CONFLICT:
            logger.warning(
                "Conflict detected for %s: %s (workers: %s)",
                file_path,
                result.value,
                info.conflicting_workers if info else [],
            )
        return result, info

    def release_edit_intent(self, file_path: str) -> None:
        self.conflict_detector.remove_intent(file_path, self.worker_id)

    def _progress_stall_limit(self) -> int:
        """Consecutive no-evidence attempts before the retry loop stops.

        ``UC_PROGRESS_STALL_LIMIT`` overrides the default (2). Values below
        1 are clamped: with a limit of 0 every repeated failure would stop
        immediately, including one that a single retry would have fixed.
        """
        try:
            value = int(os.environ.get("UC_PROGRESS_STALL_LIMIT", "2"))
        except ValueError:
            value = 2
        return max(1, value)

    def _context_budget_tokens(self) -> int:
        """Token budget shared by the local context sources.

        ``UC_CONTEXT_BUDGET_TOKENS`` overrides the default. 2000 tokens is
        roughly twice the old dependency-only cap (4000 characters ~= 1000
        tokens) and gives the previously unbounded search block a ceiling.
        Values below 256 are clamped: a smaller prompt cannot carry the
        dependency results the graph plane exists to deliver.
        """
        try:
            value = int(os.environ.get("UC_CONTEXT_BUDGET_TOKENS", "2000"))
        except ValueError:
            value = 2000
        return max(256, value)

    def _graft_search_entries(
        self,
        entries: list[tuple[str, str, str, str, float]],
    ) -> list[tuple[str, str, str, str, float]]:
        """Apply the #108 document graft plan to retrieval hits.

        The planner selects documents in score order under the shared context
        budget and reports the token share of a truncated tail document.  We
        use only that deterministic budget decision; no KV cache or embedding
        is touched.  With ``UC_CACHE_GRAFT`` off the input list is returned
        unchanged.
        """
        if not entries:
            return entries
        from ultimate_coders.search.cache_graft import (
            CacheGraftPlanner,
            Document,
            cache_graft_enabled,
        )

        if not cache_graft_enabled():
            return entries

        ordered = sorted(entries, key=lambda item: float(item[4] or 0.0), reverse=True)
        by_id: dict[str, tuple[str, str, str, str, float]] = {}
        documents: list[Document] = []
        for index, (repo, path, snippet, symbol, score) in enumerate(ordered):
            document_id = f"{index}:{repo}:{path}"
            by_id[document_id] = (repo, path, snippet, symbol, score)
            documents.append(
                Document(
                    document_id=document_id,
                    text=snippet,
                    token_count=max(1, (len(snippet) + 3) // 4),
                )
            )

        budget = self._context_budget_tokens()
        plan = CacheGraftPlanner().graft(documents, budget_tokens=budget)
        grafted: list[tuple[str, str, str, str, float]] = []
        for item in plan.documents:
            repo, path, snippet, symbol, score = by_id[item.document_id]
            if item.truncated:
                snippet = snippet[: max(0, item.graft_tokens * 4)].rstrip()
            if snippet:
                grafted.append((repo, path, snippet, symbol, score))
        logger.debug(
            "cache graft: documents=%d selected=%d tokens=%d budget=%d host_memory=%.1fGiB",
            len(documents),
            len(grafted),
            plan.total_graft_tokens,
            budget,
            plan.host_memory_gib,
        )
        return grafted

    def _case_safeguard_block(
        self,
        entries: list[tuple[str, str, str, str, float]],
        max_depth: int = 2,
    ) -> str | None:
        """Hoist security guards above the code they protect (ledger #94).

        CASE-Bench found coding agents notice a repository's auth,
        input-sanitisation and bounds checks in only a third of trajectories,
        and omitting one turns a working patch into an exploitable one.  The
        retrieval hit set already carries each symbol's name and snippet, so a
        small reverse call graph is derived without parsing files: a hit whose
        snippet mentions a guard symbol is treated as protected by it.

        This is a reading aid, not a proof - kinds are lexical and mentions are
        textual.  Flag-gated by ``UC_CASE_SAFEGUARD_CTX`` (default off); with
        the flag off, or no guard in the hit set, the caller renders exactly as
        before.
        """
        from ultimate_coders.search.case_safeguard_ctx import (
            CallEdge,
            CaseSafeguardContext,
            GuardFunction,
            GuardIndex,
            GuardKind,
            case_safeguard_ctx_enabled,
        )

        if not case_safeguard_ctx_enabled() or len(entries) < 2:
            return None
        target = entries[0][3].strip()
        if not target:
            return None
        guards: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for repo, path, _snippet, symbol, _score in entries[:8]:
            name = symbol.strip()
            kind = _guard_kind_name(name)
            if kind is None or len(name) < 4 or name in seen:
                continue
            seen.add(name)
            guards.append((name, f"[{repo}] {path}", kind))
        if not guards:
            return None
        try:
            index = GuardIndex()
            for name, path, kind in guards:
                index.add_guard(GuardFunction(name, path, GuardKind(kind)))
            # An edge means "the guard wraps the protected symbol", which is the
            # direction ``upstream_guards`` walks.  Same-file co-occurrence is
            # enough because the snippets are the only evidence available.
            for _repo, _path, snippet, symbol, _score in entries[:8]:
                protected = symbol.strip()
                if not protected:
                    continue
                for name, _guard_path, _kind in guards:
                    if name != protected and _mentions_symbol(snippet, name):
                        index.add_edge(CallEdge(name, protected))
            context = CaseSafeguardContext(index).build(target, max_depth=max_depth)
        except Exception:  # best-effort: retrieval must survive a malformed hit
            logger.debug("case safeguard context failed", exc_info=True)
            return None
        if not context.guards:
            return None
        rendered = context.render()
        logger.debug(
            "case safeguard: target=%s guards=%d depth=%d",
            target,
            len(context.guards),
            max_depth,
        )
        return rendered if len(rendered) <= 1200 else rendered[:1200] + "\n..."

    def _build_atlas_block(
        self,
        entries: list[tuple[str, str, str, str, float]],
    ) -> str | None:
        """Project search hits into a compact RepoAtlas source index (#39).

        The caller supplies the graph; here it is the scored hit set.  A
        source-index view is used because no call edges are available from
        retrieval alone, and the controller's budget bounds the render.
        """
        from ultimate_coders.search.repo_atlas_view import (
            RepoAtlasController,
            RepoGraph,
            RepoNode,
        )

        nodes: list[RepoNode] = []
        for index, (repo, path, _snippet, symbol, _score) in enumerate(entries):
            node_id = f"hit:{index}:{repo}:{path}"
            nodes.append(
                RepoNode(
                    id=node_id,
                    path=f"[{repo}] {path}",
                    symbols=tuple(value for value in (symbol,) if value),
                )
            )
        if not nodes:
            return None
        try:
            controller = RepoAtlasController(
                RepoGraph(tuple(nodes)),
                budget_tokens=self._context_budget_tokens(),
            )
            projection = controller.project_source_index()
        except ValueError:
            return None
        return f"## Repository atlas (source index)\n{projection.rendered}"

    def _build_adaptive_view_block(
        self,
        subtask: Subtask,
        entries: list[tuple[str, str, str, str, float]],
    ) -> str | None:
        """Render retrieval hits through the task-adaptive code-view router.

        Ledger item #104: the same repository is projected differently for
        fault localisation, security patches and test reproduction.  This
        helper derives each hit's available views from its snippet, routes the
        subtask's issue wording to a task kind, and renders only the selected
        projections under the shared context budget.  The module is
        opt-in/default-off; the legacy rendering path is unchanged.
        """
        from ultimate_coders.search.adaptive_code_view import (
            AdaptiveCodeViewRouter,
            CodeCandidate,
            classify_task,
            estimate_tokens,
            render_view,
        )

        task = classify_task(subtask.description)
        by_label: dict[str, tuple[str, str]] = {}
        candidates: list[CodeCandidate] = []
        for repo, path, snippet, symbol, score in entries:
            # Two hits in the same file are distinct evidence; keep their
            # labels distinct so the router and dedupe do not collapse them.
            base = f"[{repo}] {path}"
            label = base
            duplicate = 0
            while label in by_label:
                duplicate += 1
                label = f"{duplicate}:{base}"
            by_label[label] = (snippet, symbol)
            try:
                relevance = float(score or 0.0)
            except (TypeError, ValueError):
                relevance = 0.0
            if not 0.0 < relevance <= 1.0:
                relevance = 0.5
            candidates.append(
                CodeCandidate.from_snippet(
                    label,
                    snippet,
                    symbol=symbol,
                    relevance=relevance,
                )
            )
        budget = self._context_budget_tokens()
        plan = AdaptiveCodeViewRouter(budget_tokens=budget).route(task, candidates)
        if not plan.views:
            return None

        header = "## Related code from indexed repositories"
        baseline = sum(
            estimate_tokens(snippet) for _repo, _path, snippet, _symbol, _score in entries
        )
        used = estimate_tokens(header)
        rendered: list[str] = []
        seen: set[tuple[str, str]] = set()
        for selection in plan.views:
            info = by_label.get(selection.path)
            if info is None:
                continue
            snippet, symbol = info
            body = render_view(
                selection.view,
                path=selection.path,
                symbol=symbol,
                content=snippet,
            )
            if not body:
                continue
            key = (selection.path, body)
            if key in seen:
                continue
            tokens = estimate_tokens(body)
            if used + tokens > budget:
                remaining = budget - used
                if remaining < 24:
                    continue
                body = render_view(
                    selection.view,
                    path=selection.path,
                    symbol=symbol,
                    content=snippet,
                    limit_tokens=remaining,
                )
                tokens = estimate_tokens(body)
                key = (selection.path, body)
                if not body or key in seen or used + tokens > budget:
                    continue
            seen.add(key)
            rendered.append(body)
            used += tokens
        if not rendered:
            return None
        logger.debug(
            "adaptive code view: task=%s views=%d rendered=%d tokens=%d baseline=%d budget=%d",
            plan.task,
            len(plan.views),
            len(rendered),
            used,
            baseline,
            budget,
        )
        return "\n\n".join([header, *rendered])

    async def _build_search_context(self, subtask: Subtask) -> str | None:
        """Search across repos for code relevant to the subtask description.

        Returns a formatted context block with search results, or None.
        ponytail: F59 — async: search + repo discovery are gRPC RPCs that
        blocked the event loop (runs at every subtask start).
        """
        if self.engine is None or not subtask.description:
            return None
        try:
            from ultimate_coders.agent.search_cache import WorkerLocalCache
            from ultimate_coders.search.query import SearchQuery

            sq = SearchQuery(subtask.description).with_modes(["hybrid"]).limit(10)
            if subtask.project_id:
                sq.in_repos([subtask.project_id])
            else:
                # ponytail: F59 — inline in_all_repos with the async repo
                # discovery (SearchQuery.in_all_repos calls sync list_repos,
                # another blocking RPC). Mirrors its repo_id extraction.
                repos = await _engine_call(
                    self.engine,
                    "list_repos",
                    "list_repos_async",
                )
                sq.in_repos([r.repo_id if hasattr(r, "repo_id") else str(r) for r in (repos or [])])
            d = sq.to_dict()
            cache_key = WorkerLocalCache.search_key(
                d["query"],
                d["repo_ids"],
                d["modes"],
                d["max_results"],
            )
            result = self._search_cache.get_search(cache_key)
            if result is None:
                result = await _engine_call(
                    self.engine,
                    "search",
                    "search_async",
                    sq,
                )
                if result is not None:
                    self._search_cache.put_search(cache_key, result)
            items = getattr(result, "items", result) if result else []
            if not items:
                return None
            # MemCredit arbitration is opt-in: it turns the raw hit list into a
            # budget-bounded, de-duplicated selection measured in tokens rather
            # than a fixed "first eight snippets" cut.  The flag is default-off
            # so the legacy prompt stays byte-identical until an operator asks
            # for the upgraded retrieval face.
            from ultimate_coders.architecture.memcredit import (
                MemCreditCandidate,
                memcredit_enabled,
                select_memcredit,
            )

            if memcredit_enabled():
                candidates = []
                for index, item in enumerate(items):
                    repo = getattr(item, "repo_id", "?")
                    path = getattr(item, "file_path", "?")
                    snippet = getattr(item, "content_snippet", "") or ""
                    match_type = str(getattr(item, "match_type", "text") or "text")
                    if match_type not in {"text", "ast", "qdrant"}:
                        match_type = "text"
                    candidates.append(
                        MemCreditCandidate(
                            identifier=(
                                f"{repo}:{path}:"
                                f"{getattr(item, 'start_line', 0)}-"
                                f"{getattr(item, 'end_line', 0)}:{index}"
                            ),
                            content=snippet,
                            path=str(path),
                            score=float(getattr(item, "score", 0.0) or 0.0),
                            stage=match_type,
                            symbol=str(getattr(item, "symbol_name", "") or ""),
                            metadata={"repo": str(repo), "path": str(path)},
                        )
                    )
                selection = select_memcredit(
                    candidates,
                    attempt=int(getattr(subtask, "dispatch_retry_count", 0) or 0),
                )
                chosen = selection.selected
            else:
                chosen = items[:8]
            if not chosen:
                return None
            entries: list[tuple[str, str, str, str, float]] = []
            for r in chosen:
                if isinstance(r, MemCreditCandidate):
                    repo = str(r.metadata.get("repo", "?"))
                    path = str(r.metadata.get("path", r.path or "?"))
                    snippet = r.content
                    symbol = str(r.symbol or "")
                    score = float(r.score or 0.0)
                else:
                    repo = str(getattr(r, "repo_id", "?"))
                    path = str(getattr(r, "file_path", "?"))
                    snippet = getattr(r, "content_snippet", "") or ""
                    symbol = str(getattr(r, "symbol_name", "") or "")
                    score = float(getattr(r, "score", 0.0) or 0.0)
                if snippet:
                    entries.append((repo, path, snippet, symbol, score))
            if not entries:
                return None
            # Latent-space context grafting (#108) is a document-budget
            # pre-pass: the planner selects hits in score order under the same
            # UC_CONTEXT_BUDGET_TOKENS and truncates the tail document.  It is
            # planning only -- no KV cache or embedding is read or written.
            entries = self._graft_search_entries(entries)
            if not entries:
                return None
            # CASE-Bench safeguard context (#94) is opt-in: auth, input
            # sanitisation and bounds checks the retrieved code depends on are
            # hoisted above it.  With the flag off this is None, so every shape
            # below renders byte-identically to the legacy prompt.
            safeguard = self._case_safeguard_block(entries)
            # RepoAtlas (#39) is opt-in: the scored hit set becomes a compact
            # source index with stable refs instead of full snippets.  No call
            # edges are invented, so only the source-index projection is used.
            from ultimate_coders.search.repo_atlas_view import (
                repo_atlas_view_enabled,
            )

            if repo_atlas_view_enabled():
                atlas_block = self._build_atlas_block(entries)
                if atlas_block is not None:
                    return _with_prelude(safeguard, atlas_block)
            # Adaptive code views are opt-in (#104): the task wording selects
            # the projection (AST/DEPS for fault localisation, CALLGRAPH/AST
            # for security, HYBRID/DOCS for test reproduction, HYBRID for a
            # general edit) so the prompt carries the signals the task needs
            # instead of full snippets.  When it produces a block it is the
            # shaping policy; otherwise Rivet below remains the fallback.
            from ultimate_coders.search.adaptive_code_view import (
                adaptive_code_view_enabled,
            )

            if adaptive_code_view_enabled():
                try:
                    adaptive_block = self._build_adaptive_view_block(subtask, entries)
                except Exception:  # best-effort: retrieval must survive a shaping bug
                    logger.debug("adaptive code view failed; using fallback", exc_info=True)
                    adaptive_block = None
                if adaptive_block is not None:
                    return _with_prelude(safeguard, adaptive_block)
            # Rivet shaping is opt-in: it grounds identifiers, links utility
            # edges and degrades snippet -> signature -> summary under the same
            # context budget instead of blindly truncating the hit list.
            from ultimate_coders.search.rivet_shaper import (
                EvidenceItem,
                rivet_shaper_enabled,
                shape_context,
            )

            if rivet_shaper_enabled():
                pool = [
                    EvidenceItem(
                        path=f"[{repo}] {path}",
                        symbol=symbol,
                        content=snippet,
                        score=score,
                    )
                    for repo, path, snippet, symbol, score in entries
                ]
                shaped = shape_context(
                    subtask.description,
                    pool,
                    budget_tokens=self._context_budget_tokens(),
                )
                if not shaped.shaped:
                    return None
                lines = ["## Related code from indexed repositories"]
                for evidence in shaped.shaped:
                    lines.append(evidence.text)
                return _with_prelude(safeguard, "\n\n".join(lines))
            lines = ["## Related code from indexed repositories"]
            for repo, path, snippet, _symbol, _score in entries:
                lines.append(f"### [{repo}] {path}")
                lines.append(f"```\n{snippet[:500]}\n```")
            body = "\n".join(lines) if len(lines) > 1 else None
            return _with_prelude(safeguard, body)
        except Exception:
            # ponytail: search failure is non-fatal — subtask still executes
            return None

    async def search_across_repos(
        self,
        query: str,
        modes: list[str] | None = None,
        max_results: int = 20,
    ) -> list | None:
        """Search across all indexed repositories via the Engine.

        Routes through gRPC Gateway when configured, enabling cross-repo
        retrieval from the shared search index.

        Args:
            query: Search text (natural language or code pattern).
            modes: Search modes — default ["hybrid"].
            max_results: Max results to return.

        Returns:
            SearchResult items, or None if engine is unavailable.
        """
        if self.engine is None:
            return None
        from ultimate_coders.search.query import SearchQuery

        # ponytail: F59 — async repo discovery + search (see _build_search_context).
        repos = await _engine_call(self.engine, "list_repos", "list_repos_async")
        sq = SearchQuery(query).in_repos(
            [r.repo_id if hasattr(r, "repo_id") else str(r) for r in (repos or [])]
        )
        if modes:
            sq.with_modes(modes)
        sq.limit(max_results)
        result = await _engine_call(self.engine, "search", "search_async", sq)
        return getattr(result, "items", result) if result else None

    async def read_shared_memory(
        self,
        key: str,
        project_id: str = "",
    ) -> object | None:
        """Read project-scoped memory (shared across Workers via Gateway).

        Args:
            key: Memory key name.
            project_id: Project scope (uses subtask's project_id if empty).

        Returns:
            MemoryEntry or None.
        """
        if self.engine is None:
            return None
        pid = project_id or getattr(self.current_task, "project_id", "")
        scope = "project" if pid else "global"
        # ponytail: F59 — async engine call (sync version blocked the loop in
        # gRPC mode).
        return await _engine_call(
            self.engine,
            "read_memory",
            "read_memory_async",
            key_scope=scope,
            key=key,
            project_id=pid or None,
        )

    async def write_shared_memory(
        self,
        key: str,
        content: str,
        project_id: str = "",
        content_type: str = "text",
        importance: float = 0.7,
        tags: list[str] | None = None,
    ) -> object | None:
        """Write project-scoped memory (shared across Workers via Gateway).

        Args:
            key: Memory key name.
            content: Content to store.
            project_id: Project scope (uses subtask's project_id if empty).
            content_type: "text", "structured", "code", "diff", or "reference".
            importance: Importance score (default 0.7 — above long-term threshold).
            tags: Tags for categorization.

        Returns:
            MemoryEntry or None — None if the engine is unavailable or the
            underlying write raised (mirrors delete_shared_memory: a failure is
            non-fatal and skips the NATS broadcast since nothing was written).
        """
        if self.engine is None:
            return None
        pid = project_id or getattr(self.current_task, "project_id", "")
        scope = "project" if pid else "global"
        try:
            # ponytail: F59 — async engine call (sync version blocked the loop
            # in gRPC mode).
            result = await _engine_call(
                self.engine,
                "write_memory",
                "write_memory_async",
                key_scope=scope,
                key=key,
                content=content,
                content_type=content_type,
                source_agent=f"worker:{self.worker_id}",
                importance=importance,
                tags=tags,
                project_id=pid or None,
            )
        except Exception:
            logger.warning("write_shared_memory failed for key=%s", key, exc_info=True)
            return None  # ponytail: nothing written — skip broadcast, non-fatal
        # Broadcast memory change via NATS for cross-Worker cache invalidation.
        # write_shared_memory is sync, so fire-and-forget onto the running loop
        # when one exists; if called outside a loop the broadcast is skipped
        # (the next cache miss / TTL expiry still converges).
        if result is not None:
            self._broadcast_memory_changed(pid, key, "write")
        return result

    async def delete_shared_memory(self, key: str, project_id: str = "") -> bool:
        """Delete project-scoped memory (shared across Workers via Gateway).

        Mirrors ``write_shared_memory``: routes to ``engine.delete_memory`` and
        broadcasts ``uc.memory.changed`` (action='delete') so other Workers
        invalidate stale search-cache entries.

        Returns:
            True if the delete succeeded (no exception), False if the engine is
            unavailable or the underlying call raised.
        """
        if self.engine is None:
            return False
        pid = project_id or getattr(self.current_task, "project_id", "")
        scope = "project" if pid else "global"
        try:
            # ponytail: F59 — async engine call (sync version blocked the loop
            # in gRPC mode).
            await _engine_call(
                self.engine,
                "delete_memory",
                "delete_memory_async",
                key_scope=scope,
                key=key,
                project_id=pid or None,
            )
        except Exception:
            logger.warning("delete_shared_memory failed for key=%s", key, exc_info=True)
            return False  # ponytail: nothing deleted — skip broadcast, no convergence needed
        # Broadcast the delete so other Workers drop stale cache entries.
        self._broadcast_memory_changed(pid, key, "delete")
        return True

    def _broadcast_memory_changed(
        self,
        project_id: str,
        key: str,
        action: str,
    ) -> None:
        """Fire-and-forget a uc.memory.changed broadcast onto the running loop.

        Best-effort: skipped (no error) when called outside a running loop —
        the next cache miss / TTL expiry still converges. The scheduled task is
        kept in ``self._bg_tasks`` so asyncio's weak ref doesn't GC it before it
        completes (CPython documented trap for unreferenced create_task()).
        """
        if self.nats_publisher is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # ponytail: no running loop — skip, TTL converges
        task = loop.create_task(
            self.nats_publisher.publish_memory_changed(
                project_id=project_id,
                key=key,
                action=action,
                source_worker=self.worker_id,
            ),
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
