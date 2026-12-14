"""Harness ``run_plan`` tool for stateful PTC (ledger #123, partial)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ultimate_coders.agent import harness_local_loop as h
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.stateful_ptc import STATEFUL_PTC_ENV


@pytest.fixture(autouse=True)
def _flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(STATEFUL_PTC_ENV, raising=False)


def _run(root: Path, steps: list[dict[str, object]]) -> dict[str, object]:
    return json.loads(h._tool_run_plan(root, {"steps": steps}))


def test_tool_is_not_advertised_when_off() -> None:
    names = [tool["function"]["name"] for tool in h._tool_definitions()]
    assert "run_plan" not in names


def test_tool_is_advertised_when_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(STATEFUL_PTC_ENV, "1")
    names = [tool["function"]["name"] for tool in h._tool_definitions()]
    assert "run_plan" in names


def test_plan_reads_two_files_in_order(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta", encoding="utf-8")
    payload = _run(
        tmp_path,
        [
            {"tool": "read_file", "args": {"path": "a.txt"}, "output": "first"},
            {"tool": "read_file", "args": {"path": "b.txt"}, "output": "second"},
        ],
    )
    assert payload["complete"] is True
    assert payload["retries"] == 0
    outputs = payload["outputs"]
    assert set(outputs) == {"first", "second"}
    assert json.loads(outputs["first"])["content"] == "alpha"
    assert json.loads(outputs["second"])["content"] == "beta"


def test_a_failed_step_stops_the_plan(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    payload = _run(
        tmp_path,
        [
            {"tool": "read_file", "args": {"path": "a.txt"}, "output": "first"},
            {"tool": "read_file", "args": {"path": "missing.txt"}, "output": "second"},
        ],
    )
    assert payload["complete"] is False
    assert set(payload["outputs"]) == {"first"}
    records = payload["records"]
    assert records[0]["ok"] is True
    assert records[1]["ok"] is False


def test_write_tools_are_rejected(tmp_path: Path) -> None:
    payload = _run(
        tmp_path,
        [{"tool": "write_file", "args": {"path": "x", "content": "y"}, "output": "w"}],
    )
    assert "unsupported tool" in payload["error"]


def test_plan_can_bridge_a_code_search(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("needle = 1\n", encoding="utf-8")
    payload = _run(
        tmp_path,
        [{"tool": "search_code", "args": {"query": "needle"}, "output": "hits"}],
    )
    assert payload["complete"] is True
    assert "needle" in payload["outputs"]["hits"]


def test_a_plan_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(STATEFUL_PTC_ENV, "1")
    steps = [{"tool": "list_dir", "args": {"path": "."}, "output": f"s{i}"} for i in range(9)]
    payload = _run(tmp_path, steps)
    assert "at most" in payload["error"]


def test_dispatch_is_gated_even_when_the_tool_is_not_advertised(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    steps = [{"tool": "read_file", "args": {"path": "a.txt"}, "output": "a"}]
    payload = json.loads(h._dispatch_run_plan(tmp_path, {"steps": steps}))
    assert "only available" in payload["error"]


def test_dispatch_runs_the_plan_when_armed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(STATEFUL_PTC_ENV, "1")
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    steps = [{"tool": "read_file", "args": {"path": "a.txt"}, "output": "a"}]
    payload = json.loads(h._dispatch_run_plan(tmp_path, {"steps": steps}))
    assert payload["complete"] is True
    assert json.loads(payload["outputs"]["a"])["content"] == "alpha"


def test_wiring_inventory_lists_the_plan_tool() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "stateful-plan-tool"
    )
    assert row.ledger == "#123"
    assert row.surface == "harness"
    assert row.env == STATEFUL_PTC_ENV
