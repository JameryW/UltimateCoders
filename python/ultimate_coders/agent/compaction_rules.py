"""Compaction-immune mandate rules for the local harness (#122).

The Rust ``CompactionRuleGuard`` keeps hard governance rules outside the
AutoCompact summary and re-checks them at the tool boundary.  This adapter
loads an opt-in JSON rule set from ``UC_COMPACTION_RULES_JSON``; it never
executes a tool or edits a rule.

``UC_COMPACTION_RULE_GUARD`` enables the guard.  The JSON value is either a
list of rules or an object with a ``rules`` list:

    [{"id": "no-ci", "statement": "Never modify CI workflows",
      "forbidden_actions": [], "protected_paths": [".github/workflows"]}]

A malformed rule set is a configuration error: the guard is disabled with a
warning rather than partially applying rules.
"""

from __future__ import annotations

import json
import logging
import os

__all__ = [
    "COMPACTION_RULES_JSON_ENV",
    "COMPACTION_RULE_GUARD_ENV",
    "build_rule_guard",
    "compaction_rules_enabled",
    "compaction_rule_guard_enabled",
]

logger = logging.getLogger(__name__)

COMPACTION_RULE_GUARD_ENV = "UC_COMPACTION_RULE_GUARD"
COMPACTION_RULES_JSON_ENV = "UC_COMPACTION_RULES_JSON"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def compaction_rule_guard_enabled() -> bool:
    """Return whether the mandate guard is enabled."""

    return os.environ.get(COMPACTION_RULE_GUARD_ENV, "").strip().lower() in _TRUTHY


def compaction_rules_enabled() -> bool:
    """Wiring-registry alias for the module's flag helper."""

    return compaction_rule_guard_enabled()


def _rust_guard_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyCompactionRuleGuard
    except (ImportError, AttributeError, OSError):
        return None
    return PyCompactionRuleGuard


def _rule_list(raw: object) -> list[dict[str, object]]:
    if isinstance(raw, dict):
        raw = raw.get("rules", [])
    if not isinstance(raw, list):
        raise ValueError("rules must be a JSON list or an object with a rules list")
    rules: list[dict[str, object]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("each rule must be a JSON object")
        rules.append(entry)
    return rules


def build_rule_guard() -> object | None:
    """Build the Rust guard from the opt-in JSON rule set, or return None."""

    if not compaction_rule_guard_enabled():
        return None
    raw = os.environ.get(COMPACTION_RULES_JSON_ENV, "").strip()
    if not raw:
        logger.warning("UC_COMPACTION_RULE_GUARD is set but no rule JSON was provided")
        return None
    try:
        rules = _rule_list(json.loads(raw))
    except (ValueError, TypeError) as exc:
        logger.warning("invalid UC_COMPACTION_RULES_JSON; guard disabled: %s", exc)
        return None
    guard_class = _rust_guard_class()
    if guard_class is None:
        logger.debug("PyCompactionRuleGuard is unavailable; mandate guard is off")
        return None
    try:
        guard = guard_class(len(rules) or None)
        for entry in rules:
            guard.add_rule(
                str(entry.get("id") or ""),
                str(entry.get("statement") or ""),
                [str(value) for value in entry.get("forbidden_actions", [])],
                [str(value) for value in entry.get("protected_paths", [])],
            )
    except (ValueError, TypeError) as exc:
        logger.warning("invalid compaction mandate rule; guard disabled: %s", exc)
        return None
    return guard
