"""V15 #52: task-declared SWE-Gate constraints evaluate worker attempts."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_SWE_GATE_VERIFIER"
ENFORCE = "UC_SWE_GATE_ENFORCE"


class _Report:
    def __init__(
        self, constraints: list, passed: int, failed: int, checks: list, signals: tuple
    ) -> None:
        self.functional_passed = passed > 0 and failed == 0
        self.failed_constraints = []
        reasons = []
        for cid, _kind, _desc, _max, _forb, _req in constraints:
            check = next((item for item in checks if item[0] == cid), None)
            if check is None:
                self.failed_constraints.append(cid)
                reasons.append(f"constraint `{cid}` has no observation")
            elif not check[1]:
                self.failed_constraints.append(cid)
                reasons.append(f"constraint `{cid}` failed: {check[2]}")
        self.constraints_passed = not self.failed_constraints
        self.resolved = self.functional_passed and self.constraints_passed and not any(signals)
        if not self.functional_passed:
            reasons.append("functional tests did not pass")
        if any(signals):
            reasons.append("sandbox exposes a gold-patch or test-answer channel")
        self.reasons = reasons
        (
            self.git_logs_exposed,
            self.remote_tags_exposed,
            self.future_commits_exposed,
            self.inline_test_answers,
        ) = signals


class _FakeVerifier:
    def __init__(self, constraints: list, max_constraints: int | None = None) -> None:
        self.constraints = constraints
        self.max_constraints = max_constraints

    def check_patch(self, patch: str) -> list[tuple[str, bool, str]]:
        checks = []
        for cid, kind, _desc, _max, forbidden, required in self.constraints:
            if kind == "complexity_bound":
                continue
            passed = True
            evidence = ""
            if forbidden and forbidden in patch:
                passed = False
                evidence = f"forbidden pattern `{forbidden}` present"
            if required and required not in patch:
                passed = False
                message = f"required pattern `{required}` missing"
                evidence = (evidence + "; " if evidence else "") + message
            checks.append((cid, passed, evidence))
        return checks

    def evaluate(
        self, passed: int, failed: int, checks: list, signals: tuple
    ) -> _Report:
        return _Report(self.constraints, passed, failed, checks, signals)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PySweGateVerifier = _FakeVerifier  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _subtask(config: dict) -> SimpleNamespace:
    return SimpleNamespace(agent_config=config)


def _output(diff: str) -> SimpleNamespace:
    return SimpleNamespace(file_changes=[SimpleNamespace(diff=diff)])


def test_flag_off_skips_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = object.__new__(worker_module.Worker)
    assert worker._swe_gate_event(
        _subtask({"swe_gate": {"constraints": [{"id": "x"}]}}),
        _output("+eval(x)"),
        {"test_execution_status": "ok", "f2p": ["t"], "p2p": [], "broken": []},
    ) == (None, None)


def test_violated_constraint_reports_and_enforce_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._swe_gate_event(
        _subtask(
            {
                "swe_gate": {
                    "constraints": [
                        {
                            "id": "no_eval",
                            "kind": "forbidden_call",
                            "description": "avoid eval",
                            "forbidden_pattern": "eval(",
                        }
                    ]
                }
            }
        ),
        _output("+eval(user)\n"),
        {"test_execution_status": "ok", "f2p": ["test_ok"], "p2p": [], "broken": []},
    )
    assert event is not None
    assert event["phase"] == "SWE-Gate verifier"
    assert event["swe_gate_resolved"] is False
    assert event["swe_gate_functional_passed"] is True
    assert event["swe_gate_failed_constraints"] == ["no_eval"]
    assert error is not None and error.startswith("SWE-Gate verifier rejected:")


def test_satisfied_constraints_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._swe_gate_event(
        _subtask(
            {
                "swe_gate": {
                    "constraints": [
                        {
                            "id": "has_lock",
                            "kind": "security_invariant",
                            "description": "change uses the lock",
                            "required_pattern": "with lock",
                        }
                    ]
                }
            }
        ),
        _output("+with lock:\n"),
        {"test_execution_status": "ok", "f2p": ["test_ok"], "p2p": [], "broken": []},
    )
    assert event is not None
    assert event["swe_gate_resolved"] is True
    assert event["swe_gate_failed_constraints"] == []
    assert error is None


def test_missing_observation_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, _error = worker._swe_gate_event(
        _subtask(
            {
                "swe_gate": {
                    "constraints": [
                        {
                            "id": "complexity",
                            "kind": "complexity_bound",
                            "description": "stay simple",
                            "max_complexity": 4,
                        }
                    ]
                }
            }
        ),
        _output("+x = 1\n"),
        {"test_execution_status": "ok", "f2p": ["test_ok"], "p2p": [], "broken": []},
    )
    assert event is not None
    assert event["swe_gate_resolved"] is False
    assert event["swe_gate_failed_constraints"] == ["complexity"]


def test_pyo3_binding_checks_patch_and_functional_evidence() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    verifier_cls = getattr(core, "PySweGateVerifier", None)
    if verifier_cls is None:
        pytest.skip("PyO3 SWE-Gate binding not built in this environment")
    verifier = verifier_cls(
        [("no_eval", "forbidden_call", "avoid eval", None, "eval(", None)]
    )
    failed = verifier.evaluate(
        1, 0, verifier.check_patch("+eval(user)\n"), (False, False, False, False)
    )
    assert failed.resolved is False
    assert failed.failed_constraints == ["no_eval"]
    clean = verifier.evaluate(
        1, 0, verifier.check_patch("+safe(user)\n"), (False, False, False, False)
    )
    assert clean.resolved is True
