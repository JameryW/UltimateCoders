"""NATS Worker -- bridges gRPC TaskService with Python Orchestrator.

Long-running process that:
1. Subscribes to ``uc.task.submit`` (published by the Rust gRPC server)
2. Calls ``Orchestrator.submit_task()`` for each submission (sandbox decomposition)
3. Publishes status updates to ``uc.task.update`` (consumed by the gRPC server)
4. Publishes real-time events to ``uc.task.event`` (consumed by the gRPC server)
5. Publishes heartbeats to ``uc.heartbeat`` every 30 seconds

Entry point::

    python -m ultimate_agents.nats_worker

Environment variables::

    UC_NATS_URL          NATS server URL (default: nats://localhost:4222)
    UC_PROJECT_PATH      Project path for sandbox (default: current directory)
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import itertools
import json
import logging
import os
import re
import signal
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import nats
from nats.aio.client import Client as NatsClient
from nats.aio.subscription import Subscription

from ultimate_agents.agent.orchestrator import Orchestrator
from ultimate_agents.agent.radio import (
    RADIO_INBOX_DIR_ENV,
    RadioFileInbox,
    RadioMessage,
)
from ultimate_agents.agent.types import (
    DispatchMode,
    StepUsage,
    Subtask,
    SubtaskResult,
    SubtaskReview,
    SubtaskStatus,
    SubtaskUsage,
    Task,
    TaskStatus,
    WorkflowStep,
    _resolve_agent_config_field,
)
from ultimate_agents.agent.worker import Worker
from ultimate_agents.dashboard.event_history import (
    EventHistoryUnavailableError,
    list_event_history,
)
from ultimate_agents.engine import Engine
from ultimate_agents.submission_dedup import SubmissionDedup, submission_identity

logger = logging.getLogger(__name__)

# A millisecond timestamp is enough to avoid the old 5-second bucket
# collisions in normal operation, but two async callbacks can still run in
# the same millisecond. Keep a process-local sequence in the opaque message
# ID to make those events distinct as well. NATS redeliveries reuse the
# already-published payload, so they retain the same ID and still deduplicate.
_TASK_EVENT_MESSAGE_SEQUENCE = itertools.count()

# ── NATS subject constants (must match Rust server.rs) ──────────

NATS_SUBJECT_TASK_SUBMIT: str = "uc.task.submit"
NATS_SUBJECT_TASK_UPDATE: str = "uc.task.update"
NATS_SUBJECT_TASK_SNAPSHOT_REQUEST: str = "uc.task.snapshot.request"
NATS_SUBJECT_TASK_EVENT: str = "uc.task.event"
NATS_SUBJECT_HEARTBEAT: str = "uc.heartbeat"
NATS_SUBJECT_SUBTASK_EXECUTE: str = "uc.subtask.execute"
NATS_SUBJECT_FILE_CHANGED: str = "uc.file.changed"
NATS_SUBJECT_MEMORY_CHANGED: str = "uc.memory.changed"
# Night-window exclusive mode events (published by the Rust window watcher,
# #557/#559). Driven the Python Orchestrator's night_window_active flag.
NATS_SUBJECT_WINDOW_OPENED: str = "schedule.window.opened"
NATS_SUBJECT_WINDOW_CLOSED: str = "schedule.window.closed"

# ── Execution contract handshake (T1 #637) ────────────────────
#
# Must equal ``uc_types::CONTRACT_VERSION`` in crates/uc-types
# (Rust gateway). The gateway REFUSES registration/heartbeat on a
# non-empty mismatch and treats empty (a pre-handshake worker) as
# accepted-but-not-dispatchable. Gateway and workers are upgraded in
# LOCKSTEP — when this value changes, both sides ship together.
CONTRACT_VERSION: str = "v1"


def _gateway_owns_dispatch() -> bool:
    """Return True when the Rust gateway owns subtask dispatch rather than the local worker."""
    return os.environ.get("UC_GATEWAY_OWNS_DISPATCH", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _outcome_is_settled(existing: dict | None, attempt: int) -> bool:
    """Whether a stored terminal outcome already answers this dispatch.

    Settled when the stored attempt is at least the incoming one (a
    redelivery), or when it recorded a success: re-running work that
    already succeeded can duplicate its side effects, and a higher attempt
    number alone is not a reason to redo it.
    """
    if not existing:
        return False
    if int(existing.get("attempt", -1)) >= attempt:
        return True
    return bool(((existing.get("event") or {}).get("data") or {}).get("success"))


def _execution_envelope(graph_id: str, node_id: str, attempt: int) -> dict[str, str]:
    """Execution-envelope fields for a ``uc.subtask.execute`` dispatch (T1 #637).

    MUST stay byte-compatible with ``uc_types::ExecutionEnvelope::for_dispatch``
    (Rust ``crates/uc-types/src/envelope.rs``): identity mapping
    ``graph_id = task_id``, ``node_id = subtask_id``, ``attempt_id =
    dispatch_retry_count``, ``worker_epoch = ""``, and
    ``idempotency_key = sha256("{graph}:{node}:{attempt}")`` hex, first 32
    chars — deterministic, no timestamp component. Every publisher of
    ``uc.subtask.execute`` (Rust gateway AND this Python orchestrator-mode
    re-dispatch path) merges these keys into the payload so workers always
    see the envelope; the cross-language golden in
    ``tests/python/test_nats_worker_helpers.py`` pins the digest.
    """
    import hashlib

    attempt_id = str(attempt)
    digest = hashlib.sha256(f"{graph_id}:{node_id}:{attempt_id}".encode()).hexdigest()
    return {
        "graph_id": graph_id,
        "node_id": node_id,
        "attempt_id": attempt_id,
        "idempotency_key": digest[:32],
        "worker_epoch": "",
        "contract_version": CONTRACT_VERSION,
    }


# ── Payload types ───────────────────────────────────────────────


def _make_task_update_payload(task: Task, *, partial: bool = False) -> dict[str, Any]:
    """Build a ``uc.task.update`` payload from a Task object.

    The format matches the Rust ``NatsTaskUpdate`` struct so the
    gRPC server can parse it with ``serde_json::from_slice``. ``partial``
    marks worker-only updates that contain one subtask rather than the
    complete parent snapshot.
    Includes a ``message_id`` for deduplication (at-least-once NATS delivery).
    """
    import hashlib

    subtasks = []
    for st in task.subtasks:
        # The gateway's NATS snapshot schema carries subtask description but
        # has no original-request field. Preserve output and safety constraints
        # in the description it later dispatches to the remote worker.
        dispatched_description = st.description
        if not partial and st.user_request and st.user_request != st.description:
            dispatched_description = (
                f"{st.description}\n\nOriginal user request and constraints: {st.user_request}"
            )
        entry: dict[str, Any] = {
            "subtask_id": st.id,
            "status": _subtask_status_to_nats(st.status),
            "description": dispatched_description,
            "depends_on": st.depends_on,
            # T4 #640: attempt identity of the reporting side — the gateway
            # fences partial (worker-sourced) updates whose attempt is older
            # than the subtask's current one (fenced/re-dispatched attempt).
            "attempt_id": st.dispatch_retry_count,
        }
        if not partial:
            # Complete snapshots own execution configuration. Worker reports
            # carry results only and cannot replace scheduling constraints.
            entry.update(
                agent_config_json=json.dumps(st.agent_config),
                required_capabilities=st.required_capabilities,
                file_constraints=st.file_constraints,
                expected_output=st.expected_output,
                workflow_steps=[
                    {
                        **{
                            key: value
                            for key, value in step.to_dict().items()
                            if key != "agent_config"
                        },
                        "agent_config_json": json.dumps(step.agent_config),
                    }
                    for step in st.steps
                ],
            )
        if st.assigned_worker is not None:
            entry["assigned_worker"] = st.assigned_worker
        if st.result is not None:
            entry["result"] = st.result.summary
            entry["modified_files"] = [
                {
                    "path": fc.file_path,
                    "change_type": fc.change_type.value,
                    "diff": fc.diff,
                }
                for fc in st.result.modified_files
            ]
            # V10 #17: only observed, successful test measurements become a
            # test contract. Absent means the worker did not run a test
            # command; the gateway must not treat that as "all tests pass".
            test_execution = st.result.test_execution
            if isinstance(test_execution, dict) and test_execution.get("status") == "ok":
                entry["test_contract"] = {
                    "f2p_tests": list(
                        test_execution.get("f2p_tests")
                        or test_execution.get("f2p")
                        or []
                    ),
                    "p2p_tests": list(
                        test_execution.get("p2p_tests")
                        or test_execution.get("p2p")
                        or []
                    ),
                    "broken_tests": list(test_execution.get("broken") or []),
                }
            # V10 #7: an evidence-backed boundary challenge may be attached by
            # the planner. The gateway adjudicates it against file_constraints;
            # this payload only carries the request, never an approval.
            challenge = (st.agent_config or {}).get("boundary_challenge")
            if isinstance(challenge, dict):
                target_file = challenge.get("target_file")
                evidence_line = challenge.get("evidence_line")
                if isinstance(target_file, str) and target_file.strip() and isinstance(
                    evidence_line, str
                ) and evidence_line.strip():
                    entry["boundary_challenge"] = {
                        "target_file": target_file.strip(),
                        "ast_symbol": str(challenge.get("ast_symbol") or "").strip(),
                        "evidence_line": evidence_line.strip(),
                        "reason": str(challenge.get("reason") or "").strip(),
                    }
            if st.result.error:
                entry["error"] = st.result.error[:500]
            if st.result.retry_count:
                entry["retry_count"] = st.result.retry_count
            # T15 #660: this is the ONLY place subtask entries are assembled, so
            # emitting usage here covers every uc.task.update publisher (the
            # incremental worker result, the periodic snapshot, and the final
            # one) without touching a call site. Emitted only when a producer
            # attached a block — an absent key means "not reported", and the
            # gateway keeps execution_events.cost/tokens NULL rather than 0.
            if st.result.usage is not None:
                entry["usage"] = st.result.usage.to_dict()
            # T18 #668: same chokepoint, same argument as `usage` above — this
            # is the ONLY place subtask entries are assembled, so emitting the
            # per-step disaggregation here reaches every publisher (the
            # incremental worker result, the periodic snapshot, and the final
            # one) without touching a call site. Omitted when empty, which
            # keeps the pre-T18 publisher byte-identical for a result that
            # carries no step records.
            if st.result.step_usages:
                entry["steps"] = [s.to_dict() for s in st.result.step_usages]
            # T16 #661: same chokepoint argument as usage above — a verdict is
            # emitted only when a review node actually produced one.
            if st.result.review is not None:
                entry["review"] = st.result.review.to_dict()
        subtasks.append(entry)

    payload: dict[str, Any] = {
        "task_id": task.id,
        "status": _task_status_to_nats(task.status),
        "subtasks": subtasks,
        "partial": partial,
    }
    if not partial:
        # Keep the task identity context in complete snapshots so a gateway
        # that restarted while this worker was running can rehydrate the task
        # instead of discarding the first post-restart update.
        payload["description"] = task.description
        payload["project_id"] = task.project_id
        payload["agent_kind"] = getattr(task, "agent_kind", "coding")
    if task.result is not None:
        payload["result"] = task.result

    # The previous time bucket ID collapsed distinct snapshots emitted within
    # five seconds (for example InProgress followed by Failed) into one NATS
    # dedup key. Hash the snapshot instead: identical retries remain
    # idempotent, while every actual state change reaches the Rust TaskStore.
    snapshot = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()[:16]
    payload["message_id"] = f"{task.id}:update:{digest}"
    return payload


def _make_task_event_payload(
    event_type: str,
    task_id: str,
    subtask_id: str = "",
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a ``uc.task.event`` payload.

    The format matches the Rust ``NatsTaskEvent`` struct.
    Includes a ``message_id`` for deduplication (at-least-once NATS delivery).
    """
    import time

    ts_ms = int(time.time() * 1000)
    # message_id must be unique per *distinct* event. A coarse 5s bucket
    # collided two same-type events for one subtask within 5s (e.g. two
    # subtask_progress phase transitions) → the Rust-side dedup
    # (check_and_record_message_id, 5min TTL) dropped the second as a
    # duplicate, losing real state transitions. Use ms precision instead:
    # NATS redeliveries resend the identical payload (same message_id) so
    # they still dedup. The sequence closes the remaining same-ms collision
    # window without changing the raw millisecond timestamp suffix.
    # Re-publishes after a worker retry get a new ms and may double-record,
    # but the event-store replay is idempotent (SubtaskProgress is a no-op,
    # SubtaskCompleted/Failed overwrite in place).
    sequence = next(_TASK_EVENT_MESSAGE_SEQUENCE)
    message_id = f"{task_id}:{event_type}:{subtask_id}:{sequence}:{ts_ms}"
    payload: dict[str, Any] = {
        "v": 1,
        "message_id": message_id,
        "type": event_type,
        "task_id": task_id,
    }
    if subtask_id:
        payload["subtask_id"] = subtask_id
    if data:
        payload["data"] = data
    else:
        payload["data"] = {}
    return payload


def _task_status_to_nats(status: TaskStatus) -> str:
    """Convert TaskStatus enum to the string format expected by the
    Rust gRPC server's ``task_status_from_str()`` function."""
    # The Rust side expects CamelCase status names:
    # Created, Planning, InProgress, Completed, Failed, Paused
    mapping = {
        TaskStatus.CREATED: "Created",
        TaskStatus.PLANNING: "Planning",
        TaskStatus.IN_PROGRESS: "InProgress",
        TaskStatus.COMPLETED: "Completed",
        TaskStatus.FAILED: "Failed",
        TaskStatus.PAUSED: "Paused",
    }
    return mapping.get(status, status.value)


def _subtask_status_to_nats(status: SubtaskStatus) -> str:
    """Convert SubtaskStatus enum to the string format expected by
    the Rust gRPC server's ``subtask_status_from_str()`` function."""
    mapping = {
        SubtaskStatus.PENDING: "Pending",
        SubtaskStatus.ASSIGNED: "Assigned",
        SubtaskStatus.IN_PROGRESS: "InProgress",
        SubtaskStatus.COMPLETED: "Completed",
        SubtaskStatus.FAILED: "Failed",
        SubtaskStatus.CONFLICTED: "Conflicted",
    }
    return mapping.get(status, status.value)


def _dispatch_mode_from_payload(raw: Any) -> DispatchMode:
    """Parse a dispatch_mode from a NATS payload into a DispatchMode.

    Rust serializes the DispatchMode enum as its variant NAME
    (``"PreferRemote"`` / ``"Remote"`` — PascalCase), while Python's enum
    values are lowercase (``"prefer_remote"``). Accept either form,
    case-insensitively, and fall back to PreferRemote (the default) on
    anything unrecognized so a bad value never crashes the worker.

    T5 #641 / D4 #633 Q1: ``DispatchMode.Local`` was removed — a legacy
    wire value of ``"local"`` falls back to PreferRemote during the
    upgrade window (same policy as the Rust side's ``_ => PreferRemote``).

    ponytail: case-insensitive match over a small map; upgrade path is
    making DispatchMode itself tolerant via _missing_.
    """
    if not isinstance(raw, str) or not raw.strip():
        return DispatchMode.PREFER_REMOTE
    key = raw.strip().lower()
    return {
        "preferremote": DispatchMode.PREFER_REMOTE,
        "prefer_remote": DispatchMode.PREFER_REMOTE,
        "remote": DispatchMode.REMOTE,
    }.get(key, DispatchMode.PREFER_REMOTE)


# ── MergeGate (T9 #651 / D9 #646) ───────────────────────────────


class MergeGate:
    """Merge-barrier gate adapter over the gRPC Engine.

    The Orchestrator's merge arbitration consults this gate BEFORE merging:
    ``issue_merge_grant`` returns the gateway's decision (granted +
    deterministic ``merge_idempotency_key``), and ``report_merge_outcome``
    reports the outcome carrying that key. Opt-in — only wired when a gRPC
    gateway endpoint is configured; without a gate, legacy un-gated
    arbitration is preserved (no-gateway deployments).
    """

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    async def issue_merge_grant(self, graph_id: str) -> dict:
        """Ask the gateway for a merge grant (fail-closed on any error)."""
        return await self._engine.issue_merge_grant_async(graph_id)

    async def report_merge_outcome(
        self,
        graph_id: str,
        merge_idempotency_key: str,
        outcome: dict,
    ) -> dict:
        """Report the merge outcome carrying the grant key (non-fatal)."""
        return await self._engine.report_merge_outcome_async(
            graph_id,
            merge_idempotency_key,
            str(outcome.get("status", "")),
            list(outcome.get("merged_branches", [])),
            list(outcome.get("conflict_branches", [])),
            str(outcome.get("push_status", "no_push")),
        )


# ── NatsPublisher ───────────────────────────────────────────────


class NatsPublisher:
    """Publishes Orchestrator state changes to NATS.

    Injected into the Orchestrator as an optional dependency so that
    every state transition is mirrored to the gRPC server's TaskStore
    via the NATS message bus.
    """

    def __init__(self, nc: NatsClient) -> None:
        self._nc = nc

    async def publish_terminal(self, event: dict, update: dict) -> bool:
        """Confirm both recipients applied the immutable outbox payload."""
        try:
            for subject, payload, recipient in (
                (NATS_SUBJECT_TASK_EVENT, event, "coordinator"),
                (NATS_SUBJECT_TASK_UPDATE, update, "gateway"),
            ):
                response = await self._nc.request(
                    subject,
                    json.dumps(payload).encode(),
                    timeout=5,
                    headers={"UC-Recipient": recipient},
                )
                if json.loads(response.data).get("message_id") != payload["message_id"]:
                    return False
            return True
        except Exception:
            logger.warning("Terminal outcome awaits recipient confirmation", exc_info=True)
            return False

    async def confirm_update(self, update: dict) -> bool:
        """Wait for the Gateway's durable full-snapshot confirmation."""
        try:
            response = await self._nc.request(
                NATS_SUBJECT_TASK_UPDATE,
                json.dumps(update).encode(),
                timeout=5,
                headers={"UC-Recipient": "gateway"},
            )
            return json.loads(response.data).get("message_id") == update["message_id"]
        except Exception:
            logger.warning("Coordinator snapshot awaits Gateway confirmation", exc_info=True)
            return False

    async def publish_update(self, task: Task, *, partial: bool = False) -> bool:
        """Publish a task status update, optionally marking it partial.

        Returns ``True`` when NATS accepted the publish and ``False`` when
        serialization or transport failed.  The method remains non-raising so
        fire-and-forget event paths keep their graceful-degradation behaviour,
        while callers that need delivery guarantees (for example the
        Orchestrator's terminal snapshot path) can retry deliberately.
        """
        payload = _make_task_update_payload(task, partial=partial)
        return await self._publish(NATS_SUBJECT_TASK_UPDATE, payload)

    async def publish_event(
        self,
        event_type: str,
        task_id: str,
        subtask_id: str = "",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """Publish a task event to ``uc.task.event``.

        Events include a ``v`` (version) field for future schema migration.
        """
        payload = _make_task_event_payload(event_type, task_id, subtask_id, data)
        payload["v"] = 1
        return await self._publish(NATS_SUBJECT_TASK_EVENT, payload)

    async def publish_radio(self, subject: str, payload: dict[str, Any]) -> bool:
        """Publish one AgentRadio message to its graph-scoped subject.

        The worker only asks the transport to deliver an already-formed radio
        message; it never invents routing or mutates the payload. Invalid
        subjects and non-mapping payloads are rejected without publishing.
        """
        if not isinstance(subject, str) or not subject.startswith("uc.radio."):
            logger.warning("Refusing AgentRadio publish to invalid subject")
            return False
        if not isinstance(payload, dict):
            logger.warning("Refusing AgentRadio publish with a non-mapping payload")
            return False
        return await self._publish(subject, payload)

    async def publish_file_changed(self, payload: dict[str, Any]) -> bool:
        """Publish a flat FileChangeEvent directly to ``uc.file.changed``."""
        if not isinstance(payload, dict):
            logger.warning("Refusing file_changed publish with non-mapping payload")
            return False
        return await self._publish(NATS_SUBJECT_FILE_CHANGED, payload)

    async def publish_submit(
        self,
        task_id: str,
        description: str,
        project_id: str = "",
        agent_config: dict[str, Any] | None = None,
    ) -> bool:
        """Publish a task submission to ``uc.task.submit``.

        Used by the Dashboard (and gRPC server) to route task submissions
        through NATS so the independent Python consumer processes them
        with the real Orchestrator (LLM decomposition + Worker execution).

        Args:
            task_id: UUID for the new task (caller generates it).
            description: Task description text.
            project_id: Optional project/repository context.
        """
        payload: dict[str, Any] = {
            "task_id": task_id,
            "description": description,
            "project_id": project_id,
        }
        if agent_config is not None:
            payload["agent_config"] = agent_config
        return await self._publish(NATS_SUBJECT_TASK_SUBMIT, payload)

    async def publish_memory_changed(
        self,
        project_id: str,
        key: str,
        action: str = "write",
        source_worker: str = "",
    ) -> bool:
        """Broadcast a memory change to ``uc.memory.changed``.

        Other Workers subscribe and invalidate stale local search-cache
        entries, so a write on Worker A is visible to Worker B without
        waiting for the next cache miss.
        """
        payload: dict[str, Any] = {
            "project_id": project_id,
            "key": key,
            "action": action,
            "source_worker": source_worker,
        }
        return await self._publish(NATS_SUBJECT_MEMORY_CHANGED, payload)

    async def publish_heartbeat(
        self, consumer_id: str, worker_info: dict[str, Any] | None = None
    ) -> bool:
        """Publish a heartbeat to ``uc.heartbeat``."""
        payload: dict[str, Any] = {
            "consumer_id": consumer_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if worker_info:
            payload.update(worker_info)
        return await self._publish(NATS_SUBJECT_HEARTBEAT, payload)

    async def _publish(self, subject: str, payload: dict[str, Any]) -> bool:
        """Serialize and publish a JSON payload, returning delivery status."""
        try:
            data = json.dumps(payload).encode("utf-8")
            await self._nc.publish(subject, data)
            return True
        except Exception:
            logger.warning("Failed to publish to %s", subject, exc_info=True)
            return False


# ── NatsWorker ──────────────────────────────────────────────────


class NatsWorker:
    """Long-running NATS consumer that bridges gRPC TaskService with
    the Python Orchestrator.

    Lifecycle::

        worker = NatsWorker()
        await worker.start()   # connects, subscribes, starts heartbeat
        ...                    # runs until stop() or SIGINT
        await worker.stop()    # graceful shutdown
    """

    def __init__(
        self,
        nats_url: str = "nats://localhost:4222",
        project_path: str = "",
        mode: str = "default",
        grpc_endpoint: str | None = None,
    ) -> None:
        self._nats_url = nats_url
        self._project_path = project_path
        self._consumer_id = str(uuid.uuid4())
        self._mode = mode  # "default" or "worker"
        self._grpc_endpoint = grpc_endpoint

        # Will be initialized in start()
        self._nc: NatsClient | None = None
        self._publisher: NatsPublisher | None = None
        self._engine: Engine | None = None
        self._orchestrator: Orchestrator | None = None
        self._worker: Worker | None = None
        self._grpc_reg_engine: Engine | None = None  # for WorkerService registration
        self._distributed_detector: Any | None = None  # set in _init_components
        self._subscriptions: list[Subscription] = []
        self._heartbeat_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._outbox_task: asyncio.Task | None = None
        self._runtime_state = None
        self._snapshot_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._running = False
        # Event-driven dispatch: set when a subtask completes/fails, wakes _execute_subtasks.
        # ponytail: constructed lazily in start() — asyncio.Event() binds a loop at
        # construction on Python 3.9, which raises RuntimeError if NatsWorker() is
        # instantiated outside a running loop (e.g. in tests). 3.10+ defers binding.
        self._dispatch_event: asyncio.Event | None = None
        # Remote worker discovery via heartbeat
        self._known_remote_workers: dict[str, dict[str, Any]] = {}
        # ponytail: F56 — dispatch time of each remote-assigned subtask, so the
        # cleanup loop can reclaim ones whose result event got lost. "remote"
        # is never a key in _known_remote_workers, so the stale-worker path
        # could never see them — they stuck ASSIGNED forever.
        self._remote_dispatched_at: dict[str, datetime] = {}
        self._cleanup_task: asyncio.Task | None = None  # type: ignore[type-arg]
        # Hold fire-and-forget subtask execution tasks so asyncio's weak-ref GC
        # can't reap them before they run — a reaped _execute_subtasks task
        # silently abandons a task's subtasks until the 600s heartbeat timeout
        # marks the task Failed (the "OMP session interruption" symptom).
        # Set is safe to construct in __init__ (does not bind an event loop).
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # A cancellation can arrive after a remote subtask has been queued.
        # Remember it so that queued deliveries never start a sandbox process.
        self._cancelled_task_ids: set[str] = set()
        # A pause can arrive while LLM decomposition is still in flight, before
        # the Task exists in the Orchestrator. Remember it and apply before the
        # first snapshot/dispatch instead of silently dropping the control.
        self._pending_pause_task_ids: set[str] = set()
        # Active remote executions keyed by parent task, used to terminate an
        # already-running sandbox when its task is cancelled.
        self._running_subtask_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        # T7 #643 — active remote executions keyed by (task_id, node_id) for
        # attempt/node-level cooperative cancel (attempt_cancelled /
        # subtask_cancelled control events kill exactly the target node).
        self._running_node_tasks: dict[tuple[str, str], set[asyncio.Task[Any]]] = {}
        # Capacity semaphore — lazy-constructed in _init_components (Semaphore
        # binds a loop on Py3.9). Caps concurrent subtask executions.
        self._exec_semaphore: asyncio.Semaphore | None = None
        # Task-level caps (F7). Read once from the environment on first use so
        # a long-lived worker cannot change its budget mid-flight by editing
        # the env; explicit assignment wins (tests and embeddings).
        self._budget_limits_obj: Any | None = None
        # ponytail: F53 — consecutive gRPC heartbeat failures; at the threshold
        # the worker forces gateway re-registration (see _heartbeat_loop).
        self._consecutive_heartbeat_failures: int = 0
        # T4 #640 / D7: cumulative count of old-envelope dispatches this
        # worker term-dropped (legacy publisher / upgrade window). Reported
        # on every heartbeat so the gateway can surface it per worker.
        self._stale_dispatch_dropped: int = 0
        # JetStream Event Sourcing: last acked sequence for replay
        self._js_last_seq: int = 0
        # T5 #641 / D4 #633 Q1: JetStream durable pull consumer for
        # uc.subtask.execute (work-queue retention) — a hard dependency, no
        # core-NATS fallback. Until the durable consumer is bound the worker
        # refuses gateway registration (it could not consume dispatches) and
        # retries in the background; the state is surfaced on every heartbeat.
        self._subtask_js_available: bool = False
        self._subtask_pull_sub: Any | None = None  # nats.js.PullSubscription
        self._subtask_fetch_task: asyncio.Task[None] | None = None
        self._subtask_transport_task: asyncio.Task[bool] | None = None
        # T12 #654 / D12 #649 — affinity placement: this worker's OWN durable
        # consumer on its per-worker subject, and the declaration sent on
        # every heartbeat. Binding is best-effort: without it the worker is a
        # legacy worker (shared consumer only) and the gateway never targets
        # its per-worker subject, so nothing is lost.
        self._per_worker_topic: bool = False
        self._per_worker_pull_sub: Any | None = None
        self._per_worker_fetch_task: asyncio.Task[None] | None = None
        # Set by stop() so background startup loops (the subtask transport
        # bind loop) can exit even before start() has flipped _running.
        self._stopping = False

    # Constants for JetStream subtask delivery
    _SUBTASK_STREAM_NAME: str = "UC_SUBTASKS"
    _SUBTASK_CONSUMER_DURABLE: str = "subtask-workers"
    _SUBTASK_MAX_DELIVER: int = 5
    # JetStream's default ack_wait is 30s. Agent runs can take minutes, so
    # renew the lease while waiting for capacity and during execution.
    _SUBTASK_PROGRESS_INTERVAL_SECONDS: float = 10.0
    # T5 #641: how often the transport bind loop retries while JetStream is
    # unavailable (the worker refuses gateway registration in the meantime).
    _SUBTASK_TRANSPORT_RETRY_SECONDS: float = 5.0
    # T12 #654 / D12 #649 — per-worker dispatch subject. The shared consumer
    # above stays bound as the OVERFLOW path: a node whose affinity score
    # declines still reaches a worker through it, so placement can never
    # strand a node. The prefix is a cross-language contract — the Rust
    # gateway builds the identical string (see uc_grpc::placement, whose unit
    # test pins the same golden).
    _SUBTASK_PER_WORKER_SUBJECT_PREFIX: str = "uc.subtask.execute.w."
    _SUBTASK_PER_WORKER_DURABLE_PREFIX: str = "subtask-worker-"

    @classmethod
    def _per_worker_subject(cls, worker_id: str) -> str:
        """Dispatch subject reserved for ``worker_id`` (T12 #654)."""
        return f"{cls._SUBTASK_PER_WORKER_SUBJECT_PREFIX}{worker_id}"

    @classmethod
    def _per_worker_durable(cls, worker_id: str) -> str:
        """Durable consumer name for a worker's per-worker subject.

        JetStream durable names reject whitespace, ``.``, ``*`` and ``>``,
        but a worker_id may legitimately contain them, so the id is
        sanitized. Sanitization can map two ids onto one name (``a.b`` and
        ``a_b``), so a short digest is appended whenever anything changed —
        the name is deterministic and collision-free.
        """
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", worker_id)
        if safe != worker_id or not safe:
            digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:8]
            safe = f"{safe or 'w'}-{digest}"
        return f"{cls._SUBTASK_PER_WORKER_DURABLE_PREFIX}{safe}"

    def _transport_worker_id(self) -> str:
        """The worker identity the gateway knows (registration/heartbeat id).

        Must match what ``_register_with_gateway`` sends, otherwise the
        per-worker subject this worker binds would not be the one the gateway
        targets.
        """
        if self._worker is not None:
            return self._worker.get_info().id
        return self._consumer_id

    async def start(self) -> None:
        """Connect to NATS, initialize components, and subscribe.

        Mode "default": subscribe to uc.task.submit + snapshot recovery +
        uc.task.event + uc.dashboard.>
        Mode "worker": subscribe to uc.subtask.execute (queue group) only
        """
        # Bind the dispatch event here (inside a running loop) for Py3.9 safety.
        if self._dispatch_event is None:
            self._dispatch_event = asyncio.Event()

        logger.info(
            "Starting NatsWorker (consumer_id=%s, nats_url=%s, mode=%s)",
            self._consumer_id,
            self._nats_url,
            self._mode,
        )

        # Connect to NATS with retry
        self._nc = await self._connect_with_retry()

        # Set up JetStream for Event Sourcing (ensure stream + consumer exist)
        await self._ensure_jetstream_stream()
        await self._ensure_jetstream_consumer()

        # Initialize publisher
        self._publisher = NatsPublisher(self._nc)

        # Initialize Engine, Orchestrator, Worker
        await self._init_components()
        if self._worker is not None:
            await self._worker.refresh_inference_capabilities()

        # T5 #641 / D4 #633 Q1: JetStream is a hard dependency for subtask
        # dispatch — the core-NATS queue-group fallback is gone. Bind the
        # durable pull consumer in the background (retrying until JetStream
        # answers); gateway registration is refused until it is usable, so
        # the gateway never dispatches to a worker that cannot consume.
        if self._mode == "worker":
            self._subtask_transport_task = asyncio.create_task(self._ensure_subtask_transport())

        # Only a process that consumes the subtask transport may advertise
        # itself as a dispatchable worker.
        if self._mode == "worker":
            await self._register_with_gateway()

        # Load workspace repos config (uc.repos.yaml) if present — indexes all
        # repos in the workspace on startup.
        try:
            config_path = os.environ.get("UC_REPOS_CONFIG")
            if config_path or os.path.exists("uc.repos.yaml") or os.path.exists("uc.repos.yml"):
                cfg = self._engine.load_repos_config(config_path)
                logger.info(
                    "Loaded workspace repos: %d repos (workspace_id=%s)",
                    len(cfg.repos),
                    cfg.workspace_id,
                )
        except Exception:
            logger.warning("Failed to load repos config", exc_info=True)

        # Replay missed events from JetStream (catch up after restart)
        if self._mode != "worker":
            await self._replay_missed_events()

        if self._mode == "worker":
            # Worker mode: subtask delivery is the JetStream durable pull
            # consumer bound by _ensure_subtask_transport (spawned above).
            # T5 #641 / D4 #633 Q1: there is no core-NATS fallback — if
            # JetStream is unavailable the worker stays unregistered and
            # retries until the transport binds.

            # A remote Worker must receive cancellation control events too.
            # Otherwise a JetStream delivery that was queued before CancelTask
            # can still start a coding-agent subprocess.
            event_sub = await self._nc.subscribe(
                NATS_SUBJECT_TASK_EVENT,
                cb=self._handle_task_event,
            )
            self._subscriptions.append(event_sub)
            logger.info("Subscribed to %s (cancellation control)", NATS_SUBJECT_TASK_EVENT)

            # Worker mode: spool inbound AgentRadio traffic for the running
            # local harness.  The harness is a child process, so it cannot
            # share the in-memory bus; the worker appends to a per-node JSONL
            # file that the harness polls at safe turn boundaries.
            radio_sub = await self._nc.subscribe("uc.radio.*.mention.*", cb=self._handle_radio)
            self._subscriptions.append(radio_sub)
            logger.info("Subscribed to uc.radio.*.mention.* (agent radio inbox spool)")

            # Worker mode: subscribe to file change events for distributed conflict tracking
            file_change_sub = await self._nc.subscribe(
                NATS_SUBJECT_FILE_CHANGED,
                cb=self._handle_file_changed,
            )
            self._subscriptions.append(file_change_sub)
            logger.info(
                "Subscribed to %s (distributed conflict tracking)",
                NATS_SUBJECT_FILE_CHANGED,
            )

            # Worker mode: subscribe to memory change events for cache invalidation
            memory_sub = await self._nc.subscribe(
                NATS_SUBJECT_MEMORY_CHANGED,
                cb=self._handle_memory_changed,
            )
            self._subscriptions.append(memory_sub)
            logger.info(
                "Subscribed to %s (cross-worker cache invalidation)",
                NATS_SUBJECT_MEMORY_CHANGED,
            )
        else:
            # Default mode: full Orchestrator consumer
            # Subscribe to uc.task.submit
            sub = await self._nc.subscribe(
                NATS_SUBJECT_TASK_SUBMIT,
                cb=self._handle_submit,
            )
            self._subscriptions.append(sub)
            logger.info("Subscribed to %s", NATS_SUBJECT_TASK_SUBMIT)

            # Gateway request/reply recovery: return complete task snapshots
            # so a restarted gateway can rebuild tasks even when no new state
            # transition has happened since it came back up.
            snapshot_request_sub = await self._nc.subscribe(
                NATS_SUBJECT_TASK_SNAPSHOT_REQUEST,
                cb=self._handle_task_snapshot_request,
            )
            self._subscriptions.append(snapshot_request_sub)
            logger.info("Subscribed to %s", NATS_SUBJECT_TASK_SNAPSHOT_REQUEST)

            # Subscribe to uc.heartbeat for remote worker discovery
            hb_sub = await self._nc.subscribe(
                NATS_SUBJECT_HEARTBEAT,
                cb=self._handle_heartbeat,
            )
            self._subscriptions.append(hb_sub)
            logger.info("Subscribed to %s (remote worker discovery)", NATS_SUBJECT_HEARTBEAT)

            # Subscribe to Dashboard passthrough RPCs (uc.dashboard.>)
            dash_sub = await self._nc.subscribe(
                "uc.dashboard.>",
                cb=self._handle_dashboard_request,
            )
            self._subscriptions.append(dash_sub)
            logger.info("Subscribed to uc.dashboard.>")

            # Subscribe to uc.task.event (pause/resume from Rust gRPC server)
            event_sub = await self._nc.subscribe(
                NATS_SUBJECT_TASK_EVENT,
                cb=self._handle_task_event,
            )
            self._subscriptions.append(event_sub)
            logger.info("Subscribed to %s", NATS_SUBJECT_TASK_EVENT)

            # Subscribe to file change events for distributed state sync
            file_change_sub = await self._nc.subscribe(
                NATS_SUBJECT_FILE_CHANGED,
                cb=self._handle_file_changed,
            )
            self._subscriptions.append(file_change_sub)
            logger.info("Subscribed to %s (distributed state sync)", NATS_SUBJECT_FILE_CHANGED)

            # Night-window exclusive mode: subscribe to schedule.window.opened/closed.
            # On opened → orch.set_night_window_active(True) (defer real-time tasks).
            # On closed  → orch.set_night_window_active(False) + flush_pending_tasks().
            window_opened_sub = await self._nc.subscribe(
                NATS_SUBJECT_WINDOW_OPENED,
                cb=self._handle_window_opened,
            )
            self._subscriptions.append(window_opened_sub)
            logger.info(
                "Subscribed to %s (night-window exclusive mode)",
                NATS_SUBJECT_WINDOW_OPENED,
            )

            window_closed_sub = await self._nc.subscribe(
                NATS_SUBJECT_WINDOW_CLOSED,
                cb=self._handle_window_closed,
            )
            self._subscriptions.append(window_closed_sub)
            logger.info(
                "Subscribed to %s (night-window exclusive mode)",
                NATS_SUBJECT_WINDOW_CLOSED,
            )

            # Start dashboard snapshot publisher
            self._snapshot_task = asyncio.create_task(self._snapshot_loop())

            # Start stale worker cleanup loop
            self._cleanup_task = asyncio.create_task(self._stale_worker_cleanup_loop())

        # Start heartbeat loop (both modes)
        self._running = True
        self._outbox_task = asyncio.create_task(self._outbox_loop())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        logger.info("NatsWorker started and ready (mode=%s)", self._mode)

    async def stop(self) -> None:
        """Gracefully shut down the worker."""
        logger.info("Stopping NatsWorker")
        self._running = False
        # T5 #641: also flag stopping so background startup loops (the
        # subtask transport bind loop) exit even though start() may not
        # have reached the _running flip yet.
        self._stopping = True
        if self._outbox_task is not None:
            self._outbox_task.cancel()
            await asyncio.gather(self._outbox_task, return_exceptions=True)
            self._outbox_task = None

        # Deregister from gateway via gRPC WorkerService
        await self._deregister_from_gateway()

        # Cancel heartbeat
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

        # Cancel snapshot publisher
        if self._snapshot_task is not None:
            self._snapshot_task.cancel()
            try:
                await self._snapshot_task
            except asyncio.CancelledError:
                pass
            self._snapshot_task = None

        # Cancel stale worker cleanup
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

        # Cancel the subtask transport bind loop (may still be retrying
        # if JetStream never came up). T5 #641.
        if self._subtask_transport_task is not None:
            self._subtask_transport_task.cancel()
            try:
                await self._subtask_transport_task
            except (asyncio.CancelledError, Exception):
                pass
            self._subtask_transport_task = None

        # Cancel JetStream subtask fetch loop FIRST — prevents it from
        # dispatching new bg tasks after we've already snapshotted and
        # cancelled the existing ones below.
        if self._subtask_fetch_task is not None:
            self._subtask_fetch_task.cancel()
            try:
                await self._subtask_fetch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._subtask_fetch_task = None

        # T12 #654: the per-worker fetch loop holds its own subscription and
        # must be cancelled the same way, BEFORE the in-flight execution
        # snapshot below, or it could dispatch new bg tasks after the sweep.
        if self._per_worker_fetch_task is not None:
            self._per_worker_fetch_task.cancel()
            try:
                await self._per_worker_fetch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._per_worker_fetch_task = None
        self._per_worker_pull_sub = None
        self._per_worker_topic = False

        # Cancel in-flight subtask execution tasks
        for bg in list(self._bg_tasks):
            bg.cancel()
        for bg in list(self._bg_tasks):
            try:
                await bg
            except (asyncio.CancelledError, Exception):
                pass
        self._bg_tasks.clear()

        # ponytail: F57 (audit #10) — report subtasks still assigned to this
        # worker as failed. Without this, abandoned executions left their
        # subtasks RUNNING/ASSIGNED with no result ever coming — tasks stuck
        # IN_PROGRESS, invisible to operators. Apply locally (reliable; F55
        # idempotency prevents double-processing if the event loops back) and
        # publish so the gateway/other consumers learn the subtask died.
        # Worker mode has no local orchestrator — the condition skips it.
        if (
            self._orchestrator is not None
            and self._publisher is not None
            and self._worker is not None
        ):
            wid = self._worker.worker_id
            for task in self._orchestrator.tasks.values():
                if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
                    continue
                for st in task.subtasks:
                    if (
                        st.status in (SubtaskStatus.IN_PROGRESS, SubtaskStatus.ASSIGNED)
                        and st.assigned_worker == wid
                    ):
                        try:
                            await self._orchestrator.handle_subtask_result(
                                SubtaskResult(
                                    subtask_id=st.id,
                                    worker_id=wid,
                                    summary="worker shutting down",
                                    success=False,
                                )
                            )
                            await self._publisher.publish_event(
                                "subtask_failed",
                                task_id=task.id,
                                subtask_id=st.id,
                                data={
                                    "error": "worker shutting down",
                                    "worker_id": wid,
                                },
                            )
                        except Exception:
                            logger.debug(
                                "Failed to report abandoned subtask %s",
                                st.id[:8],
                                exc_info=True,
                            )

        # Unsubscribe
        for sub in self._subscriptions:
            try:
                await sub.unsubscribe()
            except Exception:
                logger.debug("Failed to unsubscribe", exc_info=True)
        self._subscriptions.clear()

        # Drain and close NATS connection.
        # Bounded drain: nats-py's drain() waits for all in-flight message
        # callbacks to finish — a long-running _execute_and_report (up to
        # 600s subtask timeout) would block stop() for the full duration. Cap
        # at 10s so graceful shutdown doesn't hang; in-flight subtasks are
        # abandoned (the sandbox subprocess kill-on-cancel from execute_subtask
        # handles cleanup).
        if self._nc is not None:
            try:
                await asyncio.wait_for(self._nc.drain(), timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("NATS drain timed out after 10s, forcing close")
            except Exception:
                logger.debug("NATS drain failed", exc_info=True)
            self._nc = None

        logger.info("NatsWorker stopped")

    # ── JetStream Event Sourcing ────────────────────────────────────

    async def _ensure_jetstream_stream(self) -> None:
        """Ensure the UC_TASK_EVENTS JetStream stream exists.

        Creates the stream if it doesn't exist, with:
        - Subjects: uc.task.event
        - Retention: interest-based, max age 7 days
        - Duplicates: 2min window

        This enables Event Sourcing — events are persisted to NATS
        JetStream and can be replayed by consumers after restart.

        ponytail: non-fatal — if JetStream is unavailable, core
        functionality still works via in-memory event pipeline.
        """
        try:
            js = self._nc.jetstream()
            await js.add_stream(
                name="UC_TASK_EVENTS",
                subjects=["uc.task.event"],
                retention="interest",
                max_age=7 * 24 * 3600,  # 7 days in seconds
                duplicate_window=120,  # 2 min dedup window
            )
            logger.info("JetStream stream UC_TASK_EVENTS created")
        except Exception as e:
            # Stream may already exist, or JetStream may be unavailable
            err_msg = str(e)
            if "stream already exists" in err_msg.lower():
                logger.debug("JetStream stream UC_TASK_EVENTS already exists")
            else:
                logger.warning(
                    "JetStream stream setup failed (non-fatal): %s",
                    err_msg,
                )

    async def _ensure_jetstream_consumer(self) -> None:
        """Ensure a durable consumer exists for Event Sourcing replay.

        Creates a push consumer "dashboard-replay" on UC_TASK_EVENTS.
        On restart, _replay_missed_events uses this consumer to catch up
        from the last acked sequence.

        ponytail: non-fatal — JetStream unavailable = no replay, live events still work.
        """
        try:
            js = self._nc.jetstream()
            try:
                # ponytail: F65 — NO deliver_subject: that made this a PUSH
                # consumer, but _replay_missed_events binds it with
                # pull_subscribe — the server rejects pull-binding a push
                # consumer, so replay setup always failed (warning-swallowed)
                # and every restart skipped replay.
                await js.add_consumer(
                    stream="UC_TASK_EVENTS",
                    durable_name="dashboard-replay",
                    ack_policy="explicit",
                    max_deliver=1,
                )
                logger.info("JetStream consumer dashboard-replay created")
            except Exception as e:
                if "consumer already exists" in str(e).lower():
                    logger.debug("JetStream consumer dashboard-replay already exists")
                else:
                    logger.warning(
                        "JetStream consumer setup failed (non-fatal): %s",
                        e,
                    )
        except Exception as e:
            logger.warning("JetStream consumer setup failed (non-fatal): %s", e)

    # ── JetStream subtask delivery (work-queue, ack-after-exec) ───────

    async def _ensure_subtask_transport(self) -> bool:
        """Bind the JetStream subtask transport, retrying until usable.

        T5 #641 / D4 #633 Q1: JetStream is a hard dependency for subtask
        dispatch — the core-NATS queue-group fallback was removed. The
        UC_SUBTASKS stream is provisioned by the gateway (uc-grpc-server);
        this worker only asserts its durable pull consumer (explicit ack
        policy, max_deliver poison guard) and binds it. Until that succeeds
        the worker refuses gateway registration — a worker that cannot
        consume uc.subtask.execute must not appear dispatchable — and the
        transport state is surfaced on every heartbeat (``subtask_transport``)
        so operators can see why a worker is idle.

        Runs as a background task (spawned in start()); returns True once
        the transport is bound and the fetch loop is running, False when
        the worker stopped first.
        """
        if self._nc is None:
            return False
        js = self._nc.jetstream()
        attempt = 0
        while not self._stopping and not self._subtask_js_available:
            try:
                # Create-or-update the shared durable pull consumer. The
                # stream itself is the gateway's responsibility (D4 Q1) —
                # if it is missing this raises and we retry below.
                #
                # T12 #654: `filter_subject` is LOAD-BEARING, not tidiness.
                # A work-queue stream admits exactly one unfiltered consumer
                # and refuses any second one ("multiple non-filtered
                # consumers not allowed on workqueue stream", err_code
                # 10099); a filtered one is refused when it overlaps a
                # consumer that is already there ("filtered consumer not
                # unique on workqueue stream", err_code 10100). Left
                # unfiltered, this consumer covers EVERY subject in
                # UC_SUBTASKS, so the per-worker consumer bound below could
                # never be created: `_bind_per_worker_consumer` swallows the
                # refusal as best-effort (by design — see its docstring),
                # `_per_worker_topic` stayed False forever, every heartbeat
                # declared false, and `WorkerRegistry::placement_target`
                # filtered on exactly that flag — so affinity placement never
                # targeted anyone and the whole of T12 silently degraded to
                # pre-T12 behaviour. Pinning the filter to the bare shared
                # subject keeps the overflow path intact (it still receives
                # every `uc.subtask.execute` message) and makes the two
                # filters disjoint.
                #
                # Changing the filter of an existing durable is safe: it was
                # verified against a live nats-server with un-acked messages
                # in flight (the update is accepted, delivery continues).
                # This is the same class of warning-swallowed JetStream
                # misconfiguration as the push/pull bug noted just above.
                await js.add_consumer(
                    stream=self._SUBTASK_STREAM_NAME,
                    durable_name=self._SUBTASK_CONSUMER_DURABLE,
                    filter_subject=NATS_SUBJECT_SUBTASK_EXECUTE,
                    ack_policy="explicit",
                    max_deliver=self._SUBTASK_MAX_DELIVER,
                )
                self._subtask_pull_sub = await js.pull_subscribe(
                    NATS_SUBJECT_SUBTASK_EXECUTE,
                    durable=self._SUBTASK_CONSUMER_DURABLE,
                    stream=self._SUBTASK_STREAM_NAME,
                )
            except Exception as e:
                attempt += 1
                self._subtask_pull_sub = None
                self._subtask_js_available = False
                # Log the first failure and then once a minute (12 × 5s)
                # so a long outage is visible without spamming the log.
                if attempt == 1 or attempt % 12 == 0:
                    logger.warning(
                        "JetStream subtask transport unavailable — refusing "
                        "gateway registration, retrying every %ss "
                        "(attempt %d): %s",
                        self._SUBTASK_TRANSPORT_RETRY_SECONDS,
                        attempt,
                        e,
                    )
                # CancelledError propagates: stop() cancels this task, and
                # cancellation must interrupt the retry loop promptly.
                await asyncio.sleep(self._SUBTASK_TRANSPORT_RETRY_SECONDS)
                continue
            self._subtask_js_available = True
            self._subtask_fetch_task = asyncio.create_task(self._subtask_fetch_loop())
            # T12 #654: bind the per-worker consumer too. Best-effort by
            # design — the shared consumer above is what makes the worker
            # dispatchable at all, and a per-worker bind can legitimately fail
            # while the gateway's stream config predates T12. A worker without
            # it simply stays legacy (never targeted, still served by
            # overflow).
            await self._bind_per_worker_consumer(js)
            logger.info(
                "Subtask transport ready: %s via JetStream durable consumer "
                "'%s' (ack-after-execution, redelivery on crash, "
                "max_deliver=%d)",
                NATS_SUBJECT_SUBTASK_EXECUTE,
                self._SUBTASK_CONSUMER_DURABLE,
                self._SUBTASK_MAX_DELIVER,
            )
            # Transport just became usable — (re-)register with the gateway
            # now instead of waiting for the next heartbeat tick. While the
            # transport was down, registration was refused (see
            # _register_with_gateway), so this is the point where the worker
            # becomes dispatchable. Idempotent with the start()/heartbeat
            # registration paths (gateway upserts by worker_id).
            await self._register_with_gateway()
            return True
        logger.info("Subtask transport bind aborted (worker stopping)")
        return False

    async def _bind_per_worker_consumer(self, js: Any) -> bool:
        """Bind this worker's own durable consumer on its per-worker subject.

        T12 #654 / D12 #649 — affinity placement. The gateway targets
        ``uc.subtask.execute.w.{worker_id}`` for a worker ONLY after it
        declared ``per_worker_topic`` on a heartbeat, so binding here is
        exactly what makes this worker *targetable*. The shared consumer
        bound by the caller stays in place as the OVERFLOW path.

        Best-effort by design: the caller has already established the shared
        transport (a hard dependency), so a failure here must not fail the
        worker — it merely stays legacy (never targeted by affinity, still
        served by overflow). The failure is logged and swallowed, and
        ``_per_worker_topic`` stays False, which is precisely what the
        gateway is told.

        Returns True once the consumer is bound and its fetch loop runs.
        """
        worker_id = self._transport_worker_id()
        subject = self._per_worker_subject(worker_id)
        durable = self._per_worker_durable(worker_id)
        try:
            await js.add_consumer(
                stream=self._SUBTASK_STREAM_NAME,
                durable_name=durable,
                filter_subject=subject,
                ack_policy="explicit",
                max_deliver=self._SUBTASK_MAX_DELIVER,
            )
            self._per_worker_pull_sub = await js.pull_subscribe(
                subject,
                durable=durable,
                stream=self._SUBTASK_STREAM_NAME,
            )
        except Exception as e:
            self._per_worker_pull_sub = None
            self._per_worker_topic = False
            logger.warning(
                "Per-worker subtask consumer unavailable — worker stays "
                "shared-only (no affinity targeting; overflow still serves "
                "it): %s",
                e,
            )
            return False
        self._per_worker_topic = True
        self._per_worker_fetch_task = asyncio.create_task(
            self._subtask_fetch_loop_for(self._per_worker_pull_sub, "per-worker")
        )
        logger.info(
            "Per-worker subtask transport ready: %s via durable consumer "
            "'%s' — the gateway may now target this worker by affinity",
            subject,
            durable,
        )
        return True

    async def _subtask_fetch_loop(self) -> None:
        """Pull-fetch loop for the SHARED JetStream subtask consumer."""
        await self._subtask_fetch_loop_for(self._subtask_pull_sub, "shared")

    async def _subtask_fetch_loop_for(self, pull_sub: Any, label: str) -> None:
        """Pull-fetch loop over one durable consumer.

        Continuously fetches batches of messages and dispatches each to
        _handle_subtask_execute_js. The loop exits when _running is False or
        the task is cancelled.

        Each message is dispatched as a background task so the fetch loop can
        continue pulling while execution runs concurrently (bounded by the
        _exec_semaphore inside _execute_and_report).

        T12 #654: the same loop serves both the shared (overflow) consumer
        and this worker's per-worker consumer; ``label`` only distinguishes
        them in logs and warnings.
        """
        batch_size = max(1, self._worker.max_capacity if self._worker else 1)
        while self._running:
            try:
                if pull_sub is None:
                    break
                # Fetch a batch — timeout so we can re-check _running
                msgs = await pull_sub.fetch(
                    batch=batch_size,
                    timeout=5.0,
                )
                for js_msg in msgs:
                    self._spawn_bg(self._handle_subtask_execute_js(js_msg))
            except asyncio.TimeoutError:
                # Normal — no messages available, loop and re-check
                continue
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning(
                    "Subtask fetch loop error (%s)",
                    label,
                    exc_info=True,
                )
                await asyncio.sleep(1.0)  # back off on repeated errors

    async def _replay_missed_events(self) -> None:
        """Replay missed events from JetStream on restart.

        Reads from the dashboard-replay consumer starting after the last
        acked sequence. Feeds events into _handle_task_event so the
        Orchestrator state catches up before live subscriptions begin.

        ponytail: bounded replay — max 500 events to avoid startup stall.
        If more were missed, the periodic snapshot reconciliation covers the gap.
        """
        # Restore last acked sequence from engine memory
        self._js_last_seq = self._load_js_seq()

        if self._js_last_seq == 0:
            # First start — no replay needed, record current stream state
            try:
                js = self._nc.jetstream()
                info = await js.stream_info("UC_TASK_EVENTS")
                self._js_last_seq = info.state.last_seq or 0
                self._save_js_seq(self._js_last_seq)
                logger.info("JetStream initial seq=%d, no replay needed", self._js_last_seq)
            except Exception:
                logger.debug("JetStream stream info unavailable, skipping replay")
            return

        try:
            js = self._nc.jetstream()
            info = await js.stream_info("UC_TASK_EVENTS")
            current_seq = info.state.last_seq or 0
            if current_seq <= self._js_last_seq:
                logger.debug(
                    "JetStream no new events (seq %d ≤ %d)",
                    current_seq,
                    self._js_last_seq,
                )
                return

            gap = current_seq - self._js_last_seq
            logger.info(
                "JetStream replaying %d missed events (seq %d→%d)",
                gap,
                self._js_last_seq,
                current_seq,
            )

            # Fetch missed messages via pull consumer
            sub = await js.pull_subscribe("uc.task.event", durable="dashboard-replay")
            try:
                # ponytail: bounded — replay at most 500 events
                batch_size = min(gap, 500)
                msgs = await sub.fetch(batch=batch_size, timeout=5.0)
                for msg in msgs:
                    # ponytail: ack + advance seq ALWAYS, even on handling
                    # failure. Replay is display-only (dashboard event log);
                    # a permanently-broken event (old schema, corrupt payload)
                    # must not block replay forever — the old code swallowed
                    # the failure without acking/advancing, so the same event
                    # re-fetched and re-failed on every restart.
                    try:
                        await self._handle_task_event(msg)
                    except Exception:
                        logger.warning(
                            "Replay event handling failed (seq=%s), skipping",
                            msg.metadata.sequence.stream,
                            exc_info=True,
                        )
                    finally:
                        await msg.ack()
                        # ponytail: F65 — nats-py Msg has no .sequence; the
                        # stream sequence lives in metadata (the old attribute
                        # raised AttributeError per message, so _js_last_seq
                        # never advanced and replay re-read the same events).
                        self._js_last_seq = msg.metadata.sequence.stream
                self._save_js_seq(self._js_last_seq)
                logger.info("JetStream replay done (%d events)", len(msgs))
            except asyncio.TimeoutError:
                logger.debug("JetStream replay fetch timed out (no missed events)")
            finally:
                await sub.unsubscribe()
        except Exception:
            logger.warning("JetStream replay failed (non-fatal)", exc_info=True)

    def _save_js_seq(self, seq: int) -> None:
        """Persist JetStream last-acked sequence for restart recovery."""
        if self._engine is None:
            return
        try:
            self._engine.write_memory(
                key_scope="event_sourcing",
                key="js_last_seq",
                content=str(seq),
                content_type="structured",
                source_agent="nats_worker",
            )
        except Exception:
            logger.debug("Failed to save js_last_seq")

    def _load_js_seq(self) -> int:
        """Load JetStream last-acked sequence from engine memory."""
        if self._engine is None:
            return 0
        try:
            raw = self._engine.read_memory(
                key_scope="event_sourcing",
                key="js_last_seq",
            )
            if raw is not None:
                # read_memory returns a MemoryEntry (or str on some
                # fallbacks). Extract .content before int() — int() on a
                # MemoryEntry raises TypeError, falling through to 0,
                # which makes every restart skip JetStream event replay.
                content = getattr(raw, "content", raw)
                return int(content)
        except Exception:
            logger.debug("Failed to load js_last_seq")
        return 0

    # ── Component initialization ─────────────────────────────────

    async def _init_components(self) -> None:
        """Initialize Engine, Orchestrator, and Worker."""
        # Engine — use gRPC when endpoint is configured (Worker mode shares
        # Gateway's search index + memory via gRPC), local otherwise.
        try:
            if self._grpc_endpoint:
                self._engine = Engine(
                    mode="grpc",
                    grpc_endpoint=self._grpc_endpoint,
                    fallback_mode="auto",
                )
                logger.info(
                    "Engine initialized (gRPC mode, endpoint=%s, fallback=auto)",
                    self._grpc_endpoint,
                )
            else:
                self._engine = Engine(mode="local")
                logger.info("Engine initialized (local mode)")
        except ImportError:
            logger.warning(
                "Rust extension not built, Engine unavailable. "
                "Task execution will have degraded functionality."
            )
            self._engine = None

        # LLM client for planning/Q&A (uses env vars for API key)
        llm_client = None
        try:
            from ultimate_agents.agent.llm import LLMClient

            llm_client = LLMClient()
            logger.info("LLMClient initialized (provider=%s)", llm_client.provider)
        except Exception:
            logger.warning("LLMClient unavailable, planning/Q&A disabled")

        # Codegraph client for AST-aware code search
        codegraph_client = None
        try:
            from ultimate_agents.agent.codegraph import CodegraphClient

            project_path = self._project_path or os.getcwd()
            codegraph_client = CodegraphClient(project_path)
            if codegraph_client.is_available():
                logger.info("CodegraphClient initialized")
            else:
                logger.debug("Codegraph DB not found, codegraph tools disabled")
                codegraph_client = None
        except Exception:
            logger.debug("CodegraphClient unavailable")

        # Phase 2: git-level merge arbiter. Constructed when UC_REPO_URL is
        # set AND UC_GIT_MERGE_ARBITRATE is enabled (defaults to enabled when
        # UC_REPO_URL is set, disabled otherwise). The arbiter fetches
        # worker-pushed uc/subtask/<id> branches and merges them into
        # origin/main when a task completes.
        merge_arbiter = None
        repo_url = os.environ.get("UC_REPO_URL", "")
        arbitrate_raw = os.environ.get("UC_GIT_MERGE_ARBITRATE", "")
        if repo_url:
            arbitrate_enabled = arbitrate_raw.lower() not in ("0", "false", "no")
        else:
            arbitrate_enabled = arbitrate_raw.lower() in ("1", "true", "yes")
        if arbitrate_enabled and repo_url:
            try:
                from ultimate_agents.agent.merge_arbiter import MergeArbiter
                from ultimate_agents.effect_ledger import EffectLedger

                repo_base_branch = os.environ.get("UC_REPO_BASE_BRANCH", "main")
                state_store = await self._state_store()
                merge_arbiter = MergeArbiter(
                    project_path=self._project_path or os.getcwd(),
                    remote_url=repo_url,
                    base_branch=repo_base_branch,
                    llm_client=llm_client,
                    # Durable publish record: a dropped push connection is
                    # reconciled against the remote instead of being
                    # retried as if it had not happened.
                    ledger=EffectLedger(state_store),
                    # Integration receipts: the arbiter is the only observer
                    # of a branch actually landing on the target ref.
                    knowledge_state=state_store,
                )
                logger.info(
                    "MergeArbiter initialized (remote=%s, base=%s)",
                    repo_url,
                    repo_base_branch,
                )
                # Ensure the clone exists for arbitration. Non-fatal: if
                # clone fails, arbitration will be skipped at runtime.
                try:
                    await merge_arbiter.ensure_clone()
                except Exception as clone_err:
                    logger.warning(
                        "MergeArbiter.ensure_clone failed, arbitration disabled: %s",
                        clone_err,
                    )
                    merge_arbiter = None
            except Exception:
                logger.debug("MergeArbiter unavailable, no merge arbitration")

        # Orchestrator with NATS publisher + LLM + Codegraph + MergeArbiter.
        # T9 #651 / D9 #646: when a gRPC gateway endpoint is configured, the
        # arbiter runs behind the merge barrier — grants are issued by the
        # gateway gated on graph quiescence. No endpoint → legacy un-gated.
        merge_gate = None
        if merge_arbiter is not None and (
            self._grpc_endpoint or os.environ.get("UC_GRPC_ENDPOINT")
        ):
            merge_gate = MergeGate(self._engine)
            logger.info("MergeGate wired (gRPC gateway) — merges require a grant")

        self._orchestrator = Orchestrator(
            engine=self._engine,
            nats_publisher=self._publisher,
            llm_client=llm_client,
            codegraph_client=codegraph_client,
            merge_arbiter=merge_arbiter,
            merge_gate=merge_gate,
        )
        # PR06: the bounded stall staircase belongs to the gateway's watchdog.
        # Attaching a client lets a stall ask it before the local policy decides;
        # an unreachable bridge fails open in `watchdog_bridge`, so pre-PR06
        # recovery behaviour is preserved on deployments without a governance
        # plane. `UC_WATCHDOG_BRIDGE=off` opts out entirely.
        self._orchestrator.governance_client = self._watchdog_governance_client()

        # Worker — sandbox-only, always
        from ultimate_agents.agent.network_mode import resolve_network_default
        from ultimate_agents.agent.sandbox import DEFAULT_CODING_AGENT, SandboxConfig

        sandbox_config = SandboxConfig(
            # Coding agent selection is plugin-registry driven; UC_CODING_AGENT
            # accepts any registered agent (built-ins: grok-build, claude-code,
            # codex; plugins: deepseek-harness, or anything added via
            # UC_AGENT_PLUGINS / the ultimate_agents.agent_adapters entry point).
            agent=os.environ.get("UC_CODING_AGENT", DEFAULT_CODING_AGENT),
            project_path=self._project_path or os.getcwd(),
            # T16 — opt-in default Restricted when UC_NETWORK_DEFAULT_RESTRICTED
            # (or UC_NETWORK_DEFAULT_MODE) is set; flag off → Full.
            network=resolve_network_default(),
        )
        logger.info("Worker coding agent: %s", sandbox_config.agent)

        # Workspace isolation for distributed execution
        workspace_manager = None
        try:
            from ultimate_agents.agent.workspace import WorkspaceManager

            repo_url = os.environ.get("UC_REPO_URL", "")
            repo_base_branch = os.environ.get("UC_REPO_BASE_BRANCH", "main")
            fetch_on_acquire = os.environ.get("UC_GIT_FETCH_ON_ACQUIRE", "").lower() in (
                "1",
                "true",
                "yes",
            )
            push_on_release = os.environ.get("UC_GIT_PUSH_ON_RELEASE", "").lower() in (
                "1",
                "true",
                "yes",
            )

            workspace_manager = WorkspaceManager(
                project_path=self._project_path or os.getcwd(),
                base_branch=repo_base_branch,
                remote_url=repo_url,
                fetch_on_acquire=fetch_on_acquire,
                push_on_release=push_on_release,
            )
            logger.info(
                "WorkspaceManager initialized (remote=%s, fetch=%s, push=%s)",
                "on" if repo_url else "off",
                fetch_on_acquire,
                push_on_release,
            )
            # Ensure the remote clone exists (no-op in local-only mode).
            # Non-fatal: if clone fails, continue in local/fallback mode so
            # the worker can still serve subtasks against an existing repo.
            try:
                await workspace_manager.ensure_clone()
            except Exception as clone_err:
                logger.warning(
                    "ensure_clone failed, falling back to local mode: %s",
                    clone_err,
                )
        except Exception:
            logger.debug("WorkspaceManager unavailable, no workspace isolation")

        # Distributed conflict detector (replaces local-only detector)
        distributed_detector = None
        try:
            from ultimate_agents.agent.distributed_conflict import DistributedConflictDetector

            distributed_detector = DistributedConflictDetector(
                nats_publisher=self._publisher,
                worker_id="",  # set after worker init
            )
            logger.info("DistributedConflictDetector initialized")
        except Exception:
            logger.debug("DistributedConflictDetector unavailable, using local-only")

        self._worker = Worker(
            engine=self._engine,
            sandbox_config=sandbox_config,
            event_emitter=self._orchestrator.event_emitter,
            nats_publisher=self._publisher,
            workspace_manager=workspace_manager,
        )
        # D18: a governed stall names this attempt's CONFIRMED effects so the
        # gateway can turn them into Replan.preserve_effects. The worker owns the
        # receipt ledger; the orchestrator only asks. Best-effort by construction.
        self._orchestrator.confirmed_effects_provider = self._worker.confirmed_effect_ids_for
        # Capacity semaphore: uc.subtask.execute messages are dispatched by NATS
        # to queue-group workers and processed concurrently by the cb. Without a
        # bound, a worker accepted every concurrent message and spawned that many
        # coding-agent subprocesses at once — exceeding max_capacity and
        # OOM-ing/CPU-starving the worker (session interruption). The semaphore
        # caps concurrent executions to max_capacity; excess messages wait.
        # Lazy-constructed (Semaphore binds a loop on Py3.9).
        self._exec_semaphore: asyncio.Semaphore = asyncio.Semaphore(
            self._worker.max_capacity,
        )

        # Wire distributed detector to worker
        if distributed_detector is not None:
            distributed_detector._worker_id = self._worker.worker_id
            self._worker.conflict_detector = distributed_detector.local_detector
            self._distributed_detector = distributed_detector
        else:
            self._distributed_detector = None

        # Register the worker with the Orchestrator (await to ensure
        # registration completes before any tasks arrive)
        worker_info = self._worker.get_info()
        await self._orchestrator.register_worker(worker_info)
        logger.info(
            "Orchestrator + Worker initialized (worker_id=%s)",
            self._worker.worker_id,
        )

    # ── NATS connection with retry ───────────────────────────────

    async def _connect_with_retry(
        self,
        max_retries: int = 5,
        retry_delay: float = 2.0,
    ) -> NatsClient:
        """Connect to NATS with exponential backoff retry.

        Runtime reconnect is unbounded (max_reconnect_attempts=-1) so a NATS
        outage doesn't permanently close the client and turn this worker into a
        silent zombie that still looks alive. disconnected/reconnected callbacks
        log state transitions at INFO (once per transition) for observability
        without flooding like async_nats's per-attempt errors.
        """

        async def _on_disconnected() -> None:
            logger.warning("NATS disconnected — will reconnect automatically")

        async def _on_reconnected() -> None:
            logger.info("NATS reconnected")

        async def _on_error(e: Exception) -> None:
            logger.debug("NATS client error: %s", e)

        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                nc = await nats.connect(
                    self._nats_url,
                    max_reconnect_attempts=-1,  # unbounded — never give up
                    reconnect_time_wait=2,
                    disconnected_cb=_on_disconnected,
                    reconnected_cb=_on_reconnected,
                    error_cb=_on_error,
                )
                logger.info(
                    "Connected to NATS at %s (attempt %d)",
                    self._nats_url,
                    attempt,
                )
                return nc
            except Exception as e:
                last_error = e
                wait = retry_delay * (2 ** (attempt - 1))
                logger.warning(
                    "NATS connection attempt %d/%d failed: %s. Retrying in %.1fs",
                    attempt,
                    max_retries,
                    e,
                    wait,
                )
                await asyncio.sleep(wait)

        raise ConnectionError(
            f"Failed to connect to NATS after {max_retries} attempts: {last_error}"
        )

    # ── Message handlers ─────────────────────────────────────────

    def _watchdog_governance_client(self) -> Any:
        """Governance client used to ask the gateway about a stall.

        Returns ``None`` when the bridge is switched off, when this worker has no
        NATS connection, or when the client cannot be imported — every one of
        those is a "keep the local policy" answer, never an error, because the
        stall path already runs when things are going wrong.
        """
        raw = os.environ.get("UC_WATCHDOG_BRIDGE", "").strip().lower()
        if raw in {"off", "0", "false", "no", "disabled"}:
            logger.info("Watchdog bridge disabled (UC_WATCHDOG_BRIDGE=%s)", raw)
            return None
        if self._nc is None:
            logger.debug("Watchdog bridge unavailable: worker has no NATS connection")
            return None
        try:
            from ultimate_agents.governance_client import GovernanceClient

            logger.info("Watchdog bridge wired to the governance plane")
            return GovernanceClient(self._nc)
        except Exception:  # pragma: no cover - import is a hard dependency
            logger.warning("Watchdog bridge could not be created", exc_info=True)
            return None

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        """Schedule a background task and hold a strong ref so the GC can't reap it.

        asyncio only keeps a weak reference to tasks created via create_task — an
        unreferenced task can be collected before it runs. We add it to
        ``_bg_tasks`` and drop it via a done-callback once complete.

        The done-callback also retrieves and logs any unhandled exception —
        without it, a raised coro surfaces only as asyncio's default "Task
        exception was never retrieved" and the dispatch/execution path dies
        silently (subtask stalls IN_PROGRESS until the 90s heartbeat-stall
        reaper). Cancelled tasks are skipped (expected on shutdown).
        """
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_done)
        return task

    def _on_bg_done(self, task: asyncio.Task[Any]) -> None:
        """Done-callback for _spawn_bg tasks: release the strong ref and log failures."""
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Background task failed", exc_info=exc)

    def _spawn_subtask_execution(
        self,
        subtask: Subtask,
        js_msg: Any | None = None,
        gateway_context_block: dict | None = None,
    ) -> asyncio.Task[Any]:
        """Start and retain an execution so its task cancellation can stop it."""
        execution = self._spawn_bg(
            self._execute_and_report(
                subtask,
                js_msg=js_msg,
                gateway_context_block=gateway_context_block,
            )
        )
        self._running_subtask_tasks.setdefault(subtask.parent_id, set()).add(execution)
        execution.add_done_callback(
            lambda done: self._remove_running_subtask(subtask.parent_id, done)
        )
        # T7 #643 — per-node registration for attempt/node-level cancel.
        self._running_node_tasks.setdefault((subtask.parent_id, subtask.id), set()).add(execution)
        execution.add_done_callback(
            lambda done: self._remove_node_task(subtask.parent_id, subtask.id, done)
        )
        return execution

    def _remove_running_subtask(
        self,
        task_id: str,
        execution: asyncio.Task[Any],
    ) -> None:
        """Release a settled execution from the cancellation registry."""
        running = self._running_subtask_tasks.get(task_id)
        if running is None:
            return
        running.discard(execution)
        if not running:
            self._running_subtask_tasks.pop(task_id, None)

    def _remove_node_task(
        self,
        task_id: str,
        node_id: str,
        execution: asyncio.Task[Any],
    ) -> None:
        """Release a settled execution from the per-node cancel registry."""
        key = (task_id, node_id)
        running = self._running_node_tasks.get(key)
        if running:
            running.discard(execution)
            if not running:
                self._running_node_tasks.pop(key, None)

    def _cancel_node_executions(self, task_id: str, node_ids: list[str]) -> int:
        """T7 #643 — cooperative cancel for attempt/node-level control events.

        Kills the agent process group(s) (sandbox kill_group) and cancels the
        execution task(s) for exactly the given nodes. Late results stay
        fenced on the graph plane (`commit_once`), so a killed attempt can
        never commit. Task-level cancellation state is deliberately NOT
        touched — the node may legitimately re-run (attempt re-arm) and
        siblings keep going.
        """
        cancelled = 0
        for node_id in node_ids:
            if not node_id:
                continue
            key = (task_id, node_id)
            killed = False
            if self._worker is not None:
                killed = self._worker.kill_node(task_id, node_id)
            executions = self._running_node_tasks.pop(key, set())
            for execution in executions:
                if not execution.done():
                    execution.cancel()
                    cancelled += 1
            if killed or executions:
                logger.info(
                    "Cooperative cancel: task=%s node=%s (killed=%s, execution_cancelled=%s)",
                    task_id[:8],
                    node_id[:8],
                    killed,
                    bool(executions),
                )
        return cancelled

    def _cancel_task_executions(self, task_id: str) -> None:
        """Remember a cancellation and terminate remote executions for the task."""
        self._cancelled_task_ids.add(task_id)
        for execution in self._running_subtask_tasks.pop(task_id, set()):
            execution.cancel()
        # T7 #643 — also kill the agent process groups: cancelling the
        # asyncio task alone leaves the spawned CLI running until its own
        # cleanup notices (and orphans its tool children entirely).
        node_keys = [k for k in self._running_node_tasks if k[0] == task_id]
        if node_keys:
            self._cancel_node_executions(task_id, [k[1] for k in node_keys])

    def _governance_client(self) -> object | None:
        """A bridge client over this worker's NATS connection, or None.

        Created lazily so a worker without a NATS connection (unit tests, the
        legacy local mode) never constructs one.
        """
        nc = getattr(self, "_nc", None)
        if nc is None:
            return None
        from ultimate_agents.governance_client import GovernanceClient

        return GovernanceClient(nc)

    async def _confirm_submission_applied(
        self, submission_id: str, task_id: str
    ) -> None:
        """Best-effort PR01 ``applied`` confirmation to the gateway.

        The task already exists, so a failure here costs audit state only — it is
        logged, never raised, for the same reason the dedup record is.
        """
        if not submission_id or not task_id:
            return
        client = self._governance_client()
        if client is None:
            return
        principal = {
            "principal_kind": os.environ.get("UC_WORKER_PRINCIPAL_KIND", "agent"),
            "principal_id": os.environ.get("UC_WORKER_PRINCIPAL_ID", "uc-worker"),
        }
        try:
            await client.apply_submission(  # type: ignore[attr-defined]
                submission_id, task_id, principal=principal
            )
        except Exception:
            logger.warning(
                "Could not confirm submission %s as applied (task_id=%s)",
                submission_id,
                task_id,
                exc_info=True,
            )

    async def _handle_submit(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle a ``uc.task.submit`` message.

        Parses the JSON payload and calls ``Orchestrator.submit_task()``.
        The Orchestrator's NATS publisher hook will automatically send
        ``uc.task.update`` and ``uc.task.event`` messages as the task
        progresses.
        """
        if self._orchestrator is None:
            logger.warning("Orchestrator not initialized, ignoring submit message")
            return

        try:
            payload = json.loads(msg.data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.warning("Invalid submit message payload: %s", e)
            return

        task_id = payload.get("task_id", "")
        description = payload.get("description", "")
        project_id = payload.get("project_id", "")
        # `scheduled` flag: True = scheduler-fired (NatsSubmitDispatcher),
        # absent/False = real-time gRPC submission. Drives night-window
        # exclusive mode deferral in Orchestrator.submit_task.
        scheduled = bool(payload.get("scheduled", False))
        verify_command = payload.get("verify_command")

        if not description:
            logger.warning(
                "Submit message has empty description (task_id=%s), ignoring",
                task_id,
            )
            return

        # ExecutionScope (T8 #650 / D8 #645) is a coding requirement. Other
        # agent families (personal/research/automation) are explicitly allowed
        # to run without a repository, so validate by profile rather than
        # rejecting every empty project_id at the NATS boundary.
        from ultimate_agents.agent.agent_kinds import get_agent_profile

        payload_agent_config = payload.get("agent_config")
        raw_agent_kind = payload.get("agent_kind")
        if not raw_agent_kind and isinstance(payload_agent_config, dict):
            raw_agent_kind = payload_agent_config.get("agent_kind")
        try:
            profile = get_agent_profile(raw_agent_kind or "coding")
        except ValueError as exc:
            logger.warning(
                "Submit message has invalid agent_kind (task_id=%s): %s",
                task_id,
                exc,
            )
            return
        if profile.requires_repository and not str(project_id or "").strip():
            logger.warning(
                "Submit message has empty project_id (task_id=%s), ignoring — "
                "%s tasks must declare a project scope (D8 #645)",
                task_id,
                profile.kind.value,
            )
            return

        # PR01 consumer idempotency: the gateway publishes at-least-once, so the
        # same submission can arrive twice (crash before ack, dispatcher restart).
        # Drop the duplicate here instead of decomposing the task twice.
        submission_id, _task_id_from_payload = submission_identity(payload)
        dedup = None
        if task_id:
            dedup = SubmissionDedup(await self._state_store())
            try:
                claim = await asyncio.to_thread(dedup.observe, submission_id, task_id)
            except Exception:
                logger.warning(
                    "Submit dedup observation failed for task_id=%s; processing anyway",
                    task_id,
                    exc_info=True,
                )
                claim = None
            if claim is not None and claim.duplicate:
                logger.info(
                    "Ignoring duplicate submit for task_id=%s (submission_id=%s, attempts=%d)",
                    task_id,
                    submission_id or "-",
                    claim.attempts,
                )
                if msg.reply:
                    await msg.respond(
                        json.dumps(
                            {
                                "task_id": claim.applied_task_id or task_id,
                                "duplicate": True,
                                "submission_id": submission_id,
                            }
                        ).encode()
                    )
                return

        logger.info(
            "Received task submit: task_id=%s description=%.80s project_id=%s scheduled=%s",
            task_id,
            description,
            project_id,
            scheduled,
        )

        try:
            task = await self._orchestrator.submit_task(
                description,
                project_id=project_id,
                task_id=task_id or None,
                agent_config=payload.get("agent_config"),
                agent_kind=profile.kind.value,
                _scheduled=scheduled,
                verify_command=verify_command,
            )
            logger.info(
                "Task %s submitted to Orchestrator (status=%s, subtasks=%d)",
                task.id,
                task.status.value,
                len(task.subtasks),
            )

            if dedup is not None:
                try:
                    await asyncio.to_thread(
                        dedup.mark_applied, submission_id, task_id, task.id
                    )
                except Exception:
                    # The task is already accepted; a lost dedup record only costs a
                    # future duplicate re-apply, which is the safe direction.
                    logger.warning(
                        "Could not record submit dedup state for task_id=%s",
                        task_id,
                        exc_info=True,
                    )

            # PR01 `applied`: the governance plane cannot see the local dedup
            # store, so the consumer is the only one who can say "the
            # orchestration exists". Without this the record stays `published`.
            await self._confirm_submission_applied(submission_id, task.id)

            # A cancel event can arrive while LLM decomposition is in flight,
            # before submit_task has inserted the task in the Orchestrator.
            # Apply that remembered cancellation before any subtask dispatch.
            if task.id in self._cancelled_task_ids:
                self._pending_pause_task_ids.discard(task.id)
                await self._orchestrator.cancel_task(task.id)
                logger.info("Task %s was cancelled during decomposition", task.id)
                await NatsWorker._publish_task_snapshot(self, task)
            else:
                if task.id in self._pending_pause_task_ids:
                    self._pending_pause_task_ids.discard(task.id)
                    if self._orchestrator.pause_task_local(task.id):
                        logger.info("Task %s was paused during decomposition", task.id)
                # Publish the complete decomposition before dispatching any
                # remote work. Worker-mode result updates contain only one
                # subtask; the gateway needs this snapshot to know the full
                # task shape before it derives a terminal parent status.
                await NatsWorker._publish_task_snapshot(self, task)

            # Reply with decomposed task if this is a request-reply message
            if msg.reply:
                reply_data = json.dumps(
                    {
                        "task_id": task.id,
                        "status": task.status.value,
                        "subtask_count": len(task.subtasks),
                        "subtasks": [
                            {
                                "id": st.id,
                                "description": st.description,
                                "depends_on": st.depends_on,
                                "status": st.status.value,
                            }
                            for st in task.subtasks
                        ],
                    }
                ).encode()
                await msg.respond(reply_data)
                logger.info(
                    "Replied to schedule trigger with %d subtasks",
                    len(task.subtasks),
                )

            # Assign and execute subtasks in background — but only if the
            # task was actually decomposed. Deferred tasks (night-window
            # exclusive mode, status PAUSED, no subtasks) skip execution;
            # they'll be re-submitted on flush_pending_tasks() when the
            # window closes.
            if task.subtasks and task.status == TaskStatus.IN_PROGRESS:
                if _gateway_owns_dispatch():
                    # The gRPC gateway dispatches ready subtasks after this
                    # snapshot. A second local scheduler can race it at
                    # startup before the remote worker's first heartbeat.
                    logger.info("Gateway owns dispatch for task %s", task.id)
                else:
                    self._spawn_bg(self._execute_subtasks(task))
            else:
                logger.info(
                    "Task %s has no subtasks (deferred or empty) — skipping execution dispatch",
                    task.id,
                )

        except Exception:
            logger.error(
                "Failed to process task submit (task_id=%s)",
                task_id,
                exc_info=True,
            )

    async def _handle_task_snapshot_request(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Reply with complete task snapshots for gateway restart recovery."""
        if not msg.reply:
            logger.debug("Ignoring task snapshot request without reply inbox")
            return

        tasks = []
        if self._orchestrator is not None:
            tasks = [_make_task_update_payload(task) for task in self._orchestrator.tasks.values()]

        try:
            await msg.respond(json.dumps({"v": 1, "tasks": tasks}).encode())
            logger.debug("Replied with %d task snapshots", len(tasks))
        except Exception:
            logger.warning("Failed to reply to task snapshot request", exc_info=True)

    async def _publish_task_snapshot(self, task: Task) -> None:
        """Publish a task snapshot through the owning Orchestrator.

        The Orchestrator owns the authoritative state transition and its NATS
        publisher. The fallback is kept for lightweight/test integrations that
        provide a worker publisher without the Orchestrator hook.
        """
        state = await self._state_store()
        await asyncio.to_thread(
            state.mutate, "coordinator_tasks", task.id, lambda _: NatsWorker._coordinator_plan(task)
        )
        callback = getattr(self._orchestrator, "_publish_task_update", None)
        if callback is not None:
            try:
                result = callback(task)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.warning(
                    "Failed to publish task snapshot for %s",
                    task.id,
                    exc_info=True,
                )
            return
        if self._publisher is not None:
            try:
                await self._publisher.publish_update(task)
            except Exception:
                logger.warning(
                    "Failed to publish task snapshot for %s",
                    task.id,
                    exc_info=True,
                )

    async def _execute_subtasks(self, task: Task) -> None:
        """Assign and execute ready subtasks for a task.

        Implements the Orchestrator-Worker execution loop with concurrency:
        - Finds ALL ready subtasks (pending, dependencies met)
        - Executes them concurrently (bounded by worker max_capacity)
        - Reports results back, then checks for newly unblocked subtasks
        - Repeats until all subtasks are done or task is complete/failed
        """
        if self._orchestrator is None or self._worker is None:
            return

        # No fixed iteration cap: remote subtasks run for up to 600s and signal
        # completion via _dispatch_event. A cap of `len(subtasks)*2+1` would
        # exhaust after ~3.5min of 30s waits (for small N) and exit while remote
        # subtasks were still running — leaving the task permanently incomplete.
        # The loop's real exit conditions are: task terminal (Paused/Completed/
        # Failed) at the top, or no ready subtasks AND none in-progress (break).
        while True:
            # Refresh task state -- a pause/resume NATS event may have
            # changed the status between iterations.
            updated = self._orchestrator.get_task_status(task.id)
            if updated is not None:
                task = updated
            if task.status in (TaskStatus.PAUSED, TaskStatus.COMPLETED, TaskStatus.FAILED):
                break

            # Collect ready subtask IDs (not objects -- avoid stale refs).
            # Use a seen set so select_next_subtask doesn't return
            # the same subtask twice within this iteration.
            ready_ids: list[str] = []
            seen: set[str] = set()
            max_retries = self._orchestrator.config.max_retries if self._orchestrator else 3
            while True:
                next_st = self._orchestrator.select_next_subtask(task)
                if next_st is None or next_st.id in seen:
                    break
                seen.add(next_st.id)
                # Skip subtasks that exceeded max retries
                if next_st.retry_count >= max_retries:
                    next_st.status = SubtaskStatus.FAILED
                    task.update_timestamp()
                    logger.warning(
                        "Subtask %s exceeded max retries (%d), marking Failed",
                        next_st.id[:8],
                        max_retries,
                    )
                    # Drive task-status advancement — without this the task
                    # sticks IN_PROGRESS when all remaining subtasks hit
                    # the retry limit (ready_ids is empty, loop breaks, but
                    # _update_task_status is never called for the FAILED).
                    self._orchestrator._update_task_status(task)
                    await NatsWorker._publish_task_snapshot(self, task)
                    continue
                ready_ids.append(next_st.id)

            if not ready_ids:
                # No more ready subtasks -- either all done or blocked
                in_progress = any(st.status == SubtaskStatus.IN_PROGRESS for st in task.subtasks)
                if not in_progress:
                    break
                # Event-driven wait: wake immediately when a subtask completes/fails
                # ponytail: 30s safety timeout prevents deadlock
                self._dispatch_event.clear()
                try:
                    await asyncio.wait_for(self._dispatch_event.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    pass  # Safety check: re-evaluate ready subtasks
                updated_task = self._orchestrator.get_task_status(task.id)
                if updated_task is not None:
                    task = updated_task
                continue

            # Execute ready subtasks — remote or local per subtask based on
            # worker availability + capability matching.
            # ponytail: dynamic capacity — read-only subtasks get higher concurrency
            capacity = self._worker._dynamic_capacity()
            batch_ids = ready_ids[:capacity]

            # Split into remote-dispatchable and local-only subtasks
            remote_batch: list[str] = []
            local_batch: list[str] = []
            for sid in batch_ids:
                st = None
                for s in task.subtasks:
                    if s.id == sid:
                        st = s
                        break
                if st is None:
                    continue
                # T5 #641 / D4 #633 Q1: DispatchMode.Local is gone — the
                # split below (remote-capable / Remote-strict / PreferRemote
                # local fallback) is the whole decision surface.
                # Check if remote workers with matching capabilities exist
                if self._has_remote_workers(st.required_capabilities or None):
                    remote_batch.append(sid)
                elif st.dispatch_mode == DispatchMode.REMOTE:
                    # Remote mode: no matching worker → keep Pending, don't execute locally
                    logger.info(
                        "Subtask %s requires remote but no capable worker, keeping Pending",
                        sid[:8],
                    )
                else:
                    # PreferRemote: no capable remote worker → fallback to local
                    local_batch.append(sid)

            # Remote dispatch
            for sid in remote_batch:
                st = None
                for s in task.subtasks:
                    if s.id == sid:
                        st = s
                        break
                if st is None:
                    continue
                await self._dispatch_remote(st)
                # Remote workers will report results via uc.task.event
                # → _handle_task_event → _dispatch_event.set() → next iteration
            # Local execution for local_batch subtasks
            if local_batch:

                async def _run_one(subtask_id: str) -> SubtaskResult:
                    """Assign, execute, and report a single subtask locally."""
                    st = None
                    for s in task.subtasks:
                        if s.id == subtask_id:
                            st = s
                            break
                    if st is None:
                        return SubtaskResult(
                            subtask_id=subtask_id,
                            worker_id=self._worker.worker_id,
                            summary="Subtask not found",
                            success=False,
                        )
                    wid = await self._orchestrator.assign_subtask(
                        st,
                        self._worker.worker_id,
                    )
                    if wid is None:
                        logger.warning("Failed to assign subtask %s", st.id)
                        return SubtaskResult(
                            subtask_id=st.id,
                            worker_id=self._worker.worker_id,
                            summary="Assignment failed",
                            success=False,
                        )
                    await NatsWorker._publish_task_snapshot(self, task)
                    # Edit intents are declared and released inside
                    # _execute_subtask_with_context, so every execution path
                    # gets them and the release survives an exception.
                    result = await self._execute_subtask_with_context(st)
                    await self._orchestrator.handle_subtask_result(result)
                    return result

                # Run local batch concurrently
                results = await asyncio.gather(
                    *[_run_one(sid) for sid in local_batch],
                    return_exceptions=True,
                )

                # Log any exceptions from gather
                for i, r in enumerate(results):
                    if isinstance(r, Exception):
                        # ponytail: F60 — index by local_batch, NOT batch_ids
                        # (which also contains remote-dispatched ids — the old
                        # code logged the WRONG subtask id whenever the remote
                        # portion was non-empty).
                        sid = local_batch[i]
                        logger.error(
                            "Subtask %s raised exception: %s",
                            sid,
                            r,
                            exc_info=True,
                        )
                        # ponytail: F60 — record a failure result. Without this,
                        # a raising subtask stayed RUNNING/ASSIGNED forever and
                        # the task stalled with no failure surfaced.
                        await self._orchestrator.handle_subtask_result(
                            SubtaskResult(
                                subtask_id=sid,
                                worker_id=self._worker.worker_id if self._worker else "local",
                                summary=f"Execution raised: {r}"[:200],
                                success=False,
                            )
                        )

            # Refresh task state
            updated_task = self._orchestrator.get_task_status(task.id)
            if updated_task is not None:
                task = updated_task

            # If task is complete, failed, or paused, stop
            if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.PAUSED):
                break

    async def _dispatch_remote(self, subtask: Subtask) -> None:
        """Dispatch a subtask to remote Workers via NATS.

        Publishes a ``uc.subtask.execute`` message. The NATS queue group
        ensures exactly one remote Worker picks it up. Results come back
        via ``uc.task.event`` (handled by _handle_task_event).
        """
        if self._publisher is None or self._nc is None:
            return

        # Mark subtask as assigned in local Orchestrator
        await self._orchestrator.assign_subtask(subtask, "remote")
        # ponytail: F56 — start the timeout clock (reclaimed by
        # _reclaim_timed_out_remote_subtasks if no result ever arrives).
        self._remote_dispatched_at[subtask.id] = datetime.now(timezone.utc)

        # Declare edit intent for conflict tracking
        if subtask.file_constraints:
            from ultimate_agents.agent.conflict import EditIntent

            for fp in subtask.file_constraints:
                self._orchestrator.conflict_detector.declare_intent(
                    EditIntent(worker_id="remote", file_path=fp)
                )

        envelope = _execution_envelope(subtask.parent_id, subtask.id, subtask.dispatch_retry_count)
        msg = json.dumps(
            {
                # T4 #640 (D3 lockstep): no legacy task_id/subtask_id — the
                # envelope below is the single identity source on the wire.
                "description": subtask.description,
                "user_request": subtask.user_request,
                "depends_on": subtask.depends_on,
                "file_constraints": subtask.file_constraints,
                "expected_output": subtask.expected_output,
                "timeout_seconds": subtask.timeout_seconds or 600,
                "dispatch_mode": subtask.dispatch_mode.value,
                "required_capabilities": subtask.required_capabilities,
                "agent_config": subtask.agent_config,
                "steps": [s.to_dict() for s in subtask.steps],
                "project_id": subtask.project_id,
                # Execution envelope (T1 #637): this re-publish path is a
                # uc.subtask.execute publisher too — the envelope contract
                # covers it. attempt = dispatch_retry_count, same identity
                # mapping as the Rust publishers.
                **envelope,
            }
        ).encode()

        try:
            # T4 #640: Nats-Msg-Id = idempotency_key activates the UC_SUBTASKS
            # stream's duplicate_window (120s), so a re-dispatch of the same
            # (graph, node, attempt) cannot reach a worker twice. The key is
            # deterministic; message_id is not, hence it can never be the key.
            await self._nc.publish(
                NATS_SUBJECT_SUBTASK_EXECUTE,
                msg,
                headers={"Nats-Msg-Id": envelope["idempotency_key"]},
            )
        except Exception as e:
            # ponytail: F56 — a failed publish used to leave the subtask
            # ASSIGNED to "remote" forever (the exception escaped into the
            # spawn-bg task, never retrieved). Reset to PENDING so
            # select_next_subtask picks it up again.
            self._remote_dispatched_at.pop(subtask.id, None)
            self._reset_subtask_to_pending(subtask.id)
            logger.warning(
                "Remote dispatch publish failed for subtask %s, reset to Pending: %s",
                subtask.id[:8],
                e,
            )
            return
        logger.info(
            "Dispatched subtask %s to remote workers",
            subtask.id[:8],
        )

    # ── Heartbeat loop ───────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        """Publish heartbeat to ``uc.heartbeat`` every 30 seconds."""
        while self._running:
            try:
                # ponytail: F52 — refresh the local Worker's OWN liveness stamp
                # at the top of every tick, before any network publish. The stall
                # detector (_stale_worker_cleanup_loop) reads
                # Worker._last_heartbeat_at, which was previously only refreshed
                # inside Worker.send_heartbeat() — a method with zero callers —
                # so every legitimate subtask execution longer than 90s was
                # declared stalled and re-dispatched WHILE STILL RUNNING
                # (duplicate worktrees, duplicate result events). "The event
                # loop made progress" is the real liveness signal; a failed
                # NATS publish must not count as the worker being dead.
                if self._worker is not None:
                    changed = await self._worker.refresh_inference_capabilities()
                    if changed:
                        await self._register_with_gateway()
                    await self._worker.send_heartbeat()
                if self._publisher is not None:
                    w_info = None
                    pending_count = 0
                    if self._worker is not None:
                        info = self._worker.get_info()
                        w_info = {
                            "worker_id": info.id,
                            "capabilities": info.capabilities,
                            "current_load": info.current_load,
                            "max_capacity": info.max_capacity,
                            # T1 #637: observers can see which execution
                            # contract each heartbeat sender speaks.
                            "contract_version": CONTRACT_VERSION,
                            # T4 #640 / D7: cumulative stale-envelope drops,
                            # surfaced per worker by the gateway (ListWorkers
                            # metadata in the heartbeat fallback path).
                            "stale_dispatch_dropped": self._stale_dispatch_dropped,
                        }
                        # T5 #641 / D4 #633 Q1: subtask transport state on
                        # every heartbeat, so an operator can see a worker
                        # that is alive but not consuming dispatches (and
                        # therefore intentionally unregistered).
                        if self._mode == "worker":
                            w_info["subtask_transport"] = (
                                "jetstream" if self._subtask_js_available else "unavailable"
                            )
                            # T12 #654 / D12 #649: whether this worker bound
                            # its per-worker subject, i.e. whether affinity
                            # placement can target it at all.
                            w_info["per_worker_topic"] = self._per_worker_topic
                        w_info["pending_subtask_count"] = info.current_load
                    # Include orchestrator pending count if available
                    if self._orchestrator is not None:
                        for task in self._orchestrator.tasks.values():
                            pending_count += sum(
                                1 for st in task.subtasks if st.status == SubtaskStatus.PENDING
                            )
                        if w_info is not None:
                            w_info["pending_subtask_count"] = pending_count
                    await self._publisher.publish_heartbeat(self._consumer_id, w_info)
                    # Refresh own worker heartbeat on Orchestrator side
                    if self._orchestrator is not None and self._worker is not None:
                        self._orchestrator.refresh_heartbeat(self._worker.worker_id)
                    # Retry gateway registration if it failed at startup (gRPC
                    # may have been temporarily unreachable during a slow start).
                    # Without this, a worker that missed registration never
                    # appears in the WorkerRegistry → dispatch_ready_subtasks
                    # never matches it → it never receives subtasks.
                    if self._mode == "worker" and self._grpc_reg_engine is None:
                        endpoint = self._grpc_endpoint or os.environ.get("UC_GRPC_ENDPOINT", "")
                        if endpoint:
                            await self._register_with_gateway()
                    # Send gRPC WorkerService heartbeat if registered
                    if self._grpc_reg_engine is not None and self._worker is not None:
                        load = self._worker.get_info().current_load if self._worker else 0
                        # T12 #654 / D12 #649: carry the affinity inputs —
                        # the worker's bounded recent-files summary and
                        # whether it bound its per-worker subject. Both are
                        # advisory: the gateway only ever targets a worker
                        # that declared per_worker_topic, and a stale/empty
                        # file list merely scores 0 (falls back to overflow).
                        if self._mode == "worker":
                            recent_files = self._worker.recent_files()
                            per_worker_topic = self._per_worker_topic
                        else:
                            recent_files = []
                            per_worker_topic = False
                        hb_ok = await self._grpc_reg_engine.worker_heartbeat_async(
                            self._worker.worker_id,
                            load,
                            CONTRACT_VERSION,
                            recent_files,
                            per_worker_topic,
                        )
                        # ponytail: F53 — worker_heartbeat_async swallows errors
                        # (debug-logged inside the engine) and returns False. The
                        # old code ignored the return: if the gateway dropped us,
                        # we'd keep running locally while dispatch stopped matching
                        # — with nothing above DEBUG to say so. After 3 consecutive
                        # failures, force re-registration via the retry path above.
                        if hb_ok:
                            self._consecutive_heartbeat_failures = 0
                        else:
                            self._consecutive_heartbeat_failures += 1
                            if self._consecutive_heartbeat_failures == 3:
                                logger.warning(
                                    "Gateway heartbeat failed 3× consecutively; "
                                    "forcing re-registration"
                                )
                                self._grpc_reg_engine = None
                    logger.debug("Heartbeat sent (consumer_id=%s)", self._consumer_id)
            except Exception:
                logger.warning("Heartbeat publish failed", exc_info=True)

            await asyncio.sleep(30.0)

    # ── Gateway registration (WorkerService gRPC) ─────────────────

    async def _register_with_gateway(self) -> None:
        """Register this worker with the gateway via gRPC WorkerService.

        Only attempts registration if UC_GRPC_ENDPOINT is set (either via
        constructor arg or environment variable). Non-fatal — worker
        operates fine without gateway registration (NATS-only mode).
        """
        if self._mode != "worker":
            logger.debug(
                "Mode %s does not consume subtask dispatch; skipping gateway registration",
                self._mode,
            )
            return
        endpoint = self._grpc_endpoint or os.environ.get("UC_GRPC_ENDPOINT", "")
        if not endpoint:
            logger.debug("No gRPC endpoint configured, skipping gateway registration")
            return

        # T5 #641 / D4 #633 Q1: a worker-mode worker without a usable
        # JetStream subtask transport must not register — the gateway would
        # dispatch subtasks it cannot consume (the core-NATS fallback is
        # gone). The heartbeat loop retries registration every tick (and
        # _ensure_subtask_transport registers on a successful bind), so the
        # worker joins the registry as soon as the transport is up.
        if self._mode == "worker" and not self._subtask_js_available:
            logger.warning(
                "Subtask transport not ready — refusing gateway registration "
                "(worker cannot consume %s without JetStream)",
                NATS_SUBJECT_SUBTASK_EXECUTE,
            )
            return

        try:
            self._grpc_reg_engine = Engine(mode="grpc", grpc_endpoint=endpoint)
            worker_id = self._consumer_id
            capabilities: list[str] = []
            max_capacity = 3

            if self._worker is not None:
                info = self._worker.get_info()
                worker_id = info.id
                capabilities = info.capabilities
                max_capacity = info.max_capacity

            success = await self._grpc_reg_engine.register_worker_async(
                worker_id,
                capabilities,
                max_capacity,
                self._registration_metadata(),
                CONTRACT_VERSION,
                self._worker_projects(),
            )
            if success:
                projects = self._worker_projects()
                logger.info(
                    "Registered with gateway (worker_id=%s, capabilities=%s, contract_version=%s, "
                    "projects=%s)",
                    worker_id,
                    capabilities,
                    CONTRACT_VERSION,
                    projects if projects else "<open — any scope>",
                )
            else:
                logger.warning(
                    "Gateway registration returned failure — check gateway/worker "
                    "contract_version lockstep (worker=%s)",
                    CONTRACT_VERSION,
                )
                self._grpc_reg_engine = None
        except Exception:
            logger.warning("Gateway registration failed (non-fatal)", exc_info=True)
            self._grpc_reg_engine = None

    def _worker_projects(self) -> list[str]:
        """Execution scopes this worker serves (T8 #650 / D8 #645).

        Read from ``UC_WORKER_PROJECTS`` (comma/semicolon-separated
        project_ids) at registration time. Unset/empty = OPEN worker: the
        gateway may dispatch tasks of ANY scope to it. Entries are trimmed
        and blanks dropped (the gateway re-normalizes on arrival; this just
        keeps the registration log honest).
        """
        raw = os.environ.get("UC_WORKER_PROJECTS", "")
        projects: list[str] = []
        for entry in raw.replace(";", ",").split(","):
            entry = entry.strip()
            if entry and entry not in projects:
                projects.append(entry)
        return projects

    def _registration_metadata(self) -> str:
        """JSON blob identifying WHERE this worker runs.

        Cross-host scaling (#607) makes worker→host mapping non-obvious;
        the gateway stores this and echoes it in WorkerProto.metadata so
        ops can tell which machine each registered worker lives on.
        Keys are stable API: hostname/pid always present, compose_project
        only when running under a compose project, contract_version always
        present (T1 #637 handshake echo — additive), subtask_transport
        present since T5 #641 (D4 Q1 observability — worker-mode
        registration is refused before the JetStream consumer binds, so a
        registered worker-mode worker always reports "jetstream").
        """
        import json
        import socket

        meta: dict = {
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "contract_version": CONTRACT_VERSION,
            # T5 #641 / D4 #633 Q1: how this worker consumes
            # uc.subtask.execute. "unavailable" on a non-worker-mode worker
            # is expected (it does not consume that subject).
            "subtask_transport": ("jetstream" if self._subtask_js_available else "unavailable"),
        }
        compose_project = os.environ.get("UC_COMPOSE_PROJECT", "")
        if compose_project:
            meta["compose_project"] = compose_project
        return json.dumps(meta, separators=(",", ":"))

    async def _deregister_from_gateway(self) -> None:
        """Deregister this worker from the gateway (graceful shutdown).

        Non-fatal — best-effort deregistration.
        """
        if self._grpc_reg_engine is None:
            return

        try:
            worker_id = self._consumer_id
            if self._worker is not None:
                worker_id = self._worker.worker_id
            await self._grpc_reg_engine.deregister_worker_async(worker_id)
            logger.info("Deregistered from gateway (worker_id=%s)", worker_id)
        except Exception:
            logger.debug("Gateway deregistration failed (non-fatal)", exc_info=True)
        finally:
            self._grpc_reg_engine = None

    # ── Worker mode: subtask execution handler ────────────────────

    async def _handle_subtask_execute_js(self, js_msg: Any) -> None:
        """Handle a JetStream ``uc.subtask.execute`` message (Worker mode).

        The only subtask dispatch path (T5 #641 / D4 #633 Q1 — the core-NATS
        queue-group fallback was removed). Delivery semantics:
        - max_deliver cap: if num_delivered >= max_deliver, term-ack + publish
          subtask_failed (poison-subtask guard — no hot-loop).
        - Capability miss: msg.nak() so NATS redelivers to another worker
          (shared durable consumer picks a different worker).
        - ACK-after-execution: msg.ack()/msg.term() happens in
          _execute_and_report's finally block — crash mid-subtask = no ack =
          redelivery to another worker (cross-host recovery).
        """
        # Check max_deliver cap (poison-subtask guard)
        num_delivered = 1
        try:
            num_delivered = js_msg.metadata.num_delivered
        except Exception:
            # Not a JetStream message or metadata unavailable — treat as
            # first delivery (shouldn't happen in the JS path, but be safe).
            num_delivered = 1

        parsed = self._parse_subtask_message(js_msg.data)
        if parsed is None:
            # Malformed message — term-ack so NATS stops redelivering it.
            await self._js_ack_safe(js_msg, term=True)
            return

        task_id, subtask_id, data = parsed

        if self._worker is None:
            logger.error("No worker initialized, cannot execute subtask")
            await self._js_ack_safe(js_msg, term=True)
            return

        if task_id in self._cancelled_task_ids:
            logger.info("ACK cancelled JetStream subtask %s", subtask_id[:8])
            await self._js_ack_safe(js_msg, ack=True)
            return

        # T4 #640 / D7: stale-envelope drop. A dispatch without the graph
        # envelope (idempotency_key + contract_version + graph identity) is
        # an old-envelope message left in the stream by a legacy publisher or
        # an upgrade window. Term it (ack-no-redelivery) WITHOUT publishing
        # subtask_failed — unlike the max_deliver cap below, the authoritative
        # re-dispatch comes from READY nodes, not from this queue — count it,
        # and publish a user-visible event (T4 owns the event surface per the
        # D6/T4 note; the gateway maps it to a TaskUpdated event).
        if self._is_stale_dispatch(data):
            self._stale_dispatch_dropped += 1
            logger.warning(
                "Term-dropping stale-envelope dispatch for subtask %s "
                "(no execution envelope; dropped=%d)",
                subtask_id[:8],
                self._stale_dispatch_dropped,
            )
            if self._publisher is not None:
                await self._publisher.publish_event(
                    "stale_dispatch_dropped",
                    task_id=task_id,
                    subtask_id=subtask_id,
                    data={
                        "reason": "missing_execution_envelope",
                        "worker_id": self._worker.worker_id if self._worker else "",
                        "stale_dispatch_dropped": self._stale_dispatch_dropped,
                    },
                )
            await self._js_ack_safe(js_msg, term=True)
            return

        # Max-deliver cap: poison subtask. Term-ack (stop redelivery) +
        # publish subtask_failed so the orchestrator marks it terminal Failed.
        if num_delivered >= self._SUBTASK_MAX_DELIVER:
            logger.warning(
                "Subtask %s hit max_deliver cap (%d), term-acking + "
                "publishing subtask_failed (poison subtask)",
                subtask_id[:8],
                num_delivered,
            )
            if self._publisher is not None:
                await self._publisher.publish_event(
                    "subtask_failed",
                    task_id=task_id,
                    subtask_id=subtask_id,
                    data={
                        "error": "max redelivery exceeded "
                        f"({num_delivered}/{self._SUBTASK_MAX_DELIVER})",
                        "worker_id": self._worker.worker_id,
                        "max_delivered": True,
                    },
                )
            await self._js_ack_safe(js_msg, term=True)
            return

        # Capability check: worker must have ALL required_capabilities
        missing_caps = self._check_capabilities(data, task_id, subtask_id)
        if missing_caps is not None:
            # Capability miss — NOT a poison subtask. nak() so NATS redelivers
            # to another worker (shared durable picks a different one). Also
            # publish rejection event for orchestrator visibility.
            logger.info(
                "NACK subtask %s (delivered %d): missing capabilities %s",
                subtask_id[:8],
                num_delivered,
                missing_caps,
            )
            await self._publish_capability_rejection(
                task_id,
                subtask_id,
                missing_caps,
            )
            await self._js_ack_safe(js_msg, nak=True)
            return

        subtask = self._build_subtask_from_data(task_id, subtask_id, data)
        if subtask is None:
            await self._js_ack_safe(js_msg, term=True)
            return

        # Dispatch execution with the JetStream msg so ack/term happens
        # AFTER execution completes (success → ack, failure → ack, crash →
        # no ack → redelivery). T10 #652: the gateway-composed context block
        # rides the dispatch — worker prefers it over the local injector.
        self._spawn_subtask_execution(
            subtask,
            js_msg=js_msg,
            gateway_context_block=data.get("context_block"),
        )

    @staticmethod
    def _is_stale_dispatch(data: dict[str, Any]) -> bool:
        """True when a dispatch lacks a required field or the worker contract.

        Registration/version refusal does not protect against a misconfigured
        publisher or a mixed-version gateway still connected to NATS, so the
        consumer boundary re-checks the non-empty contract version against its
        own before executing anything.
        """
        return not (
            data.get("idempotency_key")
            and data.get("contract_version") == CONTRACT_VERSION
            and data.get("graph_id")
            and data.get("node_id")
            and data.get("attempt_id") is not None
        )

    def _parse_subtask_message(
        self,
        raw_data: bytes,
    ) -> tuple[str, str, dict[str, Any]] | None:
        """Parse a uc.subtask.execute message payload.

        Returns (task_id, subtask_id, data) or None if the message is
        malformed/missing required fields.
        """
        try:
            data = json.loads(raw_data.decode())
        except Exception:
            logger.warning("Failed to parse uc.subtask.execute message", exc_info=True)
            return None

        # T4 #640 (D3 lockstep) + T6 #642: the graph envelope is the single
        # identity source on the wire — `graph_id`/`node_id` only. The
        # legacy `task_id`/`subtask_id` fallback is gone; pre-T4 archive
        # replays parse with empty identity and are term-dropped by the
        # stale-envelope check below.
        task_id = data.get("graph_id", "")
        subtask_id = data.get("node_id", "")
        description = data.get("description", "")

        if not task_id or not subtask_id:
            logger.warning("uc.subtask.execute missing task_id or subtask_id")
            return None

        # T1 #637 → T4 #640: envelopes ride on every dispatch (identity-mapped
        # during the transition). The JS handler REJECTS envelope-less
        # dispatches (term + counter + event, see _is_stale_dispatch); this
        # parse path stays tolerant so pre-T4 messages still parse far enough
        # to be term-dropped, but logs the mixed-version signal loudly.
        if not data.get("idempotency_key"):
            logger.info(
                "uc.subtask.execute for subtask %s carries no execution "
                "envelope (legacy publisher / mixed-version gateway)",
                subtask_id[:8],
            )

        logger.info(
            "Executing subtask %s (task %s): %s",
            subtask_id[:8],
            task_id[:8],
            description[:60],
        )
        return task_id, subtask_id, data

    def _check_capabilities(
        self,
        data: dict[str, Any],
        task_id: str,
        subtask_id: str,
    ) -> set[str] | None:
        """Check if the worker has all required capabilities.

        Returns the set of missing capabilities, or None if the worker
        has all required capabilities (or none are required).
        """
        if self._worker is None:
            return None
        required_caps = data.get("required_capabilities", [])
        if not required_caps:
            return None
        worker_caps = set(self._worker.capabilities)
        missing = set(required_caps) - worker_caps
        return missing if missing else None

    async def _publish_capability_rejection(
        self,
        task_id: str,
        subtask_id: str,
        missing: set[str],
    ) -> None:
        """Publish a subtask_dispatch_rejected event for a capability miss."""
        if self._publisher is None or self._worker is None:
            return
        await self._publisher.publish_event(
            "subtask_dispatch_rejected",
            task_id=task_id,
            subtask_id=subtask_id,
            data={
                "reason": "missing_capabilities",
                "missing": sorted(missing),
                "worker_id": self._worker.worker_id,
            },
        )

    def _build_subtask_from_data(
        self,
        task_id: str,
        subtask_id: str,
        data: dict[str, Any],
    ) -> Subtask | None:
        """Build a Subtask object from a parsed uc.subtask.execute payload."""
        if self._worker is None:
            return None

        from ultimate_agents.agent.types import SubtaskStatus

        # T4 #640: attempt identity chain — the gateway's dispatch envelope
        # carries attempt_id = dispatch_retry_count (also mirrored on
        # `retry_count`). Without reading it here every attempt would
        # reconstruct as 0 and the attempt-scoped checkpoint key would
        # collapse all attempts into one (stale-result bug returns).
        try:
            attempt = int(data.get("retry_count", data.get("attempt_id", 0)) or 0)
        except (TypeError, ValueError):
            attempt = 0

        return Subtask(
            id=subtask_id,
            parent_id=task_id,
            description=data.get("description", ""),
            user_request=data.get("user_request", ""),
            status=SubtaskStatus.PENDING,
            assigned_worker=self._worker.worker_id,
            depends_on=data.get("depends_on", []),
            file_constraints=data.get("file_constraints", []),
            expected_output=data.get("expected_output", ""),
            timeout_seconds=data.get("timeout_seconds", 600),
            dispatch_mode=_dispatch_mode_from_payload(
                data.get("dispatch_mode", "prefer_remote"),
            ),
            required_capabilities=data.get("required_capabilities", []),
            agent_config=_resolve_agent_config_field(data),
            steps=[WorkflowStep.from_dict(s) for s in data.get("steps", [])],
            project_id=data.get("project_id", ""),
            dispatch_retry_count=attempt,
        )

    async def _js_ack_safe(
        self,
        js_msg: Any,
        ack: bool = False,
        nak: bool = False,
        term: bool = False,
    ) -> None:
        """Safely ack/nak/term a JetStream message (swallows errors).

        Used in early-return paths (malformed message, max_deliver cap,
        capability miss) where the message must be settled so NATS doesn't
        redeliver indefinitely (or does redeliver for nak).
        """
        try:
            if term:
                await js_msg.term()
            elif nak:
                await js_msg.nak()
            else:
                await js_msg.ack()
        except Exception:
            logger.debug("JetStream ack/nak/term failed", exc_info=True)

    async def _execute_subtask_with_context(
        self,
        subtask: Subtask,
        gateway_context_block: dict | None = None,
    ) -> SubtaskResult:
        """Run one subtask, forwarding the gateway-composed context block
        when the dispatch carried one (T10 #652 / D10 #647).

        Declares the subtask's edit intents around the sandbox run and releases
        them on every exit path. The release used to be a straight-line call
        after ``execute_subtask``, so an exception leaked the intent and left a
        file pinned as in-edit indefinitely; and the JetStream path did not
        declare at all. Both call sites now go through here, so "declare before,
        release after" holds for whoever executes.

        With no context block the dispatch is byte-identical to the pre-T10 path
        (``execute_subtask(subtask)``) -- worker implementations that do not
        know the new keyword keep working unchanged.
        """
        detector = getattr(self._orchestrator, "conflict_detector", None)
        paths = list(dict.fromkeys(fp for fp in (subtask.file_constraints or []) if fp))

        async def dispatch() -> SubtaskResult:
            if gateway_context_block is None:
                return await self._worker.execute_subtask(subtask)
            return await self._worker.execute_subtask(
                subtask,
                gateway_context_block=gateway_context_block,
            )

        if detector is None or not paths:
            return await dispatch()

        from ultimate_agents.agent.conflict import EditIntent

        worker_id = self._worker.worker_id
        declared: list[EditIntent] = []
        try:
            for fp in paths:
                intent = EditIntent(worker_id=worker_id, file_path=fp)
                detector.declare_intent(intent)
                declared.append(intent)
            return await dispatch()
        finally:
            for intent in declared:
                detector.remove_intent(intent.file_path, worker_id, intent=intent)

    async def _execute_and_report(
        self,
        subtask: Subtask,
        js_msg: Any | None = None,
        gateway_context_block: dict | None = None,
    ) -> None:
        """Run one subtask (semaphore-bounded) and publish its result.

        ponytail: F54 — moved out of the NATS callback so executions run
        concurrently up to max_capacity instead of strictly serially.

        JetStream ACK-after-execution (ADR 1): when js_msg is provided, the
        message is acked AFTER _execute_and_report completes (success OR
        failure). A crash mid-subtask = no ack = NATS redelivers to another
        worker (cross-host recovery). On execution failure we still ack
        (the failure is reported via subtask_failed event — redelivering
        would just re-run the same failing subtask). Only max_deliver cap
        (handled in _handle_subtask_execute_js) and capability miss use
        nak/term.
        """
        progress_task = (
            asyncio.create_task(self._js_progress_until_done(js_msg))
            if js_msg is not None
            else None
        )
        try:
            await self._execute_and_report_body(
                subtask,
                js_msg=js_msg,
                gateway_context_block=gateway_context_block,
            )
        finally:
            if progress_task is not None:
                progress_task.cancel()
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass

    async def _js_progress_until_done(self, js_msg: Any) -> None:
        """Keep a long-running JetStream delivery from being redelivered."""
        while True:
            await asyncio.sleep(self._SUBTASK_PROGRESS_INTERVAL_SECONDS)
            try:
                await js_msg.in_progress()
            except Exception:
                logger.warning("JetStream subtask progress renewal failed", exc_info=True)

    async def _state_store(self):
        if self._runtime_state is None:
            from ultimate_agents.runtime_state import RuntimeState

            self._runtime_state = await asyncio.to_thread(RuntimeState)
        return self._runtime_state

    async def _deliver_outcome(self, key: str, record: dict) -> bool:
        if self._publisher is None:
            return False
        from ultimate_agents.outbox import OutcomeOutbox

        outbox = OutcomeOutbox(await self._state_store())
        claim = await asyncio.to_thread(outbox.claim, key)
        if claim is None:
            return record.get("delivered", False)

        async def renew():
            while True:
                await asyncio.sleep(30)
                await asyncio.to_thread(outbox.renew, claim)

        renewal = asyncio.create_task(renew())
        delivered = False
        try:
            delivered = await self._publisher.publish_terminal(
                claim.record["event"], claim.record["update"]
            )
            return delivered is True
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            await asyncio.to_thread(outbox.finish, claim, delivered=delivered is True)

    async def _outbox_loop(self) -> None:
        while self._running:
            try:
                state = await self._state_store()
                from ultimate_agents.outbox import OutcomeOutbox

                for record in await asyncio.to_thread(OutcomeOutbox(state).pending):
                    await self._deliver_outcome(record["key"], record)
                retention = float(os.environ.get("UC_OUTBOX_RETENTION_SECONDS", "604800"))
                if retention > 0:
                    await asyncio.to_thread(
                        state.archive_delivered, older_than=time.time() - retention
                    )
            except Exception:
                logger.warning("Result outbox replay deferred", exc_info=True)
            await asyncio.sleep(5)

    def _budget_limits(self) -> Any:
        """Caps for task-level budgets, resolved once per worker."""
        if self._budget_limits_obj is None:
            from ultimate_agents.budget import BudgetLimits

            self._budget_limits_obj = BudgetLimits.from_env()
        return self._budget_limits_obj

    async def _report_refusal(
        self,
        *,
        state: Any,
        key: str,
        attempt: int,
        task_id: str,
        subtask_id: str,
        summary: str,
        data: dict[str, Any],
        js_msg: Any | None,
    ) -> None:
        """Publish a terminal refusal for work that never executed.

        Refusals (contract changed, budget exhausted) share one shape: a
        ``subtask_failed`` with ``retryable`` false, persisted under the
        logical outcome key so a redelivery does not re-decide, ACKed so the
        broker stops resending, and delivered when it is still current.
        """
        from ultimate_agents.outbox import OutcomeOutbox, outcome_fingerprint

        payload = {
            "worker_id": self._worker.worker_id if self._worker else "",
            "summary": summary,
            "success": False,
            "error": summary,
            "attempt_id": attempt,
            "retryable": False,
            **data,
        }
        event = _make_task_event_payload("subtask_failed", task_id, subtask_id, payload)
        failed_task = self._make_subtask_result_task(
            task_id, subtask_id, "Failed", summary, dispatch_retry_count=attempt
        )
        update = _make_task_update_payload(failed_task, partial=True)
        fingerprint = outcome_fingerprint(event, update)
        event["message_id"] = f"outcome:{key}:{attempt}:{fingerprint[:12]}"
        update["message_id"] = f"outcome-update:{key}:{attempt}:{fingerprint[:12]}"
        record = await asyncio.to_thread(
            OutcomeOutbox(state).store,
            key,
            attempt=attempt,
            fingerprint=fingerprint,
            event=event,
            update=update,
        )
        if js_msg is not None:
            await self._js_ack_safe(js_msg, ack=True)
        if record.get("attempt") == attempt and not record.get("delivered"):
            await self._deliver_outcome(key, record)

    async def _execute_and_report_body(
        self,
        subtask: Subtask,
        js_msg: Any | None = None,
        gateway_context_block: dict | None = None,
    ) -> None:
        assert self._worker is not None
        task_id, subtask_id = subtask.parent_id, subtask.id
        from ultimate_agents.outbox import OutcomeOutbox, outcome_fingerprint, outcome_key

        attempt = int(subtask.dispatch_retry_count)
        # Two identities, deliberately different: the *outcome* belongs to
        # the subtask (one terminal fact, retries supersede it), while the
        # *lease* belongs to this attempt (a redelivery of the same attempt
        # must not execute twice).
        key = outcome_key(task_id, subtask_id)
        claim_key = f"{key}:{attempt}"
        claim = uuid.uuid4().hex
        owned = False
        try:
            state = await self._state_store()
            outbox = OutcomeOutbox(state)
            # Contract gate: the dispatch carries the original request text.
            # If it differs from what earlier dispatches of this task ran
            # under, the work in flight was aimed at a different goal --
            # execute nothing and report the change instead of pretending
            # the old result still answers the question. Dispatches without
            # a ``user_request`` carry no contract (legacy envelopes): there
            # is nothing to compare, and the per-subtask description is NOT
            # a contract -- sibling subtasks differ by design.
            from ultimate_agents.agent.contract import ContractRegistry

            contract_text = subtask.user_request
            contract = (
                ContractRegistry(state).observe(task_id, contract_text)
                if contract_text.strip()
                else None
            )
            if contract is not None and contract.changed:
                summary = (
                    f"Task contract changed (v{contract.previous_version} -> "
                    f"v{contract.version}); re-acceptance required"
                )
                await self._report_refusal(
                    state=state,
                    key=key,
                    attempt=attempt,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    summary=summary,
                    data={
                        "contract_changed": True,
                        "contract_version": contract.version,
                        "contract_previous_version": contract.previous_version,
                    },
                    js_msg=js_msg,
                )
                logger.warning(
                    "Subtask %s refused: contract changed v%s -> v%s",
                    subtask_id,
                    contract.previous_version,
                    contract.version,
                )
                return
            existing = await asyncio.to_thread(state.get, "result_outbox", key)
            if _outcome_is_settled(existing, attempt):
                # A newer or equal attempt already produced this subtask's
                # terminal outcome: redelivery must not re-execute or mint a
                # second record.
                if not existing.get("delivered"):
                    await self._deliver_outcome(key, existing)
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, ack=True)
                return
            if task_id in self._cancelled_task_ids:
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, ack=True)
                return
            # Budget gate (F7). Checked before a sandbox is created, not after
            # the spend: the point is to not start work that cannot be paid
            # for. With no cap configured the gate is skipped entirely -- the
            # default path stays byte-identical and pays no state-store write
            # per subtask (admission is a durable read-modify-write, and one
            # per subtask would serialize concurrent starts).
            from ultimate_agents.budget import TaskBudgetLedger

            ledger = None
            limits = self._budget_limits()
            if not limits.unlimited:
                ledger = TaskBudgetLedger(state, limits)
                budget = await asyncio.to_thread(ledger.admit, task_id)
                if budget.exhausted:
                    summary = (
                        f"Task budget exhausted ({budget.reason}); "
                        f"{budget.tokens_used} tokens, {budget.cost_used_usd:.4f} USD, "
                        f"{budget.elapsed_seconds:.0f}s spent over {budget.executions} "
                        "executions; raise the limit and re-dispatch"
                    )
                    await self._report_refusal(
                        state=state,
                        key=key,
                        attempt=attempt,
                        task_id=task_id,
                        subtask_id=subtask_id,
                        summary=summary,
                        data={
                            "budget_exhausted": True,
                            "budget_reason": budget.reason,
                            "budget": budget.to_dict(),
                        },
                        js_msg=js_msg,
                    )
                    logger.warning("Subtask %s refused: %s", subtask_id, summary)
                    return
            import socket

            from ultimate_agents.runtime_state import process_identity, process_matches

            def acquire(old):

                domain = bool(subtask.agent_config.get("inference_task")) or any(
                    step.agent_config.get("inference_task") for step in subtask.steps
                )
                if old and (
                    (old.get("host") != socket.gethostname() and domain)
                    or (
                        old.get("host") == socket.gethostname()
                        and process_matches(
                            old.get("pid", os.getpid()), old.get("process_identity")
                        )
                    )
                ):
                    return old
                return {
                    "claim": claim,
                    "host": socket.gethostname(),
                    "pid": os.getpid(),
                    "process_identity": process_identity(os.getpid()),
                }

            lease = await asyncio.to_thread(state.mutate, "execution_claims", claim_key, acquire)
            if lease.get("claim") != claim:
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, nak=True)
                return
            owned = True
            existing = await asyncio.to_thread(state.get, "result_outbox", key)
            if _outcome_is_settled(existing, attempt):
                if not existing.get("delivered"):
                    await self._deliver_outcome(key, existing)
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, ack=True)
                return
            try:
                if self._exec_semaphore is not None:
                    async with self._exec_semaphore:
                        if task_id in self._cancelled_task_ids:
                            if js_msg is not None:
                                await self._js_ack_safe(js_msg, ack=True)
                            return
                        result = await self._execute_subtask_with_context(
                            subtask, gateway_context_block
                        )
                else:
                    result = await self._execute_subtask_with_context(
                        subtask, gateway_context_block
                    )
            except asyncio.CancelledError:
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, ack=True)
                return
            except Exception as exc:
                result = SubtaskResult(
                    subtask_id=subtask_id, success=False, summary=str(exc)[:2000]
                )
            # Record the spend even when the task was cancelled below: the
            # tokens were burned either way, and a ledger that only counts
            # successes under-reports precisely the expensive failures.
            if ledger is not None:
                try:
                    await asyncio.to_thread(
                        ledger.record, task_id, result.usage, subtask_id=subtask_id
                    )
                except Exception:  # pragma: no cover - accounting must not fail work
                    logger.warning("Budget accounting failed for %s", task_id, exc_info=True)
            if task_id in self._cancelled_task_ids:
                if js_msg is not None:
                    await self._js_ack_safe(js_msg, ack=True)
                return
            event_type = "subtask_completed" if result.success else "subtask_failed"
            data = {
                "worker_id": self._worker.worker_id,
                "summary": result.summary[:2000],
                "success": result.success,
                "error": (result.error or result.summary)[:2000],
                "attempt_id": subtask.dispatch_retry_count,
                "retryable": result.retryable,
                "cleanup_pending": result.cleanup_pending,
                "modified_files": [
                    {
                        "path": fc.file_path,
                        "change_type": fc.change_type.value,
                        "diff_stats": fc.diff[:200],
                    }
                    for fc in result.modified_files
                ],
            }
            # T14: carry structured stall_signal so orchestrator can apply
            # same-contract one-shot agent redispatch without log scraping.
            if result.stall_signal:
                data["stall_signal"] = result.stall_signal
                data["loop_detected"] = True
            if isinstance(result.test_execution, dict):
                data["test_execution"] = result.test_execution
            event = _make_task_event_payload(event_type, task_id, subtask_id, data)
            task = self._make_subtask_result_task(
                task_id,
                subtask_id,
                "Completed" if result.success else "Failed",
                result.summary[:2000],
                dispatch_retry_count=subtask.dispatch_retry_count,
                usage=result.usage,
                review=result.review,
                step_usages=result.step_usages,
                modified_files=result.modified_files,
                test_execution=result.test_execution,
                agent_config=subtask.agent_config,
                error=result.error,
                retry_count=result.retry_count,
            )
            update = _make_task_update_payload(task, partial=True)
            # Message ids embed (attempt, content hash) so a *new* result is
            # never folded by the broker's dedup window, while a genuine
            # resend of the same outcome still is.
            fingerprint = outcome_fingerprint(event, update)
            event["message_id"] = f"outcome:{key}:{attempt}:{fingerprint[:12]}"
            update["message_id"] = f"outcome-update:{key}:{attempt}:{fingerprint[:12]}"
            record = await asyncio.to_thread(
                outbox.store,
                key,
                attempt=attempt,
                fingerprint=fingerprint,
                event=event,
                update=update,
            )
            # Persisting the outcome makes dispatch ACK safe, even while offline.
            # Independent replay delivers it; dispatch redelivery never reruns code.
            if js_msg is not None:
                await self._js_ack_safe(js_msg, ack=True)
            if record.get("attempt") == attempt and record.get("fingerprint") == fingerprint:
                if not record.get("delivered"):
                    await self._deliver_outcome(key, record)
            else:
                logger.info(
                    "Outcome for %s attempt %s ignored: record holds attempt %s",
                    key,
                    attempt,
                    record.get("attempt"),
                )
        except asyncio.CancelledError:
            # An uncertain remote writer must retain its lease and dispatch.
            raise
        except Exception:
            logger.error(
                "Outcome persistence failed; dispatch remains unacknowledged", exc_info=True
            )
        finally:
            if owned:
                try:
                    await asyncio.to_thread(
                        state.mutate,
                        "execution_claims",
                        claim_key,
                        lambda old: {} if old.get("claim") == claim else old,
                    )
                except Exception:
                    logger.warning("Execution claim release deferred", exc_info=True)

    def _make_subtask_result_task(
        self,
        task_id: str,
        subtask_id: str,
        status: str,
        summary: str,
        dispatch_retry_count: int = 0,
        usage: SubtaskUsage | None = None,
        review: SubtaskReview | None = None,
        step_usages: list[StepUsage] | None = None,
        modified_files: list[Any] | None = None,
        test_execution: dict[str, Any] | None = None,
        agent_config: dict[str, Any] | None = None,
        error: str | None = None,
        retry_count: int = 0,
    ) -> Task:
        """Build a minimal Task object for publishing subtask result via NatsPublisher.

        NatsPublisher.publish_update() needs a Task with subtasks, so we
        construct a lightweight one with just the result subtask. The parent
        status intentionally remains InProgress because this is a partial
        update; the ``partial=True`` marker prevents the gateway from treating
        the known one-subtask subset as the complete parent task.

        ``dispatch_retry_count`` (T4 #640) is the attempt the worker actually
        executed under — stamped onto the subtask so ``_make_task_update_payload``
        emits ``attempt_id`` and the gateway can fence late results.

        ``usage`` (T15 #660) is whatever the executor reported. It is a plain
        pass-through: ``None`` stays ``None`` and the wire omits the key, so the
        gateway records NULL rather than a fabricated zero.

        ``step_usages`` (T18 #668) is the per-step disaggregation of that block,
        carried the same way. An absent/empty list stays empty, so a result with
        no step records emits no ``steps`` key at all.
        """
        st_status = SubtaskStatus.COMPLETED if status == "Completed" else SubtaskStatus.FAILED
        has_result = bool(
            summary
            or modified_files
            or test_execution is not None
            or usage is not None
            or review is not None
            or step_usages
            or error
        )
        # Never forward internal ephemeral lease/runtime keys on partial updates;
        # keep only declared metadata such as boundary_challenge.
        safe_agent_config: dict[str, Any] = {}
        if isinstance(agent_config, dict):
            if "boundary_challenge" in agent_config:
                safe_agent_config["boundary_challenge"] = agent_config["boundary_challenge"]
        st = Subtask(
            id=subtask_id,
            parent_id=task_id,
            description="",
            status=st_status,
            assigned_worker=self._worker.worker_id if self._worker else "",
            depends_on=[],
            file_constraints=[],
            expected_output="",
            dispatch_retry_count=dispatch_retry_count,
            retry_count=retry_count,
            agent_config=safe_agent_config,
            result=SubtaskResult(
                subtask_id=subtask_id,
                worker_id=self._worker.worker_id if self._worker else "",
                modified_files=list(modified_files or []),
                summary=summary,
                success=status == "Completed",
                error=error,
                retry_count=retry_count,
                usage=usage,
                review=review,
                step_usages=list(step_usages or []),
                test_execution=test_execution if isinstance(test_execution, dict) else None,
            )
            if has_result
            else None,
        )
        return Task(
            id=task_id,
            description="",
            project_id="",
            status=TaskStatus.IN_PROGRESS,
            subtasks=[st],
        )

    def _reset_subtask_to_pending(self, subtask_id: str) -> bool:
        """Reset an ASSIGNED subtask back to PENDING for re-dispatch.

        Used when a worker rejects a dispatch (missing capabilities) —
        ``assign_subtask`` had set it ASSIGNED, and ``select_next_subtask``
        only returns PENDING, so without this reset the subtask would stick
        ASSIGNED forever. Returns True if the subtask was found + reset.
        """
        if self._orchestrator is None:
            return False
        for task in self._orchestrator.tasks.values():
            for st in task.subtasks:
                if st.id == subtask_id and st.status == SubtaskStatus.ASSIGNED:
                    st.status = SubtaskStatus.PENDING
                    st.assigned_worker = None
                    task.update_timestamp()
                    # ponytail: F56 — stop the remote-timeout clock for this
                    # subtask (it's no longer awaiting a remote result).
                    self._remote_dispatched_at.pop(subtask_id, None)
                    return True
        return False

    async def _handle_task_event(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``uc.task.event`` messages from NATS.

        Processes task_paused/resumed/cancelled events originated by the Rust
        gRPC server, and subtask_completed/failed events for event-driven
        dispatch wake-up.
        Uses Orchestrator._local methods to avoid a feedback loop.
        """
        try:
            data = json.loads(msg.data.decode())
        except Exception:
            logger.warning("Failed to parse uc.task.event message", exc_info=True)
            return

        event_type = data.get("type", "")
        task_id = data.get("task_id", "")

        if not task_id:
            logger.warning("uc.task.event missing task_id, ignoring")
            return

        if self._orchestrator is None:
            logger.debug("No orchestrator, ignoring uc.task.event %s", event_type)
            return

        # Only the default-mode coordinator owns task lifecycle. Worker-mode
        # processes receive the same broadcast events but their local task map
        # is empty; recording a deferred pause there would leak an entry that
        # can never be applied (and wrongly claims the pause occurred during
        # decomposition).
        if event_type in ("task_paused", "task_resumed") and self._mode != "default":
            return

        if event_type == "task_paused":
            task = self._orchestrator.tasks.get(task_id)
            if task is None:
                self._pending_pause_task_ids.add(task_id)
                logger.info(
                    "Task %s pause received during decomposition - applying before dispatch",
                    task_id,
                )
                return
            await self._sync_control_state_to_gateway(event_type, task_id)
            if self._orchestrator.pause_task_local(task_id):
                await self._publish_task_snapshot(task)
        elif event_type == "task_resumed":
            task = self._orchestrator.tasks.get(task_id)
            if task is None:
                # Pause-then-resume during decomposition cancels the deferred
                # pause without leaving a stale entry behind.
                self._pending_pause_task_ids.discard(task_id)
                return
            await self._sync_control_state_to_gateway(event_type, task_id)
            changed = self._orchestrator.resume_task_local(task_id)
            # A worker may finish while the parent is paused. The local task is
            # already terminal by the time resume arrives, but the Gateway
            # still holds the Paused projection. Publishing the current
            # terminal snapshot after the Gateway transition reconciles it.
            terminal = task.status in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
            )
            if changed or terminal:
                logger.info(
                    "Task %s resumed locally (status=%s, terminal=%s) - publishing snapshot",
                    task_id,
                    task.status.value,
                    terminal,
                )
                await self._publish_task_snapshot(task)
            if changed and not _gateway_owns_dispatch():
                self._spawn_bg(self._execute_subtasks(task))
        elif event_type == "task_cancelled":
            # Cancel queued/active remote executions even when this process is
            # in worker-only mode. The default-mode Orchestrator also marks its
            # local task terminal so _execute_subtasks stops dispatching.
            self._cancel_task_executions(task_id)
            await self._orchestrator.cancel_task(task_id)
            if self._dispatch_event is not None:
                self._dispatch_event.set()
        elif event_type == "attempt_cancelled":
            # T7 #643 — attempt-level cancel (cancel-attempt-keep-node): kill
            # this node's process group + execution task. Task-level
            # cancellation state is untouched — the node re-arms to READY on
            # the gateway and may be re-dispatched with a fresh attempt; any
            # late result from the killed execution stays fenced
            # (graph-plane commit_once).
            node_id = data.get("subtask_id", "")
            if node_id:
                self._cancel_node_executions(task_id, [node_id])
            if self._dispatch_event is not None:
                self._dispatch_event.set()
        elif event_type == "subtask_cancelled":
            # T7 #643 — node-level cancel: the gateway already moved the
            # downstream closure to CANCELLED; `cancelled_nodes` (CSV) in the
            # data map carries every affected node. Kill whatever is still
            # running for them here.
            inner = data.get("data", {}) or {}
            raw = str(inner.get("cancelled_nodes", "") or "")
            node_ids = [n for n in raw.split(",") if n]
            root = data.get("subtask_id", "")
            if root and root not in node_ids:
                node_ids.insert(0, root)
            if node_ids:
                self._cancel_node_executions(task_id, node_ids)
            if self._dispatch_event is not None:
                self._dispatch_event.set()
        elif event_type in ("subtask_completed", "subtask_failed"):
            # For remote dispatch: feed the result back into the Orchestrator.
            # The handler scopes by task_id (looked up in the Orchestrator), so it
            # is safe for concurrent tasks — no global "current task" guard.
            # (A prior guard compared against self._current_task_id, which was
            # never assigned and stayed "" — silently dropping EVERY remote
            # subtask result, leaking edit intents, and stalling tasks.)
            subtask_id = data.get("subtask_id", "")
            confirmation = (
                self._mode == "default"
                and getattr(msg, "reply", "")
                and (getattr(msg, "headers", None) or {}).get("UC-Recipient") == "coordinator"
            )
            if confirmation:
                await self._confirm_coordinator_outcome(msg, data)
                return
            if subtask_id:
                # ponytail: F56 — result arrived: stop the remote-timeout clock.
                self._remote_dispatched_at.pop(subtask_id, None)
                await self._handle_remote_subtask_result(event_type, task_id, subtask_id, data)
            # Wake _execute_subtasks loop so newly-unblocked subtasks
            # dispatch immediately
            if self._dispatch_event is not None:
                self._dispatch_event.set()
        elif event_type == "subtask_dispatch_rejected":
            # Worker rejected subtask (e.g. missing capabilities).
            # Reset to PENDING so select_next_subtask re-dispatches when a
            # capable worker registers. (assign_subtask already set it
            # ASSIGNED — without this reset it would stick ASSIGNED forever
            # since select_next_subtask only returns PENDING.)
            subtask_id = data.get("subtask_id", "")
            reason = data.get("data", {}).get("reason", "unknown")
            if subtask_id:
                self._reset_subtask_to_pending(subtask_id)
            logger.info(
                "Subtask %s dispatch rejected (%s), reset to Pending",
                subtask_id[:8] if subtask_id else "?",
                reason,
            )
            if self._dispatch_event is not None:
                self._dispatch_event.set()
        else:
            logger.debug("Ignoring uc.task.event type=%s", event_type)
        if (
            getattr(msg, "reply", "")
            and self._mode == "default"
            and (getattr(msg, "headers", None) or {}).get("UC-Recipient") == "coordinator"
        ):
            await msg.respond(json.dumps({"message_id": data.get("message_id")}).encode())


    async def _sync_control_state_to_gateway(self, event_type: str, task_id: str) -> None:
        """Apply a REST-originated pause/resume to the Gateway TaskStore.

        The REST compatibility path publishes a control event instead of
        calling TaskService directly. The Worker applies it locally, but the
        Gateway owns the task snapshot used by Dashboard reads and guards a
        Paused task against stale full snapshots. Forward the transition to
        TaskService before publishing the updated snapshot; events that
        originated from TaskService itself are already applied, so their
        duplicate call is expected to fail and is ignored.
        """

        engine = getattr(self, "_engine", None)
        if engine is None:
            return
        if event_type == "task_paused":
            action = getattr(engine, "pause_task", None)
        elif event_type == "task_resumed":
            action = getattr(engine, "resume_task", None)
        else:
            return
        if action is None:
            return
        try:
            await asyncio.to_thread(action, task_id)
            logger.info("Gateway control %s forwarded for task %s", event_type, task_id)
        except Exception as exc:
            logger.debug(
                "Gateway control state already advanced for %s %s: %s",
                event_type,
                task_id,
                exc,
            )

    async def _confirm_coordinator_outcome(self, msg, data: dict) -> None:
        state = await self._state_store()
        receipt = await asyncio.to_thread(state.get, "coordinator_receipts", data["message_id"])
        if receipt and receipt.get("confirmed"):
            await msg.respond(json.dumps({"message_id": data["message_id"]}).encode())
            return
        if self._nc is None or self._publisher is None:
            return
        try:
            response = await self._nc.request(
                "uc.task.gateway-snapshot.request",
                json.dumps({"task_id": data["task_id"]}).encode(),
                timeout=5,
            )
            raw = json.loads(response.data).get("task")
        except Exception:
            logger.warning("Coordinator recovery awaits Gateway snapshot", exc_info=True)
            return
        if not raw:
            return
        saved_task = self._orchestrator.get_task_status(data["task_id"])
        saved = (
            NatsWorker._coordinator_plan(saved_task)
            if saved_task
            else await asyncio.to_thread(state.get, "coordinator_tasks", data["task_id"])
        )
        task = self._coordinator_task_from_gateway(raw, saved or {})
        node = next((st for st in task.subtasks if st.id == data["subtask_id"]), None)
        if node is None:
            return
        incoming = data.get("data", {}).get("attempt_id")
        if incoming is None or incoming > node.dispatch_retry_count:
            return
        if incoming < node.dispatch_retry_count:
            await msg.respond(json.dumps({"message_id": data["message_id"]}).encode())
            return
        self._orchestrator.tasks[task.id] = task
        await self._handle_remote_subtask_result(
            data["type"],
            task.id,
            node.id,
            data,
        )
        # A previously applied partial report can already be terminal while
        # the parent snapshot still awaits delivery. Derive it from all nodes.
        if task.status not in (TaskStatus.PAUSED, TaskStatus.FAILED):
            self._orchestrator._update_task_status(task)
        await asyncio.to_thread(
            state.mutate, "coordinator_tasks", task.id, lambda _: NatsWorker._coordinator_plan(task)
        )
        await asyncio.to_thread(
            state.mutate,
            "coordinator_receipts",
            data["message_id"],
            lambda old: old or {"task_id": task.id, "confirmed": False},
        )
        if await self._publisher.confirm_update(_make_task_update_payload(task)) is not True:
            return
        await asyncio.to_thread(
            state.mutate,
            "coordinator_receipts",
            data["message_id"],
            lambda old: {**old, "confirmed": True},
        )
        await msg.respond(json.dumps({"message_id": data["message_id"]}).encode())

    @staticmethod
    def _coordinator_plan(task: Task) -> dict:
        # This is the current execution plan, not a generic task checkpoint.
        # Checkpoint restore deliberately drops runtime verification commands
        # (#561); recipient recovery must retain the command for this dispatch.
        return {**task.to_dict(), "verify_command": task.verify_command}

    @staticmethod
    def _coordinator_task_from_gateway(raw: dict, saved: dict) -> Task:
        def status(value):
            return value.replace("InProgress", "in_progress").lower()

        def timestamp(value):
            # Chrono emits UTC Z and nanoseconds; Python 3.9 accepts the
            # datetime.isoformat form with at most microsecond precision.
            value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value)
            return value[:-1] + "+00:00" if value.endswith("Z") else value

        previous = {node["id"]: node for node in saved.get("subtasks", [])}
        nodes = []
        for raw_node in raw["subtasks"]:
            prev_node = previous.get(raw_node["id"], {})
            node = {**prev_node, **raw_node}
            node["status"] = status(raw_node["status"])
            node["dispatch_mode"] = (
                raw_node.get("dispatch_mode", "PreferRemote")
                .replace("PreferRemote", "prefer_remote")
                .lower()
            )
            raw_agent_cfg = raw_node.get("agent_config_json")
            if raw_agent_cfg:
                node["agent_config"] = json.loads(raw_agent_cfg)
            elif isinstance(prev_node.get("agent_config"), dict):
                node["agent_config"] = dict(prev_node["agent_config"])
            else:
                node["agent_config"] = {}
            result = raw_node.get("result")
            if result:
                test_contract = result.get("test_contract")
                test_execution = result.get("test_execution")
                if test_execution is None and isinstance(test_contract, dict):
                    test_execution = {
                        "status": "ok",
                        "f2p": list(test_contract.get("f2p_tests", [])),
                        "p2p": list(test_contract.get("p2p_tests", [])),
                        "broken": list(test_contract.get("broken_tests", [])),
                    }
                node["result"] = {
                    **result,
                    "modified_files": [
                        {
                            "path": change["file_path"],
                            "change_type": change["change_type"].lower(),
                            "diff_stats": change.get("diff", ""),
                        }
                        for change in result.get("modified_files", [])
                    ],
                }
                if test_execution is not None:
                    node["result"]["test_execution"] = test_execution
                if result.get("completed_at"):
                    node["result"]["completed_at"] = timestamp(result["completed_at"])
            nodes.append(node)
        fields = {**saved, **raw, "status": status(raw["status"]), "subtasks": nodes}
        for key in ("created_at", "updated_at"):
            if fields.get(key):
                fields[key] = timestamp(fields[key])
        task = Task.from_dict(fields)
        task.verify_command = saved.get("verify_command")
        return task

    async def _handle_remote_subtask_result(
        self,
        event_type: str,
        task_id: str,
        subtask_id: str,
        data: dict[str, Any],
    ) -> None:
        """Process remote subtask completion/failure events.

        Removes edit intents for the subtask's file constraints and
        feeds the result into the Orchestrator.
        """
        # Remove edit intent for this subtask's files
        if self._orchestrator:
            # Find the subtask to get its file_constraints
            task = self._orchestrator.get_task_status(task_id)
            if task:
                for st in task.subtasks:
                    if st.id == subtask_id and st.file_constraints:
                        for fp in st.file_constraints:
                            self._orchestrator.conflict_detector.remove_intent(
                                fp,
                                "remote",
                            )
                        break

        # Feed result into Orchestrator.
        # handle_subtask_result is async — must be awaited, otherwise the
        # result never lands and the task status never advances (stall).
        if event_type == "subtask_completed" and self._orchestrator:
            # Reconstruct modified_files from the event data so remote
            # file changes flow into aggregation/merge arbitration.
            # The result fields (summary/modified_files/error) are nested
            # under payload["data"] by _make_task_event_payload (line 138);
            # reading them from the top level silently dropped them — remote
            # file changes were lost and errors always fell back. The sibling
            # subtask_dispatch_rejected handler (line 1836) already nests
            # correctly via data.get("data", {}).get("reason").
            from ultimate_agents.agent.types import ChangeType, FileChange

            inner = data.get("data", {}) or {}
            modified_files = [
                FileChange(
                    file_path=fc.get("path", ""),
                    change_type=ChangeType(fc.get("change_type") or fc.get("type") or "modified"),
                    diff=fc.get("diff_stats", ""),
                )
                for fc in inner.get("modified_files", [])
                if isinstance(fc, dict)
            ]
            result = SubtaskResult(
                subtask_id=subtask_id,
                worker_id="remote",
                summary=inner.get("summary", ""),
                success=True,
                modified_files=modified_files,
                # V10 #17: preserve the measured test delta across the remote
                # hop so the orchestrator can check ancestor F2P regressions.
                test_execution=(
                    inner.get("test_execution")
                    if isinstance(inner.get("test_execution"), dict)
                    else None
                ),
            )
            await self._orchestrator.handle_subtask_result(result)
        elif event_type == "subtask_failed" and self._orchestrator:
            inner = data.get("data", {}) or {}
            stall_raw = inner.get("stall_signal")
            result = SubtaskResult(
                subtask_id=subtask_id,
                worker_id="remote",
                summary=inner.get("error", "Remote subtask failed"),
                success=False,
                retryable=inner.get("retryable", True),
                cleanup_pending=inner.get("cleanup_pending", False),
                stall_signal=stall_raw if isinstance(stall_raw, dict) else None,
            )
            await self._orchestrator.handle_subtask_result(result)

        # ``Orchestrator.handle_subtask_result`` publishes the authoritative
        # full snapshot after applying the result. Keeping that responsibility
        # in one place prevents local and remote paths from diverging or
        # publishing the same terminal snapshot twice.

    # ── Remote worker discovery ─────────────────────────────────────

    async def _handle_heartbeat(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``uc.heartbeat`` messages for remote worker discovery.

        Updates known_remote_workers with the sender's info.
        Skips heartbeats from our own worker_id to avoid self-discovery.
        """
        try:
            data = json.loads(msg.data.decode())
        except Exception:
            logger.debug("Failed to parse heartbeat message", exc_info=True)
            return

        worker_id = data.get("worker_id", "")
        if not worker_id or worker_id == (self._worker.worker_id if self._worker else ""):
            return  # Skip self

        self._known_remote_workers[worker_id] = {
            "id": worker_id,
            "capabilities": data.get("capabilities", []),
            "load": data.get("current_load", 0),
            "max_capacity": data.get("max_capacity", 3),
            "last_seen": datetime.now(timezone.utc),
        }
        # Refresh heartbeat on Orchestrator side so it tracks worker liveness
        if self._orchestrator is not None:
            self._orchestrator.refresh_heartbeat(worker_id)
        logger.debug(
            "Remote worker heartbeat: %s (total remote: %d)",
            worker_id[:8],
            len(self._known_remote_workers),
        )

    # ── Night-window exclusive mode handlers ──────────────────────

    async def _handle_window_opened(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``schedule.window.opened`` — enter exclusive mode.

        Sets ``orch.night_window_active=True`` so real-time (non-scheduled)
        task submissions defer to ``_pending_tasks``. Scheduled tasks
        (from NatsSubmitDispatcher, ``scheduled=True``) bypass the deferral.
        """
        orch = self._orchestrator
        if orch is None:
            logger.warning("Window opened but Orchestrator not initialized — ignoring")
            return
        orch.set_night_window_active(True)
        logger.info(
            "Night window opened — exclusive mode active (pending backlog=%d)",
            len(orch._pending_tasks),
        )

    async def _handle_window_closed(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``schedule.window.closed`` — exit exclusive mode + flush.

        Sets ``orch.night_window_active=False`` then drains the pending
        backlog via ``flush_pending_tasks()``. Each deferred task is
        re-submitted through the normal decompose + dispatch path.
        """
        orch = self._orchestrator
        if orch is None:
            logger.warning("Window closed but Orchestrator not initialized — ignoring")
            return
        backlog = len(orch._pending_tasks)
        orch.set_night_window_active(False)
        logger.info("Night window closed — flushing %d deferred task(s)", backlog)
        executed = await orch.flush_pending_tasks()
        # Publish full task snapshots and respect UC_GATEWAY_OWNS_DISPATCH.
        gateway_owns = _gateway_owns_dispatch()
        for task in executed:
            if self._publisher is not None:
                await self._publisher.publish_update(task)
            if task.subtasks and not gateway_owns:
                self._spawn_bg(self._execute_subtasks(task))
        logger.info(
            "Night window flush complete — re-dispatched %d/%d task(s)",
            len([t for t in executed if t.subtasks]),
            len(executed),
        )

    async def _handle_radio(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Spool one inbound ``uc.radio.>`` mention/thread message for the local harness.

        Delivery is best-effort and process-local: the harness reads the JSONL
        file at its next tool boundary. Worklog broadcasts are ignored so a
        node's own mirrored worklog posts never echo back into its mention
        inbox. A malformed message or an unset ``UC_RADIO_INBOX_DIR`` is
        ignored, never fatal to the worker.
        """
        inbox_dir = os.environ.get(RADIO_INBOX_DIR_ENV, "").strip()
        if not inbox_dir:
            return
        try:
            payload = json.loads(msg.data.decode())
        except Exception:
            logger.debug("Failed to parse agent radio message", exc_info=True)
            return
        if not isinstance(payload, dict):
            return
        try:
            message = RadioMessage.from_dict(payload)
            if message.kind == "worklog":
                return
            inbox = RadioFileInbox(inbox_dir, message.graph_id, message.node_id)
            inbox.append(message)
        except (TypeError, ValueError, OSError):
            logger.debug("Dropped invalid agent radio message", exc_info=True)

    async def _handle_file_changed(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``uc.file.changed`` messages for distributed state sync.

        Processes file change events from other workers and feeds them
        into the distributed conflict detector so cross-worker conflicts
        are detected in real time.
        """
        try:
            data = json.loads(msg.data.decode())
        except Exception:
            logger.debug("Failed to parse file changed message", exc_info=True)
            return

        worker_id = data.get("worker_id", "")
        file_path = data.get("file_path", "")
        change_type = data.get("change_type", "modified")

        if not file_path:
            return

        logger.debug(
            "File changed: %s by %s (%s)",
            file_path,
            worker_id[:8] if worker_id else "?",
            change_type,
        )

        # Feed into distributed conflict detector
        if self._distributed_detector is not None:
            self._distributed_detector.receive_remote_intent(
                {
                    "worker_id": worker_id,
                    "file_path": file_path,
                    "edit_type": change_type,
                    "timestamp": data.get("timestamp", 0),
                }
            )

    async def _handle_memory_changed(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle ``uc.memory.changed`` messages for cross-Worker cache invalidation.

        When another Worker writes/deletes shared memory, invalidate local
        search cache entries that might reference stale data.
        """
        try:
            data = json.loads(msg.data.decode())
        except Exception:
            logger.debug("Failed to parse memory changed message", exc_info=True)
            return

        # ponytail: a valid-but-non-dict payload (e.g. "123", "null", "[1,2]")
        # parses fine but has no .get() — guard before field extraction so the
        # subscriber never raises on a malformed broadcast.
        if not isinstance(data, dict):
            logger.debug("Memory changed payload is not a JSON object: %r", data)
            return

        project_id = data.get("project_id", "")
        source_worker = data.get("source_worker", "")

        if source_worker == (self._worker.worker_id if self._worker else ""):
            return  # Skip own broadcasts

        logger.debug(
            "Memory changed: project=%s by %s, invalidating cache",
            project_id,
            source_worker[:8] if source_worker else "?",
        )

        # Invalidate search cache — stale memory may affect search results
        if self._worker is not None:
            self._worker._search_cache.invalidate()

    def _has_remote_workers(self, required_capabilities: list[str] | None = None) -> bool:
        """Whether any remote workers are currently known with matching capabilities.

        ponytail: if required_capabilities is provided, only returns True if
        at least one remote worker has ALL the required capabilities.
        """
        if not self._known_remote_workers:
            return False
        if not required_capabilities:
            return True
        # Check if any known remote worker has ALL required capabilities
        required_set = set(required_capabilities)
        for w in self._known_remote_workers.values():
            if required_set.issubset(set(w.get("capabilities", []))):
                return True
        return False

    async def _reclaim_timed_out_remote_subtasks(self) -> None:
        """Reset remote-assigned subtasks whose result event never arrived.

        ponytail: F56 — "remote" is not a real worker entry, so the
        stale-worker sweep above can never see these. A lost result event
        (executing worker crashed before publishing, publish swallowed
        during a NATS blip) used to leave the subtask ASSIGNED forever and
        the task stuck IN_PROGRESS with nothing surfaced. Reclaim after
        timeout_seconds + 60s grace; a missing dispatch timestamp counts as
        expired (within a session every remote dispatch records one).
        """
        if self._orchestrator is None:
            return
        now = datetime.now(timezone.utc)
        reclaimed = False
        for task in self._orchestrator.tasks.values():
            if task.status in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.PAUSED,
            ):
                continue
            for st in task.subtasks:
                if st.status != SubtaskStatus.ASSIGNED or st.assigned_worker != "remote":
                    continue
                dispatched_at = self._remote_dispatched_at.get(st.id)
                deadline = (st.timeout_seconds or 600) + 60
                elapsed = (now - dispatched_at).total_seconds() if dispatched_at else deadline + 1
                if elapsed <= deadline:
                    continue
                st.status = SubtaskStatus.PENDING
                st.assigned_worker = None
                st.retry_count += 1
                task.update_timestamp()
                self._remote_dispatched_at.pop(st.id, None)
                reclaimed = True
                logger.warning(
                    "Remote subtask %s timed out after %.0fs with no result, "
                    "reset to Pending (retry %d)",
                    st.id[:8],
                    elapsed,
                    st.retry_count,
                )
                if self._publisher is not None:
                    await self._publisher.publish_event(
                        "subtask_retrying",
                        task_id=task.id,
                        subtask_id=st.id,
                        data={
                            "reason": "remote_timeout",
                            "worker_id": "remote",
                            "retry_count": st.retry_count,
                        },
                    )
        if reclaimed and self._dispatch_event is not None:
            self._dispatch_event.set()

    async def _stale_worker_cleanup_loop(self) -> None:
        """Periodically remove workers with no heartbeat for >90s.

        When a remote worker goes stale, reassign its in-progress
        subtasks back to Pending so they can be picked up by
        other workers or executed locally.
        """
        while self._running:
            await asyncio.sleep(60)
            now = datetime.now(timezone.utc)
            stale_cutoff = 90  # seconds
            stale_ids = [
                wid
                for wid, info in self._known_remote_workers.items()
                if (now - info["last_seen"]).total_seconds() > stale_cutoff
            ]
            for wid in stale_ids:
                del self._known_remote_workers[wid]
                logger.info("Removed stale remote worker: %s", wid[:8])
                # Reassign this worker's subtasks back to Pending across ALL
                # active tasks (not just a single "current" task — the prior
                # self._current_task_id guard was always "" so this never ran,
                # leaving dead-worker subtasks stuck IN_PROGRESS forever).
                if self._orchestrator is not None:
                    for task in self._orchestrator.tasks.values():
                        for st in task.subtasks:
                            if st.assigned_worker == wid and st.status in (
                                SubtaskStatus.IN_PROGRESS,
                                SubtaskStatus.ASSIGNED,
                            ):
                                st.status = SubtaskStatus.PENDING
                                st.assigned_worker = None
                                st.retry_count += 1
                                task.update_timestamp()
                                logger.info(
                                    "Reassigned subtask %s from dead worker %s",
                                    st.id[:8],
                                    wid[:8],
                                )
                                # Publish reassignment event for Dashboard/TUI visibility
                                if self._publisher is not None:
                                    await self._publisher.publish_event(
                                        "subtask_retrying",
                                        task_id=task.id,
                                        subtask_id=st.id,
                                        data={
                                            "reason": "worker_timeout",
                                            "worker_id": wid,
                                            "retry_count": st.retry_count,
                                        },
                                    )
                    # Wake dispatch loop to pick up reassigned subtasks
                    self._dispatch_event.set()

            # ponytail: F56 — reclaim remote-assigned subtasks whose result
            # event got lost (no real worker entry to go stale for these).
            await self._reclaim_timed_out_remote_subtasks()

            # Self-heartbeat stall detection: if local Worker hasn't
            # sent a heartbeat in >90s, release its current subtask
            if self._worker is not None:
                stall_gap = (
                    datetime.now(timezone.utc) - self._worker._last_heartbeat_at
                ).total_seconds()
                if stall_gap > 90 and self._worker.current_task is not None:
                    st = self._worker.current_task
                    logger.warning(
                        "Local worker heartbeat stall (%.0fs), releasing subtask %s",
                        stall_gap,
                        st.id[:8],
                    )
                    st.status = SubtaskStatus.PENDING
                    st.assigned_worker = None
                    st.retry_count += 1
                    if self._orchestrator is not None:
                        parent_task = self._orchestrator.tasks.get(st.parent_id)
                        if parent_task is not None:
                            parent_task.update_timestamp()
                    self._worker.current_task = None
                    if self._publisher is not None:
                        await self._publisher.publish_event(
                            "subtask_retrying",
                            task_id=st.parent_id,
                            subtask_id=st.id,
                            data={
                                "reason": "worker_stall",
                                "worker_id": self._worker.worker_id,
                                "retry_count": st.retry_count,
                            },
                        )
                    self._dispatch_event.set()

    # ── Dashboard NATS request-reply handlers ──────────────────────

    NATS_SUBJECT_DASHBOARD_SNAPSHOT: str = "uc.dashboard.snapshot"

    async def _handle_dashboard_request(self, msg: nats.aio.msg.Msg) -> None:  # type: ignore[name-defined]
        """Handle NATS request-reply for DashboardService passthrough RPCs.

        Subject format: uc.dashboard.{RpcName} (e.g. uc.dashboard.ListWorkers)
        Responds with JSON matching the proto response field names.
        """
        if self._orchestrator is None:
            if msg.reply:
                await msg.respond(json.dumps({"available": False}).encode())
            return

        subject = msg.subject
        # Extract RPC name from subject: "uc.dashboard.ListWorkers" -> "ListWorkers"
        rpc_name = subject.split(".")[-1] if "." in subject else ""
        try:
            payload = json.loads(msg.data.decode()) if msg.data else {}
        except Exception:
            logger.warning("Failed to parse dashboard request payload")
            payload = {}

        handler = getattr(self, f"_dash_{rpc_name.lower()}", None)
        if handler is None:
            if msg.reply:
                await msg.respond(
                    json.dumps({"available": False, "error": f"unknown RPC: {rpc_name}"}).encode()
                )
            return

        try:
            result = await handler(payload)
            if msg.reply:
                await msg.respond(json.dumps(result).encode())
        except Exception as e:
            logger.warning("Dashboard handler %s failed: %s", rpc_name, e, exc_info=True)
            if msg.reply:
                await msg.respond(json.dumps({"available": False, "error": str(e)}).encode())

    async def _dash_listworkers(self, _payload: dict) -> dict:
        """Return the local and NATS-discovered workers for the dashboard.

        The Orchestrator owns local worker load state, while remote workers are
        intentionally tracked in ``_known_remote_workers`` for dispatch.  A
        dashboard snapshot needs both sets: remote workers must not be added to
        ``orch.workers`` because that would make the local scheduler assign
        work to a worker it cannot execute against directly.
        """
        orch = self._orchestrator
        if orch is None:
            return {"available": False, "workers": []}
        heartbeat_timeout = orch.config.heartbeat_timeout_seconds if orch.config else 60
        now = datetime.now(timezone.utc)
        workers = []
        worker_ids = set()
        for wid, w in orch.workers.items():
            age = (now - w.last_heartbeat).total_seconds()
            workers.append(
                {
                    "id": w.id,
                    "capabilities": list(w.capabilities),
                    "current_load": w.current_load,
                    "max_capacity": w.max_capacity,
                    "load_percent": (
                        round(w.current_load / w.max_capacity * 100) if w.max_capacity > 0 else 0
                    ),
                    "last_heartbeat": w.last_heartbeat.isoformat(),
                    "heartbeat_age_seconds": round(age, 1),
                    "heartbeat_stale": age > heartbeat_timeout,
                    "is_available": w.is_available,
                }
            )
            worker_ids.add(w.id)

        # Remote NATS workers are dispatch candidates but are not registered in
        # the local Orchestrator state. Merge their latest heartbeat view for
        # monitoring only, without changing scheduling ownership.
        for remote_id, remote in self._known_remote_workers.items():
            worker_id = remote.get("id", remote_id)
            if not isinstance(worker_id, str) or not worker_id or worker_id in worker_ids:
                continue

            capabilities = remote.get("capabilities", [])
            if not isinstance(capabilities, list):
                capabilities = []
            current_load = remote.get("load", remote.get("current_load", 0))
            if not isinstance(current_load, int):
                current_load = 0
            max_capacity = remote.get("max_capacity", 3)
            if not isinstance(max_capacity, int) or max_capacity <= 0:
                max_capacity = 3
            last_seen = remote.get("last_seen")
            if isinstance(last_seen, datetime):
                heartbeat_age = max(0.0, (now - last_seen).total_seconds())
                last_heartbeat = last_seen.isoformat()
            else:
                # Keep the snapshot JSON-serializable even if a malformed
                # heartbeat did not carry a timestamp.
                heartbeat_age = float(heartbeat_timeout + 1)
                last_heartbeat = ""
            heartbeat_stale = heartbeat_age > heartbeat_timeout
            is_available = not heartbeat_stale and current_load < max_capacity
            workers.append(
                {
                    "id": worker_id,
                    "capabilities": capabilities,
                    "current_load": current_load,
                    "max_capacity": max_capacity,
                    "load_percent": round(current_load / max_capacity * 100),
                    "last_heartbeat": last_heartbeat,
                    "heartbeat_age_seconds": round(heartbeat_age, 1),
                    "heartbeat_stale": heartbeat_stale,
                    "is_available": is_available,
                }
            )
            worker_ids.add(worker_id)
        return {
            "available": True,
            "workers": workers,
            "total": len(workers),
            "available_count": sum(1 for w in workers if w["is_available"]),
        }

    async def _dash_getschedulerstatus(self, _payload: dict) -> dict:
        """Return scheduler status from Orchestrator.

        DEAD PATH: The gRPC DashboardService now routes GetSchedulerStatus
        directly to the Rust SchedulerService (not via NATS). This responder
        is unreachable for scheduler RPCs but kept for safety — a stale
        dashboard or older gateway could still reach it. Returns
        available=False since orch.scheduler is always None (Rust owns it).
        """
        orch = self._orchestrator
        if orch is None or orch.scheduler is None:
            return {"available": False, "is_running": False, "jobs": [], "execution_history": []}
        sched = orch.scheduler
        night_window = None
        if sched.night_window:
            nw = sched.night_window
            night_window = {"start": nw.start, "end": nw.end, "enabled": nw.enabled}
        jobs = []
        for j in sched.jobs.values():
            jobs.append(
                {
                    "id": j.id,
                    "name": j.name,
                    "cron": j.cron,
                    "enabled": j.enabled,
                    "last_run": j.last_run.isoformat() if j.last_run else None,
                    "next_run": j.next_run.isoformat() if j.next_run else None,
                }
            )
        history = []
        for h in sched.execution_history[-50:]:
            history.append(
                {
                    "job_id": h.job_id,
                    "job_name": h.job_name,
                    "executed_at": h.executed_at.isoformat() if h.executed_at else "",
                    "success": h.success,
                    "error": h.error,
                }
            )
        return {
            "available": True,
            "is_running": sched.is_running,
            "night_window": night_window,
            "jobs": jobs,
            "execution_history": history,
        }

    async def _dash_triggerschedulerjob(self, payload: dict) -> dict:
        """Trigger a scheduled job.

        DEAD PATH: See _dash_getschedulerstatus — Rust owns scheduling now.
        """
        orch = self._orchestrator
        if orch is None or orch.scheduler is None:
            return {
                "success": False,
                "job_id": payload.get("job_id", ""),
                "error": "Scheduler not available",
            }
        ok = orch.scheduler.trigger_job(payload.get("job_id", ""))
        return {"success": ok, "job_id": payload.get("job_id", "")}

    async def _dash_flushpendingtasks(self, _payload: dict) -> dict:
        """Flush pending tasks."""
        orch = self._orchestrator
        if orch is None:
            return {
                "success": False,
                "pending_count": 0,
                "executed_count": 0,
                "error": "Orchestrator not available",
            }
        count = orch.pending_task_count
        executed = await orch.flush_pending_tasks()
        gateway_owns = _gateway_owns_dispatch()
        for task in executed:
            if self._publisher is not None:
                await self._publisher.publish_update(task)
            if task.subtasks and not gateway_owns:
                self._spawn_bg(self._execute_subtasks(task))
        return {"success": True, "pending_count": count, "executed_count": len(executed)}

    async def _dash_listevents(self, payload: dict) -> dict:
        """Return event log with pagination."""
        if self._nc is not None:
            try:
                return await list_event_history(
                    self._nc,
                    task_id=payload.get("task_id") or "",
                    limit=payload.get("limit", 100),
                    offset=payload.get("offset", 0),
                )
            except EventHistoryUnavailableError:
                pass
            except ValueError as exc:
                return {
                    "available": False,
                    "events": [],
                    "total": 0,
                    "offset": 0,
                    "limit": 0,
                    "error": str(exc),
                }
        orch = self._orchestrator
        if orch is None:
            return {"available": False, "events": [], "total": 0, "offset": 0, "limit": 0}
        # ponytail: use dashboard app's event log if available, else empty
        dash_app = getattr(orch, "_dashboard_app", None)
        if dash_app is not None and hasattr(dash_app, "_event_log"):
            events = list(dash_app._event_log)
        else:
            events = []
        task_id = payload.get("task_id")
        if task_id:
            events = [e for e in events if e.get("task_id") == task_id]
        offset = payload.get("offset", 0)
        limit = min(payload.get("limit", 100), 500)
        paginated = events[offset : offset + limit]
        return {
            "available": True,
            "events": paginated,
            "total": len(events),
            "offset": offset,
            "limit": limit,
        }

    # ── Dashboard snapshot publisher ───────────────────────────────

    async def _snapshot_loop(self) -> None:
        """Publish DashboardSnapshot to uc.dashboard.snapshot every 5 seconds.

        This replaces the SSE full-snapshot mechanism for gRPC-Web clients.
        """
        snapshot_count = 0
        while self._running:
            try:
                if self._nc is not None and self._orchestrator is not None:
                    snapshot = await self._build_snapshot()
                    payload = json.dumps(snapshot).encode()
                    await self._nc.publish(self.NATS_SUBJECT_DASHBOARD_SNAPSHOT, payload)
                    # Persist JetStream seq every 12 snapshots (~60s)
                    snapshot_count += 1
                    if snapshot_count % 12 == 0 and self._js_last_seq > 0:
                        self._save_js_seq(self._js_last_seq)
            except Exception:
                logger.debug("Dashboard snapshot publish failed", exc_info=True)
            await asyncio.sleep(5.0)

    async def _build_snapshot(self) -> dict:
        """Build a full DashboardSnapshot dict from Orchestrator state."""
        orch = self._orchestrator
        if orch is None:
            return {"timestamp": datetime.now(timezone.utc).isoformat()}

        # Health
        health = {"available": False, "status": "unavailable"}
        if orch.engine is not None:
            try:
                h = orch.engine.health()
                health = {
                    "available": True,
                    "status": h.status,
                    "version": h.version,
                    "uptime_seconds": h.uptime_seconds,
                    # Per-component detail (short_term_memory, qdrant, ...)
                    # — the dashboard /health page reads this list; omitting
                    # it made every component show blank while the engine
                    # was actually reporting 10 healthy components.
                    "components": [
                        {
                            "name": c.name,
                            "status": c.status,
                            "details": c.details,
                        }
                        for c in (h.components or [])
                    ],
                }
            except Exception:
                logger.warning("Health check failed", exc_info=True)

        # Workers
        workers = await self._dash_listworkers({})

        # Tasks are available as soon as the Orchestrator exists, even when
        # the cluster is empty.  ``available=false`` means the data source is
        # disconnected, not that there are zero tasks; conflating those states
        # made a healthy empty dashboard look offline.
        tasks = {"available": True, "tasks": [], "total": 0, "status_counts": {}}
        task_values = list(orch.tasks.values())
        if orch.engine is not None:
            try:
                # The gateway restores durable TaskService state from
                # PostgreSQL on restart; the Python Orchestrator's in-process
                # map starts empty. Prefer the engine inventory so the REST
                # snapshot agrees with the gRPC-Web dashboard.
                task_values = list(orch.engine.list_tasks())
            except Exception:
                logger.warning(
                    "Gateway task snapshot failed; using local Orchestrator state",
                    exc_info=True,
                )

        if task_values:
            status_counts: dict[str, int] = {}
            task_list = []
            for t in task_values:
                sv = t.status.value if hasattr(t.status, "value") else str(t.status)
                status_counts[sv] = status_counts.get(sv, 0) + 1
                created_at = t.created_at
                updated_at = t.updated_at
                created_ts = (
                    int(created_at.timestamp())
                    if hasattr(created_at, "timestamp")
                    else int(created_at)
                )
                updated_ts = (
                    int(updated_at.timestamp())
                    if hasattr(updated_at, "timestamp")
                    else int(updated_at)
                )
                subtask_count = getattr(t, "subtask_count", None)
                if subtask_count is None:
                    subtask_count = len(getattr(t, "subtasks", []))
                task_list.append(
                    {
                        "id": t.id,
                        "description": t.description,
                        "status": sv,
                        "project_id": t.project_id,
                        "subtask_count": subtask_count,
                        "created_at": created_ts,
                        "updated_at": updated_ts,
                        "subtasks": [],
                    }
                )
            tasks = {
                "available": True,
                "tasks": task_list,
                "total": len(task_list),
                "status_counts": status_counts,
            }

        # Scheduler
        scheduler = await self._dash_getschedulerstatus({})

        # Recent events
        dash_app = getattr(orch, "_dashboard_app", None)
        recent = []
        if dash_app is not None and hasattr(dash_app, "_event_log"):
            recent = list(dash_app._event_log)[:20]

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "health": health,
            "workers": workers,
            "tasks": tasks,
            "scheduler": scheduler,
            "recent_events": recent,
        }


# ── Main entry point ────────────────────────────────────────────


async def main() -> None:
    """Entry point for ``python -m ultimate_agents.nats_worker``.

    Supports ``--mode worker`` to start in distributed Worker mode
    (subscribes to ``uc.subtask.execute`` via NATS queue group).
    Default mode is the full Orchestrator consumer.
    """
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="UltimateAgents NATS Worker")
    parser.add_argument(
        "--mode",
        choices=["default", "worker"],
        default="default",
        help="Run mode: 'default' (Orchestrator consumer) or 'worker' (subtask executor)",
    )
    args = parser.parse_args()

    nats_url = os.environ.get("UC_NATS_URL", "nats://localhost:4222")
    project_path = os.environ.get("UC_PROJECT_PATH", os.getcwd())
    grpc_endpoint = os.environ.get("UC_GRPC_ENDPOINT") or None

    worker = NatsWorker(
        nats_url=nats_url,
        project_path=project_path,
        mode=args.mode,
        grpc_endpoint=grpc_endpoint,
    )

    # Graceful shutdown on SIGINT/SIGTERM
    loop = asyncio.get_event_loop()
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("Received shutdown signal")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            # Windows does not support add_signal_handler
            pass

    try:
        await worker.start()
        # Wait until shutdown signal
        await stop_event.wait()
    except Exception:
        logger.error("NatsWorker failed to start", exc_info=True)
        raise
    finally:
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(main())
