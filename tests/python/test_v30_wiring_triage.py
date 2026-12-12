"""Tests for the wiring triage table (open debt vs archived libraries)."""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status as ws
from ultimate_coders.agent import wiring_triage as wt

_OPEN_STATE = "module only"
_WRITTEN_STATE = {
    "needs-contract": _OPEN_STATE,
    "archive": "archived",
    "library-only": "library only",
}


def _map_states() -> dict[tuple[str, str], str]:
    return {(row["period"], row["area"]): row["state"] for row in ws.architecture_rows()}


def test_every_row_carries_a_known_decision() -> None:
    for row in wt.triage():
        assert row.decision in wt.DECISIONS, row.area
        assert row.reason.strip(), row.area
        assert len(row.reason) >= 10, row.area


def test_rows_are_unique_per_period_and_area() -> None:
    keys = [(row.period, row.area) for row in wt.triage()]
    assert len(keys) == len(set(keys))


def test_open_rows_are_the_coverage_debt() -> None:
    maps = {(row["period"], row["area"]) for row in ws.coverage()}
    opens = {(row.period, row.area) for row in wt.open_rows()}
    assert maps == opens


def test_each_decision_is_written_back_to_its_map_row() -> None:
    states = _map_states()
    for row in wt.triage():
        state = states[(row.period, row.area)]
        if row.decision == "superseded":
            assert state.startswith("superseded by #"), row.area
        else:
            assert state == _WRITTEN_STATE[row.decision], row.area


def test_every_classified_map_row_is_triaged() -> None:
    classified = {
        key
        for key, state in _map_states().items()
        if state in {_OPEN_STATE, "archived", "library only"} or state.startswith("superseded by #")
    }
    triaged = {(row.period, row.area) for row in wt.triage()}
    assert classified == triaged


def test_summary_counts_every_row() -> None:
    counts = wt.summary()
    assert sum(counts.values()) == len(wt.triage())
    assert set(counts) == set(wt.DECISIONS)


def test_open_count_matches_the_open_decisions() -> None:
    assert len(wt.open_rows()) == sum(wt.summary()[decision] for decision in wt.OPEN_DECISIONS)


def test_render_reports_open_and_closed() -> None:
    rendered = wt.render()
    header = rendered.splitlines()[0]
    assert header.startswith(f"{len(wt.triage())} triaged architecture row(s)")
    assert f"{len(wt.open_rows())} open" in header
    assert "archive" in rendered


def test_cli_prints_the_triage(capsys: pytest.CaptureFixture) -> None:
    assert ws.main(["--triage"]) == 0
    out = capsys.readouterr().out
    assert "triaged architecture row(s)" in out
