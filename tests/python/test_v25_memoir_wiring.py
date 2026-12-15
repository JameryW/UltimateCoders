"""MEMOIR lifecycle wiring for long-term memory (V25 #110)."""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.memory import memoir_tracker
from ultimate_coders.memory.memory import LongTermMemory, MemoryEntry

ENV = "UC_MEMOIR_LIFECYCLE"
EMBEDDING = [1.0, 0.0, 0.0, 0.0]


class _Engine:
    def __init__(self, entries: list[dict[str, object]] | None = None) -> None:
        self.entries = list(entries or [])
        self.searches: list[dict[str, object]] = []

    def write_memory(self, **kwargs: object) -> dict[str, object]:
        return self.entries.pop(0)

    def search_memory(self, **kwargs: object) -> list[dict[str, object]]:
        return list(self.searches)


def _entry(memory_id: str, content: str = "value", embedding=None) -> dict[str, object]:
    return {
        "id": memory_id,
        "key": {"scope": "global", "key": memory_id},
        "content": content,
        "embedding": embedding,
    }


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    memoir_tracker.reset_tracker()


def test_flag_off_tracks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine([_entry("m1", embedding=EMBEDDING)])
    LongTermMemory(engine).write("k", "value")
    assert memoir_tracker.tracked_ids() == ()
    assert memoir_tracker.track("x", "y", EMBEDDING) == ()


def test_write_tracks_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine([_entry("m1", embedding=EMBEDDING)])
    LongTermMemory(engine).write("k", "value")
    assert memoir_tracker.tracked_ids() == ("m1",)


def test_a_near_duplicate_write_reports_a_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine(
        [
            _entry("m1", "value one", EMBEDDING),
            _entry("m2", "value two", [1.0, 0.0, 0.0, 0.001]),
        ]
    )
    memory = LongTermMemory(engine)
    memory.write("k1", "value one")
    memory.write("k2", "value two")
    pairs = memoir_tracker.merge_pairs()
    assert ("m1", "m2") in pairs


def test_an_entry_without_embedding_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine([_entry("m1", embedding=None)])
    LongTermMemory(engine).write("k", "value")
    assert memoir_tracker.tracked_ids() == ()


def test_the_tracker_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setattr(memoir_tracker, "MAX_TRACKED", 1)
    memoir_tracker.track("m1", "one", EMBEDDING)
    memoir_tracker.track("m2", "two", EMBEDDING)
    assert memoir_tracker.tracked_ids() == ("m1",)


def test_search_tracks_its_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine([])
    engine.searches = [_entry("m1", embedding=EMBEDDING), _entry("m2", embedding=EMBEDDING)]
    entries = LongTermMemory(engine).search("value")
    assert len(entries) == 2
    assert memoir_tracker.tracked_ids() == ("m1", "m2")


def test_memory_entry_parses_an_embedding() -> None:
    entry = MemoryEntry.from_dict(_entry("m1", embedding=EMBEDDING))
    assert entry.embedding == EMBEDDING


def test_wiring_inventory_lists_the_tracker() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "memoir-lifecycle"
    )
    assert row.ledger == "#110"
    assert row.surface == "memory"
    assert row.env == ENV


def test_ucb_retrieve_needs_a_query_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    memoir_tracker.track("m1", "one", EMBEDDING)
    assert memoir_tracker.retrieve(None) == ()
    assert memoir_tracker.retrieve([1.0, 0.0, 0.0, 0.0]) == ("m1",)


def test_search_reranks_with_a_caller_supplied_query_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine([])
    engine.searches = [
        _entry("m1", "first", [1.0, 0.0, 0.0, 0.0]),
        _entry("m2", "second", [0.0, 1.0, 0.0, 0.0]),
    ]
    entries = LongTermMemory(engine).search(
        "second", query_vector=[0.0, 1.0, 0.0, 0.0]
    )
    assert [entry.id for entry in entries] == ["m2", "m1"]


def test_search_without_query_vector_keeps_engine_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    engine = _Engine([])
    engine.searches = [
        _entry("m1", "first", [1.0, 0.0, 0.0, 0.0]),
        _entry("m2", "second", [0.0, 1.0, 0.0, 0.0]),
    ]
    entries = LongTermMemory(engine).search("second")
    assert [entry.id for entry in entries] == ["m1", "m2"]
