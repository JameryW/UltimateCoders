"""V23 #97: Tenon residency controls parallel workflow admission."""

from __future__ import annotations

import math
import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_TENON_RESIDENCY"
BUDGET_ENV = "UC_TENON_BUDGET_MB"
OVERSUBSCRIPTION_ENV = "UC_TENON_MAX_OVERSUBSCRIPTION"


class _FakeTenon:
    def __init__(self, budget_mb: int, max_oversubscription: float) -> None:
        self._budget = max(1, int(budget_mb))
        self._oversub = (
            max_oversubscription
            if math.isfinite(max_oversubscription) and max_oversubscription > 0
            else 1.0
        )

    def budget_mb(self) -> int:
        return self._budget

    def max_oversubscription(self) -> float:
        return self._oversub

    def plan(self, demands: list[tuple[str, str, int, int]]) -> SimpleNamespace:
        rejected: list[str] = []
        actions: list[tuple[str, str]] = []
        materialized = 0
        limit = math.floor(self._budget * self._oversub)
        keep = sorted(
            (row for row in demands if row[1] != "idle"),
            key=lambda row: (row[3], row[0]),
        )
        for row in demands:
            if row[1] == "idle":
                actions.append((row[0], "dematerialize"))
        for session_id, _state, memory_mb, _step in keep:
            if materialized + memory_mb <= limit:
                materialized += memory_mb
                actions.append((session_id, "materialize"))
            else:
                actions.append((session_id, "reject"))
                rejected.append(session_id)
        admitted = [row[0] for row in demands if row[0] not in rejected]
        return SimpleNamespace(
            actions=sorted(actions),
            admitted=admitted,
            rejected=rejected,
            materialized_mb=materialized,
            oversubscription=materialized / self._budget,
        )


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyTenonResidency = _FakeTenon  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(BUDGET_ENV, raising=False)
    monkeypatch.delenv(OVERSUBSCRIPTION_ENV, raising=False)


def _group(
    memories: list[int | None],
    *,
    budget: int | None = 100,
    oversubscription: float = 1.0,
) -> tuple:
    policy: dict = {"max_oversubscription": oversubscription}
    if budget is not None:
        policy["budget_mb"] = budget
    shared = {"tenon_residency": policy}
    subtask = SimpleNamespace(id="subtask-1", agent_config=shared)
    steps = []
    for index, memory in enumerate(memories):
        config = {} if memory is None else {"tenon_memory_mb": memory}
        steps.append((index, SimpleNamespace(agent="a", agent_config=config)))
    return subtask, steps


def test_flag_off_allows_parallel_group(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([10, 20])
    assert worker._tenon_residency_gate(subtask, group) == (True, None)


def test_budget_covering_all_steps_admits_parallel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([50, 50])
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is True
    assert event is not None
    assert event["parallel_allowed"] is True
    assert event["materialized_mb"] == 100
    assert event["oversubscription"] == 1.0
    assert event["rejected"] == []
    assert [row["action"] for row in event["sessions"]] == ["materialize", "materialize"]


def test_overflow_falls_back_to_sequential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([80, 80])
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["rejected"] == ["subtask-1:step:1"]
    assert event["materialized_mb"] == 80
    assert event["sessions"][1]["action"] == "reject"
    assert event["sessions"][1]["admitted"] is False


def test_oversubscription_can_admit_more(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([80, 80], oversubscription=2.0)
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is True
    assert event is not None
    assert event["materialized_mb"] == 160
    assert abs(event["oversubscription"] - 1.6) < 1e-9
    assert event["rejected"] == []


def test_missing_memory_declaration_prevents_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([50, None])
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert "missing or invalid tenon_memory_mb" in event["reason"]
    assert event["parallel_allowed"] is False


def test_env_budget_and_invalid_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(BUDGET_ENV, "not-a-number")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([50, 50], budget=None)
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is False
    assert event is not None and "invalid or missing tenon budget" in event["reason"]
    monkeypatch.setenv(BUDGET_ENV, "90")
    subtask, group = _group([40, 40], budget=None)
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is True
    assert event is not None and event["budget_mb"] == 90


def test_missing_binding_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", None)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([50, 50])
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["reason"] == "tenon residency binding unavailable"


def test_planning_exception_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)

    def _raise(self, demands):
        raise RuntimeError("planner unavailable")

    monkeypatch.setattr(_FakeTenon, "plan", _raise)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([50, 50])
    allowed, event = worker._tenon_residency_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["reason"] == "tenon residency planning failed"


def test_pyo3_binding_plans_admissions_and_dematerializes_idle() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    residency_cls = getattr(core, "PyTenonResidency", None)
    if residency_cls is None:
        pytest.skip("PyO3 Tenon residency binding not built in this environment")
    residency = residency_cls(100, 1.0)
    assert residency.budget_mb() == 100
    assert residency.max_oversubscription() == 1.0
    plan = residency.plan(
        [
            ("b", "active", 90, 2),
            ("a", "active", 90, 1),
            ("old", "idle", 70, 0),
        ]
    )
    assert plan.rejected == ["b"]
    assert plan.materialized_mb == 90
    assert abs(plan.oversubscription - 0.9) < 1e-9
    assert plan.action_for("b") == "reject"
    assert plan.action_for("a") == "materialize"
    assert plan.action_for("old") == "dematerialize"
    generous = residency_cls(100, 2.0)
    assert generous.plan([("a", "active", 80, 1), ("b", "active", 80, 2)]).rejected == []
