"""Worker wiring for the foresight residual auditor (ledger #45).

A local workspace can be inherited dirty from a failed attempt.  These tests
pin the zero-trust prompt seam: dirty paths are labelled, a clean or flag-off
workspace is untouched, and the audit is bounded to the workspace root.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
from ultimate_coders.acceptance.foresight_residual_auditor import (
    FORESIGHT_RESIDUAL_AUDITOR_ENV,
)
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.types import Subtask
from ultimate_coders.agent.worker import Worker


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "test")
    (root / "a.py").write_text("print('baseline')\n", encoding="utf-8")
    _git(root, "add", "a.py")
    _git(root, "commit", "-m", "baseline")


def _subtask() -> Subtask:
    return Subtask(
        id="s1",
        description="fix the parser lock bug",
        user_request="fix the parser lock bug without changing the public API",
    )


def _block(root: Path) -> str:
    return asyncio.run(Worker()._residual_audit_block(_subtask(), "", str(root)))


def test_flag_off_leaves_the_context_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(FORESIGHT_RESIDUAL_AUDITOR_ENV, raising=False)
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("print('dirty')\n", encoding="utf-8")
    assert _block(tmp_path) == ""


def test_clean_workspace_has_no_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FORESIGHT_RESIDUAL_AUDITOR_ENV, "1")
    _init_repo(tmp_path)
    assert _block(tmp_path) == ""


def test_dirty_tracked_file_is_labelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FORESIGHT_RESIDUAL_AUDITOR_ENV, "1")
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("print('dirty')\n", encoding="utf-8")
    block = _block(tmp_path)
    assert "## Residual workspace audit (#45)" in block
    assert "UNVERIFIED_RESIDUAL_TAINT" in block
    assert "- a.py" in block


def test_untracked_file_is_labelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FORESIGHT_RESIDUAL_AUDITOR_ENV, "1")
    _init_repo(tmp_path)
    (tmp_path / "new.py").write_text("print('new')\n", encoding="utf-8")
    block = _block(tmp_path)
    assert "## Residual workspace audit (#45)" in block
    assert "- new.py" in block


def test_wiring_inventory_lists_the_audit() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "residual-audit"
    )
    assert row.ledger == "#45"
    assert row.surface == "worker"
    assert row.env == FORESIGHT_RESIDUAL_AUDITOR_ENV
