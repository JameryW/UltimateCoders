"""Spec-derived clarification wiring for the DecisionClarifier (V27 #126)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ultimate_agents.agent import wiring_status
from ultimate_agents.agent.clarification_context import (
    CLARIFIER_ENV,
    clarification_context_enabled,
    clarification_plan,
    render_plan,
)
from ultimate_agents.agent.types import Subtask
from ultimate_agents.agent.worker import Worker

PERCEPTION_ENV = "UC_PERCEPTION_PASS"


@pytest.fixture(autouse=True)
def _flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CLARIFIER_ENV, raising=False)
    monkeypatch.delenv(PERCEPTION_ENV, raising=False)


def _check(name: str, status: str, detail: str = "") -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def test_flag_off_yields_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CLARIFIER_ENV, raising=False)
    assert clarification_context_enabled() is False
    assert clarification_plan([_check("targets_exist", "missing")]) is None
    assert render_plan(None) is None


def test_all_pass_or_empty_checks_yield_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    assert clarification_plan([]) is None
    assert clarification_plan([_check("targets_exist", "pass")]) is None


def test_a_warning_is_assumed_silently(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    plan = clarification_plan([_check("imports_mapped", "warn", "one import external")])
    assert plan is not None
    assert plan.risk == "assume"
    assert render_plan(plan) is None


def test_a_missing_check_is_asked_about(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    plan = clarification_plan([_check("targets_exist", "missing", "missing.py not found")])
    assert plan is not None
    assert plan.risk == "ask"
    rendered = render_plan(plan)
    assert rendered is not None
    assert "Open decisions" in rendered
    assert "targets_exist" in rendered
    assert "(proceed / revise)" in rendered


def test_questions_are_capped_and_ranked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    checks = [_check(f"check_{index}", "missing") for index in range(5)]
    plan = clarification_plan(checks)
    assert plan is not None
    assert [question.name for question in plan.questions] == [
        "check_0",
        "check_1",
        "check_2",
    ]


def test_declared_planner_inventory_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    plan = clarification_plan(
        [],
        [
            {
                "name": "storage_backend",
                "impact": 0.9,
                "known": False,
                "question": "Which storage backend should the task use?",
                "options": ["sqlite", "postgres"],
            }
        ],
    )
    assert plan is not None
    assert plan.risk == "ask"
    rendered = render_plan(plan)
    assert rendered is not None
    assert "storage_backend" in rendered
    assert "(sqlite / postgres)" in rendered


def test_declared_known_or_malformed_values_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    plan = clarification_plan(
        [],
        [
            {
                "name": "known_value",
                "impact": 0.9,
                "known": True,
                "question": "Already answered",
            },
            {"name": "bad", "impact": "not-a-number", "question": "Incomplete"},
        ],
    )
    assert plan is not None
    assert render_plan(plan) is None


def test_worker_appends_the_block_for_declared_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERCEPTION_ENV, "1")
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    subtask = Subtask(
        id="s1",
        description="Edit `missing.py` to add a function.",
        agent_config={
            "clarification_parameters": [
                {
                    "name": "storage_backend",
                    "impact": 0.9,
                    "known": False,
                    "question": "Which storage backend?",
                }
            ]
        },
    )
    worker = object.__new__(Worker)
    block = worker._apply_perception_pass(subtask, "base", str(tmp_path))
    assert "## Implementation spec (PerceptionPass)" in block
    assert "storage_backend" in block


def test_worker_appends_the_block_for_a_missing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERCEPTION_ENV, "1")
    monkeypatch.setenv(CLARIFIER_ENV, "1")
    subtask = Subtask(id="s1", description="Edit `missing.py` to add a function.")
    worker = object.__new__(Worker)
    block = worker._apply_perception_pass(subtask, "base", str(tmp_path))
    assert "## Implementation spec (PerceptionPass)" in block
    assert "Open decisions" in block
    assert "targets_exist" in block


def test_wiring_inventory_lists_the_clarifier() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "spec-clarification"
    )
    assert row.ledger == "#126"
    assert row.surface == "worker"
    assert row.env == CLARIFIER_ENV
