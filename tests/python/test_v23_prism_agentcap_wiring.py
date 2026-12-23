"""V23 #99: local harness checks tool calls against minimized PRISM privileges."""

from __future__ import annotations

import json
import sys
import types

import pytest
from ultimate_coders.agent import prism_agentcap

ENV = prism_agentcap.PRISM_AGENTCAP_ENV
POLICY_ENV = prism_agentcap.PRISM_AGENTCAP_POLICY_ENV
ENFORCE = prism_agentcap.PRISM_AGENTCAP_ENFORCE_ENV


class _Minimized:
    def __init__(self, role: str, privileges: list[tuple]) -> None:
        self.role = role
        self.kept = [
            tool
            for tool, required, necessity, _blast in privileges
            if required or necessity >= 0.5
        ]
        self.removed = [
            tool
            for tool, required, necessity, _blast in privileges
            if not (required or necessity >= 0.5)
        ]
        total = len(privileges)
        self.compression_ratio = len(self.removed) / total if total else 0.0
        kept_set = set(self.kept)
        self.blast_radius = max(
            (blast for tool, _required, _necessity, blast in privileges if tool in kept_set),
            default=0.0,
        )


class _FakeMinimizer:
    def __init__(self, necessity_threshold: float | None = None) -> None:
        self.threshold = 0.5 if necessity_threshold is None else necessity_threshold

    def minimize(self, role: str, privileges: list[tuple]) -> _Minimized:
        return _Minimized(role, privileges)


class _FakeCapabilityToken:
    def __init__(
        self,
        token_id: str,
        session_id: str,
        tool: str,
        budget: int,
        ttl_seconds: int,
        now: int,
    ) -> None:
        self.token_id = token_id
        self.session_id = session_id
        self.tool = tool
        self.budget = budget
        self.ttl_seconds = ttl_seconds
        self.issued_at = now
        self.expires_at = now + ttl_seconds
        self.revoked = False

    def revoke(self) -> None:
        self.revoked = True


class _FakeCapabilityIssuer:
    @staticmethod
    def issue(
        parent: _FakeCapabilityToken,
        token_id: str,
        budget: int,
        ttl_seconds: int,
        now: int,
    ) -> _FakeCapabilityToken:
        if parent.revoked:
            raise ValueError("revoked")
        if budget > parent.budget:
            raise ValueError("budget exceeded")
        if ttl_seconds > parent.ttl_seconds:
            raise ValueError("ttl exceeded")
        child = _FakeCapabilityToken(
            token_id, parent.session_id, parent.tool, budget, ttl_seconds, now
        )
        return child


class _FakeCapabilityVerifier:
    @staticmethod
    def verify(
        token: _FakeCapabilityToken,
        session_id: str,
        tool: str,
        now: int,
        requested_budget: int,
    ) -> None:
        if token.revoked:
            raise ValueError("revoked")
        if now >= token.expires_at:
            raise ValueError("expired")
        if token.session_id != session_id:
            raise ValueError("session mismatch")
        if token.tool != tool:
            raise ValueError("tool mismatch")
        if requested_budget > token.budget:
            raise ValueError("requested budget exceeded")


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyPrismMinimizer = _FakeMinimizer  # type: ignore[attr-defined]
    module.PyCapabilityToken = _FakeCapabilityToken  # type: ignore[attr-defined]
    module.PyCapabilityIssuer = _FakeCapabilityIssuer  # type: ignore[attr-defined]
    module.PyAgentCapVerifier = _FakeCapabilityVerifier  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(POLICY_ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _policy() -> str:
    return json.dumps(
        {
            "role": "coder",
            "threshold": 0.5,
            "privileges": [
                {
                    "tool": "read_file",
                    "required": True,
                    "necessity": 0.0,
                    "blast_radius": 0.1,
                },
                {
                    "tool": "run_command",
                    "required": False,
                    "necessity": 0.1,
                    "blast_radius": 0.9,
                },
                {
                    "tool": "search_code",
                    "required": False,
                    "necessity": 0.9,
                    "blast_radius": 0.2,
                },
            ],
        }
    )


def test_flag_off_builds_no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    assert prism_agentcap.build_prism_agent_gate() is None


def test_minimized_policy_flags_removed_tool_in_audit_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(POLICY_ENV, _policy())
    _install_fake_core(monkeypatch)
    gate = prism_agentcap.build_prism_agent_gate()
    assert gate is not None
    assert gate.kept == ("read_file", "search_code")
    assert gate.removed == ("run_command",)
    block, event = gate.check("search_code")
    assert block is None and event is None
    block, event = gate.check("run_command")
    assert block is None
    assert event is not None
    assert event["decision"] == "flagged"
    assert event["declared_removed"] is True
    assert event["unlisted"] is False
    summary = gate.summary()
    assert summary["checked"] == 2
    assert summary["flagged"] == 1
    assert summary["blocked"] == 0


def test_enforce_blocks_removed_and_unlisted_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(POLICY_ENV, _policy())
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    gate = prism_agentcap.build_prism_agent_gate()
    assert gate is not None
    block, event = gate.check("run_command")
    assert block is not None and "declared unnecessary" in block
    assert event is not None and event["decision"] == "blocked"
    block, event = gate.check("delete_everything")
    assert block is not None and "not in role policy" in block
    assert event is not None and event["unlisted"] is True
    assert gate.summary()["blocked"] == 2


def test_invalid_or_missing_policy_disables_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    assert prism_agentcap.build_prism_agent_gate() is None
    monkeypatch.setenv(POLICY_ENV, "{not-json")
    assert prism_agentcap.build_prism_agent_gate() is None


def _capability_policy(budget: int = 2, ttl_seconds: int = 60) -> str:
    policy = json.loads(_policy())
    policy["capability"] = {
        "session_id": "session-1",
        "budget": budget,
        "ttl_seconds": ttl_seconds,
    }
    return json.dumps(policy)


def test_capability_tokens_consume_budget_and_enforce_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(POLICY_ENV, _capability_policy(budget=2, ttl_seconds=60))
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    monkeypatch.setattr(prism_agentcap.time, "time", lambda: 100.0)
    gate = prism_agentcap.build_prism_agent_gate()
    assert gate is not None
    assert gate.check("read_file") == (None, None)
    assert gate.check("read_file") == (None, None)
    block, event = gate.check("read_file")
    assert block is not None and "capability budget exhausted" in block
    assert event is not None and event["capability_error"] == "capability budget exhausted"
    summary = gate.summary()
    assert summary["capability_enabled"] is True
    assert summary["capability_session"] == "session-1"
    assert summary["capability_budgets"] == {"read_file": 2, "search_code": 2}
    assert summary["capability_used"]["read_file"] == 2
    assert summary["capability_denied"] == 1
    monkeypatch.setattr(prism_agentcap.time, "time", lambda: 1000.0)
    block, event = gate.check("search_code")
    assert block is not None and "expired" in block
    assert event is not None and event["capability_error"] == "expired"


def test_revoking_root_capability_blocks_kept_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(POLICY_ENV, _capability_policy())
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    monkeypatch.setattr(prism_agentcap.time, "time", lambda: 100.0)
    gate = prism_agentcap.build_prism_agent_gate()
    assert gate is not None
    assert gate.revoke("read_file") is True
    assert gate.revoke("run_command") is False
    block, event = gate.check("read_file")
    assert block is not None and "Blocked by PRISM capability token" in block
    assert event is not None and event["decision"] == "blocked"
    assert gate.summary()["blocked"] == 1


def test_pyo3_binding_minimizes_required_and_thresholded_privileges() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    minimizer_cls = getattr(core, "PyPrismMinimizer", None)
    if minimizer_cls is None:
        pytest.skip("PyO3 PRISM minimizer binding not built in this environment")
    minimized = minimizer_cls(0.5).minimize(
        "coder",
        [
            ("read", True, 0.0, 0.1),
            ("deploy", False, 0.1, 0.9),
            ("write", False, 0.9, 0.2),
        ],
    )
    assert minimized.role == "coder"
    assert minimized.kept == ["read", "write"]
    assert minimized.removed == ["deploy"]
    assert abs(minimized.compression_ratio - (1 / 3)) < 1e-9
    assert abs(minimized.blast_radius - 0.2) < 1e-9


def test_pyo3_capability_issuer_and_verifier() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    token_cls = getattr(core, "PyCapabilityToken", None)
    issuer_cls = getattr(core, "PyCapabilityIssuer", None)
    verifier_cls = getattr(core, "PyAgentCapVerifier", None)
    if token_cls is None or issuer_cls is None or verifier_cls is None:
        pytest.skip("PyO3 PRISM capability bindings not built in this environment")
    root = token_cls("root", "s1", "fs.read", 10, 60, 100)
    child = issuer_cls.issue(root, "child", 5, 30, 110)
    assert child.token_id == "child"
    assert child.budget == 5
    assert child.expires_at == 140
    verifier_cls.verify(child, "s1", "fs.read", 120, 5)
    with pytest.raises(ValueError):
        verifier_cls.verify(child, "s2", "fs.read", 120, 1)
    with pytest.raises(ValueError):
        verifier_cls.verify(child, "s1", "fs.read", 140, 1)
    with pytest.raises(ValueError):
        verifier_cls.verify(child, "s1", "fs.read", 120, 6)
    root.revoke()
    assert root.revoked is True
    with pytest.raises(ValueError):
        issuer_cls.issue(root, "grandchild", 1, 1, 120)
