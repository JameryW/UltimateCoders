"""V20 #81: long-term memory search routes semantic and lexical results."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.memory import mem_sidecar, memory

ENV = mem_sidecar.MEM_SIDECAR_ENV
CONFIDENCE_ENV = mem_sidecar.MEM_SIDECAR_CONFIDENCE_ENV


class _Report:
    def __init__(self, route: str, memory_id: str | None, tokens: int) -> None:
        self.route = route
        self.memory_id = memory_id
        self.reason = "test route"
        self.tokens = tokens


class _FakeSidecar:
    def __init__(
        self, max_prefetch: int | None = None, confidence_threshold: float | None = None
    ) -> None:
        self.threshold = 0.6 if confidence_threshold is None else confidence_threshold
        self.hooks: dict[str, list[str]] = {}
        self.prefetched: dict[str, tuple[str, float]] = {}
        self.recorded: list[tuple] = []

    def register_hook(self, event: str, memory_ids: list[str]) -> None:
        self.hooks[event] = list(memory_ids)

    def on_event(self, event: str) -> list[str]:
        return self.hooks.get(event, [])

    def observe_prediction(self, event: str, memory_id: str, probability: float) -> None:
        self.prefetched[event] = (memory_id, probability)

    def take_prefetch(self, event: str) -> tuple[str, float] | None:
        return self.prefetched.pop(event, None)

    def route(
        self,
        weight_memory: tuple | None,
        text_memory: tuple | None,
        verification_passed: bool,
    ) -> _Report:
        self.recorded.append((weight_memory, text_memory, verification_passed))
        if weight_memory and verification_passed and weight_memory[2] >= self.threshold:
            return _Report("weight", weight_memory[0], weight_memory[3])
        if text_memory:
            return _Report("text", text_memory[0], text_memory[3])
        return _Report("none", None, 0)


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyMemSidecar = _FakeSidecar  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(CONFIDENCE_ENV, raising=False)


def _entry(entry_id: str, content: str) -> memory.MemoryEntry:
    return memory.MemoryEntry(
        id=entry_id,
        content=content,
        key=memory.MemoryKey(scope="global", key=entry_id),
    )


def test_flag_off_keeps_semantic_results(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    semantic = [_entry("semantic", "semantic content")]
    lexical = [_entry("lexical", "lexical content")]
    assert mem_sidecar.select_memory(semantic, 0.9, lexical) == semantic


def test_high_score_routes_to_semantic_and_low_score_to_lexical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    semantic = [_entry("semantic", "semantic content")]
    lexical = [_entry("lexical", "lexical content")]
    assert mem_sidecar.select_memory(semantic, 0.9, lexical) == semantic
    assert mem_sidecar.select_memory(semantic, 0.4, lexical) == lexical
    assert mem_sidecar.select_memory(semantic, 0.4, []) == []


def test_missing_semantic_identity_keeps_old_semantic_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    semantic = [memory.MemoryEntry(content="content")]
    assert mem_sidecar.select_memory(semantic, 0.9, []) == semantic


def test_long_term_memory_search_uses_sidecar_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    semantic = _entry("semantic", "semantic content")
    lexical = _entry("lexical", "lexical content")

    class _Engine:
        def __init__(self, score: float) -> None:
            self.score = score

        def search_memory(self, **kwargs):
            return [SimpleNamespace(entry=semantic, score=self.score)]

    monkeypatch.setattr(
        memory,
        "_recall_entries",
        lambda pattern, limit, **kwargs: [lexical],
    )
    monkeypatch.setattr(memory, "track_memoir", lambda *args, **kwargs: ())
    high = memory.LongTermMemory(_Engine(0.9)).search("query")
    assert [entry.id for entry in high] == ["semantic"]
    low = memory.LongTermMemory(_Engine(0.4)).search("query")
    assert [entry.id for entry in low] == ["lexical"]


def test_low_score_without_lexical_journal_keeps_semantic_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    semantic = _entry("semantic", "semantic content")

    class _Engine:
        def search_memory(self, **kwargs):
            return [SimpleNamespace(entry=semantic, score=0.4)]

    monkeypatch.setattr(memory, "_recall_entries", lambda pattern, limit, **kwargs: [])
    monkeypatch.setattr(memory, "track_memoir", lambda *args, **kwargs: ())
    results = memory.LongTermMemory(_Engine()).search("query", project_id="app")
    assert [entry.id for entry in results] == ["semantic"]


def test_pyo3_binding_routes_and_exposes_hooks_prefetch() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    sidecar_cls = getattr(core, "PyMemSidecar", None)
    if sidecar_cls is None:
        pytest.skip("PyO3 MemSidecar binding not built in this environment")
    sidecar = sidecar_cls(8, 0.6)
    weight = ("w", "weight content", 0.9, 20)
    text = ("t", "text content", 0.1, 10)
    chosen = sidecar.route(weight, text, True)
    assert chosen.route == "weight"
    assert chosen.memory_id == "w"
    assert chosen.tokens == 20
    fallback = sidecar.route(("w", "weight content", 0.4, 20), text, True)
    assert fallback.route == "text"
    assert fallback.memory_id == "t"
    empty = sidecar.route(None, None, True)
    assert empty.route == "none"
    sidecar.register_hook("read_file", ["m1"])
    assert sidecar.on_event("read_file") == ["m1"]
    sidecar.observe_prediction("read_file", "m1", 0.9)
    assert sidecar.take_prefetch("read_file") == ("m1", 0.9)
    stats = sidecar.stats()
    assert stats[0] == 1
    assert stats[1] == 1
    assert stats[2] == 1
    assert stats[3] == 1
