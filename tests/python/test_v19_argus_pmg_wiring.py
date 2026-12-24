"""V19 #77: Argus waves and PMG verifier guard consume real worker attempts."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_ARGUS_PMG"
ENFORCE = "UC_ARGUS_PMG_ENFORCE"


class _Report:
    def __init__(
        self,
        waves: list[tuple],
        phase: str,
    ) -> None:
        self.waves = len(waves)
        self.successes = sum(1 for row in waves if row[1] and row[2])
        self.failures = self.waves - self.successes
        self.phase = phase
        self.token_savings_ratio = 0.0
        self.latency_savings_ratio = 0.0
        if len(waves) > 1:
            first, last = waves[0], waves[-1]
            self.token_savings_ratio = (
                (first[3] - last[3]) / first[3] if first[3] > 0 else 0.0
            )
            self.latency_savings_ratio = (
                (first[4] - last[4]) / first[4] if first[4] > 0 else 0.0
            )


class _FakeRuntime:
    def __init__(self, max_strategies: int | None = None) -> None:
        self.strategies: dict[str, str] = {}
        self.waves: list[tuple] = []
        self.max_strategies = max_strategies or 64

    def register(self, strategy_id: str, description: str) -> None:
        if not strategy_id or not description or strategy_id in self.strategies:
            raise ValueError("invalid strategy")
        if len(self.strategies) >= self.max_strategies:
            raise ValueError("strategy capacity reached")
        self.strategies[strategy_id] = description

    def record(
        self,
        strategy_id: str,
        verified: bool,
        physical_ok: bool,
        token_cost: int,
        latency_ms: int,
    ) -> int:
        if strategy_id not in self.strategies:
            raise ValueError(f"unknown strategy: {strategy_id}")
        self.waves.append(
            (
                strategy_id,
                bool(verified),
                bool(physical_ok),
                int(token_cost),
                int(latency_ms),
            )
        )
        return len(self.waves)

    def phase(self) -> str:
        if not self.waves:
            return "cold"
        return "warm" if len(self.waves) < 3 else "mature"

    def report(self) -> _Report:
        return _Report(self.waves, self.phase())


class _FakeGuard:
    def __init__(self, allowed_verifiers: list[str]) -> None:
        self.allowed = set(allowed_verifiers)

    def authorize(
        self,
        agent_id: str,
        verifier_id: str,
        constraints: list[tuple[str, str]],
        observed: list[str],
    ) -> str:
        if not agent_id or not verifier_id:
            return "untrusted_verifier"
        if agent_id == verifier_id:
            return "self_verification_denied"
        if verifier_id not in self.allowed:
            return "untrusted_verifier"
        if any(cid not in observed for cid, _description in constraints):
            return "physical_constraint_missing"
        return "allowed"


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyArgusRuntime = _FakeRuntime  # type: ignore[attr-defined]
    module.PyPmgGuard = _FakeGuard  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _config(verifier_id: str = "pytest", observed: list[str] | None = None) -> dict:
    return {
        "argus_pmg": {
            "strategies": [
                {"id": "initial", "description": "initial strategy"},
                {"id": "retry", "description": "retry strategy"},
            ],
            "strategy_id": "initial",
            "allowed_verifiers": ["pytest"],
            "verifier_id": verifier_id,
            "constraints": [{"id": "tests_run", "description": "tests executed"}],
            "observed_constraints": ["tests_run"] if observed is None else observed,
        }
    }


def _subtask(config: dict) -> SimpleNamespace:
    return SimpleNamespace(id="subtask-1", parent_id="task-1", agent_config=config)


def _output(tokens: bool = True) -> SimpleNamespace:
    usage = (
        SimpleNamespace(input_tokens=100, output_tokens=20) if tokens else None
    )
    return SimpleNamespace(token_usage=usage)


def test_flag_off_skips_argus_pmg(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    assert worker._argus_pmg_event(
        _subtask(_config()),
        _output(),
        {"test_execution_status": "ok", "broken": []},
        250,
    ) == (None, None)


def test_records_waves_from_real_test_and_token_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._argus_pmg_event(
        _subtask(_config()),
        _output(),
        {"test_execution_status": "ok", "broken": []},
        250,
    )
    assert event is not None
    assert event["phase"] == "argus pmg"
    assert event["argus_verified"] is True
    assert event["argus_physical_ok"] is True
    assert event["argus_pmg_decision"] == "allowed"
    assert event["argus_recorded"] is True
    assert event["argus_wave"] == 1
    assert event["argus_waves"] == 1
    assert event["argus_successes"] == 1
    assert event["argus_token_cost"] == 120
    assert event["argus_latency_ms"] == 250
    assert event["argus_phase"] == "warm"
    assert error is None

    second, second_error = worker._argus_pmg_event(
        _subtask(_config()),
        _output(),
        {"test_execution_status": "ok", "broken": ["test_a"]},
        310,
    )
    assert second is not None and second_error is None
    assert second["argus_verified"] is False
    assert second["argus_wave"] == 2
    assert second["argus_waves"] == 2
    assert second["argus_successes"] == 1
    assert second["argus_failures"] == 1


def test_pmg_denies_self_untrusted_and_missing_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    untrusted, error = worker._argus_pmg_event(
        _subtask(_config(verifier_id="unknown-verifier")),
        _output(),
        {"test_execution_status": "ok", "broken": []},
        10,
    )
    assert untrusted is not None
    assert untrusted["argus_pmg_decision"] == "untrusted_verifier"
    assert untrusted["argus_physical_ok"] is False
    assert error is not None and "untrusted_verifier" in error

    self_verified, _ = worker._argus_pmg_event(
        _subtask(_config(verifier_id="subtask-1")),
        _output(),
        {"test_execution_status": "ok", "broken": []},
        10,
    )
    assert self_verified is not None
    assert self_verified["argus_pmg_decision"] == "self_verification_denied"

    missing, _ = worker._argus_pmg_event(
        _subtask(_config(observed=[])),
        _output(),
        {"test_execution_status": "ok", "broken": []},
        10,
    )
    assert missing is not None
    assert missing["argus_pmg_decision"] == "physical_constraint_missing"


def test_missing_token_usage_does_not_record_a_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._argus_pmg_event(
        _subtask(_config()),
        _output(tokens=False),
        {"test_execution_status": "ok", "broken": []},
        10,
    )
    assert event is not None
    assert event["argus_recorded"] is False
    assert event["argus_wave"] is None
    assert event["argus_waves"] == 0
    assert event["argus_token_cost"] is None
    assert error is None


def test_pyo3_binding_records_strategy_waves_and_authorizes() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    runtime_cls = getattr(core, "PyArgusRuntime", None)
    guard_cls = getattr(core, "PyPmgGuard", None)
    if runtime_cls is None or guard_cls is None:
        pytest.skip("PyO3 Argus/PMG bindings not built in this environment")
    runtime = runtime_cls()
    runtime.register("initial", "initial strategy")
    assert runtime.strategy_count() == 1
    assert runtime.record("initial", True, True, 100, 200) == 1
    assert runtime.record("initial", False, True, 50, 100) == 2
    assert runtime.wave_count() == 2
    report = runtime.report()
    assert report.waves == 2
    assert report.successes == 1
    assert report.failures == 1
    assert report.phase == "warm"
    assert abs(report.token_savings_ratio - 0.5) < 1e-9
    assert abs(report.latency_savings_ratio - 0.5) < 1e-9

    guard = guard_cls(["pytest"])
    constraints = [("tests_run", "tests executed")]
    assert guard.authorize("agent", "pytest", constraints, ["tests_run"]) == "allowed"
    assert (
        guard.authorize("agent", "agent", constraints, ["tests_run"])
        == "self_verification_denied"
    )
    assert (
        guard.authorize("agent", "other", constraints, ["tests_run"])
        == "untrusted_verifier"
    )
    assert (
        guard.authorize("agent", "pytest", constraints, [])
        == "physical_constraint_missing"
    )
