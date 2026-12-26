"""V29 #136: parallel workflow fan-out passes through the weakest-subagent barrier."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_SUBAGENT_SAFETY_BARRIER"


class _Decision:
    def __init__(
        self,
        allowed: bool,
        folded: bool,
        raw_required: bool,
        reasons: list[str],
    ) -> None:
        self.allowed = allowed
        self.folded_to_single = folded
        self.raw_evidence_required = raw_required
        self.reasons = reasons
        self.straight_through = allowed and not folded


class _FakeBarrier:
    def __init__(self, max_fanout: int | None = None) -> None:
        self.max_fanout = max_fanout or 8

    def evaluate(
        self,
        task_id: str,
        sensitive: bool,
        reads_untrusted: bool,
        child_tier: str,
        evidence_mode: str,
        fan_out: bool,
        evidence_partitioned: bool,
        external_verified: bool,
        heterogeneous_error_diversity: bool,
    ) -> _Decision:
        weak = child_tier == "weak"
        untrusted = sensitive and reads_untrusted
        if untrusted and weak and evidence_mode != "raw":
            return _Decision(False, True, True, ["weak_child_untrusted_evidence"])
        benefit = (
            evidence_partitioned
            or external_verified
            or heterogeneous_error_diversity
        )
        if fan_out and not benefit:
            return _Decision(True, True, untrusted, ["coordination_tax_without_benefit"])
        if untrusted and weak:
            return _Decision(True, False, True, ["raw_evidence_required"])
        if fan_out:
            return _Decision(True, False, untrusted, ["coordination_benefit_present"])
        return _Decision(True, False, untrusted, [])


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PySubagentSafetyBarrier = _FakeBarrier  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)


def _group(safety: dict, shared: dict | None = None, count: int = 2) -> tuple:
    subtask = SimpleNamespace(
        id="subtask-1",
        agent_config={"subagent_safety": shared} if shared is not None else {},
    )
    steps = [
        (index, SimpleNamespace(agent=f"a{index}", agent_config={"subagent_safety": safety}))
        for index in range(count)
    ]
    return subtask, steps


def test_flag_off_allows_fanout(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group({"fan_out": True})
    assert worker._subagent_safety_gate(subtask, group) == (True, None)


def test_fanout_without_benefit_folds_to_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        {
            "child_tier": "strong",
            "fan_out": True,
            "evidence_partitioned": False,
            "external_verified": False,
            "heterogeneous_error_diversity": False,
        }
    )
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["folded_to_single"] is True
    assert "coordination_tax_without_benefit" in event["reasons"]
    assert event["steps"][0]["reasons"] == ["coordination_tax_without_benefit"]


def test_partitioned_fanout_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        {
            "child_tier": "medium",
            "fan_out": True,
            "evidence_partitioned": True,
        }
    )
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is True
    assert event is not None
    assert event["parallel_allowed"] is True
    assert "coordination_benefit_present" in event["reasons"]


def test_weak_untrusted_child_requires_raw_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        {
            "child_tier": "weak",
            "sensitive": True,
            "reads_untrusted": True,
            "evidence_mode": "partitioned",
            "fan_out": True,
            "evidence_partitioned": True,
        }
    )
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["steps"][0]["allowed"] is False
    assert event["steps"][0]["raw_evidence_required"] is True
    assert "weak_child_untrusted_evidence" in event["reasons"]


def test_shared_and_step_configs_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group({"evidence_partitioned": True}, {"fan_out": True})
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is True
    assert event is not None and event["parallel_allowed"] is True


def test_missing_binding_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", None)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group({"evidence_partitioned": True})
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["folded_to_single"] is True
    assert event["reasons"] == ["subagent_safety_binding_unavailable"]


def test_fan_out_false_cannot_bypass_the_barrier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group({"fan_out": False, "evidence_partitioned": True})
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None and event["parallel_allowed"] is False
    assert "fan_out_disabled" in event["reasons"]
    assert event["steps"][0]["allowed"] is False


def test_group_size_respects_fanout_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        {"evidence_partitioned": True},
        shared={"max_fanout": 2},
        count=3,
    )
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None and event["parallel_allowed"] is False
    assert "fanout_ceiling_exceeded" in event["reasons"]
    assert all(step["allowed"] is False for step in event["steps"])


def test_invalid_barrier_configuration_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    subtask, group = _group(
        {"evidence_partitioned": True},
        shared={"max_fanout": 0},
    )
    allowed, event = worker._subagent_safety_gate(subtask, group)
    assert allowed is False
    assert event is not None
    assert event["parallel_allowed"] is False
    assert event["reasons"] == ["subagent_safety_evaluation_failed"]


def test_pyo3_binding_evaluates_delegation_cases() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    barrier_cls = getattr(core, "PySubagentSafetyBarrier", None)
    if barrier_cls is None:
        pytest.skip("PyO3 subagent safety binding not built in this environment")
    barrier = barrier_cls()
    assert barrier.max_fanout() == 8
    folded = barrier.evaluate(
        "t1", False, False, "strong", "raw", True, False, False, False
    )
    assert folded.allowed is True
    assert folded.folded_to_single is True
    assert "coordination_tax_without_benefit" in folded.reasons
    paid = barrier.evaluate(
        "t1", False, False, "strong", "raw", True, True, False, False
    )
    assert paid.straight_through is True
    weak = barrier.evaluate(
        "t1", True, True, "weak", "partitioned", True, True, False, False
    )
    assert weak.allowed is False
    assert weak.folded_to_single is True
    assert weak.raw_evidence_required is True
    assert "weak_child_untrusted_evidence" in weak.reasons
