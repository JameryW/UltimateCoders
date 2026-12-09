"""Worker wiring for the RepoAtlas source-index projection (ledger #39).

Retrieval hits become graph nodes with stable ids; the controller projects a
bounded source index instead of full snippets.  No call edges are invented, so
the topology view is intentionally not used here.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.search_cache import WorkerLocalCache
from ultimate_coders.agent.types import Subtask
from ultimate_coders.agent.worker import Worker
from ultimate_coders.search.repo_atlas_view import REPO_ATLAS_VIEW_ENABLED_ENV


def _entries() -> list[tuple[str, str, str, str, float]]:
    return [
        ("backend", "src/a.py", "def parse_config():\n    ...", "parse_config", 0.9),
        ("backend", "src/b.py", "class Loader:\n    ...", "Loader", 0.8),
    ]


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


def test_source_index_contains_hits_and_symbols() -> None:
    block = Worker()._build_atlas_block(_entries())
    assert block is not None
    assert block.startswith("## Repository atlas (source index)")
    assert "source_index" in block
    assert "[backend] src/a.py" in block
    assert "parse_config" in block


def test_empty_hits_have_no_projection() -> None:
    assert Worker()._build_atlas_block([]) is None


@pytest.mark.asyncio
async def test_worker_context_prefers_the_atlas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = MagicMock()
    engine.search.return_value = MagicMock(
        items=[
            _item("src/a.py", "def parse_config():\n    ...", "parse_config"),
            _item("src/b.py", "class Loader:\n    ...", "Loader"),
        ]
    )
    engine.list_repos.return_value = []
    worker = Worker(engine=engine)
    worker._search_cache = WorkerLocalCache()
    subtask = Subtask(id="s1", description="fix parse config", project_id="backend")

    legacy = await worker._build_search_context(subtask)
    assert legacy is not None
    assert "Related code from indexed repositories" in legacy

    monkeypatch.setenv(REPO_ATLAS_VIEW_ENABLED_ENV, "1")
    atlas = await worker._build_search_context(subtask)
    assert atlas is not None
    assert "## Repository atlas (source index)" in atlas
    assert "[backend] src/a.py" in atlas


def test_wiring_inventory_lists_the_atlas() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "repo-atlas-view"
    )
    assert row.ledger == "#39"
    assert row.surface == "worker"
    assert row.env == REPO_ATLAS_VIEW_ENABLED_ENV
