"""Phase 1 provenance tags: writers stamp them, readers ignore them."""

from __future__ import annotations

import pytest
from ultimate_coders.memory.memory import LongTermMemory, ShortTermMemory
from ultimate_coders.memory.provenance import (
    AGENT_ID_ENV,
    FLAG_ENV,
    RISK_ENV,
    SCOPE_ENV,
    USER_ID_ENV,
    apply_provenance,
    current_provenance,
    parse_tags,
    provenance_enabled,
)


class _Engine:
    """Records the kwargs of every ``write_memory`` call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def write_memory(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(kwargs)
        return {
            "key": kwargs.get("key", ""),
            "content": kwargs.get("content", ""),
            "tags": kwargs.get("tags") or [],
        }


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (FLAG_ENV, USER_ID_ENV, AGENT_ID_ENV, SCOPE_ENV, RISK_ENV):
        monkeypatch.delenv(name, raising=False)


def test_flag_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    assert provenance_enabled() is False
    assert apply_provenance(["team:core"]) == ["team:core"]
    assert apply_provenance(None) is None


def test_default_provenance_is_global_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "1")
    assert apply_provenance(["team:core"]) == [
        "team:core",
        "uc.scope=global",
        "uc.risk=unknown",
    ]


def test_environment_supplies_identity_and_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "on")
    monkeypatch.setenv(SCOPE_ENV, "user-agent")
    monkeypatch.setenv(RISK_ENV, "medium")
    monkeypatch.setenv(USER_ID_ENV, "u1")
    monkeypatch.setenv(AGENT_ID_ENV, "a1")
    assert apply_provenance(None) == [
        "uc.scope=user-agent",
        "uc.risk=medium",
        "uc.user=u1",
        "uc.agent=a1",
    ]


def test_an_explicit_tag_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "1")
    monkeypatch.setenv(RISK_ENV, "low")
    tags = apply_provenance(["uc.risk=high"])
    assert "uc.risk=low" not in tags
    assert tags.count("uc.risk=high") == 1


def test_malformed_environment_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "1")
    monkeypatch.setenv(RISK_ENV, "catastrophic")
    monkeypatch.setenv(SCOPE_ENV, "team")
    provenance = current_provenance()
    assert provenance.risk == "unknown"
    assert provenance.scope == "global"


def test_parse_tags_ignores_malformed_entries() -> None:
    parsed = parse_tags(["uc.scope=global", "uc.risk=", "other", "uc.agent=a1"])
    assert parsed == {"scope": "global", "agent": "a1"}


def test_short_term_write_stamps_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "1")
    monkeypatch.setenv(RISK_ENV, "high")
    engine = _Engine()
    entry = ShortTermMemory(engine).write("k", "v", task_id="t1")
    call = engine.calls[0]
    assert "uc.scope=global" in call["tags"]
    assert "uc.risk=high" in call["tags"]
    assert "uc.risk=high" in entry.tags


def test_long_term_write_keeps_caller_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(FLAG_ENV, "1")
    engine = _Engine()
    LongTermMemory(engine).write("k", "v", tags=["team:core"])
    tags = engine.calls[0]["tags"]
    assert tags[0] == "team:core"
    assert "uc.scope=global" in tags


def test_flag_off_passes_tags_through_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    engine = _Engine()
    ShortTermMemory(engine).write("k", "v", task_id="t1", tags=["team:core"])
    assert engine.calls[0]["tags"] == ["team:core"]
