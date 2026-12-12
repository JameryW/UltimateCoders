"""MCP memory tag round-trip (memory provenance contract, phase 1).

The engine already stores tags; these tests pin that the MCP adapter does not
drop them on write and can return them on read.  No provenance is inferred and
no record is filtered here - that is the later MixUA/MEMOIR wiring.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("mcp", reason="the MCP adapter is optional")

from ultimate_coders.agent.engine_mcp import _read_memory, _write_memory


class _Entry:
    def __init__(self, content: str, tags: list[str] | None = None) -> None:
        self.content = content
        self.tags = tags or []


class _Engine:
    def __init__(self, entry: _Entry | None = None) -> None:
        self.entry = entry
        self.write_kwargs: dict[str, Any] = {}

    def write_memory(self, **kwargs: Any) -> bool:
        self.write_kwargs = kwargs
        return True

    def read_memory(self, **kwargs: Any) -> _Entry | None:
        return self.entry


def test_write_forwards_caller_tags() -> None:
    engine = _Engine()
    result = asyncio.run(
        _write_memory(
            engine,
            {
                "key": "k",
                "content": "v",
                "tags": ["uc.scope=user", "uc.risk=low"],
            },
        )
    )
    assert result[0].text == "Memory 'k' written (ok)."
    assert engine.write_kwargs["tags"] == ["uc.scope=user", "uc.risk=low"]
    assert engine.write_kwargs["source_agent"] == "mcp:uc-engine"


def test_write_without_tags_passes_none() -> None:
    engine = _Engine()
    asyncio.run(_write_memory(engine, {"key": "k", "content": "v"}))
    assert engine.write_kwargs["tags"] is None


def test_write_ignores_malformed_tags() -> None:
    engine = _Engine()
    asyncio.run(_write_memory(engine, {"key": "k", "content": "v", "tags": "not-a-list"}))
    assert engine.write_kwargs["tags"] is None


def test_read_hides_tags_by_default() -> None:
    engine = _Engine(_Entry("body", ["uc.scope=user"]))
    result = asyncio.run(_read_memory(engine, {"key": "k"}))
    assert result[0].text == "body"


def test_read_returns_tags_when_requested() -> None:
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=low"]))
    result = asyncio.run(_read_memory(engine, {"key": "k", "include_tags": True}))
    assert result[0].text == "body\n\nTags: uc.scope=user, uc.risk=low"


def test_read_missing_key_is_unchanged() -> None:
    result = asyncio.run(_read_memory(_Engine(None), {"key": "missing"}))
    assert result[0].text == "Memory key 'missing' not found."
