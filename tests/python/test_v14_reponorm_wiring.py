"""Harness wiring for the RepoNorm extractor (ledger #46, partial).

The harness reads the repository's own guidance files and appends the policy
lines a coding agent would otherwise have to discover for itself.  Only the
extractor half is wired: the patch audit needs authored regex rules, so the map
marks the row ``wired (partial)``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.repo_norms_context import (
    MAX_RULES,
    REPO_NORMS_ENV,
    build_norms_block,
    repo_norms_context_enabled,
)
from ultimate_coders.agent.sandbox import AgentOutput
from ultimate_coders.agent.types import FileChange, Subtask
from ultimate_coders.agent.worker import Worker


def _guidance(tmp_path: Path, text: str, name: str = "AGENTS.md") -> Path:
    (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_flag_off_reads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REPO_NORMS_ENV, raising=False)
    _guidance(tmp_path, "- The build must stay reproducible.\n")
    assert repo_norms_context_enabled() is False
    assert build_norms_block(tmp_path) is None


def test_policy_lines_become_a_bounded_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    _guidance(
        tmp_path,
        "# Rules\n"
        "- Never commit generated files.\n"
        "- The build must stay reproducible.\n"
        "- Keep responses short.\n",
    )
    block = build_norms_block(tmp_path)
    assert block is not None
    assert block.block.startswith("## Repository norms")
    assert "Never commit generated files." in block.block
    assert "The build must stay reproducible." in block.block
    assert "(AGENTS.md)" in block.block
    assert block.rules == 2  # the third line states no policy
    assert block.files == ("AGENTS.md",)


def test_duplicate_policy_lines_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    (tmp_path / "AGENTS.md").write_text("Never force-push.\n", encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text("Never force-push.\n", encoding="utf-8")
    block = build_norms_block(tmp_path)
    assert block is not None
    assert block.rules == 1


def test_the_block_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    lines = "\n".join(f"- Rule {index} must hold." for index in range(25))
    _guidance(tmp_path, lines + "\n")
    block = build_norms_block(tmp_path)
    assert block is not None
    assert block.rules == MAX_RULES


def test_no_guidance_files_yield_no_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    assert build_norms_block(tmp_path) is None


def test_docs_without_policy_lines_yield_no_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    _guidance(tmp_path, "# Project\n\nA small utility library.\n")
    assert build_norms_block(tmp_path) is None


def test_registry_lists_the_partial_wiring() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "repo-norms-context"
    )
    assert row.ledger == "#46"
    assert row.surface == "harness"
    assert row.env == REPO_NORMS_ENV


def _output() -> AgentOutput:
    return AgentOutput(
        summary="patched",
        file_changes=[FileChange(file_path="src/a.py", diff="+print('TODO')\n")],
        success=True,
    )


def _subtask() -> Subtask:
    return Subtask(id="s1", description="change a.py")


def test_patch_audit_reports_a_blocking_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    monkeypatch.setenv(
        "UC_REPONORM_RULES_JSON",
        json.dumps(
            [
                {
                    "rule_id": "no-todo",
                    "category": "style",
                    "text": "Do not leave TODO markers in patches.",
                    "severity": "blocking",
                    "forbidden_pattern": "TODO",
                }
            ]
        ),
    )

    async def fake_patch(self: Worker, working_dir: str, output: AgentOutput) -> str:
        return "+print('TODO')\n"

    monkeypatch.setattr(Worker, "_changed_patch", fake_patch)
    report = asyncio.run(Worker()._reponorm_audit("repo", _subtask(), _output()))
    assert report is not None
    assert report["compliant"] is False
    assert report["violations"][0]["rule_id"] == "no-todo"
    assert report["violations"][0]["severity"] == "blocking"


def test_patch_audit_skips_without_authored_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    monkeypatch.delenv("UC_REPONORM_RULES_JSON", raising=False)
    assert asyncio.run(Worker()._reponorm_audit("repo", _subtask(), _output())) is None


def test_patch_audit_ignores_malformed_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REPO_NORMS_ENV, "1")
    monkeypatch.setenv("UC_REPONORM_RULES_JSON", "{not-json")
    assert asyncio.run(Worker()._reponorm_audit("repo", _subtask(), _output())) is None


def test_patch_audit_flag_off_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(REPO_NORMS_ENV, raising=False)
    assert asyncio.run(Worker()._reponorm_audit("repo", _subtask(), _output())) is None
