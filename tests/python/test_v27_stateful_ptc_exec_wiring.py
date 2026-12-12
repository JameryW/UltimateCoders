"""Program executor for stateful PTC (ledger #123, partial)."""

from __future__ import annotations

import asyncio

import pytest
from ultimate_coders.agent import harness_local_loop as h
from ultimate_coders.agent import wiring_status

PTC_ENV = "UC_STATEFUL_PTC"
EXEC_ENV = "UC_STATEFUL_PTC_EXEC"


@pytest.fixture(autouse=True)
def _flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PTC_ENV, raising=False)
    monkeypatch.delenv(EXEC_ENV, raising=False)


def _run(root, code: str) -> dict[str, object]:
    import json

    return json.loads(asyncio.run(h._execute_run_python(root, {"code": code})))


def test_tool_is_not_advertised_without_the_exec_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    names = [tool["function"]["name"] for tool in h._tool_definitions()]
    assert "run_python" not in names


def test_tool_is_advertised_with_both_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    names = [tool["function"]["name"] for tool in h._tool_definitions()]
    assert "run_python" in names


def test_execution_requires_both_flags(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    payload = _run(tmp_path, "print(1)")
    assert "requires UC_STATEFUL_PTC and UC_STATEFUL_PTC_EXEC" in payload["error"]


def test_a_program_prints_its_output(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    payload = _run(tmp_path, "print(2 + 2)")
    assert payload["exit_code"] == 0
    assert "4" in payload["output"]


def test_the_read_helper_reads_workspace_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    payload = _run(tmp_path, "print(read_file('a.txt'))")
    assert payload["exit_code"] == 0
    assert "alpha" in payload["output"]


def test_a_syntax_error_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    payload = _run(tmp_path, "def broken(:\n")
    assert payload["exit_code"] != 0
    assert "SyntaxError" in payload["output"] or "Error" in payload["output"]


def test_a_destructive_pattern_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    payload = _run(tmp_path, 'print("rm -rf /")')
    assert "destructive" in payload["error"]


def test_an_empty_program_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(PTC_ENV, "1")
    monkeypatch.setenv(EXEC_ENV, "1")
    payload = _run(tmp_path, "   ")
    assert "must not be empty" in payload["error"]


def test_wiring_inventory_mentions_the_program() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "stateful-plan-tool"
    )
    assert row.ledger == "#123"
    assert row.surface == "harness"
    assert "program" in row.summary
