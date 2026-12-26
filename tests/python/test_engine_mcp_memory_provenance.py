"""MCP memory tag round-trip (memory provenance contract, phase 1).

The engine already stores tags; these tests pin that the MCP adapter does not
drop them on write and can return them on read.  No provenance is inferred and
no record is filtered here - that is the later MixUA/MEMOIR wiring.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

pytest.importorskip("mcp", reason="the MCP adapter is optional")

from ultimate_agents.agent.engine_mcp import _read_memory, _write_memory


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


def _shadow_env(monkeypatch: pytest.MonkeyPatch, risk: str = "high") -> None:
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD", "1")
    monkeypatch.setenv("UC_MEMORY_USER_ID", "u1")
    monkeypatch.setenv("UC_MEMORY_AGENT_ID", "a1")
    monkeypatch.setenv("UC_MEMORY_RISK", risk)


def test_low_risk_memory_is_shadow_blocked_from_a_high_risk_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _shadow_env(monkeypatch)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=low", "uc.user=u1"]))
    with caplog.at_level(logging.INFO):
        result = asyncio.run(_read_memory(engine, {"key": "low"}))
    assert result[0].text == "body"
    assert "would be blocked" in caplog.text
    assert "risk_tier_too_permissive" in caplog.text


def test_same_or_higher_risk_memory_passes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _shadow_env(monkeypatch)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=high", "uc.user=u1"]))
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "high"}))
    assert "would be blocked" not in caplog.text


def test_identity_mismatch_is_shadow_blocked(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _shadow_env(monkeypatch)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=high", "uc.user=other"]))
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "other"}))
    assert "identity_mismatch" in caplog.text


def test_legacy_mixua_tags_and_env_are_enforced(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD", "1")
    monkeypatch.delenv("UC_MEMORY_USER_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_AGENT_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_RISK", raising=False)
    monkeypatch.setenv("UC_MIXUA_USER_ID", "alice")
    monkeypatch.setenv("UC_MIXUA_AGENT_ID", "agent-1")
    monkeypatch.setenv("UC_MIXUA_RISK_TIER", "high")
    engine = _Engine(
        _Entry("body", ["mixua:scope=user", "mixua:risk=low", "mixua:user=alice"])
    )
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "legacy"}))
    assert "risk_tier_too_permissive" in caplog.text


def test_missing_context_disables_the_shadow_check(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD", "1")
    monkeypatch.delenv("UC_MEMORY_USER_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_AGENT_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_RISK", raising=False)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=low", "uc.user=u1"]))
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "k"}))
    assert "would be blocked" not in caplog.text


def test_untagged_memory_is_unknown_and_visible(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _shadow_env(monkeypatch)
    engine = _Engine(_Entry("body"))
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "k"}))
    assert "would be blocked" not in caplog.text


def test_malformed_risk_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _shadow_env(monkeypatch)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=severe", "uc.user=u1"]))
    with caplog.at_level(logging.INFO):
        asyncio.run(_read_memory(engine, {"key": "k"}))
    assert "would be blocked" not in caplog.text


def test_enforce_refuses_a_blocked_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    _shadow_env(monkeypatch)
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD_ENFORCE", "1")
    engine = _Engine(_Entry("secret", ["uc.scope=user", "uc.risk=low", "uc.user=u1"]))
    result = asyncio.run(_read_memory(engine, {"key": "low"}))
    assert "fenced by the memory scope guard" in result[0].text
    assert "risk_tier_too_permissive" in result[0].text
    assert "secret" not in result[0].text


def test_enforce_allows_a_same_risk_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    _shadow_env(monkeypatch)
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD_ENFORCE", "1")
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=high", "uc.user=u1"]))
    result = asyncio.run(_read_memory(engine, {"key": "high"}))
    assert result[0].text == "body"


def test_enforce_without_context_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD", "1")
    monkeypatch.setenv("UC_MIXUA_SCOPE_GUARD_ENFORCE", "1")
    monkeypatch.delenv("UC_MEMORY_USER_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_AGENT_ID", raising=False)
    monkeypatch.delenv("UC_MEMORY_RISK", raising=False)
    engine = _Engine(_Entry("body", ["uc.scope=user", "uc.risk=low", "uc.user=u1"]))
    result = asyncio.run(_read_memory(engine, {"key": "k"}))
    assert result[0].text == "body"
