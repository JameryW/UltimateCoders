"""PlanTERS fence wiring at the engine MCP tool boundary (ledger item #105).

The policy itself is unit-tested in Rust.  These tests cover the seam the
worker sees: the adapter prefers the PyO3 policy when the extension exports it,
falls back to the deterministic mirror otherwise, and the MCP gate revokes
injectable/side-effect tools after an untrusted read while read-only tools stay
available.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from ultimate_coders.agent import engine_mcp, wiring_status
from ultimate_coders.agent.planters_fence import (
    APPROVAL_BUDGET_ENV,
    APPROVED_TOOL_ENV,
    INJECTABLE,
    PLANTERS_FENCE_ENV,
    READ_ONLY,
    SIDE_EFFECT,
    PlanterToolGate,
    _PythonFence,
    _RustFence,
    approved_tool_name,
    build_fence,
    new_fence,
    planters_fence_enabled,
)

TOOL_MAP = {
    "search_code": READ_ONLY,
    "read_memory": READ_ONLY,
    "web_search": INJECTABLE,
    "web_fetch": INJECTABLE,
    "write_memory": SIDE_EFFECT,
    "remember_coding_memory": SIDE_EFFECT,
}


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        PLANTERS_FENCE_ENV,
        APPROVED_TOOL_ENV,
        APPROVAL_BUDGET_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def test_flag_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    assert not planters_fence_enabled()
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "yes")
    assert planters_fence_enabled()


def test_flag_off_builds_no_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    assert build_fence() is None


def test_flag_on_builds_a_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "1")
    fence = build_fence()
    assert fence is not None
    assert not fence.is_tainted()
    assert fence.authorize("write_memory", SIDE_EFFECT)[0] is True


def test_approved_tool_env_survives_taint(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "1")
    monkeypatch.setenv(APPROVED_TOOL_ENV, "write_memory")
    fence = build_fence()
    assert fence is not None
    gate = PlanterToolGate(
        fence,
        TOOL_MAP,
        {"web_fetch"},
        pre_approved_tool=approved_tool_name(),
    )

    gate.note_call("web_fetch")
    assert gate.allows("write_memory")
    assert not gate.allows("remember_coding_memory")
    assert not gate.allows("web_fetch")


def test_unknown_approved_tool_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "1")
    monkeypatch.setenv(APPROVED_TOOL_ENV, "ghost_tool")
    fence = build_fence()
    assert fence is not None
    gate = PlanterToolGate(
        fence,
        TOOL_MAP,
        {"web_fetch"},
        pre_approved_tool=approved_tool_name(),
    )

    gate.note_call("web_fetch")
    assert not gate.allows("write_memory")


def test_missing_extension_uses_the_fail_closed_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setattr(
        "ultimate_coders.agent.planters_fence._rust_fence_class",
        lambda: None,
    )
    fence = new_fence(3)
    assert fence.backend == "python"
    fence.read_untrusted()
    assert fence.authorize("write_memory", SIDE_EFFECT)[0] is False
    assert fence.authorize("search_code", READ_ONLY)[0] is True


def test_gate_revokes_privileged_tools_after_an_untrusted_read() -> None:
    fence = new_fence(3)
    gate = PlanterToolGate(fence, TOOL_MAP, {"web_search", "web_fetch"})

    assert gate.allows("web_fetch")
    assert gate.note_call("web_fetch") is True
    assert gate.tainted
    assert gate.allows("search_code")
    assert gate.allows("read_memory")
    assert not gate.allows("write_memory")
    assert not gate.allows("web_search")
    assert gate.decision("write_memory").requires_review
    assert gate.note_call("web_fetch") is False  # already tainted


def test_gate_hides_revoked_tools_and_keeps_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "1")
    fence = build_fence()
    assert fence is not None
    gate = PlanterToolGate(fence, TOOL_MAP, {"web_fetch"})
    gate.note_call("web_fetch")

    tools = [SimpleNamespace(name=name) for name in TOOL_MAP]
    visible = [tool.name for tool in gate.filter_tools(tools)]
    assert visible == ["search_code", "read_memory"]


def test_preapproved_tool_keeps_working_after_a_second_untrusted_read() -> None:
    gate = PlanterToolGate(
        new_fence(3),
        TOOL_MAP,
        {"web_fetch"},
        pre_approved_tool="web_fetch",
    )
    assert gate.note_call("web_fetch") is True
    assert gate.allows("web_fetch")
    assert gate.note_call("web_fetch") is False
    assert gate.allows("web_fetch")


def test_gate_denies_an_unclassified_tool() -> None:
    gate = PlanterToolGate(new_fence(3), TOOL_MAP, {"web_fetch"})
    decision = gate.decision("new_unclassified_tool")
    assert not decision.allowed
    assert "unclassified" in decision.reason


def test_gate_taints_only_on_untrusted_reads() -> None:
    gate = PlanterToolGate(new_fence(3), TOOL_MAP, {"web_fetch"})
    assert gate.note_call("search_code") is False
    assert not gate.tainted
    assert gate.note_call("web_fetch") is True
    assert gate.tainted


def test_python_mirror_matches_the_rust_policy() -> None:
    try:
        from ultimate_coders._uc_core import PyPlanterFence
    except (ImportError, AttributeError):
        pytest.skip("PyPlanterFence is not exported by this build")

    mirror = _PythonFence(2)
    rust = _RustFence(PyPlanterFence(2))

    def compare(tool: str, tool_class: str) -> None:
        assert mirror.authorize(tool, tool_class) == rust.authorize(tool, tool_class)

    compare("write_memory", SIDE_EFFECT)
    mirror.read_untrusted()
    rust.read_untrusted()
    compare("write_memory", SIDE_EFFECT)
    compare("search_code", READ_ONLY)

    mirror_review = mirror.request_human_review("write_memory", "needed")
    rust_review = rust.request_human_review("write_memory", "needed")
    assert mirror_review == rust_review
    mirror.approve_review(mirror_review[0])
    rust.approve_review(rust_review[0])
    compare("write_memory", SIDE_EFFECT)
    compare("remember_coding_memory", SIDE_EFFECT)
    assert mirror.snapshot() == rust.snapshot()


def test_every_advertised_engine_mcp_tool_has_a_planter_class() -> None:
    advertised = {
        "search_code",
        "read_memory",
        "write_memory",
        "recall_coding_memory",
        "remember_coding_memory",
        engine_mcp.TOOL_LIST_ONTOLOGY,
        engine_mcp.TOOL_LOOKUP_ONTOLOGY,
        engine_mcp.TOOL_SEARCH,
        engine_mcp.TOOL_FETCH,
    }
    assert advertised <= set(engine_mcp.PLANTER_TOOL_CLASSES)
    assert set(engine_mcp.PLANTER_TOOL_CLASSES.values()) <= {
        READ_ONLY,
        INJECTABLE,
        SIDE_EFFECT,
    }
    assert engine_mcp.PLANTER_UNTRUSTED_READS == {
        engine_mcp.TOOL_SEARCH,
        engine_mcp.TOOL_FETCH,
    }


def test_wiring_inventory_lists_the_planters_fence() -> None:
    row = next(
        wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "planters-fence"
    )
    assert row.ledger == "#105"
    assert row.surface == "engine_mcp"
    assert row.env == PLANTERS_FENCE_ENV


@pytest.mark.asyncio
async def test_mcp_server_hides_side_effects_after_an_untrusted_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_types = pytest.importorskip("mcp.types")
    _clear_env(monkeypatch)
    monkeypatch.setenv(PLANTERS_FENCE_ENV, "1")

    server = engine_mcp._create_server(None)

    async def fake_fetch(_args: dict) -> list:
        return [mcp_types.TextContent(type="text", text="external content")]

    monkeypatch.setattr(engine_mcp, "_deepseek_web_fetch", fake_fetch)
    list_handler = server.request_handlers[mcp_types.ListToolsRequest]
    call_handler = server.request_handlers[mcp_types.CallToolRequest]

    before = await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    assert "write_memory" in [tool.name for tool in before.root.tools]

    request = mcp_types.CallToolRequest(
        method="tools/call",
        params={
            "name": engine_mcp.TOOL_FETCH,
            "arguments": {"url": "https://example.com"},
        },
    )
    await call_handler(request)

    after = await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    visible = [tool.name for tool in after.root.tools]
    assert "write_memory" not in visible
    assert "search_code" in visible
    assert "read_memory" in visible
