"""Repository norms context for the local harness (V14 #46).

``reponorm_compliance`` distils policy-looking lines out of documentation and
git history into atomic rules, but nothing ever fed it a repository, so the
extractor half was dead weight.  This module is the missing reader for the
local harness: it loads the repository's own guidance files at the run root
(``AGENTS.md``, ``CONTRIBUTING.md``, ``README.md``), extracts the atomic rules
with ``RepoNormExtractor``, and renders one bounded block under the task prompt
so the agent sees the repository's own MUST/NEVER lines before it edits.

The compliance half of the ledger item - auditing a finished patch against
machine-checkable rules - is deliberately not wired here.  The extractor emits
prose rules without regex patterns, so an honest audit needs a policy author
that does not exist yet; this wiring is marked ``wired (partial)`` and the map
says why.

Opt-in via ``UC_REPONORM_COMPLIANCE``.  With the flag off the prompt is
byte-identical and no file is read; a directory with none of the guidance files
yields no block.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ultimate_coders.search.reponorm_compliance import (
    NormRule,
    NormSeverity,
    RepoNormExtractor,
    reponorm_compliance_enabled,
)

__all__ = [
    "MAX_BLOCK_CHARS",
    "MAX_RULES",
    "NormsBlock",
    "REPO_NORMS_ENV",
    "build_norms_block",
    "repo_norms_context_enabled",
]

#: The ledger module owns the flag; this adapter reads the same variable.
REPO_NORMS_ENV = "UC_REPONORM_COMPLIANCE"

_GUIDANCE_FILES = ("AGENTS.md", "CONTRIBUTING.md", "README.md")
_MAX_FILE_CHARS = 20_000
MAX_RULES = 10
MAX_BLOCK_CHARS = 1200


def repo_norms_context_enabled() -> bool:
    """Whether the repository-norms prompt block is enabled."""

    return reponorm_compliance_enabled()


@dataclass(frozen=True)
class NormsBlock:
    """One rendered norms block plus the counts the harness reports."""

    block: str
    rules: int
    files: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"rules": self.rules, "files": list(self.files)}


def _read_guidance(root: Path) -> dict[str, str]:
    """Read the bounded guidance files that exist at ``root``."""

    docs: dict[str, str] = {}
    for name in _GUIDANCE_FILES:
        path = root / name
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = text[:_MAX_FILE_CHARS]
        if text.strip():
            docs[name] = text
    return docs


def _select_rules(rules: Sequence[NormRule]) -> tuple[NormRule, ...]:
    """Keep blocking rules first, drop duplicate text, and cap the block."""

    ordered = sorted(
        rules,
        key=lambda rule: (rule.severity is not NormSeverity.BLOCKING, rule.rule_id),
    )
    seen: set[str] = set()
    selected: list[NormRule] = []
    for rule in ordered:
        key = rule.text.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        selected.append(rule)
        if len(selected) >= MAX_RULES:
            break
    return tuple(selected)


def build_norms_block(root: Path) -> NormsBlock | None:
    """Render the repository's own guidance as one bounded prompt block."""

    if not repo_norms_context_enabled():
        return None
    docs = _read_guidance(root)
    if not docs:
        return None
    try:
        package = RepoNormExtractor().extract(repo=root.name or "repo", docs=docs)
    except ValueError:
        return None
    selected = _select_rules(package.rules)
    if not selected:
        return None
    lines = ["## Repository norms (from this repository's own guidance)"]
    for rule in selected:
        source = rule.source if rule.source in docs else "guidance"
        lines.append(f"- [{rule.category.value}/{rule.severity.value}] {rule.text} ({source})")
    block = "\n".join(lines)
    if len(block) > MAX_BLOCK_CHARS:
        block = block[:MAX_BLOCK_CHARS].rstrip() + "\n..."
    return NormsBlock(block=block, rules=len(selected), files=tuple(docs))
