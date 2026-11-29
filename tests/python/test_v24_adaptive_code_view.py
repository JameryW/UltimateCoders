from __future__ import annotations

import pytest
from ultimate_coders.search.adaptive_code_view import (
    ADAPTIVE_CODE_VIEW_ENV,
    AdaptiveCodeViewRouter,
    CodeCandidate,
    TaskKind,
    ViewKind,
    adaptive_code_view_enabled,
    classify_task,
    estimate_tokens,
    render_view,
    supported_views,
)


def candidate(path: str, **kwargs: object) -> CodeCandidate:
    return CodeCandidate(path=path, **kwargs)


def test_flag_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ADAPTIVE_CODE_VIEW_ENV, raising=False)
    assert not adaptive_code_view_enabled()
    monkeypatch.setenv(ADAPTIVE_CODE_VIEW_ENV, "yes")
    assert adaptive_code_view_enabled()


def test_fault_localization_prefers_ast_and_deps() -> None:
    plan = AdaptiveCodeViewRouter().route(
        TaskKind.FAULT_LOCALIZATION,
        [candidate("src/a.py", has_ast=True, has_deps=True, relevance=0.8)],
    )
    assert {selection.view for selection in plan.views} == {ViewKind.AST, ViewKind.DEPS}


def test_security_patch_prefers_callgraph_then_ast() -> None:
    plan = AdaptiveCodeViewRouter().route(
        TaskKind.SECURITY_PATCH,
        [candidate("src/a.py", has_ast=True, has_callgraph=True)],
    )
    assert plan.views[0].view == ViewKind.CALLGRAPH
    assert plan.views[1].view == ViewKind.AST


def test_test_reproduction_prefers_hybrid_and_docs() -> None:
    plan = AdaptiveCodeViewRouter().route(
        TaskKind.TEST_REPRODUCTION,
        [candidate("tests/test_a.py", has_hybrid=True, has_docs=True)],
    )
    assert {selection.view for selection in plan.views} == {ViewKind.HYBRID, ViewKind.DOCS}


def test_general_task_uses_hybrid() -> None:
    plan = AdaptiveCodeViewRouter().route(
        TaskKind.GENERAL, [candidate("src/a.py", has_hybrid=True)]
    )
    assert len(plan.views) == 1
    assert plan.views[0].view == ViewKind.HYBRID


def test_budget_degradation_keeps_one_view() -> None:
    plan = AdaptiveCodeViewRouter(budget_tokens=100).route(
        TaskKind.FAULT_LOCALIZATION,
        [candidate("src/a.py", token_estimate=5000, has_ast=True, has_deps=True)],
    )
    assert plan.degraded
    assert len(plan.views) == 1
    assert plan.views[0].token_estimate == 100


def test_unknown_task_is_rejected() -> None:
    with pytest.raises(ValueError):
        AdaptiveCodeViewRouter().route("unknown", [])


def test_invalid_candidate_is_rejected() -> None:
    with pytest.raises(ValueError):
        CodeCandidate("", token_estimate=10)
    with pytest.raises(ValueError):
        CodeCandidate("src/a.py", token_estimate=0)


def test_empty_candidates_returns_empty_plan() -> None:
    plan = AdaptiveCodeViewRouter().route(TaskKind.GENERAL, [])
    assert plan.views == ()
    assert not plan.degraded


def test_render_is_stable() -> None:
    plan = AdaptiveCodeViewRouter().route(
        TaskKind.GENERAL,
        [candidate("src/a.py", has_hybrid=True, token_estimate=50)],
    )
    assert "src/a.py" in plan.render()
    assert "[hybrid]" in plan.render()


SAMPLE = """import os
from typing import Any


def authenticate(user, pwd):
    token = verify(user, pwd)
    return token


def login(user, pwd):
    return authenticate(user, pwd)
"""


def test_classify_task_prefers_security_over_fault() -> None:
    assert classify_task("fix a vulnerability in the login parser") == TaskKind.SECURITY_PATCH


def test_classify_task_detects_test_reproduction() -> None:
    assert classify_task("reproduce the failing pytest case") == TaskKind.TEST_REPRODUCTION


def test_classify_task_detects_fault_localization() -> None:
    assert classify_task("traceback when the cache is empty") == TaskKind.FAULT_LOCALIZATION


def test_classify_task_falls_back_to_general() -> None:
    assert classify_task("add a small helper for summaries") == TaskKind.GENERAL


def test_supported_views_come_from_the_snippet_not_the_task() -> None:
    views = supported_views("src/auth.py", SAMPLE, "authenticate")
    assert views == (ViewKind.HYBRID, ViewKind.AST, ViewKind.CALLGRAPH, ViewKind.DEPS)

    docs = supported_views("README.md", "# Auth\n\nHow login works.\n")
    assert ViewKind.DOCS in docs
    assert ViewKind.AST not in docs


def test_from_snippet_sets_capability_flags_and_cheapest_size() -> None:
    item = CodeCandidate.from_snippet("src/auth.py", SAMPLE, symbol="authenticate")
    assert item.has_ast and item.has_callgraph and item.has_deps and item.has_hybrid
    assert not item.has_docs
    assert item.token_estimate < estimate_tokens(SAMPLE)


def test_ast_view_keeps_the_signature_not_the_body() -> None:
    text = render_view(ViewKind.AST, path="src/auth.py", symbol="authenticate", content=SAMPLE)
    assert "def authenticate(user, pwd):" in text
    assert "token = verify(user, pwd)" not in text
    assert "[ast]" in text


def test_ast_view_recognizes_rust_pub_fn() -> None:
    code = "pub fn parse(input: &str) -> Result<()> {\n    validate(input)?;\n    Ok(())\n}\n"
    assert ViewKind.AST in supported_views("crates/core/src/lib.rs", code, "parse")
    text = render_view(ViewKind.AST, path="crates/core/src/lib.rs", symbol="parse", content=code)
    assert "pub fn parse(input: &str) -> Result<()> {" in text
    assert "validate(input)?" not in text


def test_callgraph_view_keeps_call_sites() -> None:
    text = render_view(
        ViewKind.CALLGRAPH,
        path="src/auth.py",
        symbol="authenticate",
        content=SAMPLE,
    )
    assert "return authenticate(user, pwd)" in text
    assert "def authenticate" not in text


def test_deps_view_keeps_imports() -> None:
    text = render_view(ViewKind.DEPS, path="src/auth.py", content=SAMPLE)
    assert "import os" in text
    assert "from typing import Any" in text
    assert "def login" not in text


def test_docs_view_keeps_the_opening_paragraph() -> None:
    text = render_view(
        ViewKind.DOCS,
        path="README.md",
        content="# Auth\n\nHow login works.\n\nSecond paragraph.\n",
    )
    assert "# Auth" in text
    assert "How login works." in text
    assert "Second paragraph." not in text


def test_render_view_respects_the_token_limit() -> None:
    text = render_view(
        ViewKind.HYBRID,
        path="src/auth.py",
        content="x" * 4000,
        limit_tokens=20,
    )
    assert text.endswith("...")
    assert estimate_tokens(text) <= 20


def test_unknown_view_and_empty_content_render_nothing() -> None:
    assert render_view("unknown", path="a.py", content=SAMPLE) == ""
    assert render_view(ViewKind.AST, path="a.py", content="") == ""
