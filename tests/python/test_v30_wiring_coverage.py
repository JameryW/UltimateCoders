"""Wiring coverage report — the architecture-map debt view.

`wiring_status` answers "which upgrades are armed"; `--coverage` answers "which
map rows still have no live caller".  The parser is intentionally narrow: only
status-table rows whose final cell is `module only`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ultimate_agents.agent import wiring_status as ws


def _write_map(root: Path, period: str, rows: list[str]) -> None:
    directory = root / f"{period}-upgrade"
    directory.mkdir(parents=True)
    (directory / "map.md").write_text(
        "## Status\n\n| Area | Modules | Flag | Wired at | State |\n"
        "| --- | --- | --- | --- | --- |\n"
        + "\n".join(rows)
        + "\n",
        encoding="utf-8",
    )


def test_coverage_parses_only_module_only_rows(tmp_path: Path) -> None:
    _write_map(
        tmp_path,
        "v22",
        [
            "| Wired thing | `a.py` | `UC_A` | worker hook | wired (opt-in) |",
            "| Debt thing | `b.py`, `c.py` | `UC_B` | no caller yet | module only |",
        ],
    )
    _write_map(
        tmp_path,
        "v23",
        [
            "| Other debt | `d.py` | n/a | none | module only |",
        ],
    )

    rows = ws.coverage(tmp_path)
    assert [row["area"] for row in rows] == ["Debt thing", "Other debt"]
    assert rows[0]["period"] == "v22-upgrade"
    assert rows[0]["modules"] == "`b.py`, `c.py`"
    assert rows[0]["flag"] == "`UC_B`"
    assert rows[1]["flag"] == "n/a"


def test_render_coverage_groups_by_period(tmp_path: Path) -> None:
    _write_map(tmp_path, "v22", ["| A | `a.py` | `UC_A` | x | module only |"])
    _write_map(
        tmp_path,
        "v23",
        [
            "| B | `b.py` | `UC_B` | x | module only |",
            "| C | `c.py` | | x | module only |",
        ],
    )

    rendered = ws.render_coverage(ws.coverage(tmp_path))
    assert rendered.startswith("3 module-only upgrade row(s)")
    assert "v22-upgrade: 1" in rendered
    assert "v23-upgrade: 2" in rendered


def test_architecture_rows_carry_the_declared_state(tmp_path: Path) -> None:
    _write_map(
        tmp_path,
        "v27",
        [
            "| Full | `a.py` | `UC_A` | worker | wired (opt-in) |",
            "| Partial | `b.py` | `UC_B` | worker | wired (partial) |",
        ],
    )
    states = {row["area"]: row["state"] for row in ws.architecture_rows(tmp_path)}
    assert states == {"Full": "wired (opt-in)", "Partial": "wired (partial)"}


def test_partials_render_the_remaining_capability(tmp_path: Path) -> None:
    _write_map(
        tmp_path,
        "v27",
        [
            "| Partial | `b.py` | `UC_B` | worker test-artifact gate | wired (partial) |",
            "| Full | `a.py` | `UC_A` | worker | wired (opt-in) |",
        ],
    )
    rows = ws.partials(tmp_path)
    assert [row["area"] for row in rows] == ["Partial"]
    rendered = ws.render_partials(rows)
    assert rendered.startswith("1 partial wiring row(s)")
    assert "worker test-artifact gate" in rendered


def test_cli_prints_the_partials(capsys: pytest.CaptureFixture) -> None:
    assert ws.main(["--partials"]) == 0
    out = capsys.readouterr().out
    assert "partial wiring row(s)" in out


def test_real_maps_have_no_structural_failure() -> None:
    # The debt may legitimately be cleared; every remaining row must still be
    # well formed, and a cleared backlog is not a parse failure.
    for row in ws.coverage():
        assert row["period"].startswith("v")
        assert row["period"].endswith("-upgrade")
        assert row["area"]
        assert row["modules"]


def test_cli_prints_the_coverage(
    capsys: pytest.CaptureFixture,
) -> None:
    assert ws.main(["--coverage"]) == 0
    out = capsys.readouterr().out
    assert "module-only upgrade row(s)" in out
