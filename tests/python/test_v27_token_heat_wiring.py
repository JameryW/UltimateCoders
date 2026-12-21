"""V27 #125: local harness turns record token heat against workspace epochs."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import token_heat

ENV = "UC_TOKEN_HEAT"
THRESHOLD_ENV = "UC_TOKEN_HEAT_THRESHOLD"


class _Report:
    def __init__(self, samples: list[tuple[str, str, str, int]], threshold: float) -> None:
        self.samples = len(samples)
        self.heat_tokens = sum(
            tokens for _tool, before, after, tokens in samples if before == after
        )
        self.free_energy_tokens = sum(
            tokens for _tool, before, after, tokens in samples if before != after
        )
        total = self.heat_tokens + self.free_energy_tokens
        self.heat_ratio = self.heat_tokens / total if total else 0.0
        self.free_energy_ratio = self.free_energy_tokens / total if total else 0.0
        self.threshold = threshold
        self.breach = total > 0 and self.heat_ratio > self.threshold


class _FakeTelemetry:
    def __init__(self, max_samples: int | None = None, threshold: float | None = None) -> None:
        self.threshold = 0.8 if threshold is None else float(threshold)
        self.samples: list[tuple[str, str, str, int]] = []

    def record(self, tool: str, before: str, after: str, tokens: int) -> None:
        if not tool or not before or not after or tokens <= 0:
            raise ValueError("invalid token heat sample")
        self.samples.append((tool, before, after, tokens))

    def report(self) -> _Report:
        return _Report(self.samples, self.threshold)

    def reset(self) -> None:
        self.samples.clear()


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyTokenHeatTelemetry = _FakeTelemetry  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(THRESHOLD_ENV, raising=False)


def test_flag_off_builds_no_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    assert token_heat.build_token_heat_tracker() is None


def test_unchanged_tree_records_heat_and_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    tracker = token_heat.build_token_heat_tracker()
    assert tracker is not None
    event = token_heat.record_heat_turn(
        tracker,
        ["read_file"],
        "epoch-a",
        "epoch-a",
        SimpleNamespace(completion_tokens=50),
        1,
    )
    assert event is not None
    assert event["event"] == "token_heat"
    assert event["tool"] == "read_file"
    assert event["tree_changed"] is False
    assert event["samples"] == 1
    assert event["heat_tokens"] == 50
    assert event["heat_ratio"] == 1.0
    assert event["breach"] is True
    summary = tracker.summary()
    assert summary is not None
    assert summary["samples"] == 1
    assert summary["breach"] is True


def test_changed_tree_records_free_energy_without_breach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(THRESHOLD_ENV, "0.5")
    _install_fake_core(monkeypatch)
    tracker = token_heat.build_token_heat_tracker()
    assert tracker is not None
    event = token_heat.record_heat_turn(
        tracker,
        ["write_file", "run_command"],
        "epoch-a",
        "epoch-b",
        SimpleNamespace(completion_tokens=30),
        2,
    )
    assert event is not None
    assert event["tool"] == "turn+write_file+run_command"
    assert event["tree_changed"] is True
    assert event["heat_tokens"] == 0
    assert event["free_energy_tokens"] == 30
    assert event["heat_ratio"] == 0.0
    assert event["breach"] is False
    assert tracker.summary() is not None


def test_missing_usage_or_epoch_skips_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    tracker = token_heat.build_token_heat_tracker()
    assert tracker is not None
    assert token_heat.record_heat_turn(tracker, ["read_file"], "", "b", None, 1) is None
    assert (
        token_heat.record_heat_turn(
            tracker,
            ["read_file"],
            "a",
            "b",
            SimpleNamespace(completion_tokens=0),
            1,
        )
        is None
    )


def test_pyo3_binding_aggregates_and_resets() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    telemetry_cls = getattr(core, "PyTokenHeatTelemetry", None)
    if telemetry_cls is None:
        pytest.skip("PyO3 token heat binding not built in this environment")
    telemetry = telemetry_cls(8, 0.8)
    telemetry.record("write_file", "tree-a", "tree-a", 100)
    telemetry.record("read_file", "tree-a", "tree-b", 20)
    report = telemetry.report()
    assert report.samples == 2
    assert report.heat_tokens == 100
    assert report.free_energy_tokens == 20
    assert abs(report.heat_ratio - (100 / 120)) < 1e-9
    assert report.breach is True
    telemetry.reset()
    assert telemetry.report().samples == 0
