"""Tests for the wiring triage table (open debt vs archived libraries)."""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status as ws
from ultimate_coders.agent import wiring_triage as wt


def test_every_row_carries_a_known_decision() -> None:
    for row in wt.triage():
        assert row.decision in wt.DECISIONS, row.area
        assert row.reason.strip(), row.area
        assert len(row.reason) >= 10, row.area


def test_rows_are_unique_per_period_and_area() -> None:
    keys = [(row.period, row.area) for row in wt.triage()]
    assert len(keys) == len(set(keys))


def test_the_table_and_the_maps_describe_the_same_rows() -> None:
    maps = {(row["period"], row["area"]) for row in ws.coverage()}
    triaged = {(row.period, row.area) for row in wt.triage()}
    assert triaged == maps


def test_open_rows_are_the_wiring_intent() -> None:
    open_rows = wt.open_rows()
    assert {row.decision for row in open_rows} <= set(wt.OPEN_DECISIONS)
    assert len(open_rows) == sum(wt.summary()[decision] for decision in wt.OPEN_DECISIONS)


def test_summary_counts_every_row() -> None:
    counts = wt.summary()
    assert sum(counts.values()) == len(wt.triage())
    assert set(counts) == set(wt.DECISIONS)


def test_render_reports_open_and_closed() -> None:
    rendered = wt.render()
    assert rendered.splitlines()[0].startswith(f"{len(wt.triage())} architecture row(s)")
    assert "open" in rendered
    assert "needs-contract:" in rendered


def test_cli_prints_the_triage(capsys: pytest.CaptureFixture) -> None:
    assert ws.main(["--triage"]) == 0
    out = capsys.readouterr().out
    assert "architecture row(s) without a live caller" in out
