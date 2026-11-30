"""Worker wiring for the decomposition-tax controller's re-anchoring half (#56).

A workflow step receives only the previous step's summary, so every boundary
after step 0 is a lossy hand-off.  The worker appends the controller's bounded
original-issue block when the feature is enabled; these tests pin the prompt
seam without running an agent.
"""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.decomposition_tax_controller import (
    DECOMPOSITION_TAX_CONTROLLER_ENV,
)
from ultimate_coders.agent.sandbox import AgentOutput
from ultimate_coders.agent.types import Subtask
from ultimate_coders.agent.worker import Worker


def _subtask(user_request: str = "fix the failing build without touching CI") -> Subtask:
    return Subtask(
        id="s1",
        description="repair the parser",
        user_request=user_request,
    )


def _prev() -> AgentOutput:
    return AgentOutput(
        summary="changed parser.py to reject the bad token",
        file_changes=[],
        success=True,
    )


def test_flag_off_leaves_the_prompt_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(DECOMPOSITION_TAX_CONTROLLER_ENV, raising=False)
    rendered = "## step prompt\nDo the work."
    assert (
        Worker()._reanchor_step_prompt(rendered, _subtask(), _prev(), 1) == rendered
    )


def test_flag_on_appends_the_original_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DECOMPOSITION_TAX_CONTROLLER_ENV, "1")
    result = Worker()._reanchor_step_prompt("## step prompt", _subtask(), _prev(), 1)
    assert result.startswith("## step prompt")
    assert "## Original issue (re-anchored after lossy stage: step 1)" in result
    assert "fix the failing build without touching CI" in result
    assert "changed parser.py to reject the bad token" in result
    assert "Preserve every entity, number, identifier" in result


def test_first_step_has_nothing_to_reanchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DECOMPOSITION_TAX_CONTROLLER_ENV, "1")
    rendered = "## step prompt"
    assert Worker()._reanchor_step_prompt(rendered, _subtask(), _prev(), 0) == rendered


def test_missing_previous_output_leaves_the_prompt_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DECOMPOSITION_TAX_CONTROLLER_ENV, "1")
    rendered = "## step prompt"
    assert Worker()._reanchor_step_prompt(rendered, _subtask(), None, 2) == rendered


def test_description_is_the_fallback_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DECOMPOSITION_TAX_CONTROLLER_ENV, "1")
    result = Worker()._reanchor_step_prompt("## step prompt", _subtask(""), _prev(), 1)
    assert "repair the parser" in result


def test_wiring_inventory_lists_the_reanchor() -> None:
    row = next(
        wiring
        for wiring in wiring_status.WIRINGS
        if wiring.wiring_id == "decomposition-reanchor"
    )
    assert row.ledger == "#56"
    assert row.surface == "worker"
    assert row.env == DECOMPOSITION_TAX_CONTROLLER_ENV
