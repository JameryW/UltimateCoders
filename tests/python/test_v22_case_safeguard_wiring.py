"""Worker wiring for the CASE-Bench safeguard context (ledger #94).

The retrieval hit set already carries symbol names and snippets, so the worker
can derive a small reverse call graph: a hit whose snippet mentions a guard
symbol is treated as protected by it.  Guards are then hoisted above the code
they protect.  Everything here is lexical and deterministic - no model, no file
parsing, no new dependency.
"""

from __future__ import annotations

import pytest
from ultimate_coders.agent import wiring_status
from ultimate_coders.agent.worker import (
    Worker,
    _guard_kind_name,
    _mentions_symbol,
    _with_prelude,
)
from ultimate_coders.search.case_safeguard_ctx import CASE_SAFEGUARD_CTX_ENV

Entries = list[tuple[str, str, str, str, float]]


def _worker() -> Worker:
    return object.__new__(Worker)


def _entries() -> Entries:
    return [
        (
            "repo",
            "src/handler.py",
            "def handler(request):\n    user = check_auth(request)\n    return user",
            "handler",
            0.9,
        ),
        (
            "repo",
            "src/auth.py",
            "def check_auth(request):\n    return request.user",
            "check_auth",
            0.8,
        ),
    ]


def test_flag_off_contributes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CASE_SAFEGUARD_CTX_ENV, raising=False)
    assert _worker()._case_safeguard_block(_entries()) is None


def test_upstream_guard_is_hoisted_above_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CASE_SAFEGUARD_CTX_ENV, "1")
    block = _worker()._case_safeguard_block(_entries())
    assert block is not None
    assert block.startswith("## Safety guards (must remain)")
    assert "Target: handler" in block
    assert "- auth: check_auth" in block
    assert "depth 1" in block


def test_unmentioned_guard_is_not_hoisted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CASE_SAFEGUARD_CTX_ENV, "1")
    entries = [
        ("repo", "src/handler.py", "def handler():\n    return 1", "handler", 0.9),
        ("repo", "src/auth.py", "def check_auth(): ...", "check_auth", 0.8),
    ]
    assert _worker()._case_safeguard_block(entries) is None


def test_guard_mentioned_a_couple_of_hops_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CASE_SAFEGUARD_CTX_ENV, "1")
    entries = [
        ("repo", "src/handler.py", "def handler():\n    return sanitize(raw)", "handler", 0.9),
        ("repo", "src/sanitize.py", "def sanitize(v):\n    return bound(v)", "sanitize", 0.7),
        ("repo", "src/bounds.py", "def bound(v):\n    return v", "bound", 0.6),
    ]
    block = _worker()._case_safeguard_block(entries)
    assert block is not None
    assert "sanitize" in block
    assert "bound" in block


def test_missing_target_symbol_keeps_the_legacy_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CASE_SAFEGUARD_CTX_ENV, "1")
    entries = [
        ("repo", "src/handler.py", "check_auth()", "", 0.9),
        ("repo", "src/auth.py", "def check_auth(): ...", "check_auth", 0.8),
    ]
    assert _worker()._case_safeguard_block(entries) is None


def test_guard_names_split_camel_case_and_snake_case() -> None:
    assert _guard_kind_name("check_auth") == "auth"
    # Auth words win when a name carries both (a token check is an auth guard).
    assert _guard_kind_name("validateToken") == "auth"
    assert _guard_kind_name("validate_input") == "input_sanitization"
    assert _guard_kind_name("clamp_length") == "bounds_check"
    # Whole words only: a tokenizer is not a token guard.
    assert _guard_kind_name("tokenizer") is None
    assert _guard_kind_name("handler") is None


def test_mentions_symbol_requires_an_identifier_boundary() -> None:
    assert _mentions_symbol("user = check_auth(request)", "check_auth")
    assert not _mentions_symbol("user = check_authz(request)", "check_auth")


def test_prelude_never_invents_a_block() -> None:
    assert _with_prelude(None, "body") == "body"
    assert _with_prelude("guards", None) is None
    assert _with_prelude("guards", "body") == "guards\n\nbody"


def test_wiring_inventory_lists_the_safeguard_context() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "case-safeguard-context"
    )
    assert row.ledger == "#94"
    assert row.surface == "worker"
    assert row.env == CASE_SAFEGUARD_CTX_ENV
