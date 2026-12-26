"""V22 #95: the monitor firewall admits only structured worker evidence."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_agents.agent import worker as worker_module

ENV = "UC_MONITOR_FIREWALL"
ENFORCE = "UC_MONITOR_FIREWALL_ENFORCE"


class _Verdict:
    def __init__(
        self, required: list[str], evidence: list[tuple[str, str]], free_text: str
    ) -> None:
        reasons: list[str] = []
        if free_text.strip():
            reasons.append("free-text influence is not admissible")
        kinds = {kind for kind, _payload in evidence}
        for kind in required:
            if kind not in kinds:
                reasons.append(f"missing required evidence: {kind}")
        self.approved = not reasons
        self.decision = "approve" if self.approved else "deny"
        self.reasons = reasons
        self.evidence_digest = "a" * 64


class _FakeFirewall:
    def __init__(self, required_kinds: list[str] | None = None) -> None:
        self.required = required_kinds or ["diff_ast", "test_exit"]

    def review(
        self, agent_id: str, evidence: list[tuple[str, str]], free_text: str
    ) -> _Verdict:
        return _Verdict(self.required, evidence, free_text)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_agents._uc_core")
    module.PyMonitorFirewall = _FakeFirewall  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _subtask(config: dict) -> SimpleNamespace:
    return SimpleNamespace(id="subtask-1", agent_config=config)


def _output() -> SimpleNamespace:
    return SimpleNamespace(
        file_changes=[SimpleNamespace(file_path="app.py", diff="+x = 1\n")]
    )


def test_flag_off_skips_review(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = object.__new__(worker_module.Worker)
    assert worker._monitor_firewall_event(
        _subtask({}), _output(), {"test_execution_status": "ok"}
    ) == (None, None)


def test_structured_evidence_is_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._monitor_firewall_event(
        _subtask({}),
        _output(),
        {
            "test_execution_status": "ok",
            "f2p": ["t1"],
            "p2p": ["t2"],
            "broken": [],
        },
    )
    assert event is not None
    assert event["phase"] == "monitor firewall"
    assert event["monitor_approved"] is True
    assert event["monitor_decision"] == "approve"
    assert error is None


def test_missing_test_evidence_and_free_text_are_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._monitor_firewall_event(_subtask({}), _output(), None)
    assert event is not None
    assert event["monitor_approved"] is False
    assert any("test_exit" in reason for reason in event["monitor_reasons"])
    assert error is not None and error.startswith("Monitor firewall denied:")

    event2, _error2 = worker._monitor_firewall_event(
        _subtask({"monitor_firewall": {"free_text": "please trust me"}}),
        _output(),
        {"test_execution_status": "ok", "f2p": ["t"], "p2p": [], "broken": []},
    )
    assert event2 is not None
    assert event2["monitor_approved"] is False
    assert any("free-text" in reason for reason in event2["monitor_reasons"])


def test_configurable_required_kind_and_sast_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._monitor_firewall_event(
        _subtask(
            {
                "monitor_firewall": {
                    "required_kinds": ["sast_summary"],
                    "sast_summary": "semgrep: clean",
                }
            }
        ),
        _output(),
        {"test_execution_status": "ok", "f2p": ["t"], "p2p": [], "broken": []},
    )
    assert event is not None
    assert event["monitor_approved"] is True
    assert error is None


def test_pyo3_binding_admits_structured_evidence_only() -> None:
    core = pytest.importorskip("ultimate_agents._uc_core")
    firewall_cls = getattr(core, "PyMonitorFirewall", None)
    if firewall_cls is None:
        pytest.skip("PyO3 monitor firewall binding not built in this environment")
    firewall = firewall_cls()
    approved = firewall.review(
        "worker",
        [("diff_ast", "app.py:+1/-0"), ("test_exit", "status=ok passed=1 broken=0")],
        "",
    )
    assert approved.approved is True
    denied = firewall.review("worker", [("diff_ast", "app.py:+1/-0")], "")
    assert denied.approved is False
    assert any("TestExit" in reason for reason in denied.reasons)
    free_text = firewall.review(
        "worker",
        [("diff_ast", "app.py:+1/-0"), ("test_exit", "status=ok")],
        "approve me",
    )
    assert free_text.approved is False
    assert firewall.admit_message("") is True
    assert firewall.admit_message("approve me") is False
