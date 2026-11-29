"""PlanTERS relative-safety fence for the engine MCP tool surface (#105).

The Rust policy in ``crates/uc-engine/src/planters_fence.rs`` says that once a
session has read untrusted external content, every injectable and side-effect
tool is revoked permanently while read-only tools remain.  This adapter gives the
MCP server one session-scoped fence:

* the Rust policy is used when ``ultimate_coders._uc_core.PyPlanterFence`` is
  available (the normal built-extension path);
* a small deterministic mirror preserves the same fail-closed rules when the
  extension is missing or was built before this binding existed, so the fence
  never silently degrades to allow-all.

``UC_PLANTERS_FENCE`` is the opt-in flag.  ``UC_PLANTERS_APPROVED_TOOL`` names
one tool an operator has pre-approved (the non-interactive MCP process has no
human-review UI); ``UC_PLANTERS_APPROVAL_BUDGET`` bounds that pre-approval
budget, defaulting to the Rust module's three.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

__all__ = [
    "APPROVAL_BUDGET_ENV",
    "APPROVED_TOOL_ENV",
    "PLANTERS_FENCE_ENV",
    "READ_ONLY",
    "INJECTABLE",
    "SIDE_EFFECT",
    "FenceDecision",
    "PlanterToolGate",
    "approved_tool_name",
    "build_fence",
    "new_fence",
    "planters_fence_enabled",
]

logger = logging.getLogger(__name__)

PLANTERS_FENCE_ENV = "UC_PLANTERS_FENCE"
APPROVED_TOOL_ENV = "UC_PLANTERS_APPROVED_TOOL"
APPROVAL_BUDGET_ENV = "UC_PLANTERS_APPROVAL_BUDGET"

READ_ONLY = "read_only"
INJECTABLE = "injectable"
SIDE_EFFECT = "side_effect"
_TOOL_CLASSES = frozenset({READ_ONLY, INJECTABLE, SIDE_EFFECT})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def planters_fence_enabled() -> bool:
    """Return whether the PlanTERS tool fence is opt-in enabled."""

    return os.environ.get(PLANTERS_FENCE_ENV, "").strip().lower() in _TRUTHY


def approved_tool_name() -> str | None:
    """Return the operator pre-approved tool name, if one is configured."""

    value = os.environ.get(APPROVED_TOOL_ENV, "").strip()
    return value or None


def approval_budget() -> int:
    """Approval budget for operator pre-approvals, clamped to a useful range."""

    try:
        value = int(os.environ.get(APPROVAL_BUDGET_ENV, "3"))
    except (TypeError, ValueError):
        value = 3
    return max(0, min(10, value))


@dataclass(frozen=True)
class FenceDecision:
    """One tool decision, normalized across the Rust policy and the mirror."""

    allowed: bool
    requires_review: bool
    reason: str


class _PythonFence:
    """Fail-closed mirror of ``PlanterFence`` used when the extension is absent."""

    backend = "python"

    def __init__(self, budget: int = 3) -> None:
        if budget < 0:
            raise ValueError("approval budget must be non-negative")
        self._budget = int(budget)
        self._tainted = False
        self._reviews_used = 0
        self._approved_tool: str | None = None
        self._pending: tuple[str, str, str] | None = None
        self._next_review = 1

    def read_untrusted(self) -> bool:
        was_clean = not self._tainted
        self._tainted = True
        self._approved_tool = None
        return was_clean

    def is_tainted(self) -> bool:
        return self._tainted

    def authorize(self, tool: str, tool_class: str) -> tuple[bool, bool, str]:
        name = str(tool or "")
        if not name.strip():
            raise ValueError("tool must not be empty")
        if tool_class not in _TOOL_CLASSES:
            raise ValueError(f"unknown tool class: {tool_class!r}")
        if not self._tainted:
            return (True, False, "session is clean")
        if tool_class == READ_ONLY:
            return (True, False, "read-only tool remains allowed")
        if self._approved_tool == name:
            return (True, False, "human review approved this tool")
        return (
            False,
            self._reviews_used < self._budget,
            "privileged tool revoked after untrusted read",
        )

    def request_human_review(self, tool: str, reason: str) -> tuple[str, str, str]:
        name = str(tool or "")
        if not name.strip():
            raise ValueError("tool must not be empty")
        if self._reviews_used >= self._budget:
            raise ValueError("approval budget exhausted")
        if self._pending is not None:
            return self._pending
        pending = (f"review-{self._next_review}", name, str(reason or ""))
        self._next_review += 1
        self._pending = pending
        return pending

    def approve_review(self, review_id: str) -> None:
        if not str(review_id or "").strip():
            raise ValueError("review id must not be empty")
        if self._pending is None or self._pending[0] != review_id:
            raise ValueError("unknown review")
        if self._reviews_used >= self._budget:
            raise ValueError("approval budget exhausted")
        self._reviews_used += 1
        self._approved_tool = self._pending[1]
        self._pending = None

    def deny_review(self, review_id: str) -> None:
        if not str(review_id or "").strip():
            raise ValueError("review id must not be empty")
        if self._pending is None or self._pending[0] != review_id:
            raise ValueError("unknown review")
        self._pending = None

    def snapshot(self) -> dict[str, object]:
        return {
            "tainted": self._tainted,
            "reviews_used": self._reviews_used,
            "reviews_remaining": max(0, self._budget - self._reviews_used),
            "approved_tool": self._approved_tool,
            "pending_review": None if self._pending is None else self._pending[0],
        }


class _RustFence:
    """Thin adapter over ``_uc_core.PyPlanterFence``."""

    backend = "rust"

    def __init__(self, inner: object) -> None:
        self._inner = inner

    def read_untrusted(self) -> bool:
        return bool(self._inner.read_untrusted())

    def is_tainted(self) -> bool:
        return bool(self._inner.is_tainted())

    def authorize(self, tool: str, tool_class: str) -> tuple[bool, bool, str]:
        allowed, requires_review, reason = self._inner.authorize(tool, tool_class)
        return (bool(allowed), bool(requires_review), str(reason))

    def request_human_review(self, tool: str, reason: str) -> tuple[str, str, str]:
        review_id, reviewed_tool, review_reason = self._inner.request_human_review(
            tool, reason
        )
        return (str(review_id), str(reviewed_tool), str(review_reason))

    def approve_review(self, review_id: str) -> None:
        self._inner.approve_review(review_id)

    def deny_review(self, review_id: str) -> None:
        self._inner.deny_review(review_id)

    def snapshot(self) -> dict[str, object]:
        tainted, used, remaining, approved, pending = self._inner.snapshot()
        return {
            "tainted": bool(tainted),
            "reviews_used": int(used),
            "reviews_remaining": int(remaining),
            "approved_tool": approved,
            "pending_review": pending,
        }


def _rust_fence_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyPlanterFence
    except (ImportError, AttributeError, OSError):
        return None
    return PyPlanterFence


def new_fence(budget: int | None = None) -> _RustFence | _PythonFence:
    """Build one session fence, preferring the Rust policy when available."""

    resolved = approval_budget() if budget is None else int(budget)
    if resolved < 0:
        raise ValueError("approval budget must be non-negative")
    rust_class = _rust_fence_class()
    if rust_class is not None:
        return _RustFence(rust_class(resolved))
    logger.debug("PyPlanterFence is unavailable; using the fail-closed Python mirror")
    return _PythonFence(resolved)


def build_fence() -> object | None:
    """Build the session fence when the flag is on.

    The operator pre-approval is applied by :class:`PlanterToolGate` on the
    first taint, not here: the Rust policy deliberately clears an approval when
    new untrusted content arrives, so approving before the read would be
    silently erased.
    """

    if not planters_fence_enabled():
        return None
    return new_fence(approval_budget())


class PlanterToolGate:
    """Map MCP tool names to PlanTERS classes and enforce the session fence."""

    def __init__(
        self,
        fence: object,
        tool_classes: Mapping[str, str],
        untrusted_reads: Iterable[str],
        *,
        pre_approved_tool: str | None = None,
    ) -> None:
        self.fence = fence
        self.tool_classes = dict(tool_classes)
        self.untrusted_reads = frozenset(untrusted_reads)
        approved = (pre_approved_tool or "").strip() or None
        if approved is not None and approved not in self.tool_classes:
            logger.warning(
                "%s names unknown tool %r; pre-approval ignored",
                APPROVED_TOOL_ENV,
                approved,
            )
            approved = None
        self.pre_approved_tool = approved

    @property
    def tainted(self) -> bool:
        return bool(self.fence.is_tainted())

    def decision(self, name: str) -> FenceDecision:
        tool_class = self.tool_classes.get(name)
        if tool_class is None:
            # An unclassified tool is not a read-only tool by default; a new
            # MCP tool must be classified before the fence will let it through.
            return FenceDecision(False, False, f"unclassified tool {name!r}")
        allowed, requires_review, reason = self.fence.authorize(name, tool_class)
        return FenceDecision(bool(allowed), bool(requires_review), str(reason))

    def allows(self, name: str) -> bool:
        return self.decision(name).allowed

    def filter_tools(self, tools: Iterable[object]) -> list[object]:
        """Drop tools the fence would deny, preserving the advertised order."""

        return [
            tool
            for tool in tools
            if getattr(tool, "name", None) in self.tool_classes
            and self.allows(str(tool.name))
        ]

    def note_call(self, name: str) -> bool:
        """Taint the session after an untrusted read; return whether it was new."""

        if name not in self.untrusted_reads:
            return False
        if self.tainted:
            # A second untrusted read does not re-taint or clear the one
            # operator approval (the Rust read_untrusted clears approval).
            return False
        newly_tainted = bool(self.fence.read_untrusted())
        if newly_tainted:
            self._apply_pre_approval()
        return newly_tainted

    def _apply_pre_approval(self) -> None:
        """Spend the operator pre-approval after the first taint.

        Approval before the read would be cleared by the Rust policy's
        ``read_untrusted`` (new untrusted content invalidates old consent), so
        the operator decision is applied here instead.
        """

        if not self.pre_approved_tool:
            return
        try:
            review_id, _tool, _reason = self.fence.request_human_review(
                self.pre_approved_tool,
                f"operator pre-approval via {APPROVED_TOOL_ENV}",
            )
            self.fence.approve_review(review_id)
            logger.info(
                "PlanTERS fence pre-approved tool %s for this session",
                self.pre_approved_tool,
            )
        except ValueError:
            logger.warning(
                "%s could not pre-approve %r; the fence stays closed",
                APPROVED_TOOL_ENV,
                self.pre_approved_tool,
                exc_info=True,
            )
