"""MCP polling guard wiring for the shadow router (ledger #100, partial).

Only the polling half of the ledger item is wired: the router's SODS scoring
needs features this server cannot compute, while the polling guard is
deterministic given a tool identity and a content digest.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp", reason="the MCP adapter is optional")

from ultimate_coders.agent import engine_mcp, wiring_status
from ultimate_coders.agent.shadow_mcp_router import SHADOW_MCP_ROUTER_ENV


class _Engine:
    def __init__(self, content: str = "value") -> None:
        self.content = content
        self.calls = 0

    def read_memory(self, **_kwargs: object) -> object:
        self.calls += 1
        return type("Entry", (), {"content": self.content, "tags": []})()


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHADOW_MCP_ROUTER_ENV, raising=False)
    engine_mcp._POLLING_GUARDS.clear()
    engine_mcp._POLLING_STEP = 0


def test_flag_off_tracks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert engine_mcp._polling_backoff("read_memory", "global:-:k", "digest") is None
    assert engine_mcp._POLLING_STEP == 0
    assert engine_mcp._POLLING_GUARDS == {}


def test_repeated_identical_poll_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHADOW_MCP_ROUTER_ENV, "1")
    assert engine_mcp._polling_backoff("read_memory", "global:-:k", "digest") is None
    assert engine_mcp._polling_backoff("read_memory", "global:-:k", "digest") is None
    notice = engine_mcp._polling_backoff("read_memory", "global:-:k", "digest")
    assert notice is not None
    assert "polling backoff" in notice


def test_changed_content_resets_the_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHADOW_MCP_ROUTER_ENV, "1")
    for _ in range(3):
        engine_mcp._polling_backoff("read_memory", "global:-:k", "digest")
    assert engine_mcp._polling_backoff("read_memory", "global:-:k", "new-digest") is None


def test_identities_are_tracked_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHADOW_MCP_ROUTER_ENV, "1")
    assert engine_mcp._polling_backoff("read_memory", "global:-:a", "digest") is None
    assert engine_mcp._polling_backoff("read_memory", "global:-:b", "digest") is None


def test_read_memory_returns_the_backoff_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHADOW_MCP_ROUTER_ENV, "1")
    engine = _Engine()

    async def _run():
        return [await engine_mcp._read_memory(engine, {"key": "k"}) for _ in range(3)]

    results = asyncio.run(_run())
    assert results[0][0].text == "value"
    assert results[1][0].text == "value"
    assert results[2][0].text.startswith("polling backoff")
    assert engine.calls == 3


def test_wiring_inventory_lists_the_guard() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "mcp-polling-guard"
    )
    assert row.ledger == "#100"
    assert row.surface == "engine_mcp"
    assert row.env == SHADOW_MCP_ROUTER_ENV
