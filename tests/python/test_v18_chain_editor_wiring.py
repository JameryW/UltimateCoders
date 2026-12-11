"""Worker wiring for the ChainSWE minimum-change audit (ledger #67).

The orchestrator has already applied the patch; the worker audits the diff
against the subtask's declared file boundary and reports overshoot as
diagnostic data under ``domain_result.chain_audit``.
"""

from __future__ import annotations

import math

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.chain_editor import CHAIN_EDITOR_ENV
from ultimate_coders.agent.sandbox import AgentOutput
from ultimate_coders.agent.types import FileChange, Subtask
from ultimate_coders.agent.worker import Worker


def _subtask(constraints: tuple[str, ...] = ("src/a.py",)) -> Subtask:
    return Subtask(
        id="s1",
        description="fix the parser",
        file_constraints=list(constraints),
    )


def _output(*changes: tuple[str, str]) -> AgentOutput:
    return AgentOutput(
        summary="patched",
        file_changes=[
            FileChange(file_path=path, diff=diff) for path, diff in changes
        ],
        success=True,
    )


def test_patch_inside_the_boundary_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHAIN_EDITOR_ENV, "1")
    audit = Worker()._chain_audit(
        _subtask(),
        _output(("src/a.py", "@@ -1 +1,2 @@\n+one\n+two\n")),
    )
    assert audit is not None
    assert audit["clean"] is True
    assert audit["kept_lines"] == 2
    assert audit["overshoot_lines"] == 0
    assert audit["survival"] == 1.0


def test_patch_outside_the_boundary_reports_overshoot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHAIN_EDITOR_ENV, "1")
    audit = Worker()._chain_audit(
        _subtask(),
        _output(
            ("src/a.py", "+one\n"),
            ("src/b.py", "+one\n+two\n+three\n"),
        ),
    )
    assert audit is not None
    assert audit["clean"] is False
    assert audit["kept_lines"] == 1
    assert audit["overshoot_lines"] == 3
    assert audit["stripped_paths"] == ["src/b.py"]
    assert audit["survival"] == pytest.approx(math.exp(-3.0))


def test_flag_off_skips_the_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHAIN_EDITOR_ENV, raising=False)
    assert (
        Worker()._chain_audit(
            _subtask(),
            _output(("src/a.py", "+one\n")),
        )
        is None
    )


def test_no_declared_boundary_skips_the_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHAIN_EDITOR_ENV, "1")
    assert (
        Worker()._chain_audit(
            _subtask(()),
            _output(("src/a.py", "+one\n")),
        )
        is None
    )


def test_merge_preserves_the_existing_domain_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHAIN_EDITOR_ENV, "1")
    merged = Worker()._merge_chain_audit(
        _subtask(),
        _output(("src/a.py", "+one\n")),
        {"steps": []},
    )
    assert merged is not None
    assert merged["steps"] == []
    assert merged["chain_audit"]["clean"] is True


def test_wiring_inventory_lists_the_audit() -> None:
    row = next(
        wiring
        for wiring in wiring_status.WIRINGS
        if wiring.wiring_id == "chain-scope-audit"
    )
    assert row.ledger == "#67"
    assert row.surface == "worker"
    assert row.env == CHAIN_EDITOR_ENV
