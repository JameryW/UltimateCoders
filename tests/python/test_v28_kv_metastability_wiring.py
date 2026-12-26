"""V28 #128: prefix-cache metastability budget gates parallel workflow fan-out."""

from __future__ import annotations

import math
import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_agents.agent import worker as worker_module

ENV = "UC_KV_METASTABILITY"
CAPACITY_ENV = "UC_KV_CAPACITY_MB"
SAFETY_ENV = "UC_KV_SAFETY_RATIO"


class _Plan:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)

    def clean(self) -> bool:
        return not self.suspended and self.rejected is None


class _FakeBudgeter:
    def __init__(self, capacity_mb: float, safety_ratio: float) -> None:
        if not math.isfinite(capacity_mb) or capacity_mb <= 0.0:
            raise ValueError("invalid capacity")
        if not math.isfinite(safety_ratio) or not 0.0 < safety_ratio <= 1.0:
            raise ValueError("invalid ratio")
        self.capacity = float(capacity_mb)
        self.ratio = float(safety_ratio)

    def capacity_mb(self) -> float:
        return self.capacity

    def safety_ratio(self) -> float:
        return self.ratio

    def limit_mb(self) -> float:
        return self.capacity * self.ratio

    def plan(
        self,
        sessions: list[tuple[str, float, int, int]],
        incoming: tuple[str, float, int, int] | None,
    ) -> _Plan:
        limit = self.limit_mb()
        active = list(sessions)
        total = sum(row[1] for row in active) + (incoming[1] if incoming else 0.0)
        suspended: list[str] = []
        if total > limit:
            ordered = sorted(
                active,
                key=lambda row: (row[3], row[2], -row[1], row[0]),
            )
            for candidate in ordered:
                if total <= limit:
                    break
                active = [row for row in active if row[0] != candidate[0]]
                total -= candidate[1]
                suspended.append(candidate[0])
        rejected = None
        if total > limit and incoming is not None:
            rejected = incoming[0]
        if rejected is None and incoming is not None:
            active.append(incoming)
        resident = sum(row[1] for row in active)
        return _Plan(
            admitted=sorted(row[0] for row in active),
            suspended=sorted(suspended),
            rejected=rejected,
            resident_mb=resident,
            capacity_mb=self.capacity,
            limit_mb=limit,
            saturated=resident > limit or rejected is not None,
        )


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_agents._uc_core")
    module.PyKvMetastabilityBudgeter = _FakeBudgeter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(CAPACITY_ENV, raising=False)
    monkeypatch.delenv(SAFETY_ENV, raising=False)


def _group(
    demands: list[tuple[float, int, int] | None],
    *,
    capacity: float | None = 100.0,
    safety: float | None = 0.8,
) -> tuple:
    policy: dict = {}
    if capacity is not None:
        policy["capacity_mb"] = capacity
    if safety is not None:
        policy["safety_ratio"] = safety
    subtask = SimpleNamespace(
        id="subtask-1",
        agent_config={"kv_metastability": policy},
    )
    steps = []
    for index, demand in enumerate(demands):
        if demand is None:
            step_config: dict = {}
        else:
            resident, shared_prefix, priority = demand
            step_config = {
                "kv_residency": {
                    "resident_kv_mb": resident,
                    "shared_prefix_tokens": shared_prefix,
                    "priority": priority,
                }
            }
        steps.append((index, SimpleNamespace(agent="a", agent_config=step_config)))
    return subtask, steps


def test_flag_off_allows_parallel(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 0, 1), (20, 0, 1)])
    assert worker._kv_metastability_gate(subtask, group) == (True, None)


def test_under_limit_admits_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 1000, 1), (20, 2000, 1)])
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is True
    assert event is not None
    assert event["limit_mb"] == pytest.approx(80.0)
    assert event["resident_mb"] == pytest.approx(50.0)
    assert event["saturated"] is False
    assert event["suspended"] == [] and event["rejected"] is None
    assert [row["decision"] for row in event["sessions"]] == [
        "admitted",
        "admitted",
    ]


def test_low_priority_existing_session_is_suspended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 10, 9), (40, 10, 1), (20, 10, 5)])
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["suspended"] == ["subtask-1:step:1"]
    assert event["rejected"] is None
    assert event["resident_mb"] == pytest.approx(50.0)
    assert [row["decision"] for row in event["sessions"]] == [
        "admitted",
        "suspended",
        "admitted",
    ]


def test_incoming_session_rejected_when_unavoidable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        [(30.0, 0, 1), (50.0, 0, 1)], capacity=50.0, safety=0.8
    )
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["rejected"] == "subtask-1:step:1"
    assert event["suspended"] == ["subtask-1:step:0"]
    assert event["resident_mb"] == 0.0
    assert event["saturated"] is True
    assert [row["decision"] for row in event["sessions"]] == [
        "suspended",
        "rejected",
    ]


def test_missing_demand_and_invalid_policy_fail_to_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 0, 1), None])
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert "missing or invalid kv_residency" in event["reason"]
    insufficient, group = _group([(30, 0, 1)], capacity=None)
    allowed, event = worker._kv_metastability_gate(insufficient, group)
    assert allowed is False
    assert event is not None
    assert "invalid or missing kv capacity policy" in event["reason"]


def test_env_capacity_and_safety_ratio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(CAPACITY_ENV, "200")
    monkeypatch.setenv(SAFETY_ENV, "0.5")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(40, 0, 1), (60, 0, 1)], capacity=None, safety=None)
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is True
    assert event is not None
    assert event["capacity_mb"] == 200.0
    assert event["limit_mb"] == 100.0


def test_missing_binding_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", None)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 0, 1), (20, 0, 1)])
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["reason"] == "kv metastability binding unavailable"


def test_planning_exception_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)

    def _raise(self, sessions, incoming):
        raise RuntimeError("planner unavailable")

    monkeypatch.setattr(_FakeBudgeter, "plan", _raise)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group([(30, 0, 1), (20, 0, 1)])
    allowed, event = worker._kv_metastability_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["reason"] == "kv metastability planning failed"


def test_pyo3_binding_suspends_and_rejects() -> None:
    core = pytest.importorskip("ultimate_agents._uc_core")
    budgeter_cls = getattr(core, "PyKvMetastabilityBudgeter", None)
    if budgeter_cls is None:
        pytest.skip("PyO3 KV metastability binding not built in this environment")
    budgeter = budgeter_cls(100.0, 0.8)
    assert budgeter.limit_mb() == pytest.approx(80.0)
    plan = budgeter.plan(
        [("critical", 30.0, 5, 9), ("low", 40.0, 5, 1), ("medium", 20.0, 5, 5)],
        None,
    )
    assert plan.suspended == ["low"]
    assert plan.admitted == ["critical", "medium"]
    assert plan.resident_mb == pytest.approx(50.0)
    assert plan.rejected is None and plan.saturated is False
    assert plan.clean() is False
    tight = budgeter_cls(50.0, 0.8)
    rejected = tight.plan([("a", 30.0, 0, 1)], ("b", 50.0, 0, 1))
    assert rejected.rejected == "b"
    assert rejected.suspended == ["a"]
    assert rejected.resident_mb == 0.0
    assert rejected.saturated is True
    assert rejected.clean() is False
