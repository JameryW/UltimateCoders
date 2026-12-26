"""Product-level agent kinds and their execution profiles.

Agent kind is the product-facing intent of a task (coding, personal,
research, automation), not the implementation adapter (Codex, Claude Code,
Grok Build, ...).  Profiles describe safe defaults while ``agent_config`` and
adapter selection remain the lower-level execution controls.

``coding`` is the compatibility default so existing tasks, checkpoints and
NATS payloads continue to behave exactly as before.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

__all__ = [
    "AgentKind",
    "AgentProfile",
    "AGENT_PROFILES",
    "GENERAL_TASK_TEMPLATE",
    "apply_agent_profile",
    "get_agent_profile",
    "list_agent_profiles",
    "normalize_agent_kind",
    "agent_kind_from_config",
    "strip_profile_prompt",
]


class AgentKind(str, Enum):
    """Built-in product-level agent families."""

    CODING = "coding"
    PERSONAL = "personal"
    RESEARCH = "research"
    AUTOMATION = "automation"


@dataclass(frozen=True)
class AgentProfile:
    """Declarative defaults for one agent family.

    Profiles are intentionally data-only: no executor or model SDK lives here,
    so a new family can be added without touching the Rust gateway or any
    adapter.  ``system_prompt`` is appended to the adapter's own instructions.
    """

    kind: AgentKind
    label: str
    description: str
    requires_repository: bool
    requires_workspace: bool
    default_memory_scope: str
    system_prompt: str = ""
    decomposer_guidance: str = ""
    uses_general_task_template: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "label": self.label,
            "description": self.description,
            "requires_repository": self.requires_repository,
            "requires_workspace": self.requires_workspace,
            "default_memory_scope": self.default_memory_scope,
            "uses_general_task_template": self.uses_general_task_template,
        }


AGENT_PROFILES: dict[str, AgentProfile] = {
    AgentKind.CODING.value: AgentProfile(
        kind=AgentKind.CODING,
        label="Coding agent",
        description="Plan, edit, verify and deliver changes in a repository.",
        requires_repository=True,
        requires_workspace=True,
        default_memory_scope="project",
    ),
    AgentKind.PERSONAL.value: AgentProfile(
        kind=AgentKind.PERSONAL,
        label="Personal agent",
        description="Help one person think, organize, write and act across daily tools.",
        requires_repository=False,
        requires_workspace=False,
        default_memory_scope="personal",
        system_prompt=(
            "You are a personal assistant. Focus on the user's goal rather than code changes. "
            "Do not edit repositories or run destructive actions unless the user explicitly asks. "
            "Ask a concise clarifying question when identity, private data, or an irreversible "
            "external side effect is ambiguous. Never invent private facts."
        ),
        decomposer_guidance=(
            "This is a personal-assistant task. Keep subtasks non-code unless the user explicitly "
            "mentions software. file_constraints should normally be empty."
        ),
        uses_general_task_template=True,
    ),
    AgentKind.RESEARCH.value: AgentProfile(
        kind=AgentKind.RESEARCH,
        label="Research agent",
        description="Gather, compare and synthesize evidence with explicit uncertainty.",
        requires_repository=False,
        requires_workspace=False,
        default_memory_scope="research",
        system_prompt=(
            "You are a research agent. Separate observed facts from inference, cite the evidence "
            "available to you, and state when evidence is missing. Do not modify files unless "
            "explicitly asked to produce a deliverable."
        ),
        decomposer_guidance=(
            "This is a research task. Separate evidence gathering from synthesis and verification. "
            "file_constraints should normally be empty."
        ),
        uses_general_task_template=True,
    ),
    AgentKind.AUTOMATION.value: AgentProfile(
        kind=AgentKind.AUTOMATION,
        label="Automation agent",
        description="Run bounded multi-step workflows, tools and side effects reliably.",
        requires_repository=False,
        requires_workspace=False,
        default_memory_scope="automation",
        system_prompt=(
            "You are an automation agent. Execute the requested bounded workflow, make side "
            "effects explicit, and pause for confirmation before destructive or externally "
            "visible actions that the user did not authorize."
        ),
        decomposer_guidance=(
            "This is an automation task. Make steps concrete and ordered, include verification "
            "and rollback expectations, and avoid repository-specific assumptions."
        ),
        uses_general_task_template=True,
    ),
}

_ALIASES: dict[str, str] = {
    "code": "coding",
    "developer": "coding",
    "dev": "coding",
    "assistant": "personal",
    "general": "personal",
    "life": "personal",
    "researcher": "research",
    "workflow": "automation",
}

#: Neutral framing for non-coding agent families. Coding keeps its existing
#: template byte-for-byte so prompt-cache prefixes and tests stay stable.
GENERAL_TASK_TEMPLATE = """\
Original user request and constraints: {user_request}

Current subtask: {description}
Complete only the current subtask while honoring the original request.

Expected output: {expected_output}

Referenced files or context (may be empty and is not automatically editable): {file_constraints}
"""


def normalize_agent_kind(value: Any) -> str:
    """Return the canonical kind name or raise ``ValueError``."""

    if isinstance(value, AgentKind):
        return value.value
    candidate = str(value or "").strip().lower()
    if not candidate:
        return AgentKind.CODING.value
    candidate = _ALIASES.get(candidate, candidate)
    if candidate not in AGENT_PROFILES:
        allowed = ", ".join(sorted(AGENT_PROFILES))
        raise ValueError(f"unknown agent_kind {value!r}; expected one of: {allowed}")
    return candidate


def get_agent_profile(value: Any = AgentKind.CODING) -> AgentProfile:
    """Resolve a kind name/alias to its built-in profile."""

    return AGENT_PROFILES[normalize_agent_kind(value)]


def list_agent_profiles() -> list[dict[str, Any]]:
    """Product-facing, JSON-safe catalogue of built-in agent modes."""

    return [profile.to_dict() for profile in AGENT_PROFILES.values()]


def agent_kind_from_config(config: dict[str, Any] | None) -> str | None:
    """Read a kind from an execution config without guessing from text."""

    if isinstance(config, dict):
        raw = config.get("agent_kind")
        if isinstance(raw, str) and raw.strip():
            return normalize_agent_kind(raw)
    return None


def strip_profile_prompt(prompt: str, kind: str) -> str:
    """Remove a previously applied built-in profile prompt (for step overrides)."""

    profile = AGENT_PROFILES.get(kind)
    if profile is None or not profile.system_prompt or not prompt:
        return prompt
    return prompt.replace(profile.system_prompt, "").strip()


def apply_agent_profile(
    config: dict[str, Any] | None,
    kind: Any = None,
) -> dict[str, Any]:
    """Return a copy of ``config`` with profile defaults applied.

    Explicit values win.  Coding with no explicit kind is returned unchanged
    apart from being copied, preserving the pre-profile execution contract.
    """

    merged = dict(config or {})
    raw_kind = kind if kind is not None else merged.get("agent_kind")
    profile = get_agent_profile(raw_kind or AgentKind.CODING.value)
    canonical = profile.kind.value
    previous = str(merged.pop("_applied_agent_kind", "") or "")
    if previous and previous != canonical:
        existing = strip_profile_prompt(
            str(merged.get("append_system_prompt") or ""), previous
        )
        if existing:
            merged["append_system_prompt"] = existing
        else:
            merged.pop("append_system_prompt", None)
    explicit = "agent_kind" in merged or canonical != AgentKind.CODING.value
    if explicit:
        merged["agent_kind"] = canonical
    if not profile.system_prompt:
        return merged
    existing = str(merged.get("append_system_prompt") or "").strip()
    if profile.system_prompt not in existing:
        merged["append_system_prompt"] = (
            f"{profile.system_prompt}\n\n{existing}" if existing else profile.system_prompt
        )
    merged["_applied_agent_kind"] = canonical
    return merged
