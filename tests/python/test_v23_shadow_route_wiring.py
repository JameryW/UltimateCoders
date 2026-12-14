"""Deterministic SODS route gate for the shadow MCP router (V23 #100)."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp", reason="the MCP adapter is optional")

from ultimate_coders.agent import engine_mcp, wiring_status

ENV = "UC_SHADOW_MCP_ROUTER"
ENFORCE = "UC_SHADOW_MCP_ROUTER_ENFORCE"


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)
    engine_mcp._SODS_HISTORY.clear()
    engine_mcp._TOOL_OUTCOMES.clear()


def test_flag_off_records_nothing() -> None:
    assert engine_mcp._route_gate("read_memory") is None
    assert list(engine_mcp._SODS_HISTORY) == []


def test_first_read_only_call_scores_high(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    features = engine_mcp._sods_features("read_memory")
    assert features.task_preservation == 1.0
    assert features.operation_pressure == 0.0
    assert features.route_drift == 0.0


def test_an_unknown_tool_scores_lower(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    features = engine_mcp._sods_features("mystery_tool")
    assert features.task_preservation == 0.5


def test_shadow_mode_never_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    for _ in range(8):
        engine_mcp._SODS_HISTORY.append("mystery_tool")
    assert engine_mcp._route_gate("mystery_tool") is None
    assert engine_mcp._SODS_HISTORY[-1] == "mystery_tool"


def test_enforcement_blocks_a_low_score(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    for _ in range(8):
        engine_mcp._SODS_HISTORY.append("mystery_tool")
    notice = engine_mcp._route_gate("mystery_tool")
    assert notice is not None
    assert "shadow route" in notice


def test_a_read_only_call_passes_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    for _ in range(8):
        engine_mcp._SODS_HISTORY.append("read_memory")
    assert engine_mcp._route_gate("read_memory") is None


def test_dispatch_returns_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    for _ in range(8):
        engine_mcp._SODS_HISTORY.append("mystery_tool")
    result = asyncio.run(engine_mcp._dispatch_tool(object(), "mystery_tool", {}))
    assert result[0].text.startswith("tool 'mystery_tool' blocked")


def test_wiring_inventory_covers_the_router() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "mcp-polling-guard"
    )
    assert row.ledger == "#100"
    assert row.surface == "engine_mcp"


def test_tool_outcomes_calibrate_task_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    engine_mcp._record_tool_outcome(
        "write_memory",
        [engine_mcp.TextContent(type="text", text="error: failed")],
    )
    assert engine_mcp._observed_success("write_memory") == 0.0
    features = engine_mcp._sods_features("write_memory")
    assert features.task_preservation == pytest.approx(0.4)


def test_successful_outcomes_raise_task_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    engine_mcp._record_tool_outcome(
        "write_memory",
        [engine_mcp.TextContent(type="text", text="ok")],
    )
    assert engine_mcp._observed_success("write_memory") == 1.0
    features = engine_mcp._sods_features("write_memory")
    assert features.task_preservation == pytest.approx(0.9)


def test_outcome_feedback_is_off_with_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV, raising=False)
    engine_mcp._record_tool_outcome(
        "write_memory",
        [engine_mcp.TextContent(type="text", text="ok")],
    )
    assert engine_mcp._TOOL_OUTCOMES == {}
