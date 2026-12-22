"""PRISM role-privilege minimization for the local harness tool loop.

The Rust minimizer drops tools whose causal necessity is below the configured
threshold unless the task marks them required.  This adapter builds the kept
tool set from a caller-supplied role policy and checks each real tool call.

``UC_PRISM_AGENTCAP`` enables the check.  ``UC_PRISM_AGENTCAP_POLICY_JSON``
supplies ``role`` plus ``privileges`` entries with ``tool``, optional
``required``, ``necessity``, and ``blast_radius``; optional ``threshold``
overrides the minimizer threshold.  With ``UC_PRISM_AGENTCAP_ENFORCE`` unset,
removed/unlisted calls are reported but still execute; with it set they are
blocked before dispatch.  Capability-token issuance remains a Rust-side API.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

__all__ = [
    "PRISM_AGENTCAP_ENV",
    "PRISM_AGENTCAP_ENFORCE_ENV",
    "PRISM_AGENTCAP_POLICY_ENV",
    "PrismAgentGate",
    "build_prism_agent_gate",
    "prism_agentcap_enabled",
]

logger = logging.getLogger(__name__)

PRISM_AGENTCAP_ENV = "UC_PRISM_AGENTCAP"
PRISM_AGENTCAP_POLICY_ENV = "UC_PRISM_AGENTCAP_POLICY_JSON"
PRISM_AGENTCAP_ENFORCE_ENV = "UC_PRISM_AGENTCAP_ENFORCE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def prism_agentcap_enabled() -> bool:
    """Whether the local harness checks tool calls against a PRISM policy."""

    return os.environ.get(PRISM_AGENTCAP_ENV, "").strip().lower() in _TRUTHY


class PrismAgentGate:
    """Minimized role policy applied to actual tool names."""

    def __init__(self, role: str, kept: list[str], removed: list[str], enforce: bool) -> None:
        self.role = role
        self.kept = tuple(kept)
        self.removed = tuple(removed)
        self.enforce = enforce
        self._kept_set = set(kept)
        self.checked = 0
        self.flagged = 0
        self.blocked = 0

    def check(self, tool_name: str) -> tuple[str | None, dict[str, Any] | None]:
        """Return `(block_message, event)` for one attempted tool call."""

        self.checked += 1
        if tool_name in self._kept_set:
            return None, None
        declared_removed = tool_name in self.removed
        self.flagged += 1
        event = {
            "event": "prism_agentcap",
            "role": self.role,
            "tool": tool_name,
            "decision": "blocked" if self.enforce else "flagged",
            "declared_removed": declared_removed,
            "unlisted": not declared_removed,
            "kept_tools": list(self.kept[:16]),
            "removed_tools": list(self.removed[:16]),
        }
        if not self.enforce:
            return None, event
        self.blocked += 1
        reason = "declared unnecessary" if declared_removed else "not in role policy"
        return (
            f"Blocked by PRISM privilege policy: tool {tool_name} is {reason}",
            event,
        )

    def summary(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "kept_tools": list(self.kept),
            "removed_tools": list(self.removed),
            "enforce": self.enforce,
            "checked": self.checked,
            "flagged": self.flagged,
            "blocked": self.blocked,
        }


def _minimizer_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyPrismMinimizer
    except (ImportError, AttributeError, OSError):
        return None
    return PyPrismMinimizer


def build_prism_agent_gate() -> PrismAgentGate | None:
    """Build the gate only when the flag, binding, and policy are usable."""

    if not prism_agentcap_enabled():
        return None
    raw = os.environ.get(PRISM_AGENTCAP_POLICY_ENV, "").strip()
    if not raw:
        logger.warning("UC_PRISM_AGENTCAP is set but the policy JSON is missing")
        return None
    minimizer_class = _minimizer_class()
    if minimizer_class is None:
        logger.warning("PyPrismMinimizer is unavailable; PRISM tool gate is off")
        return None
    try:
        policy = json.loads(raw)
        if not isinstance(policy, dict):
            raise ValueError("policy must be a JSON object")
        role = str(policy.get("role", "")).strip()
        if not role:
            raise ValueError("policy needs a role")
        privileges_raw = policy.get("privileges")
        if not isinstance(privileges_raw, list) or not privileges_raw:
            raise ValueError("policy needs a non-empty privileges list")
        privileges = []
        for item in privileges_raw:
            if not isinstance(item, dict):
                raise ValueError("privilege must be an object")
            privileges.append(
                (
                    str(item.get("tool", "")),
                    bool(item.get("required")),
                    float(item.get("necessity", 0.0)),
                    float(item.get("blast_radius", 0.0)),
                )
            )
        threshold = policy.get("threshold")
        minimizer = minimizer_class(
            float(threshold) if isinstance(threshold, (int, float)) else None
        )
        minimized = minimizer.minimize(role, privileges)
        enforce = (
            os.environ.get(PRISM_AGENTCAP_ENFORCE_ENV, "").strip().lower()
            in _TRUTHY
        )
        return PrismAgentGate(
            str(minimized.role),
            [str(tool) for tool in minimized.kept],
            [str(tool) for tool in minimized.removed],
            enforce,
        )
    except Exception as exc:
        logger.warning("invalid PRISM agentcap policy: %s", exc)
        return None
