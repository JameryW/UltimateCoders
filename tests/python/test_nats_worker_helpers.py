"""Tests for NatsWorker pure helpers (no NATS connection required).

Covers regression bugs fixed in the agent-deep-analysis loop:
- _load_js_seq: read_memory returns a MemoryEntry (not a str); int() on the
  object raised TypeError → returned 0 → JetStream seq never persisted →
  every restart skipped event replay.
- _reset_subtask_to_pending: a dispatch-rejected subtask was left ASSIGNED
  (assign_subtask set it ASSIGNED, select_next_subtask only returns PENDING)
  → stuck forever. Must reset to PENDING.
- modified_files round-trip: remote result events must include
  modified_files so remote file changes reach aggregation/merge arbitration.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ultimate_agents.agent.orchestrator import Orchestrator
from ultimate_agents.agent.radio import RADIO_INBOX_DIR_ENV, RadioFileInbox
from ultimate_agents.agent.types import (
    ChangeType,
    FileChange,
    StepUsage,
    Subtask,
    SubtaskResult,
    SubtaskStatus,
    SubtaskUsage,
    Task,
    TaskStatus,
    WorkflowStep,
)
from ultimate_agents.nats_worker import (
    NatsPublisher,
    _make_task_event_payload,
    _make_task_update_payload,
)
from ultimate_agents.nats_worker import NatsWorker as _NatsWorker


def _make_worker() -> _NatsWorker:
    """Build a NatsWorker without running start() (no NATS/IO)."""
    return _NatsWorker(project_path="/tmp/test", mode="default")


async def test_publish_radio_uses_the_graph_scoped_subject():
    class _Client:
        def __init__(self) -> None:
            self.published: list[tuple[str, dict]] = []

        async def publish(self, subject: str, data: bytes) -> None:
            self.published.append((subject, json.loads(data)))

    client = _Client()
    publisher = NatsPublisher(client)  # type: ignore[arg-type]

    accepted = await publisher.publish_radio(
        "uc.radio.graph-1.worklog",
        {"message_id": "m-1", "kind": "worklog", "text": "working"},
    )

    assert accepted is True
    assert client.published == [
        (
            "uc.radio.graph-1.worklog",
            {"message_id": "m-1", "kind": "worklog", "text": "working"},
        )
    ]


def test_publish_radio_rejects_non_radio_subjects():
    class _Client:
        def __init__(self) -> None:
            self.published: list[tuple[str, dict]] = []

        async def publish(self, subject: str, data: bytes) -> None:
            self.published.append((subject, json.loads(data)))

    client = _Client()
    publisher = NatsPublisher(client)  # type: ignore[arg-type]

    assert asyncio.run(publisher.publish_radio("uc.task.event", {"x": 1})) is False
    assert client.published == []


async def test_handle_radio_spools_message_for_the_local_harness(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(RADIO_INBOX_DIR_ENV, str(tmp_path))
    worker = _make_worker()
    msg = SimpleNamespace(
        data=json.dumps(
            {
                "message_id": "m-remote",
                "graph_id": "graph-1",
                "node_id": "node-1",
                "kind": "mention",
                "text": "cross-process ping",
            }
        ).encode()
    )

    await worker._handle_radio(msg)

    inbox = RadioFileInbox(tmp_path, "graph-1", "node-1")
    messages = inbox.read()
    assert [message.message_id for message in messages] == ["m-remote"]
    assert messages[0].text == "cross-process ping"


def test_task_update_message_id_changes_with_snapshot_state():
    """Distinct snapshots in one dedup window must not collapse."""
    task = Task(id="t-update", description="d", project_id="p", status=TaskStatus.IN_PROGRESS)
    failed = Task(id="t-update", description="d", project_id="p", status=TaskStatus.FAILED)

    in_progress_id = _make_task_update_payload(task)["message_id"]
    failed_id = _make_task_update_payload(failed)["message_id"]

    assert in_progress_id != failed_id
    assert in_progress_id == _make_task_update_payload(task)["message_id"]


def test_partial_task_update_is_marked_explicitly():
    """Worker-only subtask updates must not imply a complete parent snapshot."""
    task = Task(id="t-partial", description="d", status=TaskStatus.IN_PROGRESS)

    full = _make_task_update_payload(task)
    partial = _make_task_update_payload(task, partial=True)

    assert full["partial"] is False
    assert partial["partial"] is True
    assert "description" in full
    assert "project_id" in full
    assert "description" not in partial
    assert "project_id" not in partial
    assert full["message_id"] != partial["message_id"]


def test_complete_task_update_carries_rehydration_metadata():
    """A gateway restart can rebuild a task from the next full snapshot."""
    task = Task(
        id="t-rehydrate",
        description="restore the task",
        project_id="project-a",
        status=TaskStatus.IN_PROGRESS,
    )

    payload = _make_task_update_payload(task)

    assert payload["description"] == "restore the task"
    assert payload["project_id"] == "project-a"


def test_task_update_carries_modified_file_diff_for_gateway_contracts():
    """Rust BoundaryContract needs the diff, not only path/change_type."""
    task = Task(
        id="t-files",
        description="change a file",
        subtasks=[
            Subtask(
                id="t-files-s0",
                parent_id="t-files",
                status=SubtaskStatus.COMPLETED,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )
    task.subtasks[0].result = SubtaskResult(
        subtask_id="t-files-s0",
        modified_files=[
            FileChange(
                file_path="src/a.py",
                change_type=ChangeType.MODIFIED,
                diff="@@ -1 +1 @@\n-old\n+new\n",
            )
        ],
        summary="done",
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]

    assert entry["modified_files"] == [
        {
            "path": "src/a.py",
            "change_type": "modified",
            "diff": "@@ -1 +1 @@\n-old\n+new\n",
        }
    ]


def test_task_update_carries_observed_test_contract():
    """V10 #17: only a successful observed test run becomes a contract."""
    task = Task(
        id="t-tests",
        description="change a file",
        subtasks=[
            Subtask(
                id="t-tests-s0",
                parent_id="t-tests",
                status=SubtaskStatus.COMPLETED,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )
    task.subtasks[0].result = SubtaskResult(
        subtask_id="t-tests-s0",
        summary="done",
        test_execution={
            "status": "ok",
            "f2p_tests": ["tests/test_a.py::test_ok"],
            "p2p_tests": ["tests/test_a.py::test_regression"],
            "broken": ["tests/test_a.py::test_old"],
        },
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]

    assert entry["test_contract"] == {
        "f2p_tests": ["tests/test_a.py::test_ok"],
        "p2p_tests": ["tests/test_a.py::test_regression"],
        "broken_tests": ["tests/test_a.py::test_old"],
    }


def test_task_update_omits_test_contract_when_measurement_failed():
    task = Task(
        id="t-tests-failed",
        description="change a file",
        subtasks=[
            Subtask(
                id="t-tests-failed-s0",
                parent_id="t-tests-failed",
                status=SubtaskStatus.COMPLETED,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )
    task.subtasks[0].result = SubtaskResult(
        subtask_id="t-tests-failed-s0",
        summary="done",
        test_execution={"status": "error", "reason": "pytest missing"},
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]

    assert "test_contract" not in entry


def test_task_update_carries_evidence_backed_boundary_challenge():
    """A planner challenge is a request; the gateway still decides approval."""
    task = Task(
        id="t-challenge",
        description="change a file",
        subtasks=[
            Subtask(
                id="t-challenge-s0",
                parent_id="t-challenge",
                status=SubtaskStatus.COMPLETED,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )
    task.subtasks[0].agent_config = {
        "boundary_challenge": {
            "target_file": " src/b.py ",
            "ast_symbol": "impl B",
            "evidence_line": " tests/test_b.py::test_fix fails on base ",
            "reason": " required edit ",
        }
    }
    task.subtasks[0].result = SubtaskResult(
        subtask_id="t-challenge-s0",
        modified_files=[
            FileChange(
                file_path="src/b.py",
                change_type=ChangeType.MODIFIED,
                diff="",
            )
        ],
        summary="done",
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]

    assert entry["boundary_challenge"] == {
        "target_file": "src/b.py",
        "ast_symbol": "impl B",
        "evidence_line": "tests/test_b.py::test_fix fails on base",
        "reason": "required edit",
    }


def test_task_update_omits_boundary_challenge_without_evidence():
    task = Task(
        id="t-challenge-invalid",
        description="change a file",
        subtasks=[
            Subtask(
                id="t-challenge-invalid-s0",
                parent_id="t-challenge-invalid",
                status=SubtaskStatus.COMPLETED,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )
    task.subtasks[0].agent_config = {
        "boundary_challenge": {"target_file": "src/b.py", "evidence_line": "  "}
    }
    task.subtasks[0].result = SubtaskResult(
        subtask_id="t-challenge-invalid-s0",
        summary="done",
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]

    assert "boundary_challenge" not in entry


def test_complete_snapshot_preserves_original_request_for_gateway_dispatch():
    original = "Read README.md and return only its first Markdown heading."
    task = Task(
        id="t-request",
        description=original,
        subtasks=[
            Subtask(
                id="t-request-s0",
                parent_id="t-request",
                description="Read README.md",
                user_request=original,
            )
        ],
        status=TaskStatus.IN_PROGRESS,
    )

    full = _make_task_update_payload(task)
    partial = _make_task_update_payload(task, partial=True)

    assert original in full["subtasks"][0]["description"]
    assert partial["subtasks"][0]["description"] == "Read README.md"


def test_snapshot_carries_execution_configuration_but_partial_cannot_replace_it():
    config = {
        "agent": "local-harness",
        "max_turns": 12,
        "inference_task": {"workload_id": "ollama-chat"},
    }
    task = Task(
        id="t-config",
        description="verify",
        subtasks=[
            Subtask(
                id="t-config-node",
                parent_id="t-config",
                description="execute",
                agent_config=config,
                required_capabilities=["inference_infra"],
                file_constraints=["calculator.py"],
                expected_output="passing tests",
                steps=[
                    WorkflowStep(
                        agent="local-harness", prompt="verify", agent_config={"max_turns": 4}
                    )
                ],
            )
        ],
    )
    full = _make_task_update_payload(task)["subtasks"][0]
    assert json.loads(full["agent_config_json"]) == config
    assert full["required_capabilities"] == ["inference_infra"]
    assert full["file_constraints"] == ["calculator.py"]
    assert full["expected_output"] == "passing tests"
    assert json.loads(full["workflow_steps"][0]["agent_config_json"]) == {"max_turns": 4}
    partial = _make_task_update_payload(task, partial=True)["subtasks"][0]
    assert not (
        {
            "agent_config_json",
            "required_capabilities",
            "file_constraints",
            "expected_output",
            "workflow_steps",
        }
        & partial.keys()
    )


@pytest.mark.asyncio
async def test_task_snapshot_request_replies_with_complete_snapshots():
    """Gateway recovery receives complete snapshots owned by the Orchestrator."""
    nw = _make_worker()
    task = Task(
        id="t-recover",
        description="restore the task",
        project_id="project-a",
        status=TaskStatus.IN_PROGRESS,
    )
    nw._orchestrator = MagicMock(tasks={task.id: task})
    msg = MagicMock(reply="inbox")
    msg.respond = AsyncMock()

    await nw._handle_task_snapshot_request(msg)

    msg.respond.assert_awaited_once()
    payload = json.loads(msg.respond.call_args.args[0])
    assert payload["v"] == 1
    assert len(payload["tasks"]) == 1
    snapshot = payload["tasks"][0]
    assert snapshot["partial"] is False
    assert snapshot["description"] == "restore the task"
    assert snapshot["project_id"] == "project-a"


@pytest.mark.asyncio
async def test_task_snapshot_request_without_reply_is_ignored():
    """A plain subscription message must not attempt a response."""
    nw = _make_worker()
    msg = MagicMock(reply="")
    msg.respond = AsyncMock()

    await nw._handle_task_snapshot_request(msg)

    msg.respond.assert_not_awaited()


def test_task_update_message_id_changes_with_subtask_snapshot_state():
    """A subtask-only transition must reach Rust instead of being deduped."""
    st = Subtask(id="st-update", description="d", status=SubtaskStatus.PENDING)
    task = Task(
        id="t-update-subtask",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )

    pending_id = _make_task_update_payload(task)["message_id"]
    st.status = SubtaskStatus.IN_PROGRESS
    in_progress_id = _make_task_update_payload(task)["message_id"]

    assert pending_id != in_progress_id


@pytest.mark.asyncio
async def test_nats_publisher_reports_transport_failure_without_raising():
    """The publisher keeps graceful degradation but exposes failure to callers."""
    nc = MagicMock()
    nc.publish = AsyncMock(side_effect=ConnectionError("NATS down"))
    publisher = NatsPublisher(nc)

    result = await publisher.publish_update(Task(id="t-publish-status"))

    assert result is False
    nc.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_nats_publisher_reports_success():
    """A successful NATS publish is observable at the publisher seam."""
    nc = MagicMock()
    nc.publish = AsyncMock()
    publisher = NatsPublisher(nc)

    result = await publisher.publish_update(Task(id="t-publish-ok"))

    assert result is True


# ── _load_js_seq ────────────────────────────────────────────────


def test_load_js_seq_extracts_content_from_memory_entry():
    """read_memory returns a MemoryEntry; int(MemoryEntry) raised TypeError.

    Regression: returned 0 → JetStream last-acked seq never persisted →
    every restart treated as first start, skipping event replay.
    """
    nw = _make_worker()

    engine = MagicMock()
    entry = MagicMock()
    entry.content = "42"
    # Simulate the object-return path (real read_memory returns MemoryEntry).
    engine.read_memory.return_value = entry
    nw._engine = engine

    assert nw._load_js_seq() == 42


def test_load_js_seq_handles_string_return():
    """Some fallback paths return a plain str — still parse to int."""
    nw = _make_worker()
    engine = MagicMock()
    engine.read_memory.return_value = "7"
    nw._engine = engine
    assert nw._load_js_seq() == 7


def test_load_js_seq_returns_zero_when_no_engine():
    nw = _make_worker()
    nw._engine = None
    assert nw._load_js_seq() == 0


def test_load_js_seq_returns_zero_on_missing_key():
    nw = _make_worker()
    engine = MagicMock()
    engine.read_memory.return_value = None
    nw._engine = engine
    assert nw._load_js_seq() == 0


# ── _reset_subtask_to_pending ───────────────────────────────────


def test_reset_subtask_to_pending_resets_assigned_subtask():
    """A dispatch-rejected subtask was ASSIGNED; must reset to PENDING."""
    from ultimate_agents.agent.orchestrator import Orchestrator

    nw = _make_worker()
    nw._orchestrator = Orchestrator()

    st = Subtask(id="st-rejected", description="d", status=SubtaskStatus.ASSIGNED)
    st.assigned_worker = "remote"
    task = Task(
        id="t1",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )
    task.updated_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    nw._orchestrator.tasks[task.id] = task

    assert nw._reset_subtask_to_pending("st-rejected") is True
    assert st.status == SubtaskStatus.PENDING
    assert st.assigned_worker is None
    assert task.updated_at > datetime(2020, 1, 1, tzinfo=timezone.utc)


def test_reset_subtask_to_pending_skips_non_assigned():
    """Only ASSIGNED subtasks reset; a PENDING/COMPLETED one is untouched."""
    from ultimate_agents.agent.orchestrator import Orchestrator

    nw = _make_worker()
    nw._orchestrator = Orchestrator()

    st = Subtask(id="st-done", description="d", status=SubtaskStatus.COMPLETED)
    task = Task(
        id="t1",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )
    nw._orchestrator.tasks[task.id] = task

    assert nw._reset_subtask_to_pending("st-done") is False
    assert st.status == SubtaskStatus.COMPLETED


def test_reset_subtask_to_pending_unknown_id_returns_false():
    from ultimate_agents.agent.orchestrator import Orchestrator

    nw = _make_worker()
    nw._orchestrator = Orchestrator()
    assert nw._reset_subtask_to_pending("nope") is False


# ── _dispatch_remote includes steps ─────────────────────────────


def test_dispatch_remote_serializes_steps_in_nats_payload():
    """Regression: _dispatch_remote omitted `steps` from the NATS JSON.

    Python-dispatched remote subtasks lost their workflow chain (steps
    silently dropped). Rust server dispatch (NatsSubtaskExecute) already
    included steps. The fix adds `"steps": [s.to_dict() for s in subtask.steps]`.
    """
    nw = _make_worker()

    # Mock orchestrator so assign_subtask doesn't crash.
    nw._orchestrator = MagicMock()
    nw._orchestrator.assign_subtask = AsyncMock()
    nw._orchestrator.conflict_detector = MagicMock()

    # Mock NATS client to capture the published payload.
    captured: dict[str, bytes] = {}
    captured_headers: dict[str, str] = {}

    class FakeNc:
        async def publish(
            self,
            subject: str,
            payload: bytes,
            headers: dict | None = None,
        ) -> None:
            captured["subject"] = subject
            captured["payload"] = payload
            captured_headers.clear()
            captured_headers.update(headers or {})

    nw._nc = FakeNc()  # type: ignore[assignment]
    nw._publisher = MagicMock()  # truthy so the early return is skipped

    # Subtask with 2 steps — must round-trip through the NATS payload.
    steps = [
        WorkflowStep(
            agent="claude-code",
            prompt="Implement feature X",
            abort_on_failure=True,
        ),
        WorkflowStep(
            agent="codex",
            prompt="CR the implementation. {{prev_summary}}",
            abort_on_failure=False,
        ),
    ]
    subtask = Subtask(
        id="st-1",
        description="test subtask",
        parent_id="t-1",
        steps=steps,
    )

    import asyncio

    asyncio.run(nw._dispatch_remote(subtask))

    assert "payload" in captured, "NATS publish was not called"
    payload = json.loads(captured["payload"])
    assert "steps" in payload, "steps key missing from dispatch payload"
    assert len(payload["steps"]) == 2
    assert payload["steps"][0]["agent"] == "claude-code"
    assert payload["steps"][0]["prompt"] == "Implement feature X"
    assert payload["steps"][0]["abort_on_failure"] is True
    assert payload["steps"][1]["agent"] == "codex"
    assert payload["steps"][1]["abort_on_failure"] is False
    # T4 #640: the dispatch carries Nats-Msg-Id = idempotency_key so the
    # stream's duplicate_window collapses re-sends of this attempt. Without
    # the header a re-publish reaches a worker twice.
    assert captured_headers.get("Nats-Msg-Id") == payload["idempotency_key"], (
        "dispatch must carry the idempotency key as Nats-Msg-Id"
    )


# ── F52: worker liveness refresh in the heartbeat tick ────────────


async def test_heartbeat_loop_refreshes_worker_liveness():
    """CRITICAL regression: Worker._last_heartbeat_at was only refreshed
    inside Worker.send_heartbeat() — which had ZERO callers — so the stall
    detector re-dispatched every subtask running >90s while still executing
    (duplicate worktrees + duplicate result events). The heartbeat tick must
    refresh it on every pass.
    """
    import asyncio

    nw = _make_worker()
    nw._running = True
    worker = MagicMock()
    worker.refresh_inference_capabilities = AsyncMock(return_value=False)
    worker.send_heartbeat = AsyncMock(return_value={})
    nw._worker = worker
    nw._publisher = None  # skip the NATS block
    nw._orchestrator = None
    nw._grpc_reg_engine = None

    task = asyncio.create_task(nw._heartbeat_loop())
    await asyncio.sleep(0.05)  # tick body runs before the 30s sleep
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert worker.send_heartbeat.await_count >= 1


async def test_worker_send_heartbeat_refreshes_timestamp():
    """The liveness stamp must actually advance."""
    import asyncio

    from ultimate_agents.agent.worker import Worker

    w = Worker(worker_id="test-w")
    original = w._last_heartbeat_at
    await asyncio.sleep(0.01)
    info = await w.send_heartbeat()
    assert w._last_heartbeat_at > original
    assert info["worker_id"] == "test-w"


# ── F53: consecutive heartbeat failures force re-registration ─────


async def _run_one_heartbeat_tick(nw: _NatsWorker) -> None:
    import asyncio

    task = asyncio.create_task(nw._heartbeat_loop())
    await asyncio.sleep(0.05)  # one tick completes; loop then sleeps 30s
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _make_heartbeat_worker(hb_ok: bool) -> _NatsWorker:
    nw = _make_worker()
    nw._running = True
    worker = MagicMock()
    worker.refresh_inference_capabilities = AsyncMock(return_value=False)
    worker.send_heartbeat = AsyncMock(return_value={})
    worker.worker_id = "w-1"
    worker.get_info.return_value = MagicMock(current_load=0)
    nw._worker = worker
    nw._publisher = MagicMock()
    nw._publisher.publish_heartbeat = AsyncMock()
    nw._orchestrator = None
    nw._grpc_endpoint = ""  # no re-registration endpoint in this test
    engine = MagicMock()
    engine.worker_heartbeat_async = AsyncMock(return_value=hb_ok)
    nw._grpc_reg_engine = engine
    return nw


async def test_heartbeat_failure_threshold_forces_reregistration(monkeypatch):
    """After 3 consecutive gateway heartbeat failures the registration engine
    is cleared, so the next tick takes the existing re-registration path —
    instead of silently staying 'registered' while the gateway dropped us.
    """
    monkeypatch.delenv("UC_GRPC_ENDPOINT", raising=False)
    nw = _make_heartbeat_worker(hb_ok=False)
    nw._consecutive_heartbeat_failures = 2  # next failure hits the threshold
    await _run_one_heartbeat_tick(nw)
    assert nw._consecutive_heartbeat_failures == 3
    assert nw._grpc_reg_engine is None


async def test_heartbeat_success_resets_failure_counter(monkeypatch):
    monkeypatch.delenv("UC_GRPC_ENDPOINT", raising=False)
    nw = _make_heartbeat_worker(hb_ok=True)
    nw._consecutive_heartbeat_failures = 2
    await _run_one_heartbeat_tick(nw)
    assert nw._consecutive_heartbeat_failures == 0
    assert nw._grpc_reg_engine is not None


# ── F54: NATS callback must not await execution ───────────────────


async def test_handle_subtask_execute_js_dispatches_to_background():
    """HIGH regression: nats-py awaits the subscription callback inline on
    its single reader task, so awaiting execute_subtask in the callback
    serialized all subtasks (max_capacity dead) and queued messages past
    pending_msgs_limit were silently dropped. The handler must hand the
    execution to a background task and return immediately. (T5 #641: the
    JetStream handler is the only subtask dispatch path — the core-NATS
    queue-group fallback is gone.)
    """
    import asyncio

    nw = _make_worker()
    nw._running = True
    nw._dispatch_event = asyncio.Event()

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_execute(subtask, gateway_context_block=None):
        started.set()
        await release.wait()
        result = SubtaskResult()
        result.success = True
        result.summary = "done"
        result.modified_files = []
        return result

    worker = MagicMock()
    worker.worker_id = "w-1"
    worker.capabilities = []
    worker.execute_subtask = slow_execute
    nw._worker = worker
    nw._publisher = MagicMock()
    nw._publisher.publish_event = AsyncMock()
    nw._publisher.publish_update = AsyncMock()

    async def send_terminal(event, update):
        await nw._publisher.publish_event(
            event["type"],
            task_id=event["task_id"],
            subtask_id=event["subtask_id"],
            data=event["data"],
        )
        return True

    nw._publisher.publish_terminal = AsyncMock(side_effect=send_terminal)

    msg = MagicMock()
    msg.data = json.dumps(
        {
            "description": "do the thing",
            "timeout_seconds": 600,
            "dispatch_mode": "prefer_remote",
            "steps": [],
            "required_capabilities": [],
            "graph_id": "t-1",
            "node_id": "st-1",
            "attempt_id": 0,
            "idempotency_key": "t-1:st-1:0",
            "worker_epoch": "",
            "contract_version": "v1",
        }
    ).encode()
    msg.metadata.num_delivered = 1
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    msg.term = AsyncMock()

    # Handler must return while execution is still blocked on `release`.
    # (wait_for succeeding at all proves the handler didn't await the
    # execution; the poll gives the spawned task its first loop tick.)
    await asyncio.wait_for(nw._handle_subtask_execute_js(msg), timeout=2)
    for _ in range(50):
        if started.is_set():
            break
        await asyncio.sleep(0.02)
    assert started.is_set(), "execution never started"
    assert not release.is_set(), "callback waited for execution to finish"

    # Let the background task finish and publish the result.
    release.set()
    for _ in range(50):
        if nw._publisher.publish_event.await_count >= 1:
            break
        await asyncio.sleep(0.02)
    assert nw._publisher.publish_event.await_count >= 1
    published_type = nw._publisher.publish_event.await_args.args[0]
    assert published_type == "subtask_completed"


# ── F56: remote subtask timeout reclaim ───────────────────


async def test_reclaim_timed_out_remote_subtasks():
    """Remote-assigned subtasks with no result past timeout+grace reset to
    PENDING; fresh dispatches are untouched. 'remote' is never a real worker
    entry, so the stale-worker sweep could never see these before.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone

    from ultimate_agents.agent.orchestrator import Orchestrator
    from ultimate_agents.agent.types import (
        Subtask,
        SubtaskStatus,
        Task,
        TaskStatus,
    )

    nw = _make_worker()
    orch = Orchestrator()
    st = Subtask(id="st-r1", description="remote one", parent_id="t-1", timeout_seconds=600)
    st.status = SubtaskStatus.ASSIGNED
    st.assigned_worker = "remote"
    task = Task(id="t-1", description="t", subtasks=[st], status=TaskStatus.IN_PROGRESS)
    task.updated_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    orch.tasks["t-1"] = task
    nw._orchestrator = orch
    nw._publisher = MagicMock()
    nw._publisher.publish_event = AsyncMock()
    nw._dispatch_event = asyncio.Event()

    # Expired: 700s > 600 timeout + 60s grace → reclaimed
    nw._remote_dispatched_at["st-r1"] = datetime.now(timezone.utc) - timedelta(seconds=700)
    await nw._reclaim_timed_out_remote_subtasks()
    assert st.status == SubtaskStatus.PENDING
    assert st.assigned_worker is None
    assert st.retry_count == 1
    assert task.updated_at > datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert "st-r1" not in nw._remote_dispatched_at
    assert nw._publisher.publish_event.await_count == 1

    # Fresh dispatch (100s < deadline) → untouched
    st2 = Subtask(id="st-r2", description="remote two", parent_id="t-1", timeout_seconds=600)
    st2.status = SubtaskStatus.ASSIGNED
    st2.assigned_worker = "remote"
    task.subtasks.append(st2)
    nw._remote_dispatched_at["st-r2"] = datetime.now(timezone.utc) - timedelta(seconds=100)
    await nw._reclaim_timed_out_remote_subtasks()
    assert st2.status == SubtaskStatus.ASSIGNED
    assert st2.assigned_worker == "remote"


@pytest.mark.asyncio
async def test_max_retry_failure_updates_task_timestamp():
    """A pending subtask at the retry limit must advance its parent snapshot."""
    from ultimate_agents.agent.orchestrator import Orchestrator

    nw = _make_worker()
    orch = Orchestrator()
    st = Subtask(
        id="st-max-retries",
        description="retry limit",
        parent_id="t-max-retries",
        status=SubtaskStatus.PENDING,
    )
    st.retry_count = orch.config.max_retries
    task = Task(
        id="t-max-retries",
        description="t",
        subtasks=[st],
        status=TaskStatus.IN_PROGRESS,
    )
    old_timestamp = datetime(2020, 1, 1, tzinfo=timezone.utc)
    task.updated_at = old_timestamp
    orch.tasks[task.id] = task
    nw._orchestrator = orch
    nw._worker = MagicMock()

    await nw._execute_subtasks(task)

    assert st.status == SubtaskStatus.FAILED
    assert task.status == TaskStatus.FAILED
    assert task.updated_at > old_timestamp


@pytest.mark.asyncio
async def test_local_worker_stall_updates_parent_task_timestamp():
    """Stall recovery must update the parent task along with subtask state."""
    from datetime import timedelta

    from ultimate_agents.agent.orchestrator import Orchestrator

    nw = _make_worker()
    orch = Orchestrator()
    st = Subtask(
        id="st-local-stall",
        description="local stall",
        parent_id="t-local-stall",
        status=SubtaskStatus.IN_PROGRESS,
    )
    st.assigned_worker = "local"
    task = Task(
        id="t-local-stall",
        description="t",
        subtasks=[st],
        status=TaskStatus.IN_PROGRESS,
    )
    old_timestamp = datetime(2020, 1, 1, tzinfo=timezone.utc)
    task.updated_at = old_timestamp
    orch.tasks[task.id] = task
    nw._orchestrator = orch
    nw._worker = MagicMock(
        worker_id="local",
        current_task=st,
        _last_heartbeat_at=datetime.now(timezone.utc) - timedelta(seconds=120),
    )
    nw._dispatch_event = asyncio.Event()
    nw._running = True

    async def stop_after_tick(_seconds: float) -> None:
        nw._running = False

    with patch("ultimate_agents.nats_worker.asyncio.sleep", stop_after_tick):
        await nw._stale_worker_cleanup_loop()

    assert st.status == SubtaskStatus.PENDING
    assert st.assigned_worker is None
    assert st.retry_count == 1
    assert task.updated_at > old_timestamp
    assert nw._worker.current_task is None


async def test_dispatch_remote_publish_failure_resets_to_pending():
    """A failed NATS publish must not leave the subtask ASSIGNED to 'remote'
    forever — reset to PENDING so it gets re-selected.
    """
    from ultimate_agents.agent.orchestrator import Orchestrator
    from ultimate_agents.agent.types import (
        Subtask,
        SubtaskStatus,
        Task,
        TaskStatus,
    )

    nw = _make_worker()
    orch = Orchestrator()
    st = Subtask(id="st-d1", description="d", parent_id="t-2")
    task = Task(id="t-2", description="t", subtasks=[st], status=TaskStatus.IN_PROGRESS)
    orch.tasks["t-2"] = task
    nw._orchestrator = orch
    nw._publisher = MagicMock()
    nw._nc = MagicMock()
    nw._nc.publish = AsyncMock(side_effect=Exception("nats down"))

    await nw._dispatch_remote(st)

    assert st.status == SubtaskStatus.PENDING
    assert st.assigned_worker is None
    assert "st-d1" not in nw._remote_dispatched_at


# ── _build_snapshot task timestamps ─────────────────────────────


@pytest.mark.asyncio
async def test_dashboard_worker_snapshot_includes_known_remote_workers():
    """The dashboard snapshot must include remote NATS dispatch workers.

    Remote workers intentionally stay out of ``Orchestrator.workers`` so the
    local scheduler does not treat them as direct execution targets. Their
    heartbeat state lives in ``_known_remote_workers`` and must be merged only
    when generating the monitoring snapshot.
    """
    from datetime import datetime, timezone

    from ultimate_agents.agent.orchestrator import Orchestrator
    from ultimate_agents.agent.types import WorkerInfo

    nw = _make_worker()
    orch = Orchestrator()
    await orch.register_worker(WorkerInfo(id="local", capabilities=["code"], max_capacity=3))
    nw._orchestrator = orch
    nw._known_remote_workers["remote"] = {
        "id": "remote",
        "capabilities": ["code"],
        "load": 1,
        "max_capacity": 3,
        "last_seen": datetime.now(timezone.utc),
    }

    snapshot = await nw._dash_listworkers({})

    assert {worker["id"] for worker in snapshot["workers"]} == {"local", "remote"}
    remote = next(worker for worker in snapshot["workers"] if worker["id"] == "remote")
    assert remote["current_load"] == 1
    assert remote["is_available"] is True
    assert snapshot["total"] == 2
    assert snapshot["available_count"] == 2


async def test_build_snapshot_emits_real_task_timestamps():
    """_build_snapshot hardcoded created_at/updated_at to 0 → dashboard showed
    epoch. Regression: must emit int(t.<field>.timestamp()) (tz-aware UTC)."""
    from datetime import datetime, timezone

    nw = _make_worker()
    nw._dash_listworkers = AsyncMock(return_value={"workers": []})
    nw._dash_getschedulerstatus = AsyncMock(return_value={"available": False})

    created = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)
    updated = datetime(2026, 7, 20, 12, 5, 0, tzinfo=timezone.utc)
    task = Task(
        id="t1",
        description="d",
        status=TaskStatus.CREATED,
        created_at=created,
        updated_at=updated,
    )

    orch = MagicMock()
    orch.engine = None
    orch.tasks = {"t1": task}
    orch._dashboard_app = None
    nw._orchestrator = orch

    snap = await nw._build_snapshot()

    entry = snap["tasks"]["tasks"][0]
    assert entry["created_at"] == int(created.timestamp())
    assert entry["updated_at"] == int(updated.timestamp())
    assert entry["created_at"] != 0


async def test_build_snapshot_empty_task_store_is_still_available():
    """An empty healthy task store must not be reported as disconnected."""
    nw = _make_worker()
    nw._dash_listworkers = AsyncMock(return_value={"available": True, "workers": []})
    nw._dash_getschedulerstatus = AsyncMock(return_value={"available": False})

    orch = MagicMock()
    orch.engine = None
    orch.tasks = {}
    orch._dashboard_app = None
    nw._orchestrator = orch

    snap = await nw._build_snapshot()

    assert snap["tasks"] == {
        "available": True,
        "tasks": [],
        "total": 0,
        "status_counts": {},
    }


async def test_build_snapshot_prefers_gateway_task_store():
    """Standalone REST snapshots must mirror the gateway's durable tasks.

    The Python Orchestrator starts with an empty in-process task map after a
    restart, while TaskService restores persisted tasks in the gateway. Using
    only ``orch.tasks`` made the REST dashboard report zero tasks even though
    the gRPC-Web dashboard correctly showed the restored inventory.
    """
    from types import SimpleNamespace

    nw = _make_worker()
    nw._dash_listworkers = AsyncMock(return_value={"available": True, "workers": []})
    nw._dash_getschedulerstatus = AsyncMock(return_value={"available": False})

    engine = MagicMock()
    engine.health.side_effect = RuntimeError("health is irrelevant to this test")
    engine.list_tasks.return_value = [
        SimpleNamespace(
            id="gateway-task",
            description="restored from PostgreSQL",
            status="Failed",
            project_id="project-a",
            subtask_count=2,
            created_at=1_700_000_000,
            updated_at=1_700_000_100,
        )
    ]
    orch = MagicMock()
    orch.engine = engine
    orch.tasks = {}
    orch._dashboard_app = None
    nw._orchestrator = orch

    snap = await nw._build_snapshot()

    engine.list_tasks.assert_called_once_with()
    assert snap["tasks"]["total"] == 1
    assert snap["tasks"]["status_counts"] == {"Failed": 1}
    assert snap["tasks"]["tasks"][0] == {
        "id": "gateway-task",
        "description": "restored from PostgreSQL",
        "status": "Failed",
        "project_id": "project-a",
        "subtask_count": 2,
        "created_at": 1_700_000_000,
        "updated_at": 1_700_000_100,
        "subtasks": [],
    }


# ── stop() shutdown reporting ──────────────────────────────────


async def test_stop_reports_in_progress_subtask_no_attrerror():
    """stop() referenced SubtaskStatus.RUNNING (nonexistent member) →
    AttributeError aborted the shutdown reporting loop, leaving in-flight
    subtasks IN_PROGRESS forever. Regression: IN_PROGRESS subtasks owned by
    this worker must be reported as failed on shutdown, no AttributeError."""
    from ultimate_agents.agent.orchestrator import Orchestrator
    from ultimate_agents.agent.types import TaskStatus

    nw = _make_worker()
    nw._orchestrator = Orchestrator()

    worker = MagicMock()
    worker.worker_id = "w-1"
    nw._worker = worker

    publisher = MagicMock()
    publisher.publish_event = AsyncMock()
    nw._publisher = publisher

    # Suppress the real handle_subtask_result side effects beyond status flip.
    nw._orchestrator.handle_subtask_result = AsyncMock(
        side_effect=lambda r: _flip_subtask_failed(nw._orchestrator, r.subtask_id)
    )

    st = Subtask(id="st-run", description="d", status=SubtaskStatus.IN_PROGRESS)
    st.assigned_worker = "w-1"
    task = Task(
        id="t1",
        description="d",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )
    nw._orchestrator.tasks[task.id] = task

    # Must not raise AttributeError (SubtaskStatus.RUNNING did).
    await nw.stop()

    publisher.publish_event.assert_awaited()
    # The subtask was reported (handle_subtask_result called for it).
    assert any(
        call.args and call.args[0].subtask_id == "st-run"
        for call in nw._orchestrator.handle_subtask_result.await_args_list
    )


def _flip_subtask_failed(orch, subtask_id):
    """Test helper: flip the subtask to FAILED (mirrors real handler outcome)."""
    for t in orch.tasks.values():
        for st in t.subtasks:
            if st.id == subtask_id:
                st.status = SubtaskStatus.FAILED
                return


# ── _handle_remote_subtask_result nesting ───────────────────────


async def test_handle_remote_subtask_result_reads_nested_payload():
    """Regression: _handle_remote_subtask_result read summary/modified_files/
    error from the top-level payload, but _make_task_event_payload nests them
    under payload["data"]. Remote file changes + errors were silently lost."""
    nw = _make_worker()
    nw._orchestrator = MagicMock()
    captured = []

    async def _capture(result):
        captured.append(result)

    nw._orchestrator.handle_subtask_result = _capture
    nw._orchestrator.get_task_status = MagicMock(return_value=None)

    payload = {
        "v": 1,
        "type": "subtask_completed",
        "task_id": "t1",
        "subtask_id": "st-1",
        "data": {
            "summary": "did the thing",
            "modified_files": [
                {"path": "src/a.py", "change_type": "modified", "diff_stats": "+1 -1"},
            ],
        },
    }
    await nw._handle_remote_subtask_result("subtask_completed", "t1", "st-1", payload)

    assert len(captured) == 1
    r = captured[0]
    assert r.success is True
    assert r.summary == "did the thing", "summary must come from nested data"
    assert len(r.modified_files) == 1, "modified_files must survive nesting"
    assert r.modified_files[0].file_path == "src/a.py"


async def test_handle_remote_subtask_result_publishes_parent_terminal_snapshot():
    """Remote result handling publishes the Orchestrator's full task state."""
    from ultimate_agents.agent.orchestrator import Orchestrator

    publisher = MagicMock()
    publisher.publish_update = AsyncMock()
    orch = Orchestrator(nats_publisher=publisher)
    task = Task(
        id="t-remote-terminal",
        description="d",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[
            Subtask(
                id="st-1",
                parent_id="t-remote-terminal",
                description="remote",
                status=SubtaskStatus.PENDING,
            )
        ],
    )
    orch.tasks[task.id] = task

    nw = _make_worker()
    nw._orchestrator = orch
    nw._publisher = publisher
    payload = {
        "type": "subtask_completed",
        "task_id": task.id,
        "subtask_id": "st-1",
        "data": {"summary": "done"},
    }

    await nw._handle_remote_subtask_result("subtask_completed", task.id, "st-1", payload)

    publisher.publish_update.assert_awaited_once_with(task)
    assert task.status == TaskStatus.COMPLETED


async def test_handle_remote_subtask_result_reads_nested_error():
    """subtask_failed: error text must come from nested data, not fallback."""
    nw = _make_worker()
    nw._orchestrator = MagicMock()
    captured = []

    async def _capture(result):
        captured.append(result)

    nw._orchestrator.handle_subtask_result = _capture
    nw._orchestrator.get_task_status = MagicMock(return_value=None)

    payload = {
        "v": 1,
        "type": "subtask_failed",
        "task_id": "t1",
        "subtask_id": "st-1",
        "data": {"error": "boom: out of disk"},
    }
    await nw._handle_remote_subtask_result("subtask_failed", "t1", "st-1", payload)

    assert len(captured) == 1
    r = captured[0]
    assert r.success is False
    assert r.summary == "boom: out of disk", "error must come from nested data"


async def test_handle_remote_subtask_result_falls_back_when_data_missing():
    """No nested data key → fallback summary, no crash."""
    nw = _make_worker()
    nw._orchestrator = MagicMock()
    captured = []

    async def _capture(result):
        captured.append(result)

    nw._orchestrator.handle_subtask_result = _capture
    nw._orchestrator.get_task_status = MagicMock(return_value=None)

    payload = {"v": 1, "type": "subtask_failed", "task_id": "t1", "subtask_id": "st-1"}
    await nw._handle_remote_subtask_result("subtask_failed", "t1", "st-1", payload)

    assert captured[0].summary == "Remote subtask failed"


# ── _replay_missed_events skip-on-failure ───────────────────────


def _make_replay_msg(seq: int):
    """Build a fake JetStream msg with metadata.sequence.stream = seq."""
    msg = MagicMock()
    msg.metadata.sequence.stream = seq
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


async def test_replay_skips_malformed_event_and_advances_seq():
    """A malformed event that raises in _handle_task_event must not stall
    replay: ack it, advance _js_last_seq past it, log warning.

    Regression: old code swallowed the failure without acking/advancing, so
    the same broken event re-fetched and re-failed on every restart.
    """
    nw = _make_worker()
    nw._load_js_seq = MagicMock(return_value=5)
    saved: list[int] = []
    nw._save_js_seq = lambda s: saved.append(s)

    good_msg = _make_replay_msg(6)
    bad_msg = _make_replay_msg(7)
    acks = []

    async def _handle(msg):
        # First call (seq 6) succeeds; second (seq 7) simulates a malformed
        # event whose handler raises.
        if msg is bad_msg:
            raise ValueError("malformed event payload")

    nw._handle_task_event = _handle
    # Record ack order to assert the broken event was still acked.
    _orig_ack_good = good_msg.ack
    _orig_ack_bad = bad_msg.ack

    async def _ack_good():
        acks.append(6)
        await _orig_ack_good()

    async def _ack_bad():
        acks.append(7)
        await _orig_ack_bad()

    good_msg.ack = _ack_good
    bad_msg.ack = _ack_bad

    js = MagicMock()
    info = MagicMock()
    info.state.last_seq = 7
    js.stream_info = AsyncMock(return_value=info)
    sub = MagicMock()
    sub.fetch = AsyncMock(return_value=[good_msg, bad_msg])
    sub.unsubscribe = AsyncMock()
    js.pull_subscribe = AsyncMock(return_value=sub)
    nw._nc = MagicMock()
    nw._nc.jetstream = MagicMock(return_value=js)

    await nw._replay_missed_events()

    # Both messages acked, including the one whose handler raised.
    assert acks == [6, 7]
    # Seq advanced past the broken event (not stuck at 6).
    assert nw._js_last_seq == 7
    # Persisted seq reflects progress past the broken event.
    assert saved[-1] == 7


# ── _spawn_bg done-callback logs exceptions ─────────────────────


def test_spawn_bg_logs_failed_task_exception(caplog: pytest.LogCaptureFixture) -> None:
    """A bg task whose coro raises must surface a warning (with traceback), not
    die silently as asyncio's default 'Task exception was never retrieved'.

    Regression: old done-callback only discarded the strong ref.
    """

    async def _run() -> None:
        nw = _make_worker()

        async def _boom() -> None:
            raise ValueError("dispatch exploded")

        caplog.set_level(logging.WARNING, logger="ultimate_agents.nats_worker")
        task = nw._spawn_bg(_boom())
        try:
            await task
        except ValueError:
            pass
        # Let the done-callback run.
        await asyncio.sleep(0)
        return task, nw

    task, nw = asyncio.run(_run())

    # Strong ref released.
    assert task not in nw._bg_tasks
    # Warning logged with the exception.
    assert any("Background task failed" in r.message and r.exc_info for r in caplog.records)


def test_spawn_bg_cancelled_task_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A cancelled bg task is expected (shutdown) — must NOT log a warning."""

    async def _run() -> None:
        nw = _make_worker()

        async def _hang() -> None:
            await asyncio.sleep(60)

        caplog.set_level(logging.WARNING, logger="ultimate_agents.nats_worker")
        task = nw._spawn_bg(_hang())
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0)

    asyncio.run(_run())

    assert not any("Background task failed" in r.message for r in caplog.records)


def test_event_payload_message_id_distinct_for_rapid_same_type_events():
    """Regression: a 5s bucket made two same-type events for one subtask
    within 5s share a message_id → Rust-side dedup (5min TTL) dropped the
    second, losing real state transitions (e.g. two subtask_progress phase
    changes). message_id must now use ms precision so distinct events differ.
    """
    p1 = _make_task_event_payload("subtask_progress", "t1", "st-1", {"percent": 10})
    # Spin until the ms clock advances (usually 1 iteration), then build p2.
    import time

    t0 = int(time.time() * 1000)
    while int(time.time() * 1000) == t0:
        time.sleep(0.001)
    p2 = _make_task_event_payload("subtask_progress", "t1", "st-1", {"percent": 50})
    assert p1["message_id"] != p2["message_id"], (
        "same-type events must get distinct message_ids (ms precision), "
        "else Rust dedup drops the second"
    )


def test_event_payload_message_id_distinct_within_same_millisecond():
    """A sequence suffix prevents collisions when two events share one ms."""
    with patch("time.time", return_value=123.456789):
        p1 = _make_task_event_payload("subtask_progress", "t1", "st-1", {"percent": 10})
        p2 = _make_task_event_payload("subtask_progress", "t1", "st-1", {"percent": 50})

    assert p1["message_id"] != p2["message_id"]
    assert p1["message_id"].rsplit(":", 1)[1] == "123456"
    assert p2["message_id"].rsplit(":", 1)[1] == "123456"


def test_event_payload_message_id_no_5s_bucket_suffix():
    """The old format ended in a 5s-bucket integer (ts_ms // 5000). The new
    format uses ms precision so the suffix must be the raw ms timestamp,
    not a bucketed value."""
    import time

    before = int(time.time() * 1000)
    p = _make_task_event_payload("subtask_started", "t1", "st-1")
    after = int(time.time() * 1000)
    suffix = int(p["message_id"].rsplit(":", 1)[1])
    assert before <= suffix <= after, "message_id suffix should be raw ms, not a bucket"


def test_registration_metadata_shape(monkeypatch):
    """Cross-host observability (#607 follow-up): the gateway registration
    metadata must be stable JSON with hostname+pid always present and
    compose_project only when running under a compose project."""

    monkeypatch.delenv("UC_COMPOSE_PROJECT", raising=False)
    # T5 #641: instance method now — reads _subtask_js_available state.
    meta = json.loads(_make_worker()._registration_metadata())
    assert isinstance(meta["hostname"], str) and meta["hostname"]
    assert isinstance(meta["pid"], int)
    assert "compose_project" not in meta

    monkeypatch.setenv("UC_COMPOSE_PROJECT", "uc-prod")
    meta = json.loads(_make_worker()._registration_metadata())
    assert meta["compose_project"] == "uc-prod"


# ── T1 #637: contract_version handshake ─────────────────────────


def test_registration_metadata_carries_contract_version():
    """The registration metadata (stable keys, additive) must echo the
    execution contract the worker speaks so ListWorkers consumers can see
    per-worker versions during a lockstep upgrade."""
    from ultimate_agents.nats_worker import CONTRACT_VERSION

    assert CONTRACT_VERSION == "v1"  # mirrors uc_types::CONTRACT_VERSION
    meta = json.loads(_make_worker()._registration_metadata())
    assert meta["contract_version"] == CONTRACT_VERSION


def test_gateway_registration_sends_contract_version():
    """_register_with_gateway must hand the handshake version to the
    WorkerService RPC (explicit proto field, not metadata-only)."""
    from ultimate_agents import nats_worker as nw_mod

    nw = _make_worker()
    nw._mode = "worker"
    nw._subtask_js_available = True
    nw._grpc_endpoint = "http://gateway:50051"
    captured: dict = {}

    class FakeEngine:
        def __init__(self, mode: str = "", grpc_endpoint: str = "") -> None:
            pass

        async def register_worker_async(
            self,
            worker_id,
            capabilities,
            max_capacity,
            metadata,
            contract_version=None,
            projects=None,
        ) -> bool:
            captured["contract_version"] = contract_version
            captured["metadata"] = metadata
            captured["projects"] = projects
            return True

    with patch.object(nw_mod, "Engine", FakeEngine):
        asyncio.run(nw._register_with_gateway())

    assert captured["contract_version"] == nw_mod.CONTRACT_VERSION
    assert json.loads(captured["metadata"])["contract_version"] == nw_mod.CONTRACT_VERSION
    # T8 #650: default (no UC_WORKER_PROJECTS) registers as an open worker.
    assert captured["projects"] == []


async def test_heartbeat_w_info_and_grpc_hb_carry_contract_version():
    """Both heartbeat paths — the NATS ``uc.heartbeat`` w_info and the gRPC
    WorkerHeartbeat — must carry contract_version (gateway gates stale
    handling and dispatch on it)."""
    nw = _make_worker()
    nw._mode = "worker"
    nw._running = True
    worker = MagicMock()
    worker.refresh_inference_capabilities = AsyncMock(return_value=False)
    worker.send_heartbeat = AsyncMock(return_value={})
    worker.worker_id = "w-hb"
    worker.get_info = MagicMock(
        return_value=MagicMock(id="w-hb", capabilities=[], current_load=1, max_capacity=3)
    )
    nw._worker = worker
    nw._publisher = MagicMock()
    nw._publisher.publish_heartbeat = AsyncMock(return_value=True)
    nw._orchestrator = None
    nw._grpc_reg_engine = MagicMock()
    nw._grpc_reg_engine.worker_heartbeat_async = AsyncMock(return_value=True)

    task = asyncio.create_task(nw._heartbeat_loop())
    await asyncio.sleep(0.05)  # one tick runs before the 30s sleep
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    from ultimate_agents.nats_worker import CONTRACT_VERSION

    args, _kwargs = nw._publisher.publish_heartbeat.await_args
    w_info = args[1]
    assert w_info["contract_version"] == CONTRACT_VERSION

    hb_args, _ = nw._grpc_reg_engine.worker_heartbeat_async.await_args
    assert hb_args[2] == CONTRACT_VERSION


def test_parse_subtask_message_reads_graph_identity_and_drops_legacy():
    """T1: the worker parses envelope-bearing dispatches without regressions.
    T6 #642: the legacy task_id/subtask_id fallback is gone — an envelope-less
    legacy payload parses to None (empty graph identity) and is term-dropped
    by the stale-envelope check in the JS handler."""
    nw = _make_worker()
    with_envelope = json.dumps(
        {
            "task_id": "t-1",
            "subtask_id": "st-1",
            "description": "d",
            "graph_id": "t-1",
            "node_id": "st-1",
            "attempt_id": "0",
            "idempotency_key": "abc",
            "worker_epoch": "",
            "contract_version": "v1",
        }
    ).encode()
    parsed = nw._parse_subtask_message(with_envelope)
    assert parsed is not None
    task_id, subtask_id, data = parsed
    assert (task_id, subtask_id) == ("t-1", "st-1")
    assert data["idempotency_key"] == "abc"
    assert data["contract_version"] == "v1"

    legacy = json.dumps({"task_id": "t-1", "subtask_id": "st-1", "description": "d"}).encode()
    # T6 #642: legacy identity keys are no longer read — no graph envelope,
    # no identity, no execution.
    assert nw._parse_subtask_message(legacy) is None


# ── T4 #640: stale-envelope drop + attempt identity chain ──────


def test_is_stale_dispatch_requires_full_envelope():
    """D7: a dispatch missing ANY envelope field counts as stale."""
    full = {
        "task_id": "t-1",
        "subtask_id": "st-1",
        "graph_id": "t-1",
        "node_id": "st-1",
        "attempt_id": "0",
        "idempotency_key": "abc",
        "contract_version": "v1",
    }
    assert _NatsWorker._is_stale_dispatch(full) is False

    for missing in ("graph_id", "node_id", "attempt_id", "idempotency_key", "contract_version"):
        broken = dict(full)
        del broken[missing]
        assert _NatsWorker._is_stale_dispatch(broken) is True, f"missing {missing} must be stale"

    wrong_version = dict(full, contract_version="v999")
    assert _NatsWorker._is_stale_dispatch(wrong_version) is True


def test_build_subtask_reads_attempt_from_dispatch():
    """T4 attempt identity chain: the worker's Subtask must carry the
    dispatch envelope's attempt (retry_count), or the attempt-scoped
    checkpoint key collapses every attempt into attempt 0."""
    nw = _make_worker()
    nw._worker = MagicMock(worker_id="w-1")

    data = json.dumps(
        {
            "task_id": "t-att",
            "subtask_id": "st-att",
            "retry_count": 2,
            "graph_id": "t-att",
            "node_id": "st-att",
            "attempt_id": "2",
        }
    )
    subtask = nw._build_subtask_from_data("t-att", "st-att", json.loads(data))
    assert subtask is not None
    assert subtask.dispatch_retry_count == 2

    # Fallback to the envelope's attempt_id when retry_count is absent.
    data = json.dumps(
        {
            "task_id": "t-att",
            "subtask_id": "st-att",
            "attempt_id": "3",
        }
    )
    subtask = nw._build_subtask_from_data("t-att", "st-att", json.loads(data))
    assert subtask is not None
    assert subtask.dispatch_retry_count == 3

    # Garbage attempt fields degrade to 0, never crash.
    data = json.dumps({"task_id": "t-att", "subtask_id": "st-att", "retry_count": "x"})
    subtask = nw._build_subtask_from_data("t-att", "st-att", json.loads(data))
    assert subtask is not None
    assert subtask.dispatch_retry_count == 0


def test_task_update_payload_stamps_attempt_id():
    """The gateway fences on attempt_id — the payload must always stamp it."""
    st = Subtask(
        id="st-stamp",
        description="d",
        status=SubtaskStatus.COMPLETED,
        dispatch_retry_count=2,
    )
    task = Task(
        id="t-stamp",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )

    payload = _make_task_update_payload(task, partial=True)
    entry = payload["subtasks"][0]
    assert entry["attempt_id"] == 2


def test_parse_subtask_message_prefers_graph_identity():
    """T4 #640 (D3 lockstep) + T6 #642: the parser reads identity from the
    graph envelope only. Legacy task_id/subtask_id keys are no longer a
    fallback — a legacy-only payload yields None (then term-dropped)."""
    nw = _make_worker()

    graph_only = json.dumps(
        {
            "graph_id": "t-graph",
            "node_id": "st-graph",
            "description": "d",
            "attempt_id": "1",
            "idempotency_key": "abc",
            "contract_version": "v1",
        }
    ).encode()
    parsed = nw._parse_subtask_message(graph_only)
    assert parsed is not None
    task_id, subtask_id, _ = parsed
    assert (task_id, subtask_id) == ("t-graph", "st-graph")

    # Legacy payload (old archive replay): no fallback — identity is None.
    legacy = json.dumps(
        {
            "task_id": "t-legacy",
            "subtask_id": "st-legacy",
            "description": "d",
        }
    ).encode()
    assert nw._parse_subtask_message(legacy) is None


def test_dispatch_remote_omits_legacy_identity_keys():
    """T4 #640 (D3 lockstep): the publisher must NOT emit task_id/subtask_id —
    the graph envelope is the single identity source on the wire."""
    nw = _make_worker()
    nw._orchestrator = MagicMock()
    nw._orchestrator.assign_subtask = AsyncMock()
    nw._orchestrator.conflict_detector = MagicMock()

    captured: dict[str, bytes] = {}

    class FakeNc:
        async def publish(self, subject, payload, headers=None):
            captured["payload"] = payload

    nw._nc = FakeNc()  # type: ignore[assignment]
    nw._publisher = MagicMock()

    subtask = Subtask(id="st-nolegacy", description="d", parent_id="t-nolegacy")
    asyncio.run(nw._dispatch_remote(subtask))

    payload = json.loads(captured["payload"])
    assert "task_id" not in payload, "legacy task_id must not be published"
    assert "subtask_id" not in payload, "legacy subtask_id must not be published"
    assert payload["graph_id"] == "t-nolegacy"
    assert payload["node_id"] == "st-nolegacy"


# ── T1 #637: Python envelope derivation + re-publish path ──────


def test_execution_envelope_matches_rust_golden():
    """Cross-language golden: ``_execution_envelope`` must derive the SAME
    idempotency key as Rust ``ExecutionEnvelope::derive_idempotency_key``
    (crates/uc-types/src/envelope.rs pins sha256("g-1:n-1:0") hex[:32] as
    ``394e2a22ec4c60361079d90a62b8a9b7``). If either side changes the preimage
    format or truncation, this test and the Rust one fail together."""
    from ultimate_agents.nats_worker import _execution_envelope

    env = _execution_envelope("g-1", "n-1", 0)
    assert env["idempotency_key"] == "394e2a22ec4c60361079d90a62b8a9b7"
    assert len(env["idempotency_key"]) == 32
    # Deterministic: same triple → identical envelope bytes (re-publish safe).
    assert env == _execution_envelope("g-1", "n-1", 0)
    # Each identity component participates: different attempt → different key.
    assert _execution_envelope("g-1", "n-1", 1)["idempotency_key"] != env["idempotency_key"]
    # Identity mapping + transitional defaults (attempt as decimal string).
    assert env == {
        "graph_id": "g-1",
        "node_id": "n-1",
        "attempt_id": "0",
        "idempotency_key": "394e2a22ec4c60361079d90a62b8a9b7",
        "worker_epoch": "",
        "contract_version": "v1",
    }


def test_dispatch_remote_publishes_execution_envelope():
    """T1 #637 deviation fix: ``_dispatch_remote`` is a uc.subtask.execute
    publisher too — it must stamp the same six envelope fields (identity
    mapping: graph_id = wire task_id, node_id = subtask_id, attempt =
    dispatch_retry_count) instead of leaking envelope-less payloads."""
    nw = _make_worker()
    nw._orchestrator = MagicMock()
    nw._orchestrator.assign_subtask = AsyncMock()
    nw._orchestrator.conflict_detector = MagicMock()

    captured: dict[str, bytes] = {}
    captured_headers: dict[str, str] = {}

    class FakeNc:
        async def publish(
            self,
            subject: str,
            payload: bytes,
            headers: dict | None = None,
        ) -> None:
            captured["subject"] = subject
            captured["payload"] = payload
            captured_headers.clear()
            captured_headers.update(headers or {})

    nw._nc = FakeNc()  # type: ignore[assignment]
    nw._publisher = MagicMock()

    from ultimate_agents.nats_worker import _execution_envelope

    subtask = Subtask(
        id="st-9",
        parent_id="t-9",
        description="d",
        dispatch_retry_count=2,
    )
    asyncio.run(nw._dispatch_remote(subtask))

    assert "payload" in captured, "NATS publish was not called"
    payload = json.loads(captured["payload"])
    # T4 #640 (D3 lockstep): legacy identity keys are gone from the wire —
    # the envelope is the single identity source.
    assert payload.get("task_id") is None, "legacy task_id must not be emitted"
    assert payload.get("subtask_id") is None, "legacy subtask_id must not be emitted"
    assert payload["graph_id"] == "t-9"
    assert payload["node_id"] == "st-9"
    assert payload["attempt_id"] == "2"
    assert payload["worker_epoch"] == ""
    assert payload["contract_version"] == "v1"
    assert payload["idempotency_key"] == _execution_envelope("t-9", "st-9", 2)["idempotency_key"]
    # T4 #640: same key on the wire header — this is the publisher half of
    # the dedup contract (the broker half is test_nats_dedup_integration.py).
    assert captured_headers.get("Nats-Msg-Id") == payload["idempotency_key"], (
        "dispatch must carry the idempotency key as Nats-Msg-Id"
    )


# ── T15 #660: usage rides uc.task.update ────────────────────────


def test_task_update_payload_emits_usage_with_rust_field_names():
    """Cross-language golden: the Rust ``SubtaskUsage`` deserializes these exact
    keys (crates/uc-types/src/agent.rs pins them from the other side).

    ``serde`` ignores unknown keys, so renaming a field on one side only is a
    *silent* drop rather than an error — this test and
    ``subtask_result_omits_usage_key_when_absent_and_locks_field_names`` fail
    together if either side drifts.
    """
    st = Subtask(
        id="st-usage",
        description="d",
        status=SubtaskStatus.COMPLETED,
        result=SubtaskResult(
            subtask_id="st-usage",
            worker_id="w1",
            summary="ok",
            success=True,
            usage=SubtaskUsage(
                input_tokens=120,
                output_tokens=30,
                total_cost_usd=0.5,
                source="claude-code",
            ),
        ),
    )
    task = Task(
        id="t-usage",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]
    assert entry["usage"] == {
        "input_tokens": 120,
        "output_tokens": 30,
        "total_cost_usd": 0.5,
        "source": "claude-code",
    }


def test_task_update_payload_omits_usage_when_not_reported():
    """An absent key means "not reported": the gateway keeps
    ``execution_events.cost``/``tokens`` NULL instead of fabricating a zero,
    which is the whole reason this change is additive (no contract_version
    bump)."""
    st = Subtask(
        id="st-nousage",
        description="d",
        status=SubtaskStatus.COMPLETED,
        result=SubtaskResult(
            subtask_id="st-nousage",
            worker_id="w1",
            summary="ok",
            success=True,
        ),
    )
    task = Task(
        id="t-nousage",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )

    assert "usage" not in _make_task_update_payload(task, partial=True)["subtasks"][0]

    # A block that is present but empty is still emitted verbatim: Python does
    # not second-guess it, the gateway's own emptiness fold is what keeps the
    # columns NULL (and withdraws the provenance claim).
    st.result.usage = SubtaskUsage()
    assert _make_task_update_payload(task, partial=True)["subtasks"][0]["usage"] == {}


# ── T18 #668: per-step usage rides the same chokepoint ──────────


def _subtask_with_step_usages(step_usages: list[StepUsage]) -> Task:
    st = Subtask(
        id="st-steps",
        description="d",
        status=SubtaskStatus.COMPLETED,
        result=SubtaskResult(
            subtask_id="st-steps",
            worker_id="w1",
            summary="ok",
            success=True,
            step_usages=step_usages,
        ),
    )
    return Task(
        id="t-steps",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )


def test_task_update_payload_emits_steps_with_rust_field_names() -> None:
    """Cross-language golden: the Rust ``StepUsage`` deserializes these keys.

    ``serde`` ignores unknown keys, so a rename on one side only is a silent
    drop; this test and the Rust ``step_usage_wire_shape_is_locked`` fail
    together if either side drifts.
    """
    task = _subtask_with_step_usages(
        [
            StepUsage(
                step_index=0,
                parallel_group="",
                usage=SubtaskUsage(input_tokens=10, output_tokens=4, source="grok-build"),
                source="grok-build",
            ),
            # Ran, adapter reported nothing: `null`, and still named.
            StepUsage(step_index=1, parallel_group="", usage=None, source="codex"),
            StepUsage(
                step_index=2,
                parallel_group="review",
                usage=SubtaskUsage(input_tokens=7, source="codex"),
                source="codex",
            ),
        ]
    )

    entry = _make_task_update_payload(task, partial=True)["subtasks"][0]
    assert entry["steps"] == [
        {
            "step_index": 0,
            "parallel_group": "",
            "usage": {"input_tokens": 10, "output_tokens": 4, "source": "grok-build"},
            "source": "grok-build",
        },
        {
            "step_index": 1,
            "parallel_group": "",
            "usage": None,
            "source": "codex",
        },
        {
            "step_index": 2,
            "parallel_group": "review",
            "usage": {"input_tokens": 7, "source": "codex"},
            "source": "codex",
        },
    ]


def test_task_update_payload_omits_steps_when_no_records() -> None:
    """An absent key means "no step records" — the pre-T18 publisher shape.

    Same additive discipline as T15's ``usage``: a result that collected
    nothing emits no ``steps`` key, so the pre-T18 wire stays byte-identical
    for every subtask this field has nothing to say about. This is what keeps
    acceptance 6 (no ``contract_version`` bump) honest.
    """
    task = _subtask_with_step_usages([])
    assert "steps" not in _make_task_update_payload(task, partial=True)["subtasks"][0]

    # And a result that never set the field at all behaves identically.
    st = Subtask(
        id="st-plain",
        description="d",
        status=SubtaskStatus.COMPLETED,
        result=SubtaskResult(subtask_id="st-plain", summary="ok", success=True),
    )
    plain = Task(
        id="t-plain",
        description="d",
        project_id="p",
        status=TaskStatus.IN_PROGRESS,
        subtasks=[st],
    )
    assert "steps" not in _make_task_update_payload(plain, partial=True)["subtasks"][0]


def test_make_subtask_result_task_carries_step_usages_through() -> None:
    """The worker→publisher hop, same argument T15 made for ``usage``.

    ``_make_subtask_result_task`` rebuilds a fresh ``SubtaskResult``; every
    field it does not copy is a field the terminal event loses.
    """
    w = _make_worker()
    steps = [
        StepUsage(
            step_index=0,
            parallel_group="",
            usage=SubtaskUsage(input_tokens=5, source="grok-build"),
            source="grok-build",
        )
    ]
    task = w._make_subtask_result_task(
        "t-1",
        "st-1",
        "Completed",
        "done",
        usage=SubtaskUsage(input_tokens=5, source="grok-build"),
        step_usages=steps,
    )
    carried = task.subtasks[0].result
    assert carried is not None
    assert carried.step_usages == steps
    assert carried.usage == SubtaskUsage(input_tokens=5, source="grok-build")

    # Absent stays absent (never a fabricated one-entry list).
    bare = w._make_subtask_result_task("t-1", "st-1", "Completed", "done")
    assert bare.subtasks[0].result is not None
    assert bare.subtasks[0].result.step_usages == []


def test_task_update_payload_emits_review_only_when_a_verdict_exists() -> None:
    """T16 #661: the verdict rides the same single chokepoint as T15's usage.

    The key names are the TS `SubtaskDef.review` ones, and an absent verdict
    must produce NO key — the UI distinguishes "not reviewed" from "rejected"
    by presence, exactly like `usage_reported` does for cost/tokens.
    """
    from ultimate_agents.agent.types import SubtaskReview

    reviewed = Task(
        id="t-review",
        subtasks=[
            Subtask(
                id="s1",
                result=SubtaskResult(
                    subtask_id="s1",
                    review=SubtaskReview(approved=True, suggestions=["nice"]),
                ),
            )
        ],
    )
    entry = _make_task_update_payload(reviewed, partial=True)["subtasks"][0]
    assert entry["review"] == {"approved": True, "issues": [], "suggestions": ["nice"]}

    unreviewed = Task(
        id="t-plain",
        subtasks=[Subtask(id="s1", result=SubtaskResult(subtask_id="s1"))],
    )
    assert "review" not in _make_task_update_payload(unreviewed, partial=True)["subtasks"][0]


class TestEditIntentLifecycle:
    """Declare before the sandbox run, release on every exit path.

    The release used to be a straight-line call after ``execute_subtask``, so an
    exception leaked the intent and left the file pinned as in-edit forever.
    The JetStream dispatch path did not declare at all. Both now go through
    ``_execute_subtask_with_context``, which is what these pin.
    """

    def _make_harness(self, execute) -> tuple[_NatsWorker, Orchestrator]:
        nw = _make_worker()
        worker = MagicMock()
        worker.worker_id = "w-1"
        worker.execute_subtask = execute
        nw._worker = worker
        orch = Orchestrator()
        nw._orchestrator = orch
        return nw, orch

    def _make_subtask(self, paths: list[str]) -> Subtask:
        return Subtask(
            id="t-s0",
            parent_id="t",
            description="edit a file",
            user_request="edit a file",
            status=SubtaskStatus.PENDING,
            file_constraints=list(paths),
        )

    async def test_intents_are_released_when_execution_raises(self):
        """The leak: an exception must not leave an intent behind."""
        boom = AsyncMock(side_effect=RuntimeError("sandbox exploded"))
        nw, orch = self._make_harness(boom)
        st = self._make_subtask(["src/main.rs", "src/lib.rs"])

        with pytest.raises(RuntimeError):
            await nw._execute_subtask_with_context(st)

        assert orch.conflict_detector._active_intents == {}, (
            "an exception must not leave edit intents pinned"
        )

    async def test_intents_are_present_during_execution_and_gone_after(self):
        observed = {}

        async def execute(subtask, **kwargs):
            observed["intents"] = {
                path: [i.worker_id for i in intents]
                for path, intents in nw._orchestrator.conflict_detector._active_intents.items()
            }
            return SubtaskResult(subtask_id=subtask.id, success=True, summary="ok")

        nw, _ = self._make_harness(execute)
        st = self._make_subtask(["src/main.rs"])

        await nw._execute_subtask_with_context(st)

        assert observed["intents"] == {"src/main.rs": ["w-1"]}
        assert nw._orchestrator.conflict_detector._active_intents == {}

    async def test_context_dispatch_path_declares_too(self):
        """The JetStream path never declared at all; it does now."""
        execute = AsyncMock(
            return_value=SubtaskResult(subtask_id="t-s0", success=True, summary="ok")
        )
        nw, orch = self._make_harness(execute)
        st = self._make_subtask(["src/main.rs"])

        await nw._execute_subtask_with_context(st, gateway_context_block={"k": "v"})

        assert execute.await_args.kwargs.get("gateway_context_block") == {"k": "v"}
        assert orch.conflict_detector._active_intents == {}

    async def test_no_intents_without_file_constraints(self):
        execute = AsyncMock(
            return_value=SubtaskResult(subtask_id="t-s0", success=True, summary="ok")
        )
        nw, orch = self._make_harness(execute)
        st = self._make_subtask([])

        await nw._execute_subtask_with_context(st)

        assert orch.conflict_detector._active_intents == {}
        assert execute.await_count == 1

    async def test_mid_declaration_failure_releases_prior_intents(self):
        execute = AsyncMock()
        nw, orch = self._make_harness(execute)
        declare = orch.conflict_detector.declare_intent

        def fail_second(intent):
            if intent.file_path == "b.rs":
                raise RuntimeError("cannot declare b")
            return declare(intent)

        with patch.object(orch.conflict_detector, "declare_intent", side_effect=fail_second):
            with pytest.raises(RuntimeError, match="cannot declare b"):
                await nw._execute_subtask_with_context(self._make_subtask(["a.rs", "b.rs"]))

        assert orch.conflict_detector._active_intents == {}
        execute.assert_not_awaited()

    async def test_cancellation_releases_only_its_own_intent(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def execute(subtask, **kwargs):
            entered.set()
            await finish.wait()
            return SubtaskResult(subtask_id=subtask.id, success=True)

        nw, orch = self._make_harness(execute)
        first = self._make_subtask(["shared.rs"])
        second = self._make_subtask(["shared.rs"])
        second.id = "t-s1"
        running = asyncio.create_task(nw._execute_subtask_with_context(first))
        sibling = None
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            entered.clear()
            sibling = asyncio.create_task(nw._execute_subtask_with_context(second))
            await asyncio.wait_for(entered.wait(), timeout=1)
            assert len(orch.conflict_detector._active_intents["shared.rs"]) == 2
            sibling_intent = orch.conflict_detector._active_intents["shared.rs"][1]

            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            remaining = orch.conflict_detector._active_intents["shared.rs"]
            assert len(remaining) == 1 and remaining[0] is sibling_intent

            finish.set()
            await sibling
            assert orch.conflict_detector._active_intents == {}
        finally:
            finish.set()
            running.cancel()
            if sibling is not None:
                sibling.cancel()
            await asyncio.gather(
                *[task for task in (running, sibling) if task is not None], return_exceptions=True
            )
