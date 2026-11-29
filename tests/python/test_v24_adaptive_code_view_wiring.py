"""Worker wiring for the task-adaptive code-view router (ledger item #104).

The router module and its legacy caller predate this wiring: the worker used
to shape retrieval hits exclusively through Rivet.  These tests exercise the
real seam, ``Worker._build_search_context``, and pin the three properties the
wiring exists for:

* a fault-localisation task gets AST/dependency projections instead of full
  snippets, and the block is measurably smaller than the legacy one;
* a general edit keeps the hybrid snippet, so the router is not just a
  lossy trimmer;
* an adaptive block takes precedence over Rivet when both flags are set, and
  the rendered block stays inside ``UC_CONTEXT_BUDGET_TOKENS``.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.search_cache import WorkerLocalCache
from ultimate_coders.agent.types import Subtask
from ultimate_coders.agent.worker import Worker
from ultimate_coders.search.adaptive_code_view import (
    ADAPTIVE_CODE_VIEW_ENV,
    estimate_tokens,
)

SAMPLE = """import os
from typing import Any


def authenticate(user, pwd):
    # BODY_MARKER: the full body is only useful to the hybrid view
    token = verify(user, pwd)
    audit_event(user)
    return token


def login(user, pwd):
    return authenticate(user, pwd)
"""


def _item(
    *,
    repo: str = "backend",
    path: str = "src/auth.py",
    snippet: str = SAMPLE,
    symbol: str = "authenticate",
    score: float = 0.9,
) -> MagicMock:
    item = MagicMock()
    item.repo_id = repo
    item.file_path = path
    item.content_snippet = snippet
    item.symbol_name = symbol
    item.match_type = "ast"
    item.score = score
    item.start_line = 1
    item.end_line = 12
    return item


def _engine(items: list[MagicMock]) -> MagicMock:
    engine = MagicMock()
    engine.search.return_value = MagicMock(items=items)
    engine.list_repos.return_value = []
    return engine


def _worker(items: list[MagicMock]) -> Worker:
    worker = Worker(engine=_engine(items))
    # The default cache is a process singleton; isolate this test's hits.
    worker._search_cache = WorkerLocalCache()
    return worker


def _clear_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        ADAPTIVE_CODE_VIEW_ENV,
        "UC_RIVET_SHAPER",
        "UC_MEMCREDIT",
        "UC_CONTEXT_BUDGET_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_fault_localization_uses_compact_ast_and_deps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_flags(monkeypatch)
    st = Subtask(id="s1", description="fix traceback in authenticate", project_id="backend")
    worker = _worker([_item()])

    legacy = await worker._build_search_context(st)
    assert legacy is not None
    assert "BODY_MARKER" in legacy

    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    adaptive = await worker._build_search_context(st)
    assert adaptive is not None
    assert "[ast]" in adaptive
    assert "[deps]" in adaptive
    assert "import os" in adaptive
    assert "def authenticate(user, pwd):" in adaptive
    assert "BODY_MARKER" not in adaptive
    assert len(adaptive) < len(legacy)
    # The ledger's 25-39% range is a property of the projection, not of this
    # fixture; the fixture is deliberately body-heavy, so pin only the lower
    # bound the wiring must never undercut.
    assert len(adaptive) <= int(len(legacy) * 0.75)


@pytest.mark.asyncio
async def test_general_edit_keeps_the_hybrid_snippet(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    st = Subtask(id="s1", description="add a helper for summaries", project_id="backend")

    ctx = await _worker([_item()])._build_search_context(st)
    assert ctx is not None
    assert "[hybrid]" in ctx
    assert "BODY_MARKER" in ctx


@pytest.mark.asyncio
async def test_security_task_prefers_call_sites_then_ast(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    st = Subtask(id="s1", description="prevent injection in authenticate", project_id="backend")

    ctx = await _worker([_item()])._build_search_context(st)
    assert ctx is not None
    assert "[callgraph]" in ctx
    assert "return authenticate(user, pwd)" in ctx
    assert "[ast]" in ctx
    assert "BODY_MARKER" not in ctx


@pytest.mark.asyncio
async def test_test_reproduction_can_select_the_docs_view(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    docs = _item(
        repo="backend",
        path="docs/auth.md",
        snippet="# Auth\n\nHow login works.\n\nSecond paragraph.\n",
        symbol="",
    )
    st = Subtask(id="s1", description="reproduce the failing login test", project_id="backend")

    ctx = await _worker([_item(), docs])._build_search_context(st)
    assert ctx is not None
    assert "[hybrid]" in ctx
    assert "[docs]" in ctx
    assert "How login works." in ctx


@pytest.mark.asyncio
async def test_adaptive_block_wins_over_rivet_when_both_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    monkeypatch.setenv("UC_RIVET_SHAPER", "1")
    st = Subtask(id="s1", description="fix traceback in authenticate", project_id="backend")

    ctx = await _worker([_item()])._build_search_context(st)
    assert ctx is not None
    assert "[ast]" in ctx
    assert "BODY_MARKER" not in ctx


@pytest.mark.asyncio
async def test_adaptive_block_stays_inside_the_context_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    monkeypatch.setenv("UC_CONTEXT_BUDGET_TOKENS", "256")
    items = [_item(path=f"src/auth{index}.py", snippet="x" * 4000) for index in range(3)]
    st = Subtask(id="s1", description="add a helper for summaries", project_id="backend")

    ctx = await _worker(items)._build_search_context(st)
    assert ctx is not None
    assert estimate_tokens(ctx) <= 256


@pytest.mark.asyncio
async def test_two_hits_in_the_same_file_are_not_collapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")
    other = _item(
        symbol="login",
        snippet="def login(user, pwd):\n    return authenticate(user, pwd)\n",
    )
    st = Subtask(id="s1", description="fix traceback in authenticate", project_id="backend")

    ctx = await _worker([_item(), other])._build_search_context(st)
    assert ctx is not None
    assert "def authenticate(user, pwd):" in ctx
    assert "def login(user, pwd):" in ctx


@pytest.mark.asyncio
async def test_adaptive_shaping_failure_falls_back_to_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_flags(monkeypatch)
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "1")

    def _boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("renderer bug")

    monkeypatch.setattr("ultimate_coders.search.adaptive_code_view.render_view", _boom)
    st = Subtask(id="s1", description="fix traceback in authenticate", project_id="backend")

    ctx = await _worker([_item()])._build_search_context(st)
    assert ctx is not None
    assert "### [backend] src/auth.py" in ctx
    assert "BODY_MARKER" in ctx


def test_wiring_inventory_lists_the_adaptive_view() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "adaptive-code-view"
    )
    assert row.ledger == "#104"
    assert row.surface == "worker"
    assert row.env == ADAPTIVE_CODE_VIEW_ENV
