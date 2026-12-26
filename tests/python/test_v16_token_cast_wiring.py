"""V16 #57: local harness turns feed real usage into the TokenCast budgeter."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_agents.agent import token_cast

ENV = "UC_TOKENCAST_BUDGETER"
BUDGET_ENV = "UC_TOKENCAST_BUDGET_TOKENS"


class _Forecast:
    def __init__(
        self, observed_count: int, observed: float, remaining_count: int, remaining: float
    ) -> None:
        self.observed_segments = observed_count
        self.observed_tokens = observed
        self.remaining_segments = remaining_count
        self.remaining_tokens = remaining
        self.predicted_total = observed + remaining


class _Decision:
    def __init__(self, forecast: _Forecast, action: str, headroom: float) -> None:
        self.forecast = forecast
        self.action = action
        self.headroom = headroom


class _FakeBudgeter:
    def __init__(self, max_segments: int | None = None) -> None:
        self.segments: list[tuple[int, int, float]] = []

    def observe(self, direct: int, growth: int, multiplier: float) -> bool:
        self.segments.append((direct, growth, multiplier))
        return True

    def decide(
        self, remaining: list[tuple[int, int, float]], budget: int, progress: float
    ) -> _Decision:
        observed = sum(direct + growth * mult for direct, growth, mult in self.segments)
        rest = sum(direct + growth * mult for direct, growth, mult in remaining)
        forecast = _Forecast(len(self.segments), observed, len(remaining), rest)
        total = forecast.predicted_total
        if total <= budget:
            action = "within_budget"
        elif progress >= 0.8:
            action = "relax"
        elif progress >= 0.5:
            action = "prune"
        else:
            action = "compact"
        return _Decision(forecast, action, budget - total)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_agents._uc_core")
    module.PyTokenCastBudgeter = _FakeBudgeter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(BUDGET_ENV, raising=False)


def test_flag_off_builds_no_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    assert token_cast.build_token_cast_tracker() is None


def test_real_usage_projects_remaining_turns_and_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(BUDGET_ENV, "200")
    _install_fake_core(monkeypatch)
    tracker = token_cast.build_token_cast_tracker()
    assert tracker is not None
    decision = token_cast.observe_turn_usage(
        tracker,
        SimpleNamespace(prompt_tokens=100, completion_tokens=50),
        max_turns=4,
        turns=1,
    )
    assert decision is not None
    assert decision["budget_tokens"] == 200
    assert decision["observed_segments"] == 1
    assert decision["observed_tokens"] == 150.0
    assert decision["remaining_segments"] == 3
    assert decision["remaining_tokens"] == 450.0
    assert decision["predicted_total"] == 600.0
    assert decision["progress"] == 0.25
    assert decision["headroom"] == -400.0
    assert decision["action"] == "compact"
    assert tracker.summary() == decision


def test_zero_usage_and_missing_usage_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    tracker = token_cast.build_token_cast_tracker()
    assert tracker is not None
    assert token_cast.observe_turn_usage(tracker, None, 4, 1) is None
    assert token_cast.observe_turn_usage(
        tracker, SimpleNamespace(prompt_tokens=0, completion_tokens=0), 4, 1
    ) is None


def test_pyo3_binding_forecasts_and_decides() -> None:
    core = pytest.importorskip("ultimate_agents._uc_core")
    budgeter_cls = getattr(core, "PyTokenCastBudgeter", None)
    if budgeter_cls is None:
        pytest.skip("PyO3 TokenCast binding not built in this environment")
    budgeter = budgeter_cls()
    assert budgeter.observe(100, 50, 2.0) is True
    assert budgeter.observed_segments() == 1
    assert budgeter.observed_tokens() == 200.0
    decision = budgeter.decide([(100, 50, 0.0)], 150, 0.4)
    assert abs(decision.forecast.predicted_total - 300.0) < 1e-9
    assert decision.action == "compact"
    assert decision.headroom == -150.0
    budgeter.clear()
    assert budgeter.observed_segments() == 0
