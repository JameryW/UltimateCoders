"""V21 #85: the vulnerability guard audits changed files and added diff lines."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from ultimate_agents.agent import worker as worker_module

ENV = "UC_VULN_GUARD"
ENFORCE = "UC_VULN_GUARD_ENFORCE"


class _MemoryReport:
    def __init__(self, findings: list[str]) -> None:
        self.files_scanned = 1
        self.findings = findings
        self.clean = not findings


class _PatchReport:
    def __init__(self, findings: list[str]) -> None:
        self.blocked = bool(findings)
        self.snippets_considered = 0
        self.findings = findings


class _FakeGuard:
    def audit_memory(self, files: list[tuple[str, str]]) -> _MemoryReport:
        findings = [
            f"{path}: MEM-001: eval("
            for path, content in files
            if "eval(" in content
        ]
        return _MemoryReport(findings)

    def review_patch(self, hunks: list[tuple[str, str, list[str]]]) -> _PatchReport:
        findings = [
            f"{path}: unsafe added line {line}"
            for path, _symbol, lines in hunks
            for line in lines
            if "eval(" in line
        ]
        return _PatchReport(findings)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_agents._uc_core")
    module.PyVulnGuard = _FakeGuard  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_agents._uc_core", module)


def _output(path: str, diff: str) -> SimpleNamespace:
    return SimpleNamespace(
        file_changes=[SimpleNamespace(file_path=path, diff=diff, change_type="modified")]
    )


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def test_added_lines_ignore_patch_headers() -> None:
    assert worker_module._vuln_added_lines(
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+eval(x)\n-normal"
    ) == ["eval(x)"]


def test_flag_off_skips_the_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install_fake_core(monkeypatch)
    target = tmp_path / "app.py"
    target.write_text("eval(user)\n", encoding="utf-8")
    worker = object.__new__(worker_module.Worker)
    assert worker._vuln_guard_audit(
        str(tmp_path), _output("app.py", "+eval(user)\n")
    ) == (None, None)


def test_flag_on_reports_memory_and_patch_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    target = tmp_path / "app.py"
    target.write_text("eval(user)\n", encoding="utf-8")
    worker = object.__new__(worker_module.Worker)
    event, error = worker._vuln_guard_audit(
        str(tmp_path), _output("app.py", "+eval(user)\n")
    )
    assert event is not None
    assert event["phase"] == "vulnerability audit"
    assert event["clean"] is False
    assert event["memory_findings"]
    assert event["patch_findings"]
    assert error is None


def test_enforce_turns_findings_into_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    (tmp_path / "app.py").write_text("eval(user)\n", encoding="utf-8")
    worker = object.__new__(worker_module.Worker)
    _event, error = worker._vuln_guard_audit(
        str(tmp_path), _output("app.py", "+eval(user)\n")
    )
    assert error is not None
    assert error.startswith("Vulnerability guard rejected:")


def test_pyo3_binding_audits_memory_and_patch() -> None:
    core = pytest.importorskip("ultimate_agents._uc_core")
    guard_cls = getattr(core, "PyVulnGuard", None)
    if guard_cls is None:
        pytest.skip("PyO3 vulnerability guard binding not built in this environment")
    guard = guard_cls()
    memory = guard.audit_memory([("app.py", "eval(user_input)")])
    assert memory.clean is False
    assert memory.findings
    patch = guard.review_patch([("app.py", "main", ["eval(user_input)"])])
    assert patch.blocked is True
    assert patch.findings
