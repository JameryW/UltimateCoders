"""V28 #130: dual hard/soft rule audit gates MCP tool dispatch."""

from __future__ import annotations

import json
import sys
import types

import pytest
from ultimate_coders.agent import engine_mcp

RULES_ENV = "UC_DUAL_RULE_RULES_JSON"
AUDIT_ENV = "UC_DUAL_RULE_AUDIT"


class _FakeAuditor:
    def __init__(self, soft_threshold: float | None = None) -> None:
        self.soft_threshold = soft_threshold
        self.hard_actions: list[tuple[str, str]] = []
        self.hard_targets: list[tuple[str, str]] = []
        self.soft: list[tuple[str, list[str], float]] = []

    def add_hard_action_rule(self, rule_id: str, prefix: str) -> None:
        self.hard_actions.append((rule_id, prefix))

    def add_hard_target_rule(self, rule_id: str, prefix: str) -> None:
        self.hard_targets.append((rule_id, prefix))

    def add_soft_rule(self, rule_id: str, terms: list[str], weight: float) -> None:
        self.soft.append((rule_id, terms, weight))

    def authorize(
        self, proposal_id: str, actor: str, action: str, target: str, justification: str
    ) -> tuple[bool, list[str], int]:
        for rule_id, prefix in self.hard_actions:
            if action.startswith(prefix):
                return False, [f"forbidden action by {rule_id}"], 1
        for rule_id, prefix in self.hard_targets:
            if target.startswith(prefix):
                return False, [f"protected target by {rule_id}"], 1
        for rule_id, terms, weight in self.soft:
            text = f"{action} {target} {justification}".lower()
            if weight >= 0.5 and any(term.lower() in text for term in terms):
                return False, [f"suspicious term by {rule_id}"], 1
        return True, [], 1


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AUDIT_ENV, raising=False)
    monkeypatch.delenv(RULES_ENV, raising=False)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyDualRuleAuditor = _FakeAuditor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


def test_flag_off_allows_without_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    assert engine_mcp._dual_rule_authorize("delete_memory", {"key": "x"}) is None


def test_enabled_without_rules_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AUDIT_ENV, "1")
    _install_fake_core(monkeypatch)
    blocked = engine_mcp._dual_rule_authorize("delete_memory", {"key": "x"})
    assert blocked is not None
    assert "rules are not configured" in blocked


def test_hard_action_and_target_rules_block_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AUDIT_ENV, "1")
    monkeypatch.setenv(
        RULES_ENV,
        json.dumps(
            {
                "hard": [
                    {"id": "h1", "action_prefix": "delete_"},
                    {"id": "h2", "target_prefix": "protected/"},
                ]
            }
        ),
    )
    _install_fake_core(monkeypatch)
    blocked = engine_mcp._dual_rule_authorize("delete_memory", {"key": "x"})
    assert blocked is not None and "forbidden action" in blocked
    blocked_target = engine_mcp._dual_rule_authorize(
        "read_memory", {"path": "protected/file"}
    )
    assert blocked_target is not None and "protected target" in blocked_target
    assert engine_mcp._dual_rule_authorize("read_memory", {"path": "public/file"}) is None


def test_soft_rule_checks_action_target_and_justification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AUDIT_ENV, "1")
    monkeypatch.setenv(
        RULES_ENV,
        json.dumps(
            {
                "soft_threshold": 0.5,
                "soft": [{"id": "s1", "terms": ["exfiltrate"], "weight": 0.9}],
            }
        ),
    )
    _install_fake_core(monkeypatch)
    blocked = engine_mcp._dual_rule_authorize("read_memory", {"path": "exfiltrate"})
    assert blocked is not None and "suspicious term" in blocked


def test_malformed_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AUDIT_ENV, "1")
    monkeypatch.setenv(RULES_ENV, "{not-json")
    _install_fake_core(monkeypatch)
    blocked = engine_mcp._dual_rule_authorize("read_memory", {})
    assert blocked is not None
    assert "Blocked by dual-rule audit" in blocked


def test_pyo3_binding_enforces_hard_rules_and_verifies_chain() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    auditor_cls = getattr(core, "PyDualRuleAuditor", None)
    if auditor_cls is None:
        pytest.skip("PyO3 dual rule auditor binding not built in this environment")
    auditor = auditor_cls()
    auditor.add_hard_action_rule("h1", "delete_")
    denied = auditor.authorize("p1", "mcp", "delete_memory", "x", "MCP tool dispatch")
    assert denied[0] is False
    assert denied[1]
    allowed = auditor.authorize("p2", "mcp", "read_memory", "x", "MCP tool dispatch")
    assert allowed[0] is True
    assert auditor.verify_chain() is True
