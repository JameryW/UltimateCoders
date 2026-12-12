"""Worker wiring for CodeSpec declared-file coverage (ledger #73).

The planner still emits subtasks rather than CodeSpec sub-requirements, so the
worker synthesizes one requirement per declared file constraint and checks
that the completed patch touched each declared component. This is a coverage
audit, not a planner rewrite.
"""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.codespec_compiler import CODESPEC_COMPILER_ENV
from ultimate_coders.agent.sandbox import AgentOutput
from ultimate_coders.agent.types import FileChange, Subtask
from ultimate_coders.agent.worker import Worker


def _subtask(constraints: tuple[str, ...] = ("src/a.py",)) -> Subtask:
    return Subtask(
        id="s1",
        description="implement the parser",
        file_constraints=list(constraints),
    )


def _output(*paths: str) -> AgentOutput:
    return AgentOutput(
        summary="patched",
        file_changes=[FileChange(file_path=path, diff="+one\n") for path in paths],
        success=True,
    )


def test_declared_file_touched_is_consistent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CODESPEC_COMPILER_ENV, "1")
    audit = Worker()._codespec_audit(_subtask(), _output("src/a.py"))
    assert audit is not None
    assert audit["complete"] is True
    assert audit["consistent"] is True
    assert audit["gaps"] == []


def test_missing_declared_file_is_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CODESPEC_COMPILER_ENV, "1")
    audit = Worker()._codespec_audit(_subtask(), _output("src/b.py"))
    assert audit is not None
    assert audit["consistent"] is False
    assert audit["gaps"] == [
        {
            "requirement_id": "s1:0",
            "kind": "unimplemented_component",
            "detail": "src/a.py",
        }
    ]


def test_flag_off_skips_the_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CODESPEC_COMPILER_ENV, raising=False)
    assert Worker()._codespec_audit(_subtask(), _output("src/a.py")) is None


def test_no_constraints_skips_the_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CODESPEC_COMPILER_ENV, "1")
    assert Worker()._codespec_audit(_subtask(()), _output("src/a.py")) is None


def test_merge_preserves_existing_domain_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CODESPEC_COMPILER_ENV, "1")
    merged = Worker()._merge_codespec_audit(
        _subtask(), _output("src/a.py"), {"steps": []}
    )
    assert merged is not None
    assert merged["steps"] == []
    assert merged["codespec"]["consistent"] is True


def test_wiring_inventory_lists_the_audit() -> None:
    row = next(
        wiring
        for wiring in wiring_status.WIRINGS
        if wiring.wiring_id == "codespec-coverage"
    )
    assert row.ledger == "#73"
    assert row.surface == "worker"
    assert row.env == CODESPEC_COMPILER_ENV
