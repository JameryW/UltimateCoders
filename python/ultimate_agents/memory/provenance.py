"""Memory provenance tags (memory provenance contract, phase 1).

The MixUA scope/risk guard (ledger #129) and MEMOIR usage accounting (#110) need
to know where a memory came from and how risky it was when it was learned.
Phase 1 is a *dark write*: writers stamp namespaced tags, readers ignore them,
and recall behavior is unchanged.  The contract, including the later shadow and
enforce stages, lives in ``docs/architecture/memory-provenance-contract.md``.

Flag: ``UC_MIXUA_SCOPE_GUARD`` (default off).  Identity and risk come from
``UC_MEMORY_USER_ID``, ``UC_MEMORY_AGENT_ID``, ``UC_MEMORY_SCOPE`` and
``UC_MEMORY_RISK``; an explicit ``uc.*`` tag always wins over the environment,
and an absent or malformed value falls back to ``global`` / ``unknown``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass

__all__ = [
    "AGENT_ID_ENV",
    "FLAG_ENV",
    "RISK_ENV",
    "SCOPE_ENV",
    "TAG_PREFIX",
    "USER_ID_ENV",
    "Provenance",
    "apply_provenance",
    "current_provenance",
    "parse_tags",
    "provenance_enabled",
]

TAG_PREFIX = "uc."
FLAG_ENV = "UC_MIXUA_SCOPE_GUARD"
USER_ID_ENV = "UC_MEMORY_USER_ID"
AGENT_ID_ENV = "UC_MEMORY_AGENT_ID"
SCOPE_ENV = "UC_MEMORY_SCOPE"
RISK_ENV = "UC_MEMORY_RISK"

_SCOPES = frozenset({"user-agent", "user", "agent", "global"})
_RISKS = frozenset({"low", "medium", "high", "critical", "unknown"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def provenance_enabled() -> bool:
    """Whether phase 1 (dark-write tagging) is armed."""

    return os.environ.get(FLAG_ENV, "").strip().lower() in _TRUTHY


@dataclass(frozen=True)
class Provenance:
    """The provenance a writer stamps on a new memory record."""

    scope: str = "global"
    risk: str = "unknown"
    user_id: str = ""
    agent_id: str = ""

    def tags(self) -> list[str]:
        tags = [f"{TAG_PREFIX}scope={self.scope}", f"{TAG_PREFIX}risk={self.risk}"]
        if self.user_id:
            tags.append(f"{TAG_PREFIX}user={self.user_id}")
        if self.agent_id:
            tags.append(f"{TAG_PREFIX}agent={self.agent_id}")
        return tags


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _choice(value: str, allowed: frozenset[str], default: str) -> str:
    candidate = value.strip().lower()
    return candidate if candidate in allowed else default


def current_provenance() -> Provenance:
    """Read the process's provenance from the environment."""

    return Provenance(
        scope=_choice(_env(SCOPE_ENV) or "global", _SCOPES, "global"),
        risk=_choice(_env(RISK_ENV) or "unknown", _RISKS, "unknown"),
        user_id=_env(USER_ID_ENV),
        agent_id=_env(AGENT_ID_ENV),
    )


def parse_tags(tags: Iterable[str] | None) -> dict[str, str]:
    """Extract the ``uc.`` tag values from a tag list, ignoring malformed ones."""

    parsed: dict[str, str] = {}
    for tag in tags or ():
        if not isinstance(tag, str) or not tag.startswith(TAG_PREFIX):
            continue
        key, separator, value = tag[len(TAG_PREFIX) :].partition("=")
        if separator and key.strip() and value.strip():
            parsed[key.strip()] = value.strip()
    return parsed


def apply_provenance(
    tags: Iterable[str] | None = None,
    *,
    provenance: Provenance | None = None,
) -> list[str] | None:
    """Append the provenance tags a write is missing; never overwrite one.

    With the flag off the input is returned unchanged (including ``None``), so
    a dark-write rollout can be armed and rolled back without touching a single
    stored record or changing the engine call.
    """

    if not provenance_enabled():
        return list(tags) if tags is not None else None
    result = [tag for tag in (tags or ()) if isinstance(tag, str)]
    current = provenance or current_provenance()
    present = parse_tags(result)
    for key, value in (
        ("scope", current.scope),
        ("risk", current.risk),
        ("user", current.user_id),
        ("agent", current.agent_id),
    ):
        if value and key not in present:
            result.append(f"{TAG_PREFIX}{key}={value}")
    return result
