"""TokenCast budget forecasting from real local-harness provider usage.

The Rust ``TokenCastBudgeter`` aggregates additive execution segments and
recommends a budget action.  This adapter observes provider-reported
``prompt_tokens`` and ``completion_tokens`` on each local-harness turn, projects
the remaining turns from that turn average, and emits an advisory decision.

``UC_TOKENCAST_BUDGETER`` is opt-in. ``UC_TOKENCAST_BUDGET_TOKENS`` overrides
the default 128,000-token budget. When the PyO3 binding is unavailable the
tracker is disabled and the harness keeps its legacy behavior.
"""

from __future__ import annotations

import logging
import os
from typing import Any

__all__ = [
    "DEFAULT_BUDGET_TOKENS",
    "TOKEN_CAST_BUDGET_ENV",
    "TOKEN_CAST_ENV",
    "TokenCastTracker",
    "build_token_cast_tracker",
    "observe_turn_usage",
    "token_cast_budget_tokens",
    "token_cast_enabled",
]

logger = logging.getLogger(__name__)

TOKEN_CAST_ENV = "UC_TOKENCAST_BUDGETER"
TOKEN_CAST_BUDGET_ENV = "UC_TOKENCAST_BUDGET_TOKENS"
DEFAULT_BUDGET_TOKENS = 128_000
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def token_cast_enabled() -> bool:
    """Whether the local harness should emit TokenCast forecasts."""

    return os.environ.get(TOKEN_CAST_ENV, "").strip().lower() in _TRUTHY


def token_cast_budget_tokens() -> int:
    """Configured TokenCast budget with a bounded positive range."""

    try:
        value = int(os.environ.get(TOKEN_CAST_BUDGET_ENV, str(DEFAULT_BUDGET_TOKENS)))
    except (TypeError, ValueError):
        value = DEFAULT_BUDGET_TOKENS
    return max(1, min(10_000_000, value))


def _budgeter_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyTokenCastBudgeter
    except (ImportError, AttributeError, OSError):
        return None
    return PyTokenCastBudgeter


class TokenCastTracker:
    """Feed observed turn usage into TokenCast and retain the last decision."""

    def __init__(self, budget_tokens: int | None = None) -> None:
        self.budget_tokens = budget_tokens or token_cast_budget_tokens()
        budgeter_class = _budgeter_class()
        self.available = budgeter_class is not None
        self._budgeter = budgeter_class() if budgeter_class is not None else None
        self._observed: list[tuple[int, int, float]] = []
        self.last_decision: dict[str, Any] | None = None

    def observe_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        max_turns: int | None = None,
        turns: int = 0,
    ) -> dict[str, Any] | None:
        """Observe one provider-reported turn and return the updated forecast."""

        if self._budgeter is None:
            return None
        prompt = max(0, int(prompt_tokens))
        completion = max(0, int(completion_tokens))
        if prompt + completion <= 0:
            return None
        direct = completion
        context_growth = prompt
        multiplier = 1.0
        if not self._budgeter.observe(direct, context_growth, multiplier):
            return None
        self._observed.append((direct, context_growth, multiplier))
        remaining: list[tuple[int, int, float]] = []
        if (
            isinstance(max_turns, int)
            and max_turns > 0
            and turns >= 0
            and self._observed
        ):
            remaining_turns = max(0, max_turns - turns)
            if remaining_turns > 0:
                direct_avg = round(
                    sum(item[0] for item in self._observed) / len(self._observed)
                )
                growth_avg = round(
                    sum(item[1] for item in self._observed) / len(self._observed)
                )
                remaining = [(direct_avg, growth_avg, 1.0)] * remaining_turns
        progress = (
            max(0.0, min(1.0, float(turns) / float(max_turns)))
            if isinstance(max_turns, int) and max_turns > 0
            else 0.0
        )
        decision = self._budgeter.decide(remaining, self.budget_tokens, progress)
        forecast = decision.forecast
        self.last_decision = {
            "budget_tokens": self.budget_tokens,
            "progress": round(progress, 4),
            "observed_segments": int(forecast.observed_segments),
            "observed_tokens": round(float(forecast.observed_tokens), 2),
            "remaining_segments": int(forecast.remaining_segments),
            "remaining_tokens": round(float(forecast.remaining_tokens), 2),
            "predicted_total": round(float(forecast.predicted_total), 2),
            "headroom": round(float(decision.headroom), 2),
            "action": str(decision.action),
        }
        return dict(self.last_decision)

    def summary(self) -> dict[str, Any] | None:
        """Return the most recent decision for the final harness envelope."""

        return dict(self.last_decision) if self.last_decision is not None else None


def build_token_cast_tracker() -> TokenCastTracker | None:
    """Create the tracker only when the flag and the Rust binding exist."""

    if not token_cast_enabled():
        return None
    tracker = TokenCastTracker()
    if not tracker.available:
        logger.debug("PyTokenCastBudgeter is unavailable; TokenCast harness forecast is off")
        return None
    return tracker


def observe_turn_usage(
    tracker: TokenCastTracker | None,
    usage: Any,
    max_turns: int | None,
    turns: int,
) -> dict[str, Any] | None:
    """Extract provider-reported usage fields and feed the tracker."""

    if tracker is None or usage is None:
        return None
    try:
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
    except (TypeError, ValueError):
        return None
    return tracker.observe_usage(prompt, completion, max_turns=max_turns, turns=turns)
