"""Task-adaptive code-representation routing for retrieval (ledger item #104).

The same repository is projected differently for fault localisation, security
patches, test reproduction, and general edits. This router selects the cheapest
MCP view class that supplies the signals the task actually needs, instead of a
single one-size-fits-all representation.  ``render_view`` supplies the matching
lossy projection for a snippet the caller already retrieved; the module never
reads files or talks to an index.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

__all__ = [
    "ADAPTIVE_CODE_VIEW_ENV",
    "ViewKind",
    "TaskKind",
    "CodeCandidate",
    "CodeViewSelection",
    "CodeViewPlan",
    "AdaptiveCodeViewRouter",
    "adaptive_code_view_enabled",
    "classify_task",
    "estimate_tokens",
    "render_view",
    "supported_views",
]

ADAPTIVE_CODE_VIEW_ENV = "UC_ADAPTIVE_CODE_VIEW"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def adaptive_code_view_enabled() -> bool:
    return os.environ.get(ADAPTIVE_CODE_VIEW_ENV, "").strip().lower() in _TRUTHY


class ViewKind(str):
    AST = "ast"
    CALLGRAPH = "callgraph"
    DEPS = "deps"
    DOCS = "docs"
    HYBRID = "hybrid"


class TaskKind(str):
    FAULT_LOCALIZATION = "fault_localization"
    SECURITY_PATCH = "security_patch"
    TEST_REPRODUCTION = "test_reproduction"
    GENERAL = "general"


_TASK_VIEWS = {
    TaskKind.FAULT_LOCALIZATION: (ViewKind.AST, ViewKind.DEPS),
    TaskKind.SECURITY_PATCH: (ViewKind.CALLGRAPH, ViewKind.AST),
    TaskKind.TEST_REPRODUCTION: (ViewKind.HYBRID, ViewKind.DOCS),
    TaskKind.GENERAL: (ViewKind.HYBRID,),
}

#: Issue wording that selects a task kind.  Security is checked before tests and
#: faults so a "security fix" cannot be diluted into a generic edit; tests come
#: before faults so "reproduce the failing test" gets the reproduction views.
_SECURITY_WORDS = re.compile(
    r"\b(?:security|vulnerab\w*|cve-\d+|owasp|exploit\w*|injection|xss|csrf|"
    r"saniti[sz]\w*|secret|secrets|credential\w*|privilege\w*|bypass|"
    r"unauthori[sz]ed|attacker|permission\w*)\b",
    re.IGNORECASE,
)
_TEST_WORDS = re.compile(
    r"\b(?:test|tests|testing|pytest|unittest|repro|reproduce|reproduction|"
    r"regression|flaky|assertion|asserts?)\b",
    re.IGNORECASE,
)
_FAULT_WORDS = re.compile(
    r"\b(?:bug|bugs|fix|fixes|fixing|error|errors|exception|traceback|crash|"
    r"crashes|panic|failure|failures|failing|failed|broken|incorrect|wrong|"
    r"debug|debugging|null|undefined|segfault|deadlock|race|leak)\b",
    re.IGNORECASE,
)

#: File suffixes whose contents are documentation rather than executable code.
_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".adoc", ".asciidoc")

_DEFINITION = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|fn|struct|enum|trait|impl|"
    r"interface|type|module|func|const|let|var|public|private|protected|"
    r"static|export|pub|unsafe)\b"
)
_IMPORT = re.compile(
    r"^\s*(?:import\b|from\b[^:]*\bimport\b|require\s*\(|include\b|#include\b|"
    r"use\b|extern\s+crate\b|package\b|using\b)"
)


class AdaptiveCodeViewError(ValueError):
    pass


def classify_task(text: str) -> str:
    """Classify an issue statement into one of the router's task kinds.

    The classifier is deliberately lexical and deterministic: the worker has
    no task taxonomy from the gateway, so the issue wording is the only signal
    it owns.  Security wins over tests and faults, tests over faults.
    """

    issue = text or ""
    if _SECURITY_WORDS.search(issue):
        return TaskKind.SECURITY_PATCH
    if _TEST_WORDS.search(issue):
        return TaskKind.TEST_REPRODUCTION
    if _FAULT_WORDS.search(issue):
        return TaskKind.FAULT_LOCALIZATION
    return TaskKind.GENERAL


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~four characters per token), never below one."""

    return max(1, (len(text or "") + 3) // 4)


def _lines(content: str) -> list[str]:
    return [line.rstrip() for line in str(content or "").splitlines()]


def _bracket_delta(line: str) -> int:
    """Net opening brackets on one line."""

    opens = line.count("(") + line.count("[") + line.count("{")
    closes = line.count(")") + line.count("]") + line.count("}")
    return opens - closes


def _has_definition(content: str, symbol: str) -> bool:
    for line in _lines(content):
        if not _DEFINITION.search(line):
            continue
        if not symbol or symbol in line:
            return True
    return False


def _import_lines(content: str) -> list[str]:
    return [line for line in _lines(content) if _IMPORT.search(line)][:8]


def _call_site_lines(content: str, symbol: str) -> list[str]:
    if not symbol:
        return []
    pattern = re.compile(rf"\b{re.escape(symbol)}\s*(?:\(|\.|::|<)")
    found: list[str] = []
    for line in _lines(content):
        if symbol not in line or _DEFINITION.search(line):
            continue
        if pattern.search(line):
            found.append(line)
    return found[:6]


def _signature_lines(content: str, symbol: str) -> list[str]:
    """The definition line plus a bounded continuation of a split signature."""

    lines = _lines(content)
    index: int | None = None
    for position, line in enumerate(lines):
        if not line.strip():
            continue
        if symbol and symbol in line and _DEFINITION.search(line):
            index = position
            break
        if not symbol and _DEFINITION.search(line):
            index = position
            break
    if index is None:
        return []

    selected = [lines[index]]
    depth = _bracket_delta(lines[index])
    position = index
    while (
        (depth > 0 or lines[position].rstrip().endswith((",", "\\")))
        and not lines[position].rstrip().endswith("{")
        and position + 1 < len(lines)
        and len(selected) < 6
    ):
        position += 1
        selected.append(lines[position])
        depth += _bracket_delta(lines[position])
    return selected


def _docs_excerpt(content: str) -> list[str]:
    """Opening heading plus the first paragraph, bounded to six lines."""

    lines = _lines(content)
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines):
        return []

    excerpt: list[str] = []
    if lines[index].lstrip().startswith("#"):
        excerpt.append(lines[index])
        index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1
    while index < len(lines) and lines[index].strip():
        excerpt.append(lines[index])
        index += 1
        if len(excerpt) >= 6:
            break
    return excerpt


def _is_doc_path(path: str) -> bool:
    return str(path or "").lower().endswith(_DOC_SUFFIXES)


def supported_views(path: str, content: str, symbol: str = "") -> tuple[str, ...]:
    """Views the supplied snippet can actually render.

    Capabilities are derived from the snippet itself, not assumed from the
    search mode: an AST hit without a definition line cannot produce an AST
    view, and a call-graph view needs at least one call site.  The caller
    supplies the content; this module never reads a file.
    """

    snippet = str(content or "")
    views: list[str] = []
    if snippet.strip():
        views.append(ViewKind.HYBRID)
    if snippet.strip() and _has_definition(snippet, symbol):
        views.append(ViewKind.AST)
    if _call_site_lines(snippet, symbol):
        views.append(ViewKind.CALLGRAPH)
    if _import_lines(snippet):
        views.append(ViewKind.DEPS)
    if _is_doc_path(path):
        views.append(ViewKind.DOCS)
    return tuple(views)


def _clip_to_tokens(text: str, limit_tokens: int) -> str:
    if limit_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= limit_tokens:
        return text
    clipped = text[: max(0, limit_tokens * 4)]
    if "\n" in clipped:
        clipped = clipped.rsplit("\n", 1)[0]
    clipped = clipped.rstrip()
    if not clipped:
        return ""
    while clipped and estimate_tokens(clipped + "\n...") > limit_tokens:
        clipped = clipped[:-1].rstrip()
    return f"{clipped}\n..." if clipped else ""


def render_view(
    view: str,
    *,
    path: str,
    symbol: str = "",
    content: str = "",
    limit_tokens: int | None = None,
) -> str:
    """Render one snippet as ``view``.

    Views are lossy by design: AST keeps the signature, call-graph keeps call
    sites, dependency keeps imports, documentation keeps the opening
    paragraph, and hybrid keeps the snippet.  The module never reads a file;
    the caller supplies ``content`` and owns retrieval and budgets.
    """

    snippet = str(content or "")
    if not snippet.strip() or view not in {
        ViewKind.AST,
        ViewKind.CALLGRAPH,
        ViewKind.DEPS,
        ViewKind.DOCS,
        ViewKind.HYBRID,
    }:
        return ""

    if view == ViewKind.AST:
        body_lines = _signature_lines(snippet, symbol) or _docs_excerpt(snippet)
    elif view == ViewKind.CALLGRAPH:
        body_lines = _call_site_lines(snippet, symbol) or _signature_lines(snippet, symbol)
    elif view == ViewKind.DEPS:
        body_lines = _import_lines(snippet) or _signature_lines(snippet, symbol)
    elif view == ViewKind.DOCS:
        body_lines = _docs_excerpt(snippet)
    else:
        body_lines = _lines(snippet)

    body = "\n".join(body_lines).rstrip()
    if not body:
        return ""
    header = f"{path}::{symbol} [{view}]" if symbol else f"{path} [{view}]"
    text = f"{header}\n{body}"
    if limit_tokens is not None:
        return _clip_to_tokens(text, limit_tokens)
    return text


@dataclass(frozen=True)
class CodeCandidate:
    path: str
    token_estimate: int = 200
    has_ast: bool = False
    has_callgraph: bool = False
    has_deps: bool = False
    has_docs: bool = False
    has_hybrid: bool = False
    relevance: float = 0.5

    def __post_init__(self) -> None:
        if not self.path.strip():
            raise AdaptiveCodeViewError("path must not be empty")
        if self.token_estimate <= 0:
            raise AdaptiveCodeViewError("token_estimate must be positive")
        if not 0.0 <= self.relevance <= 1.0:
            raise AdaptiveCodeViewError("relevance must be in [0, 1]")

    def supports(self, kind: str) -> bool:
        return {
            ViewKind.AST: self.has_ast,
            ViewKind.CALLGRAPH: self.has_callgraph,
            ViewKind.DEPS: self.has_deps,
            ViewKind.DOCS: self.has_docs,
            ViewKind.HYBRID: self.has_hybrid,
        }.get(kind, False)

    @classmethod
    def from_snippet(
        cls,
        path: str,
        content: str,
        *,
        symbol: str = "",
        relevance: float = 0.5,
    ) -> CodeCandidate:
        """Derive the available views from one retrieval snippet.

        ``token_estimate`` is the cheapest projection's size, because the
        router is choosing the cheapest view that still carries the task's
        signals.  The caller still owns the final rendered-block budget.
        """

        snippet = str(content or "")
        views = supported_views(path, snippet, symbol)
        sizes = [
            estimate_tokens(
                render_view(view, path=path, symbol=symbol, content=snippet)
            )
            for view in views
        ]
        return cls(
            path=path,
            token_estimate=min(sizes) if sizes else estimate_tokens(snippet),
            has_ast=ViewKind.AST in views,
            has_callgraph=ViewKind.CALLGRAPH in views,
            has_deps=ViewKind.DEPS in views,
            has_docs=ViewKind.DOCS in views,
            has_hybrid=ViewKind.HYBRID in views,
            relevance=relevance,
        )


@dataclass(frozen=True)
class CodeViewSelection:
    path: str
    view: str
    token_estimate: int
    score: float


@dataclass(frozen=True)
class CodeViewPlan:
    task: str
    views: tuple[CodeViewSelection, ...]
    reason: str
    budget_tokens: int
    degraded: bool = False

    def render(self) -> str:
        lines = [f"## Code views for {self.task}"]
        for selection in self.views:
            lines.append(
                f"- [{selection.view}] {selection.path} (~{selection.token_estimate} tokens)"
            )
        return "\n".join(lines)


class AdaptiveCodeViewRouter:
    """Route a set of repository candidates to task-appropriate views."""

    def __init__(self, budget_tokens: int = 4000) -> None:
        if budget_tokens <= 0:
            raise AdaptiveCodeViewError("budget_tokens must be positive")
        self.budget_tokens = budget_tokens

    def route(
        self,
        task: str,
        candidates: tuple[CodeCandidate, ...] | list[CodeCandidate],
        *,
        budget_tokens: int | None = None,
    ) -> CodeViewPlan:
        if task not in _TASK_VIEWS:
            raise AdaptiveCodeViewError(f"unknown task kind: {task}")
        budget = self.budget_tokens if budget_tokens is None else budget_tokens
        if budget <= 0:
            raise AdaptiveCodeViewError("budget_tokens must be positive")

        preferred = _TASK_VIEWS[task]
        scored: list[CodeViewSelection] = []
        for candidate in candidates:
            for priority, view in enumerate(preferred):
                if candidate.supports(view):
                    score = candidate.relevance + (len(preferred) - priority) * 0.1
                    scored.append(
                        CodeViewSelection(
                            path=candidate.path,
                            view=view,
                            token_estimate=candidate.token_estimate,
                            score=round(score, 4),
                        )
                    )
        scored.sort(key=lambda item: (-item.score, item.path, item.view))
        selected: list[CodeViewSelection] = []
        used = 0
        degraded = False
        for selection in scored:
            if used + selection.token_estimate <= budget:
                selected.append(selection)
                used += selection.token_estimate
            else:
                degraded = True
        if not selected:
            # Preserve at least one useful projection even in a tight budget.
            fallback = min(
                candidates,
                key=lambda candidate: (
                    candidate.token_estimate,
                    -candidate.relevance,
                    candidate.path,
                ),
                default=None,
            )
            if fallback is not None:
                view = preferred[0] if fallback.supports(preferred[0]) else ViewKind.HYBRID
                selected = [
                    CodeViewSelection(
                        path=fallback.path,
                        view=view,
                        token_estimate=min(fallback.token_estimate, budget),
                        score=round(fallback.relevance, 4),
                    )
                ]
                degraded = True
        reason = "preferred views fit budget" if not degraded else "budget required degradation"
        return CodeViewPlan(
            task=task,
            views=tuple(selected),
            reason=reason,
            budget_tokens=budget,
            degraded=degraded,
        )
