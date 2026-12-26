"""Token heat telemetry from real local-harness turns and workspace epochs.

The Rust ``TokenHeatTelemetry`` records how many model text tokens were spent
on a turn whose tool calls left the git-derived workspace epoch unchanged
versus turns that changed it.  This adapter consumes provider-reported
``completion_tokens`` and ``snapshot_workspace`` epochs; with no provider
usage or no git workspace it does not guess a sample.

``UC_TOKEN_HEAT`` is opt-in. ``UC_TOKEN_HEAT_THRESHOLD`` changes the breach
threshold (default 0.8) and ``UC_TOKEN_HEAT_MAX_SAMPLES`` bounds retention.
"""

from __future__ import annotations

import logging
import os
from typing import Any

__all__ = [
    "DEFAULT_MAX_SAMPLES",
    "DEFAULT_THRESHOLD",
    "TOKEN_HEAT_ENV",
    "TOKEN_HEAT_MAX_SAMPLES_ENV",
    "TOKEN_HEAT_THRESHOLD_ENV",
    "TokenHeatTracker",
    "build_token_heat_tracker",
    "record_heat_turn",
    "token_heat_enabled",
]

logger = logging.getLogger(__name__)

TOKEN_HEAT_ENV = "UC_TOKEN_HEAT"
TOKEN_HEAT_THRESHOLD_ENV = "UC_TOKEN_HEAT_THRESHOLD"
TOKEN_HEAT_MAX_SAMPLES_ENV = "UC_TOKEN_HEAT_MAX_SAMPLES"
DEFAULT_THRESHOLD = 0.8
DEFAULT_MAX_SAMPLES = 4096
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def token_heat_enabled() -> bool:
    """Whether the local harness records token heat samples."""

    return os.environ.get(TOKEN_HEAT_ENV, "").strip().lower() in _TRUTHY


def _threshold_value() -> float:
    try:
        value = float(os.environ.get(TOKEN_HEAT_THRESHOLD_ENV, str(DEFAULT_THRESHOLD)))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD
    return value if 0.0 <= value <= 1.0 else DEFAULT_THRESHOLD


def _max_samples_value() -> int:
    try:
        value = int(os.environ.get(TOKEN_HEAT_MAX_SAMPLES_ENV, str(DEFAULT_MAX_SAMPLES)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_SAMPLES
    return max(1, min(65536, value))


def _telemetry_class() -> object | None:
    try:
        from ultimate_agents._uc_core import PyTokenHeatTelemetry
    except (ImportError, AttributeError, OSError):
        return None
    return PyTokenHeatTelemetry


class TokenHeatTracker:
    """Record one bounded heat sample per tool-bearing harness turn."""

    def __init__(self, max_samples: int | None = None, threshold: float | None = None) -> None:
        telemetry_class = _telemetry_class()
        self.available = telemetry_class is not None
        self._telemetry = (
            telemetry_class(
                max_samples or _max_samples_value(),
                threshold if threshold is not None else _threshold_value(),
            )
            if telemetry_class is not None
            else None
        )
        self.latest_event: dict[str, Any] | None = None

    def record_turn(
        self,
        tool_names: list[str],
        tree_before: str,
        tree_after: str,
        completion_tokens: int,
        turn: int,
    ) -> dict[str, Any] | None:
        """Record one tool-bearing turn when actual usage and epochs exist."""

        if self._telemetry is None:
            return None
        if not tree_before or not tree_after:
            return None
        tokens = max(0, int(completion_tokens))
        if tokens <= 0:
            return None
        names = [str(name).strip() for name in tool_names if str(name).strip()]
        if not names:
            return None
        label = names[0] if len(names) == 1 else ("turn+" + "+".join(names))[:120]
        try:
            self._telemetry.record(label, tree_before, tree_after, tokens)
        except Exception as exc:
            logger.debug("token heat sample rejected: %s", exc)
            return None
        report = self._telemetry.report()
        event = {
            "event": "token_heat",
            "turn": int(turn),
            "tool": label,
            "tokens": tokens,
            "tree_changed": tree_before != tree_after,
            "samples": int(report.samples),
            "heat_tokens": int(report.heat_tokens),
            "free_energy_tokens": int(report.free_energy_tokens),
            "heat_ratio": round(float(report.heat_ratio), 6),
            "free_energy_ratio": round(float(report.free_energy_ratio), 6),
            "threshold": round(float(report.threshold), 6),
            "breach": bool(report.breach),
        }
        self.latest_event = event
        return dict(event)

    def summary(self) -> dict[str, Any] | None:
        """Current bounded report for the final harness envelope."""

        if self._telemetry is None:
            return None
        report = self._telemetry.report()
        return {
            "samples": int(report.samples),
            "heat_tokens": int(report.heat_tokens),
            "free_energy_tokens": int(report.free_energy_tokens),
            "heat_ratio": round(float(report.heat_ratio), 6),
            "free_energy_ratio": round(float(report.free_energy_ratio), 6),
            "threshold": round(float(report.threshold), 6),
            "breach": bool(report.breach),
        }

    def reset(self) -> None:
        if self._telemetry is not None:
            self._telemetry.reset()
        self.latest_event = None


def build_token_heat_tracker() -> TokenHeatTracker | None:
    """Create the tracker only when the flag and the Rust binding exist."""

    if not token_heat_enabled():
        return None
    tracker = TokenHeatTracker()
    if not tracker.available:
        logger.debug("PyTokenHeatTelemetry is unavailable; token heat telemetry is off")
        return None
    return tracker


def record_heat_turn(
    tracker: TokenHeatTracker | None,
    tool_names: list[str],
    tree_before: str,
    tree_after: str,
    usage: Any,
    turn: int,
) -> dict[str, Any] | None:
    """Extract provider completion tokens and record the turn's heat sample."""

    if tracker is None or usage is None:
        return None
    try:
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
    except (TypeError, ValueError):
        return None
    return tracker.record_turn(tool_names, tree_before, tree_after, completion, turn)
