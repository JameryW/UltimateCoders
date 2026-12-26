"""Continuous benchmark calibration over measured inference benchmark runs.

``UC_CONTINUOUS_BENCH`` enables the adapter. ``UC_CONTINUOUS_BENCH_SPEC_JSON``
supplies the benchmark budget identity and attribution labels:

    {
      "name": "swe-bench-lite",
      "version": "1",
      "budget": {
        "wall_clock_ms": 30000,
        "cpu_cores": 4,
        "memory_mb": 8192,
        "gpu_count": 0
      },
      "assumptions": ["fixed wall clock"],
      "model": "qwen3.5",
      "harness": "omp"
    }

``BenchmarkRunner.measure`` records one result per measured environment with
actual elapsed wall-clock time and a binary pass count from the measured
``BenchmarkResult.compile_success`` and ``correctness`` fields. The calibration
report is attached to ``BenchmarkResult.statistics["continuous_bench"]``.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

__all__ = [
    "CONTINUOUS_BENCH_ENV",
    "CONTINUOUS_BENCH_SPEC_ENV",
    "ContinuousBenchAdapter",
    "build_continuous_bench_adapter",
    "continuous_bench_enabled",
]

logger = logging.getLogger(__name__)

CONTINUOUS_BENCH_ENV = "UC_CONTINUOUS_BENCH"
CONTINUOUS_BENCH_SPEC_ENV = "UC_CONTINUOUS_BENCH_SPEC_JSON"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def continuous_bench_enabled() -> bool:
    return os.environ.get(CONTINUOUS_BENCH_ENV, "").strip().lower() in _TRUTHY


def _bench_class() -> object | None:
    try:
        from ultimate_agents._uc_core import PyContinuousBench
    except (ImportError, AttributeError, OSError):
        return None
    return PyContinuousBench


def _parse_config(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    name = str(data.get("name", "")).strip()
    version = str(data.get("version", "")).strip()
    model = str(data.get("model", "")).strip()
    harness = str(data.get("harness", "")).strip()
    if not name or not version or not model or not harness:
        raise ValueError("config needs name, version, model, and harness")
    budget = data.get("budget")
    if not isinstance(budget, dict):
        raise ValueError("config needs a budget object")
    wall = int(budget.get("wall_clock_ms", 0))
    memory = int(budget.get("memory_mb", 0))
    gpu = int(budget.get("gpu_count", 0))
    cpu = float(budget.get("cpu_cores", 0.0))
    if wall <= 0 or memory <= 0 or gpu < 0 or cpu <= 0:
        raise ValueError("budget values must be positive (gpu_count non-negative)")
    assumptions_raw = data.get("assumptions", [])
    if not isinstance(assumptions_raw, list):
        raise ValueError("assumptions must be a list")
    return {
        "name": name,
        "version": version,
        "model": model,
        "harness": harness,
        "wall_clock_ms": wall,
        "cpu_cores": cpu,
        "memory_mb": memory,
        "gpu_count": gpu,
        "assumptions": [str(item) for item in assumptions_raw],
    }


class ContinuousBenchAdapter:
    """Record measured BenchmarkRunner results into the Rust ledger."""

    def __init__(self, config: dict[str, Any], bench_class: object) -> None:
        self._name = config["name"]
        self._model = config["model"]
        self._harness = config["harness"]
        self._bench = bench_class()
        self._bench.register_spec(
            self._name,
            config["version"],
            config["wall_clock_ms"],
            config["cpu_cores"],
            config["memory_mb"],
            config["gpu_count"],
            list(config["assumptions"]),
        )
        self._fingerprint = str(self._bench.budget_fingerprint(self._name))

    def record_benchmark(
        self, result: Any, wall_clock_ms: int
    ) -> dict[str, Any] | None:
        """Record the measured compile/correctness outcome and calibrate."""

        passed = int(
            bool(getattr(result, "compile_success", False))
            and bool(getattr(result, "correctness", False))
        )
        total = 1
        elapsed_ms = max(1, int(wall_clock_ms))
        self._bench.record(
            self._name,
            self._model,
            self._harness,
            passed,
            total,
            elapsed_ms,
            self._fingerprint,
        )
        report = self._bench.calibrate(self._name)
        return {
            "spec_name": str(report.spec_name),
            "spec_version": str(report.spec_version),
            "budget_fingerprint": str(report.budget_fingerprint),
            "result_count": int(report.result_count),
            "mismatched_results": int(report.mismatched_results),
            "mean_score": float(report.mean_score),
            "passed": passed,
            "total": total,
            "wall_clock_ms": elapsed_ms,
        }


def build_continuous_bench_adapter() -> ContinuousBenchAdapter | None:
    """Build the adapter only when enabled with a usable spec and binding."""

    if not continuous_bench_enabled():
        return None
    raw = os.environ.get(CONTINUOUS_BENCH_SPEC_ENV, "").strip()
    if not raw:
        logger.warning("UC_CONTINUOUS_BENCH is set but the spec JSON is missing")
        return None
    bench_class = _bench_class()
    if bench_class is None:
        logger.warning("PyContinuousBench is unavailable; continuous calibration is off")
        return None
    try:
        config = _parse_config(raw)
        return ContinuousBenchAdapter(config, bench_class)
    except Exception as exc:
        logger.warning("invalid continuous benchmark config: %s", exc)
        return None
