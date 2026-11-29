"""Worker wiring for the latent-space document graft planner (ledger item #108).

The planner's own unit tests live in ``test_v24_cache_graft.py``.  This file
pins the seam the worker uses: retrieval hits become documents in score order,
the shared context budget decides which documents survive and how much of the
tail is kept, and the prompt rendering runs on the grafted list.  No KV cache
or embedding is involved.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.search_cache import WorkerLocalCache
from ultimate_coders.agent.types import Subtask
from ultimate_coders.agent.worker import Worker
from ultimate_coders.search.adaptive_code_view import estimate_tokens
from ultimate_coders.search.cache_graft import CACHE_GRAFT_ENV


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        CACHE_GRAFT_ENV,
        "UC_CONTEXT_BUDGET_TOKENS",
        "UC_ADAPTIVE_CODE_VIEW",
        "UC_RIVET_SHAPER",
        "UC_MEMCREDIT",
    ):
        monkeypatch.delenv(name, raising=False)


def _entries(snippets: list[str]) -> list[tuple[str, str, str, str, float]]:
    return [
        ("backend", f"src/file{index}.py", snippet, f"symbol{index}", 1.0 - index * 0.1)
        for index, snippet in enumerate(snippets)
    ]


def _worker(items: list[MagicMock]) -> Worker:
    engine = MagicMock()
    engine.search.return_value = MagicMock(items=items)
    engine.list_repos.return_value = []
    worker = Worker(engine=engine)
    worker._search_cache = WorkerLocalCache()
    return worker


def _item(path: str, snippet: str, symbol: str) -> MagicMock:
    item = MagicMock()
    item.repo_id = "backend"
    item.file_path = path
    item.content_snippet = snippet
    item.symbol_name = symbol
    item.match_type = "text"
    item.score = 0.9
    item.start_line = 1
    item.end_line = 2
    return item


def test_flag_off_returns_the_entries_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    entries = _entries(["small snippet", "another snippet"])
    assert Worker()._graft_search_entries(entries) == entries


def test_empty_entries_stay_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(CACHE_GRAFT_ENV, "1")
    assert Worker()._graft_search_entries([]) == []


def test_budget_drops_the_documents_past_the_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(CACHE_GRAFT_ENV, "1")
    monkeypatch.setenv("UC_CONTEXT_BUDGET_TOKENS", "256")
    entries = _entries(["a" * 4000, "b" * 4000, "c" * 4000])

    grafted = Worker()._graft_search_entries(entries)
    assert len(grafted) == 1
    assert grafted[0][0] == "backend"
    assert grafted[0][1] == "src/file0.py"
    assert len(grafted[0][2]) <= 256 * 4
    assert sum(estimate_tokens(snippet) for _, _, snippet, _, _ in grafted) <= 256


def test_small_documents_fit_without_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(CACHE_GRAFT_ENV, "1")
    entries = _entries(["a" * 100, "b" * 100, "c" * 100])

    grafted = Worker()._graft_search_entries(entries)
    assert [path for _, path, _, _, _ in grafted] == [
        "src/file0.py",
        "src/file1.py",
        "src/file2.py",
    ]
    assert [snippet for _, _, snippet, _, _ in grafted] == [
        "a" * 100,
        "b" * 100,
        "c" * 100,
    ]


@pytest.mark.asyncio
async def test_worker_context_is_built_from_the_grafted_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("UC_CONTEXT_BUDGET_TOKENS", "256")
    items = [
        _item("src/first.py", "FIRST_MARKER " + "x" * 4000, "first"),
        _item("src/second.py", "SECOND_MARKER " + "y" * 4000, "second"),
    ]
    st = Subtask(id="s1", description="add a helper", project_id="backend")
    worker = _worker(items)

    legacy = await worker._build_search_context(st)
    assert legacy is not None
    assert "FIRST_MARKER" in legacy
    assert "SECOND_MARKER" in legacy

    monkeypatch.setenv(CACHE_GRAFT_ENV, "1")
    grafted = await worker._build_search_context(st)
    assert grafted is not None
    assert "FIRST_MARKER" in grafted
    assert "SECOND_MARKER" not in grafted


def test_wiring_inventory_lists_the_cache_graft() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "cache-graft"
    )
    assert row.ledger == "#108"
    assert row.surface == "worker"
    assert row.env == CACHE_GRAFT_ENV
