"""Minimal Orchestrator — lightweight task + worker state management.

Replaces the full Python Orchestrator (removed in PR #161) with just enough
functionality for nats_worker.py to operate.

Provides:
- Task CRUD (submit, assign subtask, handle result, get status)
- Worker registration + heartbeat tracking
- Conflict detection (stubs)
- Event emission (via TaskEventEmitter or NATS publisher)
- Subtask selection (simple DAG-ordered ready check)
- Pause/resume/cancel
- LLM-based task decomposition (when llm_client available; newline-split fallback)

NOT provided (was in full Orchestrator, now handled by OMP extension):
- Scheduler (cron jobs)
- Dashboard snapshot (nats_worker builds its own)
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ultimate_agents.agent.agent_kinds import (
    AgentKind,
    agent_kind_from_config,
    apply_agent_profile,
    get_agent_profile,
)
from ultimate_agents.agent.aggregator import ResultAggregator
from ultimate_agents.agent.coding_challenger import (
    CHALLENGER_EPISODE_KEY,
    finalize_coding_challenger_observation,
    is_report_challenger_episode,
    load_challenger_episode,
    maybe_apply_coding_challenger,
)
from ultimate_agents.agent.conflict import ConflictDetector
from ultimate_agents.agent.event_emitter import TaskEventEmitter
from ultimate_agents.agent.proactive_bridge import propose_on_stall
from ultimate_agents.agent.routing import ModelRouter, Stage, derive_risk
from ultimate_agents.agent.stall_redispatch import (
    STALL_EPISODE_KEY,
    load_stall_episode,
    maybe_apply_stall_redispatch,
    stall_signal_from_mapping,
)
from ultimate_agents.agent.types import (
    Subtask,
    SubtaskResult,
    SubtaskStatus,
    Task,
    TaskStatus,
)
from ultimate_agents.agent.watchdog_bridge import (
    consult_watchdog,
    stopping_action,
)
from ultimate_agents.agent.worker import WorkerInfo

logger = logging.getLogger(__name__)


def validate_decomposition(items: Any) -> str | None:
    """Say why a parsed decomposition is unusable, or ``None`` if it is sound.

    The builder used to be permissive: an item with no description was dropped,
    a ``depends_on`` index outside the range was dropped, and nothing at all
    looked for a dependency cycle. Each of those silently changes what the plan
    means -- a dropped dependency is a task that runs before the thing it was
    supposed to wait for, and a cycle is a DAG that never becomes ready. This
    turns "the LLM produced something shaped wrong" into a named reason so the
    caller can re-decompose instead of shipping a plan nobody asked for.
    """
    if not isinstance(items, list) or not items:
        return "decomposition produced no subtask items"

    for position, item in enumerate(items):
        if not isinstance(item, dict):
            return f"item {position} is not an object"
        description = item.get("description", "")
        if not isinstance(description, str) or not description.strip():
            return f"item {position} has no description"
        files = item.get("file_constraints", [])
        if (
            files is not None
            and files != ""
            and (not isinstance(files, list) or any(not isinstance(path, str) for path in files))
        ):
            return f"item {position} has invalid file_constraints"
        expected = item.get("expected_output", "")
        if expected is not None and not isinstance(expected, str):
            return f"item {position} has a non-string expected_output"

    count = len(items)
    edges: dict[int, list[int]] = {}
    for position, item in enumerate(items):
        raw_deps = item.get("depends_on", [])
        if raw_deps in (None, ""):
            raw_deps = []
        if not isinstance(raw_deps, list):
            return f"item {position} has a non-list depends_on"
        targets: list[int] = []
        for dep in raw_deps:
            if isinstance(dep, bool) or not isinstance(dep, (int, str)):
                return f"item {position} has a non-integer depends_on entry {dep!r}"
            try:
                index = int(dep) - 1  # LLM speaks 1-based
            except (TypeError, ValueError):
                return f"item {position} has a non-numeric depends_on entry {dep!r}"
            if not 0 <= index < count:
                return f"item {position} depends on index {dep!r}, which is outside 1..{count}"
            if index == position:
                return f"item {position} depends on itself"
            targets.append(index)
        edges[position] = targets

    # Drain the ready nodes without recursion: a long valid chain must not hit
    # Python's recursion limit and be mistaken for an invalid decomposition.
    dependents: list[list[int]] = [[] for _ in items]
    unresolved = [len(edges[node]) for node in range(count)]
    for node, targets in edges.items():
        for target in targets:
            dependents[target].append(node)
    ready = [node for node in range(count) if not unresolved[node]]
    visited = 0
    while ready:
        node = ready.pop()
        visited += 1
        for dependent in dependents[node]:
            unresolved[dependent] -= 1
            if not unresolved[dependent]:
                ready.append(dependent)
    if visited != count:
        blocked = next(node for node in range(count) if unresolved[node])
        return f"items form a dependency cycle blocking item {blocked}"

    descriptions = [str(item.get("description", "")).strip() for item in items]
    if len(set(descriptions)) == 1 and count > 1:
        return f"all {count} items describe the same work"

    return None


# ── Config ─────────────────────────────────────────────────────


@dataclass
class OrchestratorConfig:
    """Minimal config — matches what nats_worker access."""

    max_retries: int = 3
    heartbeat_timeout_seconds: int = 90
    # ponytail: remaining fields are stubs that workers check but don't functionally use
    scheduler: Any = None
    night_window: Any = None


# ── Worker tracking ────────────────────────────────────────────


@dataclass
class WorkerEntry:
    """Tracks a registered worker's state."""

    id: str
    capabilities: list[str] = field(default_factory=list)
    current_load: int = 0
    max_capacity: int = 3
    last_heartbeat: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_available(self) -> bool:
        return self.current_load < self.max_capacity


# ── MinimalOrchestrator ────────────────────────────────────────


class Orchestrator:
    """Lightweight orchestrator for nats_worker.

    Provides just enough state management to run tasks through Workers.
    LLM decomposition is wired via ``llm_client`` (stored at init);
    when unavailable or on failure, falls back to newline-split.
    """

    def __init__(
        self,
        engine: Any = None,
        nats_publisher: Any = None,
        llm_client: Any = None,
        codegraph_client: Any = None,
        merge_arbiter: Any = None,
        merge_gate: Any = None,
        model_router: Any = None,
        governance_client: Any = None,
        proactive_principal: tuple[str, str] | None = None,
    ) -> None:
        self.engine = engine
        self.nats_publisher = nats_publisher
        self.llm_client = llm_client
        self.codegraph_client = codegraph_client
        # Phase 2: git-level merge arbitration. Opt-in — only set when an
        # external remote is configured (UC_REPO_URL). When None, the
        # Orchestrator behaves exactly as before (local-only, no remote sync).
        self.merge_arbiter = merge_arbiter
        # Phase 2.5: merge-barrier gate (T9 #651 / D9 #646). Opt-in — wired
        # by nats_worker when a gRPC gateway endpoint is configured. Must
        # expose ``issue_merge_grant(graph_id)`` and
        # ``report_merge_outcome(graph_id, key, outcome)`` (async, dict-out).
        # The arbiter must hold a grant BEFORE merging; when None, legacy
        # un-gated arbitration is preserved (no-gateway deployments).
        self.merge_gate = merge_gate

        # Governance bridge (optional). When set, the bounded stall staircase is
        # owned by the gateway's watchdog: this orchestrator asks what to do
        # instead of deciding alone. When None (no bridge, older gateway), the
        # pre-existing local redispatch policy runs unchanged.
        self.governance_client = governance_client
        # Optional source of this attempt's CONFIRMED effect ids (D18). The
        # worker owns the receipt ledger and injects a callable returning the
        # ids; without one a governed stall sends an empty list, exactly as
        # before. Best-effort: a lookup failure must never block the stall path.
        self.confirmed_effects_provider: Any = None
        # Who a proactive proposal is attributed to. `agent` is the honest kind:
        # the suggestion came from this worker, and the gateway still decides
        # whether that principal may propose at all.
        self.proactive_principal = proactive_principal or ("agent", "uc-worker")
        # Last evaluation outcome, for observability and tests.
        self.last_proactive_outcome: Any = None
        # Advisory in-memory result aggregator. Runs at task completion
        # (before MergeArbiter) to surface same-file conflicts between
        # concurrent subtasks early. Advisory only — does NOT write merged
        # content; MergeArbiter remains the writer. LLM synthesis is
        # out-of-scope (llm_client=None) per PRD.
        self.aggregator = ResultAggregator(llm_client=None)
        # Hold strong refs to fire-and-forget aggregation tasks so the event
        # loop's weak references don't GC them mid-flight (mirrors
        # _pending_arbitration).
        self._pending_aggregation: set[asyncio.Task[Any]] = set()
        # Hold strong refs to fire-and-forget arbitration tasks so the event
        # loop's weak references don't GC them mid-flight (CPython asyncio
        # warns/finalizes unreferenced tasks). Cleared as each completes.
        self._pending_arbitration: set[asyncio.Task[Any]] = set()
        # Hold strong refs to fire-and-forget task-event emissions (the #107
        # failure-bisect diagnostic is sync to call and async to record).
        self._pending_events: set[asyncio.Task[Any]] = set()
        self.config = OrchestratorConfig()
        self.conflict_detector = ConflictDetector()
        self.event_emitter: TaskEventEmitter | Any = TaskEventEmitter()

        # Model routing (agent-os-architecture.md §5): an explicit
        # (stage, risk) table for the model and reasoning budget of each
        # planning call. With no UC_ROUTE_TABLE configured every decision
        # is the identity, so the decompose calls below are byte-identical
        # to the pre-routing behavior. ``model_router`` is injectable so
        # tests describe a table instead of the process environment.
        self._model_router = model_router if model_router is not None else ModelRouter()

        # Task + worker state
        self.tasks: dict[str, Task] = {}
        self.workers: dict[str, WorkerEntry] = {}

        # Night-window exclusive mode (scheduler-spec.md §"Orchestrator
        # Night-Window Exclusive Mode"). When True, real-time (non-scheduled)
        # task submissions defer to ``_pending_tasks`` instead of immediate
        # decomposition/dispatch; scheduled tasks bypass the queue. Driven by
        # NATS ``schedule.window.opened``/``closed`` events (see nats_worker).
        self._night_window_active: bool = False
        self._pending_tasks: list[dict[str, Any]] = []

        # Kept as None — Rust SchedulerService owns scheduling (see
        # crates/uc-engine/src/scheduler/). nats_worker + dashboard guard
        # on `orch.scheduler is None` and return available=False.
        self.scheduler = None

    # ── Worker registration ────────────────────────────────────

    async def register_worker(self, worker_info: WorkerInfo) -> str:
        """Register a worker. Returns worker ID."""
        entry = WorkerEntry(
            id=worker_info.id,
            capabilities=worker_info.capabilities,
            max_capacity=worker_info.max_capacity,
        )
        self.workers[worker_info.id] = entry
        logger.info("Registered worker: %s", worker_info.id)
        return worker_info.id

    def refresh_heartbeat(self, worker_id: str) -> None:
        """Update a worker's heartbeat timestamp."""
        entry = self.workers.get(worker_id)
        if entry:
            entry.last_heartbeat = datetime.now(timezone.utc)

    # ── Task submission ────────────────────────────────────────

    async def submit_task(
        self,
        description: str,
        project_id: str = "",
        task_id: str | None = None,
        agent_config: dict[str, Any] | None = None,
        _scheduled: bool = False,
        verify_command: str | None = None,
        agent_kind: str = "",
    ) -> Task:
        """Submit a task with LLM decomposition (newline-split fallback).

        When ``self.llm_client`` is available, the description is sent to
        the LLM for decomposition into ordered subtasks (with dependencies,
        file constraints, and expected output). The LLM's JSON output is
        parsed by ``parse_decomposition_output`` (reused from sandbox.py).

        If ``llm_client`` is None, the LLM call raises, or parsing fails,
        the task falls back to newline-split decomposition (graceful,
        non-fatal — the task still runs).

        Night-window exclusive mode: when ``night_window_active`` is True
        and this submission is NOT scheduler-fired (``_scheduled=False``),
        the task is deferred to ``_pending_tasks`` with status PAUSED
        instead of being decomposed/dispatched immediately. Scheduled tasks
        (``_scheduled=True``) bypass the deferral and execute normally.
        See scheduler-spec.md §"Orchestrator Night-Window Exclusive Mode".

        Args:
            description: Task description (natural language or newline-separated).
            project_id: Project identifier.
            task_id: Optional explicit task ID.
            agent_config: Per-subtask agent config overrides (applied to all subtasks).
            _scheduled: Internal — True if this submit originated from the
                scheduler (cron/one-shot fire). Must NEVER be set by external
                callers; only the scheduler dispatch path sets it. Setting it
                incorrectly will bypass the night-window queue for real-time
                tasks.
            verify_command: Optional verification command threaded to the
                result aggregator (``aggregate(verify_command=)``).
            agent_kind: Product-level agent family (coding/personal/research/
                automation). Empty derives it from ``agent_config.agent_kind``
                and defaults to coding for backward compatibility.
        """
        requested_kind = agent_kind.strip() if isinstance(agent_kind, str) else agent_kind
        resolved_kind = (
            requested_kind
            or agent_kind_from_config(agent_config)
            or AgentKind.CODING.value
        )
        profile = get_agent_profile(resolved_kind)
        normalized_config = apply_agent_profile(agent_config, profile.kind.value)
        effective_config: dict[str, Any] | None = (
            normalized_config
            if agent_config is not None or profile.kind is not AgentKind.CODING
            else None
        )

        # Night-window exclusive mode: defer real-time tasks to the pending
        # backlog. Scheduled tasks (from NatsSubmitDispatcher) bypass.
        if self._night_window_active and not _scheduled:
            tid = task_id or f"t-{uuid.uuid4().hex[:8]}"
            task = Task(
                id=tid,
                description=description,
                project_id=project_id,
                status=TaskStatus.PAUSED,
                subtasks=[],
                verify_command=verify_command,
                agent_kind=profile.kind.value,
            )
            self.tasks[tid] = task
            self._pending_tasks.append(
                {
                    "task_id": tid,
                    "description": description,
                    "project_id": project_id,
                    "agent_config": effective_config,
                    "agent_kind": profile.kind.value,
                    "verify_command": verify_command,
                }
            )
            logger.info(
                "Task %s deferred to _pending_tasks (night window active, "
                "real-time submit) — backlog size=%d",
                tid,
                len(self._pending_tasks),
            )
            return task

        tid = task_id or f"t-{uuid.uuid4().hex[:8]}"

        from ultimate_agents.inference.agent import InferenceInfraAgent

        explicit_route = InferenceInfraAgent.route("", effective_config)

        # Try LLM decomposition first; fall back to newline-split on any
        # failure (llm_client None, complete() raises, parse fails, empty).
        subtasks: list[Subtask] | None = None
        if not (explicit_route and (agent_config or {}).get("inference_task")):
            try:
                subtasks = await self._decompose_task(
                    description,
                    tid,
                    project_id,
                    effective_config,
                    agent_kind=profile.kind.value,
                )
            except Exception:
                logger.exception(
                    "LLM decomposition failed for task %s, falling back to newline-split",
                    tid,
                )
                subtasks = None

        if not subtasks:
            subtasks = self._newline_split_subtasks(
                description, tid, project_id, effective_config
            )

        # An explicit domain task is one execution unit, even if its prose
        # contains multiple lines. UC's existing planner owns generic work.
        if explicit_route and (effective_config or {}).get("inference_task"):
            subtasks = [
                Subtask(
                    id=f"{tid}-s0",
                    parent_id=tid,
                    description=description,
                    user_request=description,
                    project_id=project_id,
                    agent_config=explicit_route,
                    required_capabilities=InferenceInfraAgent.required_capabilities(explicit_route),
                )
            ]
        else:
            for subtask in subtasks:
                routed = InferenceInfraAgent.route(subtask.description, subtask.agent_config)
                if routed:
                    subtask.agent_config = routed
                    subtask.required_capabilities = list(
                        dict.fromkeys(
                            [
                                *subtask.required_capabilities,
                                *InferenceInfraAgent.required_capabilities(routed),
                            ],
                        )
                    )

        for subtask in subtasks:
            subtask.agent_kind = profile.kind.value
            if subtask.agent_config or profile.kind is not AgentKind.CODING:
                subtask.agent_config = apply_agent_profile(
                    subtask.agent_config, profile.kind.value
                )

        task = Task(
            id=tid,
            description=description,
            project_id=project_id,
            status=TaskStatus.IN_PROGRESS,
            subtasks=subtasks,
            verify_command=verify_command,
            agent_kind=profile.kind.value,
        )
        self.tasks[tid] = task
        logger.info("Task %s submitted (%d subtasks)", tid, len(subtasks))
        return task

    # ── Decomposition ─────────────────────────────────────────

    #: System prompt for LLM decomposition. Instructs the LLM to output a
    #: JSON array matching the schema that ``parse_decomposition_output``
    #: (sandbox.py:689) expects.
    _DECOMPOSE_SYSTEM = (
        "You are a task decomposition agent. Break the given task into "
        "ordered subtasks that can be executed independently (or with "
        "dependencies). Output ONLY a JSON array — no prose, no markdown "
        "fences.\n\n"
        "Each element must be an object with these keys:\n"
        '  "description": string — a clear, self-contained subtask description\n'
        '  "depends_on": array of integers — 1-based indices of subtasks '
        "this one depends on (empty array if none)\n"
        '  "file_constraints": array of strings — file paths the subtask '
        "may read or modify (empty array if unknown)\n"
        '  "expected_output": string — what a successful result looks like\n'
        "\nExample:\n"
        "[\n"
        '  {"description": "Add foo() to bar.py", "depends_on": [], '
        '"file_constraints": ["bar.py"], "expected_output": "foo() defined"},\n'
        '  {"description": "Call foo() from main", "depends_on": [1], '
        '"file_constraints": ["main.py"], "expected_output": "main calls foo()"}\n'
        "]"
    )

    async def _decompose_task(
        self,
        description: str,
        task_id: str,
        project_id: str,
        agent_config: dict[str, Any] | None,
        *,
        agent_kind: str = AgentKind.CODING.value,
    ) -> list[Subtask] | None:
        """Decompose a task description via LLM into Subtask objects.

        Returns ``None`` if ``llm_client`` is not available or the LLM
        returns no usable subtasks. Any exception (network error, parse
        failure) propagates to the caller (``submit_task``), which catches
        it and falls back to newline-split.

        The returned subtasks have:
        - ``id``: ``"{task_id}-s{i}"`` (0-based index)
        - ``depends_on``: list of ``"{task_id}-s{idx-1}"`` (converting
          1-based LLM indices to 0-based subtask IDs)
        - ``file_constraints`` and ``expected_output`` from the LLM output
        """
        if self.llm_client is None:
            return None

        from ultimate_agents.agent.sandbox import parse_decomposition_output

        # Validate the plan and, if it is not sound, re-decompose exactly once
        # with the reason named. A second unreasonable plan falls through to the
        # caller's newline-split fallback -- we ask twice, not until it passes.
        problem: str | None = None
        items: list[dict[str, Any]] = []
        # Route the planning call by the task's risk, and route the re-ask as
        # the recovery it is: a rejected plan is a malformed result, so the
        # second call carries a reduced budget instead of repeating the
        # request verbatim. With no table configured both decisions are the
        # identity and the numbers are the historical env defaults.
        risk = derive_risk(description)
        route = self._model_router.route(Stage.PLANNING, risk)
        for attempt in (1, 2):
            prompt = (
                f"Decompose this task into ordered subtasks as a JSON array.\n"
                f"Output ONLY the JSON array, no prose.\n\n"
                f"Task: {description}"
            )
            if problem is not None:
                prompt += (
                    f"\n\nYour previous decomposition was rejected: {problem}.\n"
                    f"Fix that specific defect. Keep the same JSON shape."
                )
                decision = self._model_router.route(Stage.PLANNING, risk, failure="schema")
            else:
                decision = route
            # ponytail: thinking-style local models (Qwen3 distills) can burn
            # 1-3k tokens on reasoning BEFORE the JSON -- the old hard 2048 cap
            # truncated them to empty output. Env-tunable, default 4096; a
            # configured route overrides it per call.
            decompose_max_tokens = (
                decision.budget.max_tokens
                if decision.budget.max_tokens is not None
                else int(os.environ.get("UC_LLM_DECOMPOSE_MAX_TOKENS", "4096"))
            )
            if not decision.is_identity:
                logger.info(
                    "Decompose task %s attempt %d routed: stage=%s risk=%s "
                    "model=%s max_tokens=%d (%s)",
                    task_id,
                    attempt,
                    decision.stage,
                    decision.risk,
                    decision.model or "default",
                    decompose_max_tokens,
                    decision.reason,
                )
            extra: dict[str, Any] = {"model": decision.model} if decision.model else {}
            profile = get_agent_profile(agent_kind)
            system_prompt = self._DECOMPOSE_SYSTEM
            if profile.decomposer_guidance:
                system_prompt = f"{system_prompt}\n\n{profile.decomposer_guidance}"
            result = await self.llm_client.complete(
                messages=[{"role": "user", "content": prompt}],
                system=system_prompt,
                max_tokens=decompose_max_tokens,
                **extra,
            )

            # LLMClient.complete returns LLMResponse (has .text). Be defensive
            # -- duck-type for .text, fall back to str() for unknown shapes.
            if hasattr(result, "text"):
                raw_text = result.text
            elif isinstance(result, str):
                raw_text = result
            else:
                raw_text = str(result) if result else ""

            if not isinstance(raw_text, str) or not raw_text.strip():
                problem = "the model returned no text"
                logger.warning(
                    "LLM decomposition attempt %d returned empty text for task %s",
                    attempt,
                    task_id,
                )
                continue

            try:
                parsed = parse_decomposition_output(raw_text)
            except ValueError as exc:
                problem = str(exc)
            else:
                problem = validate_decomposition(parsed)
            if problem is None:
                items = parsed
                break
            logger.warning(
                "LLM decomposition attempt %d rejected for task %s: %s",
                attempt,
                task_id,
                problem,
            )

        if not items:
            logger.warning(
                "LLM decomposition still unreasonable after re-decompose for task %s "
                "(last problem: %s); falling back",
                task_id,
                problem,
            )
            return None

        subtasks: list[Subtask] = []
        for i, item in enumerate(items):
            # Validation has accepted every item and dependency. Build the whole
            # plan without dropping entries or changing its dependency meaning.
            depends_on = list(
                dict.fromkeys(
                    f"{task_id}-s{int(dep) - 1}" for dep in (item.get("depends_on") or [])
                )
            )
            subtasks.append(
                Subtask(
                    id=f"{task_id}-s{i}",
                    parent_id=task_id,
                    description=item["description"].strip(),
                    user_request=description,
                    status=SubtaskStatus.PENDING,
                    depends_on=depends_on,
                    file_constraints=item.get("file_constraints", []) or [],
                    expected_output=item.get("expected_output", "") or "",
                    agent_config=dict(agent_config) if agent_config else {},
                    project_id=project_id,
                )
            )

        logger.info(
            "LLM decomposition for task %s: %d subtasks",
            task_id,
            len(subtasks),
        )
        return subtasks

    @staticmethod
    def _newline_split_subtasks(
        description: str,
        task_id: str,
        project_id: str,
        agent_config: dict[str, Any] | None,
    ) -> list[Subtask]:
        """Fallback: split description by newlines into subtasks."""
        lines = [line.strip() for line in description.split("\n") if line.strip()]
        if not lines:
            lines = [description]
        return [
            Subtask(
                id=f"{task_id}-s{i}",
                parent_id=task_id,
                description=line,
                user_request=description,
                status=SubtaskStatus.PENDING,
                depends_on=[],  # no deps for simple split
                agent_config=dict(agent_config) if agent_config else {},
                project_id=project_id,
            )
            for i, line in enumerate(lines)
        ]

    # ── Subtask lifecycle ──────────────────────────────────────

    async def assign_subtask(self, subtask: Subtask, worker_id: str) -> str | None:
        """Assign a subtask to a worker."""
        task = self.tasks.get(subtask.parent_id)
        if task is None or subtask.id not in {st.id for st in task.subtasks}:
            return None
        subtask.status = SubtaskStatus.ASSIGNED
        subtask.assigned_worker = worker_id
        task.update_timestamp()
        # Update worker load
        entry = self.workers.get(worker_id)
        if entry:
            entry.current_load += 1
        return worker_id

    def _cumulative_regression_error(
        self,
        task: Task,
        subtask: Subtask,
        result: SubtaskResult,
    ) -> str | None:
        """Return an ancestor-regression error for a measured successful result.

        V10 #17 (Python runtime half). The authoritative cumulative-regression
        plan lives in the Rust engine; until engine nodes carry F2P contracts,
        the orchestrator can still enforce the same rule over observed pytest
        deltas: if an ancestor's F2P test is broken by this result, the
        descendant must not complete. Absent measurement stays a pass — no data
        is never treated as "no regression".
        """
        if not result.success:
            return None
        current = result.test_execution
        if not isinstance(current, dict):
            return None
        if current.get("status") != "ok" and current.get("test_execution_status") != "ok":
            return None
        raw_broken = current.get("broken")
        if not isinstance(raw_broken, (list, tuple, set)):
            return None
        broken = {entry for entry in raw_broken if isinstance(entry, str)}
        if not broken:
            return None

        by_id = {st.id: st for st in task.subtasks}
        ancestors: set[str] = set()
        pending = list(subtask.depends_on)
        while pending:
            ancestor_id = pending.pop()
            if ancestor_id in ancestors:
                continue
            ancestors.add(ancestor_id)
            ancestor = by_id.get(ancestor_id)
            if ancestor is not None:
                pending.extend(ancestor.depends_on)

        inherited: dict[str, str] = {}
        for ancestor_id in sorted(ancestors):
            ancestor = by_id.get(ancestor_id)
            if ancestor is None or ancestor.result is None or not ancestor.result.success:
                continue
            measurement = ancestor.result.test_execution
            if not isinstance(measurement, dict):
                continue
            if (
                measurement.get("status") is not None
                or measurement.get("test_execution_status") is not None
            ) and (
                measurement.get("status") != "ok"
                and measurement.get("test_execution_status") != "ok"
            ):
                continue
            inherited_tests = measurement.get("f2p_tests")
            if inherited_tests is None:
                inherited_tests = measurement.get("f2p")
            if not isinstance(inherited_tests, (list, tuple, set)):
                continue
            for test_id in inherited_tests:
                if isinstance(test_id, str):
                    inherited.setdefault(test_id, ancestor_id)

        overlap = sorted(broken & inherited.keys())
        if not overlap:
            return None
        return (
            f"Cumulative regression: {overlap[0]} passed for ancestor "
            f"{inherited[overlap[0]]} but is broken now "
            f"({len(overlap)} inherited test(s) failed)"
        )

    async def handle_subtask_result(self, result: SubtaskResult) -> None:
        """Process a subtask result — update task state.

        On progress-stop ``stall_signal`` with ``UC_STALL_REDISPATCH_ENFORCE``
        on, may reopen Failed→Pending once with an alternate agent under the
        same contract digest (T14 / D7). Flag off keeps today's terminal stop.

        On success with ``UC_CODING_CHALLENGER_ENFORCE`` on, may reopen
        success→Pending once (skip Completed) with a report-role challenger
        under the same digest (V8 P2 / D8). Flag off keeps today's Completed
        path. Observe-only: no auto-promote; a failed report-role challenger
        still Completes with the champion outcome. Stall owns failure/stall
        swaps outside the challenger episode.
        """
        for task in self.tasks.values():
            for st in task.subtasks:
                if st.id == result.subtask_id:
                    # ponytail: F55 — idempotent. A result can legitimately
                    # arrive twice: default-mode workers consume their own
                    # published uc.task.event loopback (audit #3), so the
                    # _run_one direct call and the loopback both land here.
                    # Double-processing used to decrement worker load twice
                    # (stealing capacity accounting from concurrent subtasks)
                    # and re-fire _schedule_arbitration — two concurrent
                    # MergeArbiter runs merging into main. First result wins;
                    # retries are unaffected because the subtask is reset to
                    # PENDING before re-execution (status leaves terminal).
                    if st.status in (
                        SubtaskStatus.COMPLETED,
                        SubtaskStatus.FAILED,
                    ):
                        logger.debug(
                            "Subtask %s result already applied (%s); ignoring duplicate",
                            st.id[:8],
                            st.status.value,
                        )
                        return
                    # Duplicate of a stall that already triggered swap_once:
                    # status left terminal → PENDING; ignore the replay.
                    if (
                        st.status == SubtaskStatus.PENDING
                        and load_stall_episode(st.agent_config).swaps_used >= 1
                        and (result.stall_signal or not result.success)
                    ):
                        logger.debug(
                            "Subtask %s stall redispatch already applied; ignoring duplicate",
                            st.id[:8],
                        )
                        return
                    # Duplicate of a challenger reopen: success already applied
                    # challenge_once → PENDING; ignore the replay.
                    if (
                        st.status == SubtaskStatus.PENDING
                        and load_challenger_episode(st.agent_config).swaps_used >= 1
                        and result.success
                    ):
                        logger.debug(
                            "Subtask %s coding challenger already applied; ignoring duplicate",
                            st.id[:8],
                        )
                        return

                    # Finishing the report-role challenger attempt (quota used).
                    # Observe-only: do not stall-swap or demote champion.
                    challenger_observe = is_report_challenger_episode(st.agent_config)

                    redispatched = False
                    if not result.success and not challenger_observe:
                        redispatched = await self._maybe_stall_agent_redispatch_governed(
                            task, st, result
                        )

                    if redispatched:
                        # Worker binding is done; free capacity for the reopen.
                        wid = result.worker_id
                        entry = self.workers.get(wid)
                        if entry and entry.current_load > 0:
                            entry.current_load -= 1
                        self._update_task_status(task)
                        task.update_timestamp()
                        await self._publish_task_update(task)
                        self.evict_terminal_tasks()
                        return

                    regression_error = self._cumulative_regression_error(task, st, result)
                    if regression_error is not None:
                        result.success = False
                        result.error = regression_error
                        logger.warning(
                            "Subtask %s blocked by cumulative regression: %s",
                            st.id[:8],
                            regression_error,
                        )

                    challenged = False
                    if result.success and not challenger_observe:
                        challenged = self._maybe_coding_challenger(st, result)

                    if challenged:
                        wid = result.worker_id
                        entry = self.workers.get(wid)
                        if entry and entry.current_load > 0:
                            entry.current_load -= 1
                        self._update_task_status(task)
                        task.update_timestamp()
                        await self._publish_task_update(task)
                        self.evict_terminal_tasks()
                        return

                    if challenger_observe:
                        result = finalize_coding_challenger_observation(st, result)
                        st.status = SubtaskStatus.COMPLETED
                        st.result = result
                        wid = result.worker_id
                        entry = self.workers.get(wid)
                        if entry and entry.current_load > 0:
                            entry.current_load -= 1
                        self._update_task_status(task)
                        task.update_timestamp()
                        await self._publish_task_update(task)
                        self.evict_terminal_tasks()
                        return

                    st.status = SubtaskStatus.COMPLETED if result.success else SubtaskStatus.FAILED
                    st.result = result
                    # Update worker load
                    wid = result.worker_id
                    entry = self.workers.get(wid)
                    if entry and entry.current_load > 0:
                        entry.current_load -= 1
                    # Check if all subtasks done
                    self._update_task_status(task)
                    # Keep dashboard snapshots and checkpoints aligned with
                    # the latest in-memory subtask transition, even when the
                    # parent task remains InProgress.
                    task.update_timestamp()
                    # Publish the authoritative parent snapshot after the
                    # in-memory status transition. Worker-only result
                    # messages are intentionally minimal, so the gateway
                    # cannot learn the terminal parent status from them alone.
                    await self._publish_task_update(task)
                    # Evict terminal tasks to bound memory on long-running workers.
                    self.evict_terminal_tasks()
                    return

    async def _confirmed_effect_ids(
        self, task: Task, subtask: Subtask, result: SubtaskResult
    ) -> tuple[str, ...]:
        """This attempt's CONFIRMED effect ids, for the watchdog (D18).

        The provider is injected by the worker, which owns the receipt ledger.
        Without one — and on any provider failure — the list is empty, i.e. the
        pre-D18 behaviour: the watchdog then protects nothing rather than a
        guessed effect, and an evidence lookup never blocks the stall path.
        """
        provider = self.confirmed_effects_provider
        if provider is None:
            return ()
        try:
            ids = await provider(task, subtask, result)
        except Exception:  # noqa: BLE001 - evidence must not block recovery
            logger.debug("confirmed-effect lookup failed", exc_info=True)
            return ()
        cleaned: list[str] = []
        for item in ids or ():
            text = str(item).strip() if isinstance(item, str) else ""
            if text and text not in cleaned:
                cleaned.append(text)
        return tuple(cleaned)

    async def _maybe_stall_agent_redispatch_governed(
        self, task: Task, subtask: Subtask, result: SubtaskResult
    ) -> bool:
        """Ask the gateway watchdog, then obey it; fall back to local policy.

        The gateway owns the staircase (attempts, replans, escalation), so this
        method asks it first when a bridge is attached and records the verdict on
        the stall signal so the published failure event carries it. On
        ``escalate`` / ``stop`` it stops retrying (the gateway has already
        projected the escalation onto the attention board); on ``replan`` it also
        stops, because a replan is the gateway's decision surface and a worker
        must not invent plan edits. ``continue`` / ``retry_same_contract`` keep
        the existing local decision, capped by the gateway's remaining budget.
        Without a bridge the old behaviour is exactly preserved: an outage must
        not freeze recovery.

        Returns True when the subtask was reopened for another attempt.
        """
        stall = stall_signal_from_mapping(result.stall_signal)
        if stall is None or self.governance_client is None:
            return self._maybe_stall_agent_redispatch(subtask, result)

        try:
            action = await consult_watchdog(
                self.governance_client,
                task_id=getattr(task, "id", ""),
                subtask_id=subtask.id,
                no_progress_count=stall.stalled_streak,
                evidence_signature=stall.error_signature or None,
                last_error=(result.error or None),
                confirmed_effect_ids=await self._confirmed_effect_ids(task, subtask, result),
                attempts_used=getattr(result, "retry_count", 0),
                already_retried=getattr(result, "retry_count", 0) > 0,
                case_id=getattr(task, "case_id", None),
            )
        except Exception as exc:  # noqa: BLE001 - a bad verdict must not crash the loop
            logger.warning(
                "Watchdog verdict rejected for subtask %s (%s); treating it as escalate",
                subtask.id[:8],
                exc,
            )
            result.retryable = False
            return False

        if action is None:
            return self._maybe_stall_agent_redispatch(subtask, result)

        if isinstance(result.stall_signal, Mapping):
            enriched = {
                **result.stall_signal,
                "verdict": action.action,
                "verdict_source": "gateway",
                "replans_remaining": action.replans_remaining,
            }
            if action.replans_used is not None:
                enriched["replans_used"] = action.replans_used
            if action.preserve_effects:
                enriched["preserve_effects"] = list(action.preserve_effects)
            result.stall_signal = enriched

        if stopping_action(action):
            result.retryable = False
            logger.info(
                "Watchdog verdict %s for subtask %s; not retrying (reason: %s)",
                action.action,
                subtask.id[:8],
                action.reason or "none given",
            )
            await self._propose_on_stall(task, subtask, result, stall, watchdog=action)
            return False

        if action.attempts_remaining == 0:
            result.retryable = False
            logger.info(
                "Watchdog has no attempts left for subtask %s; not retrying",
                subtask.id[:8],
            )
            await self._propose_on_stall(task, subtask, result, stall, watchdog=action)
            return False

        return self._maybe_stall_agent_redispatch(subtask, result)

    async def _propose_on_stall(
        self,
        task: Task,
        subtask: Subtask,
        result: SubtaskResult,
        stall: Any,
        *,
        watchdog: Any = None,
    ) -> None:
        """Offer the stopped stall to the proactive evaluator (PR06).

        Runs only where the staircase has already stopped this worker, and only
        when a bridge exists. The mode gate is inside the bridge (`off` does not
        even evaluate), so a default deployment does no work here. A refusal is
        recorded, never raised: the failure path is already the wrong place for a
        second exception.

        Passes the watchdog verdict as ``action`` (``replan`` / ``escalate`` /
        ``stop``) so the evaluator can mint a structured replan proposal when
        ``UC_REPLAN_PROPOSAL_ENFORCE`` is on. Never mutates digest / DAG here.
        """
        if self.governance_client is None:
            return
        # Prefer the live WatchdogAction; fall back to stall_signal enrichment.
        action_token = "stop"
        preserve_effects: list[str] | None = None
        replans_remaining: int | None = None
        if watchdog is not None:
            action_token = getattr(watchdog, "action", None) or "stop"
            effects = tuple(getattr(watchdog, "preserve_effects", ()) or ())
            if effects:
                preserve_effects = list(effects)
            remaining = getattr(watchdog, "replans_remaining", None)
            if isinstance(remaining, int) and not isinstance(remaining, bool):
                replans_remaining = remaining
        elif isinstance(result.stall_signal, Mapping):
            verdict = result.stall_signal.get("verdict")
            if isinstance(verdict, str) and verdict.strip():
                action_token = verdict.strip()
            raw_effects = result.stall_signal.get("preserve_effects")
            if isinstance(raw_effects, (list, tuple)):
                preserve_effects = [e for e in raw_effects if isinstance(e, str) and e.strip()]
            remaining = result.stall_signal.get("replans_remaining")
            if isinstance(remaining, int) and not isinstance(remaining, bool):
                replans_remaining = remaining

        contract_digest = getattr(stall, "contract_digest", None)
        if not contract_digest and isinstance(result.stall_signal, Mapping):
            contract_digest = result.stall_signal.get("contract_digest")
        if not contract_digest:
            user_request = getattr(subtask, "user_request", None)
            if isinstance(user_request, str) and user_request.strip():
                try:
                    from ultimate_agents.agent.contract import contract_digest as digest_of

                    contract_digest = digest_of(user_request)
                except Exception:  # noqa: BLE001 - digest is advisory for proposals
                    contract_digest = None

        try:
            outcome = await propose_on_stall(
                self.governance_client,
                task_id=getattr(task, "id", ""),
                task_status=getattr(getattr(task, "status", None), "value", None),
                project_id=getattr(task, "project_id", None) or None,
                case_id=getattr(task, "case_id", None),
                stalled_streak=getattr(stall, "stalled_streak", 0),
                action=action_token,
                subtask_id=subtask.id,
                preserve_effects=preserve_effects,
                contract_digest=contract_digest if isinstance(contract_digest, str) else None,
                replans_remaining=replans_remaining,
                principal_kind=self.proactive_principal[0],
                principal_id=self.proactive_principal[1],
            )
        except Exception:  # noqa: BLE001 - never fail the failure path
            logger.warning(
                "proactive proposal attempt failed for subtask %s", subtask.id[:8], exc_info=True
            )
            return
        self.last_proactive_outcome = outcome
        if outcome.submitted:
            logger.info(
                "Stalled subtask %s produced %d governed proposal(s) in %s mode",
                subtask.id[:8],
                len(outcome.submitted),
                outcome.mode.value,
            )

    def _maybe_stall_agent_redispatch(self, subtask: Subtask, result: SubtaskResult) -> bool:
        """Apply same-contract one-shot agent swap when policy says swap_once.

        Returns True when the subtask was reopened to Pending (caller must not
        mark Failed). Escalate / noop leave the subtask for the Failed path.
        """
        stall = stall_signal_from_mapping(result.stall_signal)
        if stall is None:
            return False
        try:
            from ultimate_agents.agent.registry import available_agents
        except Exception:  # pragma: no cover - registry import is hard dependency
            logger.warning(
                "Stall redispatch: agent registry unavailable for subtask %s",
                subtask.id[:8],
                exc_info=True,
            )
            return False

        decision = maybe_apply_stall_redispatch(
            subtask,
            stall=stall,
            available=available_agents(),
        )
        if decision.action == "swap_once":
            logger.info(
                "Stall redispatch: subtask %s → Pending with agent %s (episode key %s)",
                subtask.id[:8],
                decision.alternate_agent,
                STALL_EPISODE_KEY,
            )
            return True
        if decision.action == "escalate":
            logger.info(
                "Stall redispatch escalate for subtask %s: %s",
                subtask.id[:8],
                decision.reason,
            )
            # Ensure escalate stays non-retryable for outer dispatch.
            result.retryable = False
        return False

    def _maybe_coding_challenger(self, subtask: Subtask, result: SubtaskResult) -> bool:
        """Apply same-contract one-shot report-role challenger after success.

        Returns True when the subtask was reopened to Pending (caller must not
        mark Completed). Noop leaves the subtask for the Completed path —
        including when the challenger quota is already used.
        """
        try:
            from ultimate_agents.agent.registry import available_agents
        except Exception:  # pragma: no cover - registry import is hard dependency
            logger.warning(
                "Coding challenger: agent registry unavailable for subtask %s",
                subtask.id[:8],
                exc_info=True,
            )
            return False

        decision = maybe_apply_coding_challenger(
            subtask,
            success=True,
            available=available_agents(),
            champion_summary=getattr(result, "summary", None),
        )
        if decision.action == "challenge_once":
            logger.info(
                "Coding challenger: subtask %s → Pending with agent %s "
                "(eval_role=report; episode key %s)",
                subtask.id[:8],
                decision.challenger_agent,
                CHALLENGER_EPISODE_KEY,
            )
            return True
        return False

    def _bisect_task_failure(self, task: Task) -> dict[str, Any] | None:
        """Locate the first divergent subtask in a failed task graph (#107).

        Subtask ``depends_on`` edges are the computation graph; a completed
        node is a pass, a failed node is the divergence, and a still-pending
        independent node is not a divergence (its branch simply did not run
        before the task failed).  This uses the graph-bisection half of the
        module, not its input fuzzer.
        """
        from ultimate_agents.acceptance.diff_bisect_fuzzer import (
            ComputationGraph,
            DifferentialBisector,
            GraphNode,
            diff_bisect_fuzzer_enabled,
        )

        if not diff_bisect_fuzzer_enabled() or not task.subtasks:
            return None
        by_id = {subtask.id: subtask for subtask in task.subtasks}
        graph = ComputationGraph()
        remaining = list(task.subtasks)
        pending_ids = {subtask.id for subtask in remaining}
        while remaining:
            added = False
            for subtask in list(remaining):
                if any(dep not in by_id for dep in subtask.depends_on):
                    return None
                if any(dep in pending_ids for dep in subtask.depends_on):
                    continue
                graph.add(
                    GraphNode(
                        node_id=subtask.id,
                        op=(subtask.description[:80].strip() or "subtask"),
                        inputs=tuple(subtask.depends_on),
                    )
                )
                pending_ids.discard(subtask.id)
                remaining.remove(subtask)
                added = True
            if not added:
                logger.warning(
                    "Task %s failure bisect skipped: dependency cycle or missing node",
                    task.id,
                )
                return None

        # Pending subtasks are not evidence of divergence; only FAILED nodes
        # are. Marking them True keeps the first failure as the origin.
        matching = {
            subtask.id: subtask.status != SubtaskStatus.FAILED for subtask in task.subtasks
        }
        result = DifferentialBisector().bisect(graph, matching)
        if result.faulty_node is None:
            return None
        return {
            "faulty_node": result.faulty_node,
            "path": list(result.path),
            "divergence_index": result.divergence_index,
            "confidence": result.confidence,
        }

    def _report_task_failure_bisect(self, task: Task) -> dict[str, Any] | None:
        """Compute and record the #107 failure bisect for one failed task."""

        bisect = self._bisect_task_failure(task)
        if bisect is None:
            return None
        faulty = next(
            (subtask for subtask in task.subtasks if subtask.id == bisect["faulty_node"]),
            None,
        )
        logger.warning(
            "Task %s failure bisect: first divergent subtask %s (%s; path=%s; confidence=%.2f)",
            task.id,
            bisect["faulty_node"],
            (faulty.description[:60] if faulty is not None else "?"),
            " -> ".join(bisect["path"]),
            bisect["confidence"],
        )
        self._schedule_task_event(
            "task_failure_bisect",
            task.id,
            bisect["faulty_node"],
            bisect,
        )
        return bisect

    def _schedule_task_event(
        self,
        event_type: str,
        task_id: str,
        subtask_id: str,
        data: dict[str, Any],
    ) -> None:
        """Record one diagnostic task event without blocking the sync path."""

        try:
            event_task = asyncio.create_task(
                self.event_emitter.emit(
                    event_type,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    data=data,
                )
            )
        except RuntimeError:
            logger.debug("cannot schedule %s event (no running event loop)", event_type)
            return
        self._pending_events.add(event_task)
        event_task.add_done_callback(self._pending_events.discard)

    def _update_task_status(self, task: Task) -> None:
        """Update task status based on subtask states."""
        if task.subtasks and all(st.status == SubtaskStatus.COMPLETED for st in task.subtasks):
            task.status = TaskStatus.COMPLETED
            # Advisory in-memory aggregation — surfaces same-file conflicts
            # between concurrent subtasks early (non-fatal, does NOT write).
            # Runs before MergeArbiter so conflicts are visible in logs
            # before git-level merge is attempted. Fire-and-forget via
            # asyncio.create_task so the sync _update_task_status path is
            # not blocked (mirrors _schedule_arbitration below).
            self._schedule_aggregation(task)
            # Phase 2: fire git-level merge arbitration when all subtasks
            # complete. Opt-in — only when a MergeArbiter is configured.
            # Non-fatal: arbitration failures are logged, never crash task
            # completion. Fire-and-forget via asyncio.create_task so the
            # sync _update_task_status path is not blocked.
            if self.merge_arbiter is not None:
                self._schedule_arbitration(task)
        elif any(st.status == SubtaskStatus.FAILED for st in task.subtasks):
            done_statuses = (SubtaskStatus.COMPLETED, SubtaskStatus.FAILED)
            # A failed prerequisite can leave its descendants Pending forever.
            # Keep running independent ready work, but fail the parent once
            # nothing is active or eligible to run.
            active_statuses = (SubtaskStatus.ASSIGNED, SubtaskStatus.IN_PROGRESS)
            if all(st.status in done_statuses for st in task.subtasks) or (
                not any(st.status in active_statuses for st in task.subtasks)
                and self.select_next_subtask(task) is None
            ):
                was_failed = task.status == TaskStatus.FAILED
                task.status = TaskStatus.FAILED
                if not was_failed:
                    self._report_task_failure_bisect(task)

    async def _publish_task_update(self, task: Task) -> None:
        """Publish the current task snapshot to the gateway with bounded retry.

        ``_update_task_status`` is synchronous because it is also used by
        retry bookkeeping and existing callers. The async boundary belongs
        immediately after the state transition, where the caller can await
        publication and preserve the ordering: mutate -> publish -> evict.
        A NATS outage must not undo a locally-applied subtask result. Reusing
        the same snapshot on retry is safe because its content-derived message
        ID makes delivery idempotent at the gateway.
        """
        if self.nats_publisher is None:
            return
        attempts = 3
        failure_reason = "publisher returned False"
        for attempt in range(1, attempts + 1):
            try:
                published = await self.nats_publisher.publish_update(task)
                # NatsPublisher deliberately converts transport failures into
                # False so event paths stay non-raising.  Treat only an
                # explicit False as failure; older injected adapters that
                # return None on success remain backward compatible.
                if published is not False:
                    return
            except Exception:
                failure_reason = "publisher raised an exception"
                logger.debug(
                    "Task update publish attempt %d/%d failed for %s",
                    attempt,
                    attempts,
                    task.id,
                    exc_info=True,
                )

            if attempt < attempts:
                await asyncio.sleep(0)
                continue

            logger.warning(
                "Failed to publish task update for %s after %d attempts (%s)",
                task.id,
                attempts,
                failure_reason,
            )

    # Cap on retained tasks. Terminal tasks (Completed/Failed/Cancelled) beyond
    # this count are evicted to prevent unbounded growth on a long-running
    # worker. Mirrors the TypeScript orchestrator's evictCompletedTasks.
    MAX_RETAINED_TASKS: int = 200

    def evict_terminal_tasks(self) -> int:
        """Evict oldest terminal tasks when the map exceeds MAX_RETAINED_TASKS.

        Returns the number of tasks evicted.
        """
        if len(self.tasks) <= self.MAX_RETAINED_TASKS:
            return 0
        # Task has no completed_at; use created_at as the eviction ordering key.
        terminal = [
            (tid, t.created_at)
            for tid, t in self.tasks.items()
            if t.status in (TaskStatus.COMPLETED, TaskStatus.FAILED)
        ]
        if not terminal:
            return 0
        # Evict oldest terminal tasks first (smallest created_at).
        terminal.sort(key=lambda item: item[1])
        excess = len(self.tasks) - self.MAX_RETAINED_TASKS
        to_evict = min(excess, len(terminal))
        for tid, _ in terminal[:to_evict]:
            del self.tasks[tid]
        return to_evict

    def _schedule_aggregation(self, task: Task) -> None:
        """Schedule advisory result aggregation as a background task.

        Collects ``SubtaskResult`` objects from completed subtasks, sources
        ``base_files`` from the MergeArbiter's project path (if available),
        and runs the ``ResultAggregator`` to surface same-file conflicts.
        Advisory only — does NOT write merged content; MergeArbiter remains
        the writer. Non-fatal: aggregation failures are logged, never crash
        task completion.

        Mirrors ``_schedule_arbitration``: fire-and-forget via
        ``asyncio.create_task`` so the sync ``_update_task_status`` path is
        not blocked.
        """
        # Collect results from subtasks that have one (completed subtasks).
        subtask_results = [st.result for st in task.subtasks if st.result is not None]
        if not subtask_results:
            return
        verify_command = task.verify_command
        try:
            agg_task = asyncio.create_task(
                self._aggregate_results(
                    task.id,
                    subtask_results,
                    verify_command=verify_command,
                )
            )
        except RuntimeError:
            # No running event loop — cannot schedule. Log and skip.
            logger.warning(
                "Cannot schedule result aggregation for task %s (no running event loop)",
                task.id,
            )
            return
        # Hold a strong reference so the task is not GC'd mid-flight.
        self._pending_aggregation.add(agg_task)
        agg_task.add_done_callback(self._pending_aggregation.discard)

    async def _aggregate_results(
        self,
        task_id: str,
        subtask_results: list[SubtaskResult],
        verify_command: str | None = None,
    ) -> None:
        """Run advisory result aggregation for a completed task (non-fatal).

        Sources ``base_files`` from the MergeArbiter's project path if
        available; if no MergeArbiter or no project path, ``base_files``
        is empty (first-modifier-wins semantics). Logs the aggregation
        result — conflicts are warned about but never abort the task.
        Wrapped in try/except so aggregation failures never propagate.

        If the task has a ``verify_command``, it is passed to
        ``aggregate(verify_command=)`` so ``AggregatedResult.verification_passed``
        is populated (True/False — None means not verified).
        """
        try:
            base_files = self._collect_base_files(subtask_results)
            if verify_command is None:
                task = self.tasks.get(task_id)
                verify_command = task.verify_command if task is not None else None
            result = await self.aggregator.aggregate(
                subtask_results,
                base_files,
                verify_command=verify_command,
            )
            if result.conflict_files:
                logger.warning(
                    "Result aggregation for task %s: status=%s, "
                    "conflicts=%d (%s), merged=%d, verification=%s",
                    task_id,
                    result.status.value,
                    len(result.conflict_files),
                    ", ".join(result.conflict_files),
                    len(result.merged_files),
                    result.verification_passed,
                )
            else:
                logger.info(
                    "Result aggregation for task %s: status=%s, merged=%d files, verification=%s",
                    task_id,
                    result.status.value,
                    len(result.merged_files),
                    result.verification_passed,
                )
        except Exception:
            logger.exception(
                "Result aggregation failed for task %s (non-fatal)",
                task_id,
            )

    def _collect_base_files(
        self,
        subtask_results: list[SubtaskResult],
    ) -> dict[str, str]:
        """Source original file contents for the three-way merge base.

        Reads from the MergeArbiter's project path (if configured). Only
        files that appear in the subtask results' ``modified_files`` are
        read — avoids reading the entire workspace. If no MergeArbiter or
        no project path, returns ``{}`` (empty base — first-modifier-wins).
        """
        if self.merge_arbiter is None:
            return {}
        project_path = getattr(self.merge_arbiter, "_project_path", None)
        if not project_path:
            return {}

        # Collect all modified file paths across all subtask results.
        modified_paths: set[str] = set()
        for sr in subtask_results:
            for fc in sr.modified_files:
                if fc.file_path:
                    modified_paths.add(fc.file_path)

        base_files: dict[str, str] = {}
        root_real = os.path.realpath(project_path)
        for fpath in modified_paths:
            if os.path.isabs(fpath):
                logger.warning("Skipping absolute base path outside workspace: %s", fpath)
                continue
            full_path = os.path.realpath(os.path.join(root_real, fpath))
            try:
                if os.path.commonpath([root_real, full_path]) != root_real:
                    logger.warning("Skipping base path escaping workspace: %s", fpath)
                    continue
                with open(full_path, encoding="utf-8") as f:
                    base_files[fpath] = f.read()
            except (OSError, UnicodeDecodeError, ValueError):
                # File may not exist yet (created by a subtask) or be
                # binary — skip it. An empty/missing base is acceptable
                # (first-modifier-wins).
                logger.debug(
                    "Could not read base for %s (skipping): %s",
                    fpath,
                    full_path,
                )
        return base_files

    def _schedule_arbitration(self, task: Task) -> None:
        """Schedule merge arbitration as a background task (non-blocking).

        Collects the ``uc/subtask/<id>`` branch names from the task's
        subtasks (branch naming matches ``WorkspaceManager.acquire``:
        ``uc/subtask/{subtask_id[:12]}``).

        The created task is stored in ``self._pending_arbitration`` (a strong
        ref) so CPython's event loop cannot garbage-collect it before it
        completes. The coroutine removes itself from the set on exit.
        """
        from ultimate_agents.agent.workspace import subtask_branch
        from ultimate_agents.inference.agent import InferenceInfraAgent

        branches = [
            subtask_branch(
                st.id, inference=InferenceInfraAgent.requires_workspace(st.agent_config, st.steps)
            )
            for st in task.subtasks
        ]
        try:
            arb_task = asyncio.create_task(
                self._arbitrate_task(
                    task.id,
                    branches,
                    project_id=str(getattr(task, "project_id", "") or ""),
                )
            )
        except RuntimeError:
            # No running event loop — cannot schedule. Log and skip.
            logger.warning(
                "Cannot schedule merge arbitration for task %s (no running event loop)",
                task.id,
            )
            return
        # Hold a strong reference so the task is not GC'd mid-flight.
        self._pending_arbitration.add(arb_task)
        arb_task.add_done_callback(self._pending_arbitration.discard)

    async def _arbitrate_task(
        self,
        task_id: str,
        branches: list[str],
        *,
        project_id: str = "",
    ) -> None:
        """Run merge arbitration for a completed task (non-fatal).

        T9 #651 / D9 #646: when a merge gate is wired (gRPC gateway), the
        arbiter must hold a grant BEFORE merging. ``granted=False`` → log
        and skip (never merge unauthorized); ``idempotent_replay=True`` →
        the merge already reported — skip execution AND the report. On a
        fresh grant, arbitrate then report with the grant key (the report
        itself is non-fatal). Without a gate, legacy un-gated arbitration
        is preserved.

        Wrapped in try/except so arbitration failures never propagate to
        the task-completion path.
        """
        if self.merge_arbiter is None:
            return
        from ultimate_agents.knowledge.model import KnowledgeScope

        branch = str(
            getattr(self.merge_arbiter, "base_branch", "")
            or os.environ.get("UC_REPO_BASE_BRANCH", "")
            or "main"
        )
        knowledge_scope = KnowledgeScope(
            graph_id=task_id,
            repo_id=project_id,
            branch=branch,
        )
        grant: dict[str, Any] | None = None
        try:
            if self.merge_gate is not None:
                grant = await self.merge_gate.issue_merge_grant(task_id)
                if not grant.get("granted", False):
                    logger.warning(
                        "Merge grant refused for task %s: %s — merge skipped "
                        "(graph not quiescent or gate error)",
                        task_id,
                        grant.get("error") or "unspecified",
                    )
                    return
                if grant.get("idempotent_replay", False):
                    logger.info(
                        "Merge grant already consumed for task %s (replay) "
                        "— merge skipped, no-op report",
                        task_id,
                    )
                    return
            logger.info(
                "Starting merge arbitration for task %s (%d branches)",
                task_id,
                len(branches),
            )
            result = await self.merge_arbiter.arbitrate(
                branches, knowledge_scope=knowledge_scope
            )
            logger.info(
                "Merge arbitration for task %s: status=%s, merged=%d, conflicts=%d, push=%s",
                task_id,
                result.get("status"),
                len(result.get("merged_branches", [])),
                len(result.get("conflict_branches", [])),
                result.get("push_status"),
            )
            if self.merge_gate is not None and grant is not None:
                key = grant.get("merge_idempotency_key", "")
                report = await self.merge_gate.report_merge_outcome(
                    task_id,
                    key,
                    {
                        "status": str(result.get("status", "")),
                        "merged_branches": list(result.get("merged_branches", [])),
                        "conflict_branches": list(result.get("conflict_branches", [])),
                        "push_status": str(result.get("push_status", "")),
                    },
                )
                if not report.get("accepted", False):
                    logger.warning(
                        "Merge report rejected for task %s (key=%s…): "
                        "unknown/superseded key — stale aggregation loses",
                        task_id,
                        key[:8],
                    )
        except Exception as exc:
            logger.exception(
                "Merge arbitration failed for task %s (non-fatal)",
                task_id,
            )
            if self.merge_gate is not None and grant is not None:
                key = grant.get("merge_idempotency_key", "")
                try:
                    await self.merge_gate.report_merge_outcome(
                        task_id,
                        key,
                        {
                            "status": "failed",
                            "merged_branches": [],
                            "conflict_branches": [],
                            "push_status": "failed",
                            "error": str(exc)[:500],
                        },
                    )
                except Exception:
                    logger.debug(
                        "Failed to report merge arbitration error for task %s",
                        task_id,
                        exc_info=True,
                    )

    # ── Task queries ───────────────────────────────────────────

    def get_task_status(self, task_id: str) -> Task | None:
        """Get current task state."""
        return self.tasks.get(task_id)

    def _parallact_conflicts_with_active(
        self,
        candidate: Subtask,
        active: list[Subtask],
    ) -> bool:
        """Whether a candidate's declared file scope conflicts with active work.

        Only declared ``file_constraints`` are compared; the mesh's
        capability/evidence layer is not used because the orchestrator has no
        per-agent verification evidence.  Flag-gated by ``UC_PARALLACT_MESH``.
        """
        from ultimate_agents.agent.parallact_mesh import (
            AgentCapability,
            ParallactMesh,
            WriteScope,
        )

        mesh = ParallactMesh()
        for subtask in [*active, candidate]:
            mesh.register_capability(
                AgentCapability(
                    subtask.id,
                    role=subtask.id,
                    evidence_partitioned=True,
                )
            )
            mesh.register_scope(
                WriteScope(
                    subtask.id,
                    paths=frozenset(subtask.file_constraints),
                )
            )
        return any(
            conflict.left == candidate.id or conflict.right == candidate.id
            for conflict in mesh.conflicts()
        )

    def select_next_subtask(
        self,
        task: Task,
        worker_capabilities: list[str] | None = None,
    ) -> Subtask | None:
        """Select the next ready (pending, deps met) subtask.

        If worker_capabilities is provided, only return subtasks whose
        required_capabilities are a subset of worker_capabilities (ALL match).
        With ``UC_PARALLACT_MESH`` set, a candidate whose declared file
        constraints overlap an active subtask is skipped so two agents cannot
        be dispatched into the same path.
        """
        completed_ids = {st.id for st in task.subtasks if st.status == SubtaskStatus.COMPLETED}
        active = [
            st
            for st in task.subtasks
            if st.status in (SubtaskStatus.ASSIGNED, SubtaskStatus.IN_PROGRESS)
        ]
        from ultimate_agents.agent.parallact_mesh import parallact_mesh_enabled

        guard_conflicts = parallact_mesh_enabled() and bool(active)
        worker_caps = set(worker_capabilities) if worker_capabilities else None
        for st in task.subtasks:
            if st.status != SubtaskStatus.PENDING:
                continue
            # Check dependencies
            if not all(dep in completed_ids for dep in st.depends_on):
                continue
            # Check capabilities
            if worker_caps is not None and st.required_capabilities:
                if not set(st.required_capabilities).issubset(worker_caps):
                    continue
            if guard_conflicts and self._parallact_conflicts_with_active(st, active):
                continue
            return st
        return None

    # ── Task control ───────────────────────────────────────────

    def pause_task_local(self, task_id: str) -> bool:
        """Pause a task from a NATS event and report whether it changed."""
        task = self.tasks.get(task_id)
        if task and task.status == TaskStatus.IN_PROGRESS:
            task.status = TaskStatus.PAUSED
            task.update_timestamp()
            return True
        return False

    def resume_task_local(self, task_id: str) -> bool:
        """Resume a paused task from a NATS event and report whether it changed."""
        task = self.tasks.get(task_id)
        if task and task.status == TaskStatus.PAUSED:
            task.status = TaskStatus.IN_PROGRESS
            task.update_timestamp()
            return True
        return False

    async def cancel_task(self, task_id: str, subtask_id: str | None = None) -> bool:
        """Cancel a task or specific subtask."""
        task = self.tasks.get(task_id)
        if not task:
            return False
        if subtask_id:
            for st in task.subtasks:
                if st.id == subtask_id:
                    st.status = SubtaskStatus.FAILED
                    self._update_task_status(task)
                    task.update_timestamp()
                    return True
            return False
        task.status = TaskStatus.FAILED
        task.update_timestamp()
        return True

    # ── Night-window exclusive mode ─────────────────────────────

    @property
    def night_window_active(self) -> bool:
        """Whether the night window is active (exclusive mode).

        When True, real-time (non-scheduled) task submissions defer to
        ``_pending_tasks``; scheduled tasks bypass the queue. Driven by
        NATS ``schedule.window.opened``/``closed`` events.
        """
        return self._night_window_active

    def set_night_window_active(self, active: bool) -> None:
        """Toggle night-window exclusive mode.

        Called by nats_worker on ``schedule.window.opened`` (True) /
        ``schedule.window.closed`` (False) events. The ``closed`` handler
        also calls ``flush_pending_tasks()`` to drain the backlog.

        Args:
            active: True to enter exclusive mode (defer real-time tasks);
                False to exit (real-time tasks execute normally).
        """
        if self._night_window_active == active:
            return
        self._night_window_active = active
        logger.info(
            "Night window %s (exclusive mode %s, pending backlog=%d)",
            "opened" if active else "closed",
            "active" if active else "inactive",
            len(self._pending_tasks),
        )

    # ── Convenience properties ─────────────────────────────────

    @property
    def pending_task_count(self) -> int:
        # Tasks are submitted as IN_PROGRESS (never CREATED); "pending" means
        # active (not yet terminal). Count IN_PROGRESS + PAUSED.
        return sum(
            1
            for t in self.tasks.values()
            if t.status in (TaskStatus.IN_PROGRESS, TaskStatus.PAUSED)
        )

    async def flush_pending_tasks(self) -> list[Task]:
        """Flush the night-window pending backlog.

        Drains ``_pending_tasks`` — each deferred task is re-submitted via
        the normal ``submit_task`` path (decomposition + dispatch), with
        ``_scheduled=False`` (they are real-time tasks that were deferred).
        The list is cleared before re-submission so a re-entrant defer (if
        the window reopens mid-flush) starts fresh.

        Called by nats_worker on ``schedule.window.closed`` (after setting
        ``night_window_active=False``) and by the dashboard
        ``flushpendingtasks`` RPC.

        Returns:
            The list of re-submitted Task objects (may be shorter than the
            backlog if some fail to decompose).
        """
        if not self._pending_tasks:
            return []
        backlog = self._pending_tasks
        self._pending_tasks = []
        logger.info("Flushing %d deferred task(s) from _pending_tasks", len(backlog))
        executed: list[Task] = []
        for entry in backlog:
            try:
                task = await self.submit_task(
                    entry["description"],
                    project_id=entry["project_id"],
                    task_id=entry["task_id"],
                    agent_config=entry.get("agent_config"),
                    _scheduled=False,
                    verify_command=entry.get("verify_command"),
                    agent_kind=entry.get("agent_kind", ""),
                )
                executed.append(task)
            except Exception:
                logger.exception(
                    "Failed to re-submit deferred task %s during flush",
                    entry.get("task_id"),
                )
        logger.info("Flushed %d/%d deferred task(s)", len(executed), len(backlog))
        return executed
