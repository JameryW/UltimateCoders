"""PRISM role-privilege minimization for the local harness tool loop.

The Rust minimizer drops tools whose causal necessity is below the configured
threshold unless the task marks them required.  This adapter builds the kept
tool set from a caller-supplied role policy and checks each real tool call.

``UC_PRISM_AGENTCAP`` enables the check.  ``UC_PRISM_AGENTCAP_POLICY_JSON``
supplies ``role`` plus ``privileges`` entries with ``tool``, optional
``required``, ``necessity``, and ``blast_radius``; optional ``threshold``
overrides the minimizer threshold.  With ``UC_PRISM_AGENTCAP_ENFORCE`` unset,
removed/unlisted calls are reported but still execute; with it set they are
blocked before dispatch.  An optional ``capability`` object in the policy
(``session_id``, ``budget``, ``ttl_seconds``, optional ``budget_by_tool``)
issues root tokens for kept tools and verifies a budgeted child token per call;
expiry, revocation, or exhaustion follows the same audit/block mode.
"""

from __future__ import annotations

import json
import logging
import os
import time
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

    def __init__(
        self,
        role: str,
        kept: list[str],
        removed: list[str],
        enforce: bool,
        capability: dict[str, Any] | None = None,
    ) -> None:
        self.role = role
        self.kept = tuple(kept)
        self.removed = tuple(removed)
        self.enforce = enforce
        self._kept_set = set(kept)
        self.checked = 0
        self.flagged = 0
        self.blocked = 0
        self.capability_denied = 0
        self._session = ""
        self._budgets: dict[str, int] = {}
        self._used: dict[str, int] = {tool: 0 for tool in kept}
        self._tokens: dict[str, Any] = {}
        self._issuer: Any = None
        self._verifier: Any = None
        self._token_class: Any = None
        if capability is not None:
            self._session = str(capability["session_id"])
            budget_by_tool = dict(capability.get("budget_by_tool") or {})
            default_budget = int(capability["budget"])
            ttl_seconds = int(capability["ttl_seconds"])
            now = int(time.time())
            (
                self._token_class,
                self._issuer,
                self._verifier,
            ) = _capability_classes()
            for tool in kept:
                budget = int(budget_by_tool.get(tool, default_budget))
                self._budgets[tool] = budget
                self._tokens[tool] = self._token_class(
                    f"root:{role}:{tool}",
                    self._session,
                    tool,
                    budget,
                    ttl_seconds,
                    now,
                )

    def _authorize_capability(self, tool_name: str) -> str | None:
        parent = self._tokens.get(tool_name)
        if parent is None:
            return "no capability token for tool"
        now = int(time.time())
        used = self._used.get(tool_name, 0)
        remaining = self._budgets.get(tool_name, 0) - used
        if remaining <= 0:
            return "capability budget exhausted"
        ttl_remaining = max(0, int(parent.expires_at) - now)
        child_ttl = min(ttl_remaining, int(parent.ttl_seconds))
        try:
            child = self._issuer.issue(
                parent,
                f"call:{tool_name}:{used + 1}",
                remaining,
                child_ttl,
                now,
            )
            self._verifier.verify(child, self._session, tool_name, now, 1)
        except Exception as exc:
            return str(exc) or type(exc).__name__
        self._used[tool_name] = used + 1
        return None

    def revoke(self, tool_name: str) -> bool:
        """Revoke the root capability token for one kept tool."""

        token = self._tokens.get(tool_name)
        if token is None:
            return False
        token.revoke()
        return True

    def check(self, tool_name: str) -> tuple[str | None, dict[str, Any] | None]:
        """Return `(block_message, event)` for one attempted tool call."""

        self.checked += 1
        if tool_name in self._kept_set:
            if not self._session:
                return None, None
            capability_error = self._authorize_capability(tool_name)
            if capability_error is None:
                return None, None
            self.flagged += 1
            self.capability_denied += 1
            event = {
                "event": "prism_agentcap",
                "role": self.role,
                "tool": tool_name,
                "decision": "blocked" if self.enforce else "flagged",
                "capability_error": capability_error[:200],
                "capability_remaining": max(
                    0, self._budgets.get(tool_name, 0) - self._used.get(tool_name, 0)
                ),
            }
            if not self.enforce:
                return None, event
            self.blocked += 1
            return (
                f"Blocked by PRISM capability token: {capability_error}"[:500],
                event,
            )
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
            "capability_enabled": bool(self._session),
            "capability_session": self._session,
            "capability_budgets": dict(self._budgets),
            "capability_used": dict(self._used),
            "capability_denied": self.capability_denied,
        }


def _minimizer_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyPrismMinimizer
    except (ImportError, AttributeError, OSError):
        return None
    return PyPrismMinimizer


def _capability_classes() -> tuple[Any, Any, Any]:
    from ultimate_coders._uc_core import (
        PyAgentCapVerifier,
        PyCapabilityIssuer,
        PyCapabilityToken,
    )

    return PyCapabilityToken, PyCapabilityIssuer, PyAgentCapVerifier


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
        capability_raw = policy.get("capability")
        capability = None
        if capability_raw is not None:
            if not isinstance(capability_raw, dict):
                raise ValueError("capability must be an object")
            session_id = str(capability_raw.get("session_id", "")).strip()
            if not session_id:
                raise ValueError("capability needs a session_id")
            budget = int(capability_raw.get("budget", 1))
            if budget <= 0:
                raise ValueError("capability budget must be positive")
            ttl_seconds = int(capability_raw.get("ttl_seconds", 300))
            if ttl_seconds <= 0:
                raise ValueError("capability ttl_seconds must be positive")
            budget_by_tool_raw = capability_raw.get("budget_by_tool", {})
            if not isinstance(budget_by_tool_raw, dict):
                raise ValueError("capability budget_by_tool must be an object")
            budget_by_tool = {}
            for tool, amount in budget_by_tool_raw.items():
                parsed = int(amount)
                if parsed <= 0:
                    raise ValueError("capability per-tool budget must be positive")
                budget_by_tool[str(tool)] = parsed
            capability = {
                "session_id": session_id,
                "budget": budget,
                "ttl_seconds": ttl_seconds,
                "budget_by_tool": budget_by_tool,
            }
        return PrismAgentGate(
            str(minimized.role),
            [str(tool) for tool in minimized.kept],
            [str(tool) for tool in minimized.removed],
            enforce,
            capability,
        )
    except Exception as exc:
        logger.warning("invalid PRISM agentcap policy: %s", exc)
        return None
