"""Orchestrator wiring for the ParallACT conflict mesh (ledger #91).

The orchestrator compares declared ``file_constraints`` of a pending subtask
against active subtasks before dispatching it.  The mesh contributes its
deterministic write-scope conflict detector; no reviewer or model is called.
"""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.orchestrator import Orchestrator
from ultimate_coders.agent.parallact_mesh import PARALLACT_MESH_ENV
from ultimate_coders.agent.types import Subtask, SubtaskStatus, Task


def _subtask(
    subtask_id: str,
    status: SubtaskStatus,
    constraints: tuple[str, ...],
) -> Subtask:
    return Subtask(
        id=subtask_id,
        description=f"work {subtask_id}",
        status=status,
        file_constraints=list(constraints),
    )


def _task(*subtasks: Subtask) -> Task:
    return Task(id="t1", description="parallel work", subtasks=list(subtasks))


def test_flag_off_keeps_the_declaration_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PARALLACT_MESH_ENV, raising=False)
    task = _task(
        _subtask("active", SubtaskStatus.IN_PROGRESS, ("src/a.py",)),
        _subtask("same", SubtaskStatus.PENDING, ("src/a.py",)),
        _subtask("other", SubtaskStatus.PENDING, ("src/b.py",)),
    )
    assert Orchestrator().select_next_subtask(task).id == "same"


def test_overlapping_scope_is_skipped_for_an_independent_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARALLACT_MESH_ENV, "1")
    task = _task(
        _subtask("active", SubtaskStatus.IN_PROGRESS, ("src/a.py",)),
        _subtask("same", SubtaskStatus.PENDING, ("src/a.py",)),
        _subtask("other", SubtaskStatus.PENDING, ("src/b.py",)),
    )
    assert Orchestrator().select_next_subtask(task).id == "other"


def test_all_overlapping_candidates_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARALLACT_MESH_ENV, "1")
    task = _task(
        _subtask("active", SubtaskStatus.IN_PROGRESS, ("src/a.py",)),
        _subtask("same", SubtaskStatus.PENDING, ("src/a.py",)),
    )
    assert Orchestrator().select_next_subtask(task) is None


def test_candidates_without_constraints_are_not_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARALLACT_MESH_ENV, "1")
    task = _task(
        _subtask("active", SubtaskStatus.IN_PROGRESS, ("src/a.py",)),
        _subtask("free", SubtaskStatus.PENDING, ()),
    )
    assert Orchestrator().select_next_subtask(task).id == "free"


def test_wiring_inventory_lists_the_gate() -> None:
    row = next(
        wiring
        for wiring in wiring_status.WIRINGS
        if wiring.wiring_id == "parallact-conflict-gate"
    )
    assert row.ledger == "#91"
    assert row.surface == "orchestrator"
    assert row.env == PARALLACT_MESH_ENV
