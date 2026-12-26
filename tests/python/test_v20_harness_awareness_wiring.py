"""V20 #79: worker retry routing uses verified adapter health observations."""

from __future__ import annotations

import json
import math
import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_agents.agent import worker as worker_module

ENV = "UC_HARNESS_AWARENESS"
PROFILES_ENV = "UC_ADAPTER_PROFILES_JSON"


class _Score:
    def __init__(
        self, endpoint: str, success_probability: float, expected_latency_ms: float, regret: float
    ) -> None:
        self.endpoint = endpoint
        self.success_probability = success_probability
        self.expected_latency_ms = expected_latency_ms
        self.expected_regret_ms = regret


class _Decision:
    def __init__(self, selected: str, scores: list[_Score]) -> None:
        self.selected = selected
        self.reason = "minimum expected policy regret over verified telemetry"
        self.scores = scores


class _FakeRouter:
    def __init__(self, window_capacity: int | None = None) -> None:
        self.observations: dict[str, list[tuple[bool, float, bool]]] = {}
        self.window_capacity = window_capacity or 32

    def record(
        self,
        endpoint: str,
        success: bool,
        latency_ms: float,
        fault_injected: bool,
        verified: bool,
    ) -> None:
        if not verified:
            return
        rows = self.observations.setdefault(endpoint, [])
        rows.append((bool(success), float(latency_ms), bool(fault_injected)))
        del rows[: max(0, len(rows) - self.window_capacity)]

    def snapshot(self, endpoint: str) -> SimpleNamespace:
        rows = self.observations.get(endpoint, [])
        samples = len(rows)
        success_rate = sum(1 for row in rows if row[0]) / samples if samples else 0.5
        p95 = (
            sorted(row[1] for row in rows)[max(0, math.ceil(samples * 0.95) - 1)]
            if samples
            else 0.0
        )
        return SimpleNamespace(
            endpoint=endpoint,
            samples=samples,
            success_rate=success_rate,
            p95_latency_ms=p95,
            fault_injected=any(row[2] for row in rows),
            healthy=True,
        )

    def route(self, candidates: list[tuple[str, float]]) -> _Decision:
        scores = []
        for endpoint, base_latency in candidates:
            snapshot = self.snapshot(endpoint)
            expected_latency = max(base_latency, snapshot.p95_latency_ms)
            penalty = 10_000.0 if snapshot.fault_injected else 0.0
            regret = expected_latency * (1.0 - snapshot.success_rate) + penalty
            scores.append(_Score(endpoint, snapshot.success_rate, expected_latency, regret))
        scores.sort(key=lambda score: (score.expected_regret_ms, score.endpoint))
        return _Decision(scores[0].endpoint, scores)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_agents._uc_core")
    module.PyHarnessAwarenessRouter = _FakeRouter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(PROFILES_ENV, raising=False)


def _worker(candidates: list[str]) -> SimpleNamespace:
    worker = object.__new__(worker_module.Worker)
    worker._adapter_candidates = lambda: candidates
    return worker


def _subtask(agent: str = "a") -> SimpleNamespace:
    return SimpleNamespace(
        id="subtask-1",
        agent_config={"agent": agent},
        _last_agent=agent,
    )


def test_flag_off_falls_back_to_complementary_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _worker(["a", "b"])
    worker._route_retry_adapter = lambda *args, **kwargs: "fallback-choice"
    assert worker._route_retry_adapter_dispatch(
        _subtask(), last_failure="error", failure_kind="error"
    ) == "fallback-choice"


def test_records_real_attempt_outcome_and_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker(["a", "b"])
    subtask = _subtask("a")
    worker._record_harness_awareness_attempt(
        subtask, SimpleNamespace(success=False), 1234
    )
    router = worker._harness_awareness
    assert router.observations["a"] == [(False, 1234.0, False)]
    worker._record_harness_awareness_attempt(
        subtask,
        SimpleNamespace(success=True),
        50,
        accepted=False,
    )
    assert router.observations["a"][-1] == (False, 50.0, False)


def test_routes_to_healthy_candidate_from_observed_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    monkeypatch.setenv(
        PROFILES_ENV,
        json.dumps(
            [
                {"adapter": "a", "avg_latency_ms": 100},
                {"adapter": "b", "avg_latency_ms": 100},
                {"adapter": "c", "avg_latency_ms": 100},
            ]
        ),
    )
    worker = _worker(["a", "b", "c"])
    subtask = _subtask("a")
    router = worker._harness_awareness_router()
    assert router is not None
    router.record("a", False, 100.0, False, True)
    router.record("b", True, 100.0, False, True)
    router.record("c", True, 50.0, False, True)
    choice = worker._route_retry_adapter_dispatch(
        subtask, last_failure="boom", failure_kind="runtime_error"
    )
    assert choice is not None
    assert choice.adapter == "b"
    assert choice.score == 1.0
    assert "minimum expected policy regret" in choice.reason
    assert "regret=" in choice.reason
    assert choice.alternatives == ("c",)
    assert subtask.agent_config["agent"] == "b"


def test_routing_returns_none_when_only_failed_candidate_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker(["a"])
    assert (
        worker._route_retry_adapter_dispatch(
            _subtask("a"), last_failure="boom", failure_kind="runtime_error"
        )
        is None
    )


def test_routing_does_not_treat_missing_profiles_as_zero_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker(["a", "b", "c"])
    subtask = _subtask("a")
    router = worker._harness_awareness_router()
    assert router is not None
    router.record("a", False, 100.0, False, True)
    router.record("b", True, 100.0, False, True)
    # No profiles at all: routing must not pick an unobserved zero baseline.
    assert (
        worker._route_retry_adapter_dispatch(
            subtask, last_failure="boom", failure_kind="runtime_error"
        )
        is None
    )
    assert subtask.agent_config["agent"] == "a"

    # Only c has a known cost; b is healthy but its missing baseline is unknown.
    monkeypatch.setenv(
        PROFILES_ENV,
        json.dumps([{"adapter": "c", "avg_latency_ms": 40}]),
    )
    choice = worker._route_retry_adapter_dispatch(
        subtask, last_failure="boom", failure_kind="runtime_error"
    )
    assert choice is not None
    assert choice.adapter == "c"
    assert "b" not in choice.alternatives


def test_pyo3_binding_records_snapshots_and_routes() -> None:
    core = pytest.importorskip("ultimate_agents._uc_core")
    router_cls = getattr(core, "PyHarnessAwarenessRouter", None)
    if router_cls is None:
        pytest.skip("PyO3 harness awareness binding not built in this environment")
    router = router_cls(4)
    router.record("a", False, 100.0, False, True)
    router.record("b", True, 100.0, False, True)
    assert router.snapshot("a").samples == 1
    assert router.snapshot("a").success_rate == 0.0
    assert router.snapshot("b").success_rate == 1.0
    assert router.route([("a", 100.0), ("b", 100.0)]).selected == "b"
    router.record("ignored", True, 1.0, False, False)
    assert router.snapshot("ignored").samples == 0
