"""V21 #90: measured inference benchmark runs feed ContinuousBench calibration."""

from __future__ import annotations

import json
import sys
import types
from time import perf_counter
from types import SimpleNamespace

import pytest
from ultimate_coders.inference import benchmark, continuous_bench
from ultimate_coders.inference.models import BenchmarkResult

ENV = continuous_bench.CONTINUOUS_BENCH_ENV
SPEC_ENV = continuous_bench.CONTINUOUS_BENCH_SPEC_ENV


class _Report:
    def __init__(
        self,
        name: str,
        version: str,
        fingerprint: str,
        count: int,
        mismatched: int,
        mean: float,
    ) -> None:
        self.spec_name = name
        self.spec_version = version
        self.budget_fingerprint = fingerprint
        self.result_count = count
        self.mismatched_results = mismatched
        self.mean_score = mean


class _FakeBench:
    def __init__(self, max_specs: int | None = None, max_results: int | None = None) -> None:
        self.specs: dict[str, tuple] = {}
        self.results: list[tuple] = []

    def register_spec(
        self,
        name: str,
        version: str,
        wall_clock_ms: int,
        cpu_cores: float,
        memory_mb: int,
        gpu_count: int,
        assumptions: list[str],
    ) -> None:
        self.specs[name] = (
            version,
            wall_clock_ms,
            cpu_cores,
            memory_mb,
            gpu_count,
            assumptions,
        )

    def budget_fingerprint(self, name: str) -> str:
        if name not in self.specs:
            raise ValueError("unknown spec")
        version, wall, cpu, memory, gpu, _assumptions = self.specs[name]
        return f"{name}:{version}:{wall}:{cpu}:{memory}:{gpu}"

    def record(
        self,
        name: str,
        model: str,
        harness: str,
        passed: int,
        total: int,
        wall_clock_ms: int,
        fingerprint: str,
    ) -> None:
        if fingerprint != self.budget_fingerprint(name):
            raise ValueError("budget fingerprint mismatch")
        self.results.append((name, model, harness, passed, total, wall_clock_ms, fingerprint))

    def calibrate(self, name: str) -> _Report:
        if name not in self.specs:
            raise ValueError("unknown spec")
        fingerprint = self.budget_fingerprint(name)
        matching = [row for row in self.results if row[0] == name and row[6] == fingerprint]
        mismatched = sum(
            1 for row in self.results if row[0] == name and row[6] != fingerprint
        )
        mean = (
            sum(row[3] / row[4] for row in matching) / len(matching) if matching else 0.0
        )
        version = self.specs[name][0]
        return _Report(name, version, fingerprint, len(matching), mismatched, mean)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyContinuousBench = _FakeBench  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(SPEC_ENV, raising=False)


def _spec_json() -> str:
    return json.dumps(
        {
            "name": "swe-lite",
            "version": "1",
            "budget": {
                "wall_clock_ms": 30000,
                "cpu_cores": 4,
                "memory_mb": 8192,
                "gpu_count": 0,
            },
            "assumptions": ["fixed wall clock"],
            "model": "qwen3.5",
            "harness": "omp",
        }
    )


def test_flag_off_builds_no_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    assert continuous_bench.build_continuous_bench_adapter() is None


def test_records_measured_compile_and_correctness_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(SPEC_ENV, _spec_json())
    _install_fake_core(monkeypatch)
    adapter = continuous_bench.build_continuous_bench_adapter()
    assert adapter is not None
    passed = SimpleNamespace(compile_success=True, correctness=True)
    report = adapter.record_benchmark(passed, 123)
    assert report is not None
    assert report["spec_name"] == "swe-lite"
    assert report["spec_version"] == "1"
    assert report["budget_fingerprint"] == "swe-lite:1:30000:4.0:8192:0"
    assert report["result_count"] == 1
    assert report["mismatched_results"] == 0
    assert report["mean_score"] == 1.0
    assert report["passed"] == 1
    assert report["total"] == 1
    assert report["wall_clock_ms"] == 123
    failed = adapter.record_benchmark(
        SimpleNamespace(compile_success=False, correctness=True), 80
    )
    assert failed is not None
    assert failed["result_count"] == 2
    assert failed["mean_score"] == 0.5


def test_benchmark_runner_attaches_calibration_to_result_statistics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(SPEC_ENV, _spec_json())
    _install_fake_core(monkeypatch)
    runner = object.__new__(benchmark.BenchmarkRunner)
    runner._continuous_bench = continuous_bench.build_continuous_bench_adapter()
    result = BenchmarkResult(
        workload_id="swe-lite",
        correctness=True,
        compile_success=True,
        statistics={"existing": 1},
    )
    calibrated = runner._calibrate_result(result, perf_counter() - 0.01)
    assert calibrated.statistics["existing"] == 1
    report = calibrated.statistics["continuous_bench"]
    assert report["passed"] == 1 and report["total"] == 1
    assert report["wall_clock_ms"] >= 1


def test_invalid_spec_disables_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    assert continuous_bench.build_continuous_bench_adapter() is None
    monkeypatch.setenv(SPEC_ENV, "{bad-json")
    assert continuous_bench.build_continuous_bench_adapter() is None


def test_pyo3_binding_fingerprints_records_and_calibrates() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    bench_cls = getattr(core, "PyContinuousBench", None)
    if bench_cls is None:
        pytest.skip("PyO3 ContinuousBench binding not built in this environment")
    bench = bench_cls()
    bench.register_spec(
        "swe-lite",
        "1",
        30000,
        4.0,
        8192,
        0,
        ["fixed wall clock"],
    )
    fingerprint = bench.budget_fingerprint("swe-lite")
    assert len(fingerprint) == 64
    bench.record("swe-lite", "m", "h", 8, 10, 12000, fingerprint)
    bench.record("swe-lite", "m", "h", 6, 10, 13000, fingerprint)
    report = bench.calibrate("swe-lite")
    assert report.result_count == 2
    assert report.mismatched_results == 0
    assert abs(report.mean_score - 0.7) < 1e-9
    assert bench.result_count() == 2
    with pytest.raises(ValueError):
        bench.record("swe-lite", "m", "h", 1, 1, 1, "wrong")
