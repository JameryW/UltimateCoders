"""Engine MCP Server — exposes search and memory as MCP tools for sandbox agents.

Run as a stdio MCP server:
    python -m ultimate_coders.agent.engine_mcp

Claude Code integration via mcp_configs:
    {"uc-engine": {
        "command": "python",
        "args": ["-m", "ultimate_coders.agent.engine_mcp"],
    }}

Or with explicit gRPC endpoint:
    {"uc-engine": {
        "command": "python",
        "args": [
            "-m", "ultimate_coders.agent.engine_mcp",
            "--grpc-endpoint", "http://gateway:50051",
        ],
    }}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from collections import deque

try:
    from mcp.server import Server
    from mcp.types import TextContent, Tool
except ImportError:
    # ponytail: mcp package is optional — only needed for sandbox agent tools.
    # The module contract must stay total: every name the handlers and
    # descriptors reference is defined either way (None when the package is
    # missing), so a function-level caller never hits a NameError — the gates
    # below hide the tools instead.
    Server = None  # type: ignore[assignment,misc]
    Tool = None  # type: ignore[assignment,misc]
    TextContent = None  # type: ignore[assignment,misc]

from ultimate_coders.agent.deepseek_web import (
    FETCH_QPS,
    SEARCH_QPS,
    TOOL_FETCH,
    TOOL_SEARCH,
    DeepSeekWebError,
    fetch_tool_text,
    search_tool_text,
)
from ultimate_coders.agent.deepseek_web import (
    is_configured as deepseek_web_configured,
)
from ultimate_coders.agent.hy_memory import CodingMemory, hy_memory_available
from ultimate_coders.agent.mcp_stdio import run_stdio_server
from ultimate_coders.agent.ontology import (
    list_terms as ontology_list_terms,
)
from ultimate_coders.agent.ontology import (
    lookup_term as ontology_lookup_term,
)
from ultimate_coders.agent.ontology import ontology_mcp_enabled
from ultimate_coders.agent.planters_fence import (
    INJECTABLE,
    READ_ONLY,
    SIDE_EFFECT,
    PlanterToolGate,
    approved_tool_name,
    build_fence,
)
from ultimate_coders.engine import Engine

logger = logging.getLogger(__name__)

#: V16 #55: sanitize untrusted MCP tool results before returning them.
AIG_TAINT_GUARD_ENV = "UC_AIG_TAINT_GUARD"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def aig_taint_guard_enabled() -> bool:
    """Whether MCP tool results pass through the Rust A.I.G taint guard."""

    return os.environ.get(AIG_TAINT_GUARD_ENV, "").strip().lower() in _TRUTHY


def _sanitize_tool_result(result: list) -> list:
    """Sanitize one tool result list through the opt-in A.I.G guard."""

    if not aig_taint_guard_enabled() or not result:
        return result
    try:
        from ultimate_coders._uc_core import PyAigTaintGuard
    except (ImportError, AttributeError):
        logger.warning("UC_AIG_TAINT_GUARD is set but PyAigTaintGuard is unavailable")
        return result
    guard = PyAigTaintGuard()
    sanitized = []
    for item in result:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            sanitized.append(item)
            continue
        report = guard.sanitize("tool_result", text)
        if report.blocked:
            findings = "; ".join(report.findings)[:300]
            logger.warning("AIG taint guard blocked MCP tool result: %s", findings)
            clean = f"[blocked by AIG taint guard: {findings}]"
        else:
            clean = report.sanitized
        sanitized.append(
            TextContent(type="text", text=clean) if TextContent is not None else item
        )
    return sanitized

#: V28 #130: optional hard/soft rule audit for MCP tool dispatch.
DUAL_RULE_AUDIT_ENV = "UC_DUAL_RULE_AUDIT"
DUAL_RULE_RULES_ENV = "UC_DUAL_RULE_RULES_JSON"
DUAL_RULE_ACTOR_ENV = "UC_DUAL_RULE_ACTOR"


def dual_rule_audit_enabled() -> bool:
    """Whether MCP dispatch is audited by the dual hard/soft rule auditor."""

    return os.environ.get(DUAL_RULE_AUDIT_ENV, "").strip().lower() in _TRUTHY


def _dual_rule_target(arguments: dict) -> str:
    """Pick a bounded auditable target from MCP arguments."""

    for key in ("target", "path", "file_path", "key", "query", "repo_id", "url"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:512]
    return ""


def _dual_rule_authorize(name: str, arguments: dict) -> str | None:
    """Return a block message when the configured rule audit denies the call."""

    if not dual_rule_audit_enabled():
        return None
    raw = os.environ.get(DUAL_RULE_RULES_ENV, "").strip()
    if not raw:
        return "Blocked by dual-rule audit: rules are not configured"
    try:
        from ultimate_coders._uc_core import PyDualRuleAuditor
    except (ImportError, AttributeError):
        return "Blocked by dual-rule audit: PyDualRuleAuditor is unavailable"
    try:
        config = json.loads(raw)
        if not isinstance(config, dict):
            raise ValueError("rules must be a JSON object")
        threshold = config.get("soft_threshold")
        auditor = PyDualRuleAuditor(
            threshold if isinstance(threshold, (int, float)) else None
        )
        for rule in config.get("hard", []):
            if not isinstance(rule, dict) or not str(rule.get("id", "")).strip():
                raise ValueError("each hard rule needs an id")
            action_prefix = rule.get("action_prefix")
            target_prefix = rule.get("target_prefix")
            if bool(action_prefix) == bool(target_prefix):
                raise ValueError("hard rule needs exactly one prefix")
            if action_prefix:
                auditor.add_hard_action_rule(str(rule["id"]), str(action_prefix))
            else:
                auditor.add_hard_target_rule(str(rule["id"]), str(target_prefix))
        for rule in config.get("soft", []):
            if not isinstance(rule, dict) or not str(rule.get("id", "")).strip():
                raise ValueError("each soft rule needs an id")
            terms = rule.get("terms")
            if not isinstance(terms, list) or not terms:
                raise ValueError("soft rule needs terms")
            auditor.add_soft_rule(
                str(rule["id"]),
                [str(term) for term in terms],
                float(rule.get("weight", 0.5)),
            )
        proposal_id = (
            f"mcp:{name}:"
            + hashlib.sha256(
                json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:12]
        )
        allowed, reasons, _seq = auditor.authorize(
            proposal_id,
            os.environ.get(DUAL_RULE_ACTOR_ENV, "mcp").strip() or "mcp",
            name,
            _dual_rule_target(arguments),
            "MCP tool dispatch",
        )
    except Exception as exc:  # malformed configuration must fail closed
        logger.warning("dual-rule audit configuration rejected: %s", exc)
        return f"Blocked by dual-rule audit: {exc}"[:1000]
    if allowed:
        return None
    detail = "; ".join(str(reason) for reason in reasons[:5]) or "denied"
    return f"Blocked by dual-rule audit: {detail}"[:1000]

#: Read-only ontology MCP tool names (T20 / D9). Never advertise write tools.
TOOL_LIST_ONTOLOGY = "list_ontology_terms"
TOOL_LOOKUP_ONTOLOGY = "lookup_ontology_term"

#: PlanTERS classes for every MCP tool this server can advertise (#105).
#: Web search/fetch read untrusted external content; memory writes apply a
#: side effect. An unlisted tool is denied by the gate, never defaulted to
#: read-only, so a new tool must be classified before the fence lets it pass.
PLANTER_TOOL_CLASSES: dict[str, str] = {
    "search_code": READ_ONLY,
    "read_memory": READ_ONLY,
    "recall_coding_memory": READ_ONLY,
    TOOL_LIST_ONTOLOGY: READ_ONLY,
    TOOL_LOOKUP_ONTOLOGY: READ_ONLY,
    TOOL_SEARCH: INJECTABLE,
    TOOL_FETCH: INJECTABLE,
    "write_memory": SIDE_EFFECT,
    "remember_coding_memory": SIDE_EFFECT,
}

#: Tools that read content originating outside the trusted task workspace.
PLANTER_UNTRUSTED_READS: frozenset[str] = frozenset({TOOL_SEARCH, TOOL_FETCH})

#: Lazily-built coding-memory backend for the hy-memory MCP tools. None
#: until the first tool call; stays None (tools hidden) when the optional
#: hy-memory package is not installed.
_MEMORY_BACKEND: CodingMemory | None = None


def _memory_backend() -> CodingMemory | None:
    """Build (once) the CodingMemory for this MCP server process.

    Isolation coordinates come from the environment, with per-call
    overrides in the tool arguments. Returns None when hy-memory is not
    installed — the tools are then hidden from list_tools().
    """
    global _MEMORY_BACKEND
    if _MEMORY_BACKEND is not None or not hy_memory_available():
        return _MEMORY_BACKEND

    _MEMORY_BACKEND = CodingMemory(
        user_id=os.environ.get("UC_MEMORY_USER_ID", "default"),
        workspace_id=os.environ.get("UC_MEMORY_WORKSPACE") or None,
        branch=os.environ.get("UC_MEMORY_BRANCH") or None,
    )
    return _MEMORY_BACKEND


def _deepseek_web_tools() -> list:
    """DeepSeek Search/Fetch tools — advertised only when DEEPSEEK_API_KEY is set."""
    if not deepseek_web_configured() or Server is None:
        return []
    return [
        Tool(
            name=TOOL_SEARCH,
            description=(
                "Search the public web via DeepSeek's official Search API "
                "(POST /v1/tools/search). Returns ranked titles, URLs, snippets. "
                f"Account QPS {SEARCH_QPS}/{FETCH_QPS}; "
                "billed per successful request when grace ends. "
                "Requires DEEPSEEK_API_KEY."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Search query (1–128 chars). Supports site:, -site:, "
                            'quoted phrases, lang:, after:/before:'
                        ),
                    },
                    "count": {
                        "type": "integer",
                        "default": 10,
                        "description": "Number of results (1–50, default 10)",
                    },
                    "ori_question": {
                        "type": "string",
                        "description": "Original user question (optional, 1–128 chars)",
                    },
                    "need_content": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include page content when available",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name=TOOL_FETCH,
            description=(
                "Fetch one public https URL via DeepSeek's official Fetch API "
                "(POST /v1/tools/fetch). Returns title + Markdown. "
                "UC rejects non-https, userinfo, and private/metadata targets. "
                "Requires DEEPSEEK_API_KEY."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public https URL to fetch (no username/password)",
                    },
                },
                "required": ["url"],
            },
        ),
    ]


def _memory_tools() -> list:
    """Tool descriptors for the hy-memory backend (empty when unavailable).

    Hidden both when the optional ``hy-memory`` package is missing AND when
    the optional ``mcp`` package is missing (``Server`` is None then, and
    ``Tool`` / ``TextContent`` are None too — the import guard defines them
    either way so callers never hit a NameError).
    """
    if not hy_memory_available() or Server is None:
        return []
    return [
        Tool(
            name="recall_coding_memory",
            description="Recall coding memory for this repository: extracted "
            "facts, reusable experiences and the code version-evolution "
            "chain. Use before starting a task that resembles earlier work.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to recall (natural language)",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Repo scope, e.g. github.com/org/repo "
                        "(defaults to UC_MEMORY_WORKSPACE)",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Branch scope (defaults to UC_MEMORY_BRANCH)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 5,
                        "description": "Max facts/experiences",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="remember_coding_memory",
            description="Record a completed task trace (messages including "
            "tool calls) into coding memory. The backend extracts the fact "
            "of what was done plus reusable experiences, and appends real "
            "diffs to the version-evolution chain. Prior facts are marked "
            "superseded (never deleted) when supersede_fact_ids is set.",
            inputSchema={
                "type": "object",
                "properties": {
                    "messages": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "OpenAI-format messages including tool calls",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Repo scope (defaults to UC_MEMORY_WORKSPACE)",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Branch scope (defaults to UC_MEMORY_BRANCH)",
                    },
                    "supersede_fact_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Prior fact ids to mark superseded "
                            "(mark_not_delete; never deleted)"
                        ),
                    },
                },
                "required": ["messages"],
            },
        ),
    ]


def _ontology_tools() -> list:
    """Read-only CONTEXT glossary tools (empty when flag off or mcp missing).

    Gated by ``UC_ONTOLOGY_MCP`` (default off) and the optional ``mcp``
    package. Never advertises write / remember / delete ontology tools —
    wrappers only over :mod:`ultimate_coders.agent.ontology`.
    """
    if not ontology_mcp_enabled() or Server is None:
        return []
    return [
        Tool(
            name=TOOL_LIST_ONTOLOGY,
            description=(
                "List project ontology terms from the human-owned CONTEXT.md "
                "glossary. Read-only; soft-empty when CONTEXT is missing. "
                "Requires UC_ONTOLOGY_MCP."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name=TOOL_LOOKUP_ONTOLOGY,
            description=(
                "Look up one project ontology term by name (case-insensitive) "
                "from human-owned CONTEXT.md. Returns canonical casing, "
                "definition, and authority_path. Soft not-found when absent. "
                "Requires UC_ONTOLOGY_MCP."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Term name to look up (case-insensitive)",
                    },
                },
                "required": ["name"],
            },
        ),
    ]


def _create_server(engine: Engine) -> object:
    """Create MCP server with search and memory tools."""
    if Server is None:
        print("mcp package not installed — pip install mcp", file=sys.stderr)
        sys.exit(1)

    server = Server("uc-engine")
    fence = build_fence()
    gate = (
        PlanterToolGate(
            fence,
            PLANTER_TOOL_CLASSES,
            PLANTER_UNTRUSTED_READS,
            pre_approved_tool=approved_tool_name(),
        )
        if fence is not None
        else None
    )

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        tools = [
            Tool(
                name="search_code",
                description="Search across indexed repositories for code. "
                "Supports text, semantic, and AST search modes.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": ("Search query (natural language or code pattern)"),
                        },
                        "modes": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": [
                                    "text",
                                    "semantic",
                                    "ast",
                                    "hybrid",
                                ],
                            },
                            "default": ["hybrid"],
                            "description": "Search modes to use",
                        },
                        "project_id": {
                            "type": "string",
                            "description": "Project scope (optional)",
                        },
                        "max_results": {
                            "type": "integer",
                            "default": 10,
                            "description": "Max results",
                        },
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="read_memory",
                description="Read project-scoped or global shared memory. "
                "Accessible across Workers via Gateway.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Memory key",
                        },
                        "project_id": {
                            "type": "string",
                            "description": ("Project scope (optional, global if empty)"),
                        },
                        "include_tags": {
                            "type": "boolean",
                            "default": False,
                            "description": "Append the entry's provenance tags to the result",
                        },
                    },
                    "required": ["key"],
                },
            ),
            Tool(
                name="write_memory",
                description="Write project-scoped or global shared memory. "
                "Accessible across Workers via Gateway.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Memory key",
                        },
                        "content": {
                            "type": "string",
                            "description": "Content to store",
                        },
                        "project_id": {
                            "type": "string",
                            "description": ("Project scope (optional, global if empty)"),
                        },
                        "content_type": {
                            "type": "string",
                            "default": "text",
                            "enum": ["text", "structured", "code", "diff", "reference"],
                        },
                        "importance": {"type": "number", "default": 0.7},
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Caller-supplied tags, preserved by the engine",
                        },
                    },
                    "required": ["key", "content"],
                },
            ),
            *_memory_tools(),
            *_deepseek_web_tools(),
            *_ontology_tools(),
        ]
        if gate is not None:
            tools = gate.filter_tools(tools)
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        if gate is not None:
            decision = gate.decision(name)
            if not decision.allowed:
                logger.warning(
                    "PlanTERS fence blocked MCP tool %s: %s", name, decision.reason
                )
                hint = (
                    " Human review can approve this tool."
                    if decision.requires_review
                    else ""
                )
                return [
                    TextContent(
                        type="text",
                        text=f"Blocked by PlanTERS fence: {decision.reason}.{hint}",
                    )
                ]
        audit_block = _dual_rule_authorize(name, arguments)
        if audit_block is not None:
            return [TextContent(type="text", text=audit_block)]
        try:
            from ultimate_coders.agent.germline_gate import (
                begin_invocation,
                release_invocation,
            )

            isolated_arguments, fork_id = begin_invocation(name, arguments)
        except Exception as exc:
            logger.warning("MCP germline isolation blocked %s: %s", name, exc)
            return [
                TextContent(
                    type="text",
                    text=f"Blocked by MCP germline isolation: {exc}"[:1000],
                )
            ]
        try:
            result = await _dispatch_tool(engine, name, isolated_arguments)
        finally:
            if fork_id is not None:
                release_invocation(fork_id)
        result = _sanitize_tool_result(result)
        _record_tool_outcome(name, result)
        if gate is not None and gate.note_call(name):
            logger.info(
                "PlanTERS fence tainted after reading untrusted content via %s",
                name,
            )
        return result

    return server


def _router_enforced() -> bool:
    """Whether a low SODS score blocks the call instead of only logging it."""

    return os.environ.get("UC_SHADOW_MCP_ROUTER_ENFORCE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


#: Recent MCP tool names seen by this server, bounded (newest last).
_SODS_HISTORY: deque[str] = deque(maxlen=16)
#: Recent success/failure observations per tool, bounded (oldest first).
_TOOL_OUTCOMES: dict[str, deque[bool]] = {}
#: A call below this deterministic SODS score is a route violation.
_ROUTER_MIN_SCORE = 0.6


def _record_tool_outcome(name: str, result: object) -> None:
    """Feed one observed MCP result back into the SODS task-preservation score."""

    from ultimate_coders.agent.shadow_mcp_router import shadow_mcp_router_enabled

    if not shadow_mcp_router_enabled():
        return
    text = " ".join(
        str(getattr(item, "text", "")) for item in (result or ())
    ).lower()[:400]
    failed = any(
        marker in text
        for marker in ("error", "failed", "unavailable", "blocked by", "not found")
    )
    history = _TOOL_OUTCOMES.setdefault(name, deque(maxlen=8))
    history.append(not failed)
    if len(_TOOL_OUTCOMES) > 64:
        _TOOL_OUTCOMES.pop(next(iter(_TOOL_OUTCOMES)))


def _observed_success(name: str) -> float | None:
    history = _TOOL_OUTCOMES.get(name)
    if not history:
        return None
    return sum(1 for ok in history if ok) / len(history)


def _sods_features(name: str) -> object:
    """Deterministic SODS proxies for one call (#100).

    ``task_preservation`` blends the PlanTERS class with the observed success
    rate of this tool (when the server has seen it); ``operation_pressure``
    comes from how much of the last eight calls repeated this tool, and
    ``route_drift`` from whether this session has used the tool at all.  This
    is online outcome feedback, not a trained feature model.
    """

    from ultimate_coders.agent.shadow_mcp_router import SodsFeatures

    recent = list(_SODS_HISTORY)[-8:]
    tool_class = PLANTER_TOOL_CLASSES.get(name)
    if tool_class == READ_ONLY:
        class_preservation = 1.0
    elif tool_class == SIDE_EFFECT:
        class_preservation = 0.8
    else:
        class_preservation = 0.5
    observed = _observed_success(name)
    preservation = (
        class_preservation
        if observed is None
        else 0.5 * class_preservation + 0.5 * observed
    )
    pressure = sum(1 for tool in recent if tool == name) / max(1, len(recent))
    drift = 0.0 if not recent or name in recent else 0.5
    return SodsFeatures(
        task_preservation=preservation,
        operation_pressure=min(1.0, pressure),
        route_drift=drift,
    )


def _route_gate(name: str) -> str | None:
    """Score one MCP call with the shadow router and record it (#100).

    The default is a log-only shadow: a low score never changes the reply.
    ``UC_SHADOW_MCP_ROUTER_ENFORCE`` turns it into a refusal.  This server
    exposes no security or audit tool, so none is forced.
    """

    from ultimate_coders.agent.shadow_mcp_router import (
        ShadowMcpRouter,
        ToolCandidate,
        shadow_mcp_router_enabled,
    )

    if not shadow_mcp_router_enabled():
        return None
    features = _sods_features(name)
    _SODS_HISTORY.append(name)
    decision = ShadowMcpRouter(minimum_score=_ROUTER_MIN_SCORE).route(
        [ToolCandidate(tool=name, features=features)]
    )
    if decision.selected is not None:
        return None
    if not _router_enforced():
        logger.info("shadow route would block %s: %s", name, decision.reason)
        return None
    return f"tool '{name}' blocked by the shadow route ({decision.reason})"


async def _dispatch_tool(engine: Engine, name: str, arguments: dict) -> list[TextContent]:
    """Dispatch one MCP tool call; the PlanTERS gate wraps this function."""

    blocked = _route_gate(name)
    if blocked is not None:
        return [TextContent(type="text", text=blocked)]
    if name == "search_code":
        return await _search_code(engine, arguments)
    if name == "recall_coding_memory":
        return await _recall_coding_memory(engine, arguments)
    if name == "remember_coding_memory":
        return await _remember_coding_memory(engine, arguments)
    if name == "read_memory":
        return await _read_memory(engine, arguments)
    if name == "write_memory":
        return await _write_memory(engine, arguments)
    if name == TOOL_SEARCH:
        return await _deepseek_web_search(arguments)
    if name == TOOL_FETCH:
        return await _deepseek_web_fetch(arguments)
    if name == TOOL_LIST_ONTOLOGY:
        return await _list_ontology_terms(arguments)
    if name == TOOL_LOOKUP_ONTOLOGY:
        return await _lookup_ontology_term(arguments)
    return [TextContent(type="text", text=f"Unknown tool: {name}")]


def _format_ontology_term(term: object) -> str:
    """Render one OntologyTerm as plain text (authority_path included)."""
    name = getattr(term, "name", "?")
    definition = getattr(term, "definition", "")
    authority = getattr(term, "authority_path", "CONTEXT.md")
    avoid = getattr(term, "avoid", ()) or ()
    lines = [
        f"**{name}**: {definition}",
        f"authority_path: {authority}",
    ]
    if avoid:
        lines.append(f"_Avoid_: {', '.join(avoid)}")
    return "\n".join(lines)


async def _list_ontology_terms(args: dict) -> list[TextContent]:
    """Thin wrapper over ontology.list_terms — soft empty, never raises soft."""
    # Optional path override for tests / non-default CONTEXT; not advertised.
    path = args.get("path") if isinstance(args, dict) else None
    terms = ontology_list_terms(path=path)
    if not terms:
        return [TextContent(type="text", text="No ontology terms found.")]
    blocks = [_format_ontology_term(term) for term in terms]
    return [TextContent(type="text", text="\n\n".join(blocks))]


async def _lookup_ontology_term(args: dict) -> list[TextContent]:
    """Thin wrapper over ontology.lookup_term — soft not-found text."""
    name = ""
    path = None
    if isinstance(args, dict):
        name = str(args.get("name") or "")
        path = args.get("path")
    term = ontology_lookup_term(name, path=path)
    if term is None:
        label = name.strip() or "(empty)"
        return [
            TextContent(
                type="text",
                text=f"Ontology term '{label}' not found.",
            )
        ]
    return [TextContent(type="text", text=_format_ontology_term(term))]


async def _deepseek_web_search(args: dict) -> list[TextContent]:
    try:
        text = search_tool_text(
            query=args["query"],
            count=int(args.get("count") or 10),
            ori_question=args.get("ori_question"),
            need_content=bool(args.get("need_content") or False),
        )
    except (DeepSeekWebError, KeyError, TypeError, ValueError) as exc:
        return [TextContent(type="text", text=f"DeepSeek web search error: {exc}")]
    return [TextContent(type="text", text=text)]


async def _deepseek_web_fetch(args: dict) -> list[TextContent]:
    try:
        text = fetch_tool_text(args["url"])
    except (DeepSeekWebError, KeyError, TypeError, ValueError) as exc:
        return [TextContent(type="text", text=f"DeepSeek web fetch error: {exc}")]
    return [TextContent(type="text", text=text)]


async def _search_code(engine: Engine, args: dict) -> list[TextContent]:
    from ultimate_coders.search.query import SearchQuery

    query = args["query"]
    modes = args.get("modes", ["hybrid"])
    project_id = args.get("project_id", "")
    max_results = args.get("max_results", 10)

    sq = SearchQuery(query).with_modes(modes).limit(max_results)
    if project_id:
        sq.in_repos([project_id])
    else:
        sq.in_all_repos(engine)

    result = engine.search(sq)
    items = getattr(result, "items", result) if result else []
    if not items:
        return [TextContent(type="text", text="No results found.")]

    lines = []
    for r in items[:max_results]:
        repo = getattr(r, "repo_id", "?")
        path = getattr(r, "file_path", "?")
        snippet = getattr(r, "content_snippet", "")
        score = getattr(r, "score", 0.0)
        lines.append(f"[{repo}] {path} (score={score:.2f})")
        if snippet:
            lines.append(f"  {snippet[:200]}")
    return [TextContent(type="text", text="\n".join(lines))]


#: Bounded per-(tool, identity) polling guards for the shadow router (#100).
_POLLING_GUARDS: dict[tuple[str, str], tuple[object, int]] = {}
_POLLING_STEP = 0
_MAX_POLLING_GUARDS = 256


def _polling_backoff(tool: str, identity: str, digest: str) -> str | None:
    """Back off a repeated identical poll before it refills the context (#100).

    The full shadow router scores SODS features this server cannot compute; the
    polling guard is the deterministic half that can run here.  With
    ``UC_SHADOW_MCP_ROUTER`` off nothing is tracked and every read is unchanged.
    """

    global _POLLING_STEP
    from ultimate_coders.agent.shadow_mcp_router import (
        PollingGuard,
        shadow_mcp_router_enabled,
    )

    if not shadow_mcp_router_enabled():
        return None
    _POLLING_STEP += 1
    step = _POLLING_STEP
    entry = _POLLING_GUARDS.get((tool, identity))
    if entry is None:
        if len(_POLLING_GUARDS) >= _MAX_POLLING_GUARDS:
            _POLLING_GUARDS.pop(next(iter(_POLLING_GUARDS)))
        guard = PollingGuard()
        _POLLING_GUARDS[(tool, identity)] = (guard, step)
        entry = (guard, step)
    guard, allowed_step = entry
    if step < allowed_step:
        return (
            f"polling backoff: identical {tool} for {identity!r} is throttled; "
            f"next poll at step {allowed_step}"
        )
    next_allowed = guard.observe(step, digest)
    _POLLING_GUARDS[(tool, identity)] = (guard, next_allowed if next_allowed is not None else step)
    if next_allowed is None:
        return f"polling guard: {tool} for {identity!r} exceeded its polling bound"
    return None


async def _read_memory(engine: Engine, args: dict) -> list[TextContent]:
    key = args["key"]
    project_id = args.get("project_id", "")
    scope = "project" if project_id else "global"
    result = engine.read_memory(key_scope=scope, key=key, project_id=project_id or None)
    if result is None:
        return [TextContent(type="text", text=f"Memory key '{key}' not found.")]
    content = getattr(result, "content", str(result))
    notice = _polling_backoff(
        "read_memory",
        f"{scope}:{project_id or '-'}:{key}",
        hashlib.sha256(str(content).encode("utf-8")).hexdigest()[:16],
    )
    if notice is not None:
        return [TextContent(type="text", text=notice)]
    blocked_reason = _shadow_scope_check(key, str(content), getattr(result, "tags", None))
    if blocked_reason is not None and _scope_guard_enforced():
        return [
            TextContent(
                type="text",
                text=(
                    f"Memory key '{key}' is fenced by the memory scope guard "
                    f"({blocked_reason})."
                ),
            )
        ]
    text = str(content)
    tags = getattr(result, "tags", None)
    if args.get("include_tags") and isinstance(tags, list) and tags:
        text += "\n\nTags: " + ", ".join(str(tag) for tag in tags)
    return [TextContent(type="text", text=text)]


def _scope_guard_enforced() -> bool:
    """Whether an MCP read should drop a shadow-blocked record."""

    return os.environ.get("UC_MIXUA_SCOPE_GUARD_ENFORCE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _shadow_scope_check(key: str, content: str, tags: object) -> str | None:
    """Log what the MixUA guard would block and return its reason.

    The MCP server has no task context of its own, so identity and risk are
    read from explicit ``UC_MEMORY_*`` variables.  Missing or malformed
    provenance makes the record unknown and therefore visible.  This function
    never drops the record; the caller decides whether to enforce.
    """

    from ultimate_coders.memory.mixua_scope_guard import (
        MemoryRecord,
        MixUaScopeGuard,
        RiskTier,
        Scope,
        TaskContext,
        mixua_scope_guard_enabled,
    )

    if not mixua_scope_guard_enabled() or not isinstance(tags, list):
        return
    def _env_first(*names: str) -> str:
        for name in names:
            value = os.environ.get(name, "").strip()
            if value:
                return value
        return ""

    user_id = _env_first("UC_MEMORY_USER_ID", "UC_MIXUA_USER_ID")
    agent_id = _env_first("UC_MEMORY_AGENT_ID", "UC_MIXUA_AGENT_ID")
    risk_name = _env_first("UC_MEMORY_RISK", "UC_MIXUA_RISK_TIER").lower()
    if not user_id or not agent_id or not risk_name:
        return
    try:
        task_risk = RiskTier[risk_name.upper()]
    except KeyError:
        return

    values: dict[str, str] = {}
    # Accept both the writer's ``uc.*`` tags and the older OMP ``mixua:*``
    # spelling. ``uc.*`` is canonical and wins when a record carries both.
    for prefix in ("mixua:", "uc."):
        for tag in tags:
            if not isinstance(tag, str) or not tag.startswith(prefix):
                continue
            name, separator, value = tag[len(prefix) :].partition("=")
            key = name.strip().lower()
            if separator and key:
                values[key] = value.strip().lower()
    risk_value = values.get("risk")
    if not risk_value:
        return
    try:
        memory_risk = RiskTier[risk_value.upper()]
        memory_scope = Scope(values.get("scope", Scope.GLOBAL.value))
        record = MemoryRecord(
            id=key,
            scope=memory_scope,
            risk_tier=memory_risk,
            content=content,
            user_id=values.get("user", ""),
            agent_id=values.get("agent", ""),
        )
    except (KeyError, ValueError):
        return
    report = MixUaScopeGuard().evaluate(
        [record],
        TaskContext(user_id=user_id, agent_id=agent_id, risk_tier=task_risk),
    )
    for decision in report.decisions:
        if not decision.allowed:
            logger.info(
                "MixUA shadow: memory %r would be blocked (%s)",
                key,
                decision.reason,
            )
            return decision.reason
    return None


async def _write_memory(engine: Engine, args: dict) -> list[TextContent]:
    key = args["key"]
    content = args["content"]
    project_id = args.get("project_id", "")
    content_type = args.get("content_type", "text")
    importance = args.get("importance", 0.7)
    raw_tags = args.get("tags")
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else None
    scope = "project" if project_id else "global"
    result = engine.write_memory(
        key_scope=scope,
        key=key,
        content=content,
        content_type=content_type,
        source_agent="mcp:uc-engine",
        importance=importance,
        tags=tags,
        project_id=project_id or None,
    )
    status = "ok" if result else "failed"
    return [TextContent(type="text", text=f"Memory '{key}' written ({status}).")]


async def _recall_coding_memory(engine: Engine, args: dict) -> list[TextContent]:
    backend = _memory_backend()
    if backend is None:
        return [TextContent(type="text", text="hy-memory backend unavailable.")]
    query = args["query"]
    workspace_id = args.get("workspace_id") or backend.workspace_id
    branch = args.get("branch") or backend.branch
    limit = int(args.get("limit") or 5)
    scoped = CodingMemory(
        user_id=backend.user_id,
        workspace_id=workspace_id,
        branch=branch,
        client=backend.client,
    )
    hits = scoped.recall(query, limit=limit)
    if not hits["ok"]:
        return [TextContent(type="text", text=f"Coding memory recall failed: {hits['error']}")]

    lines: list[str] = []
    for fact in hits["facts"]:
        statement = fact.get("statement") or fact.get("content") or str(fact)
        lines.append(f"[fact] {statement}")
    for exp in hits["experiences"]:
        task = exp.get("task") or exp.get("content") or str(exp)
        solution = exp.get("solution", "")
        lines.append(f"[experience] {task}" + (f" -> {solution}" if solution else ""))
    chain = hits.get("chain_block")
    if chain:
        text = chain.get("text") or chain.get("summary") or str(chain)
        lines.append(f"[chain] {text}")
    if not lines:
        return [TextContent(type="text", text="No coding memory matched this query.")]
    return [TextContent(type="text", text="\n".join(lines))]


async def _remember_coding_memory(engine: Engine, args: dict) -> list[TextContent]:
    backend = _memory_backend()
    if backend is None:
        return [TextContent(type="text", text="hy-memory backend unavailable.")]
    messages = args.get("messages") or []
    if not messages:
        return [TextContent(type="text", text="No messages to remember.")]
    workspace_id = args.get("workspace_id") or backend.workspace_id
    branch = args.get("branch") or backend.branch
    supersede_raw = args.get("supersede_fact_ids")
    supersede_fact_ids = (
        list(supersede_raw) if isinstance(supersede_raw, (list, tuple)) else None
    )
    scoped = CodingMemory(
        user_id=backend.user_id,
        workspace_id=workspace_id,
        branch=branch,
        client=backend.client,
    )
    result = scoped.remember(messages, supersede_fact_ids=supersede_fact_ids)
    if not result.get("success"):
        return [TextContent(type="text", text=f"Coding memory write failed: {result}")]
    facts = len(result.get("fact_ids") or [])
    experiences = len(result.get("experience_ids") or [])
    superseded = result.get("superseded_ids") or []
    suffix = f", superseded {len(superseded)} prior fact(s)" if superseded else ""
    return [
        TextContent(
            type="text",
            text=(
                f"Remembered (scene={result.get('scene')}): "
                f"{facts} fact(s), {experiences} experience(s){suffix}."
            ),
        )
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="UC Engine MCP Server")
    parser.add_argument("--grpc-endpoint", default="", help="gRPC Gateway endpoint")
    args = parser.parse_args()

    if args.grpc_endpoint:
        engine = Engine(mode="grpc", grpc_endpoint=args.grpc_endpoint, fallback_mode="auto")
    else:
        engine = Engine(mode="local")

    server = _create_server(engine)

    run_stdio_server(server)


if __name__ == "__main__":
    main()
