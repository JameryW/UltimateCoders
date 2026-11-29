"""Orchestrator wiring for the diff-bisect fuzzer's graph bisector (ledger #107).

The input fuzzer half of the module is not used here.  A failed task is already
a computation graph: subtasks are nodes and ``depends_on`` are edges.  The
adapter marks completed nodes as passes, failed nodes as divergences, and
pending independent nodes as not-yet-run, then reports the first failure in
execution order.
"""

from __future__ import annotations

import asyncio

import pytest
from ultimate_coders.acceptance.diff_bisect_fuzzer import DIFF_BISECT_FUZZER_ENV
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.orchestrator import Orchestrator
from ultimate_coders.agent.types import Subtask, SubtaskStatus, Task, TaskStatus


def _subtask(
    subtask_id: str,
    status: SubtaskStatus,
    depends_on: tuple[str, ...] = (),
) -> Subtask:
    return Subtask(
        id=subtask_id,
        description=f"do {subtask_id}",
        status=status,
        depends_on=list(depends_on),
    )


def _task(*subtasks: Subtask) -> Task:
    return Task(id="t1", description="fix the build", subtasks=list(subtasks))


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DIFF_BISECT_FUZZER_ENV, "1")


def _disable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DIFF_BISECT_FUZZER_ENV, raising=False)


def test_flag_off_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable(monkeypatch)
    task = _task(_subtask("a", SubtaskStatus.FAILED))
    assert Orchestrator()._bisect_task_failure(task) is None


def test_bisect_finds_the_first_failed_subtask(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    task = _task(
        _subtask("prepare", SubtaskStatus.COMPLETED),
        _subtask("compile", SubtaskStatus.FAILED, ("prepare",)),
        _subtask("package", SubtaskStatus.FAILED, ("compile",)),
    )
    result = Orchestrator()._bisect_task_failure(task)
    assert result is not None
    assert result["faulty_node"] == "compile"
    assert result["path"] == ["prepare", "compile"]
    assert result["divergence_index"] == 1
    assert result["confidence"] > 0.0


def test_pending_independent_branch_is_not_a_divergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch)
    task = _task(
        _subtask("a", SubtaskStatus.FAILED),
        _subtask("b", SubtaskStatus.PENDING),
    )
    result = Orchestrator()._bisect_task_failure(task)
    assert result is not None
    assert result["faulty_node"] == "a"


def test_dependency_cycle_skips_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    task = _task(
        _subtask("a", SubtaskStatus.FAILED, ("b",)),
        _subtask("b", SubtaskStatus.FAILED, ("a",)),
    )
    assert Orchestrator()._bisect_task_failure(task) is None


@pytest.mark.asyncio
async def test_failed_task_emits_one_bisect_event(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    orchestrator = Orchestrator()
    task = _task(
        _subtask("prepare", SubtaskStatus.COMPLETED),
        _subtask("compile", SubtaskStatus.FAILED, ("prepare",)),
    )
    task.status = TaskStatus.IN_PROGRESS

    orchestrator._update_task_status(task)
    assert task.status == TaskStatus.FAILED
    await asyncio.gather(*orchestrator._pending_events)

    events = orchestrator.event_emitter.get_recent_events(task_id="t1")
    bisects = [event for event in events if event.get("type") == "task_failure_bisect"]
    assert len(bisects) == 1
    assert bisects[0]["subtask_id"] == "compile"
    assert bisects[0]["data"]["faulty_node"] == "compile"
    assert bisects[0]["data"]["path"] == ["prepare", "compile"]

    # A repeated status update must not report the same failure twice.
    orchestrator._update_task_status(task)
    await asyncio.gather(*orchestrator._pending_events)
    events = orchestrator.event_emitter.get_recent_events(task_id="t1")
    assert len([event for event in events if event.get("type") == "task_failure_bisect"]) == 1


def test_wiring_inventory_lists_the_failure_bisect() -> None:
    row = next(
        wiring
        for wiring in wiring_status.WIRINGS
        if wiring.wiring_id == "diff-bisect-failure"
    )
    assert row.ledger == "#107"
    assert row.surface == "orchestrator"
    assert row.env == DIFF_BISECT_FUZZER_ENV
