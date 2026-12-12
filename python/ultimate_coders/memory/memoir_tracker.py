"""MEMOIR lifecycle tracking for long-term memory (V25 #110).

MEMOIR separates two concerns: a query-time UCB retrieval (which needs the query
embedding) and a training-free lifecycle that finds near-duplicate memories and
merges them.  The engine now returns each long-term entry's embedding, so this
adapter can run the lifecycle half: every written or retrieved entry is tracked
by cosine similarity, and a write reports the pairs that would merge.

The UCB half still needs the query vector, so the map marks this row
``wired (partial)``; the tracker is deliberately process-local and bounded.

Flag: ``UC_MEMOIR_LIFECYCLE``.
"""

from __future__ import annotations

from ultimate_coders.search.memoir_lifecycle import (
    MemoirLifecycle,
    MemoryItem,
    memoir_lifecycle_enabled,
)

__all__ = [
    "MAX_TRACKED",
    "MEMOIR_ENV",
    "memoir_tracker_enabled",
    "merge_pairs",
    "reset_tracker",
    "track",
    "tracked_ids",
]

#: The ledger module owns the flag; this adapter reads the same variable.
MEMOIR_ENV = "UC_MEMOIR_LIFECYCLE"

MAX_TRACKED = 256

_TRACKER: MemoirLifecycle | None = None


def memoir_tracker_enabled() -> bool:
    """Whether MEMOIR lifecycle tracking is enabled."""

    return memoir_lifecycle_enabled()


def _lifecycle() -> MemoirLifecycle | None:
    global _TRACKER
    if not memoir_tracker_enabled():
        return None
    if _TRACKER is None:
        _TRACKER = MemoirLifecycle()
    return _TRACKER


def reset_tracker() -> None:
    """Drop the process-wide tracker (tests and maintenance)."""

    global _TRACKER
    _TRACKER = None


def tracked_ids() -> tuple[str, ...]:
    """Ids currently tracked, in insertion order."""

    lifecycle = _lifecycle()
    if lifecycle is None:
        return ()
    return tuple(item.id for item in lifecycle.items())


def merge_pairs() -> tuple[tuple[str, str], ...]:
    """Near-duplicate pairs the tracked entries currently disagree on."""

    lifecycle = _lifecycle()
    if lifecycle is None:
        return ()
    return tuple((pair[0], pair[1]) for pair in lifecycle.merge_candidates())


def track(
    memory_id: str,
    content: str,
    embedding: list[float] | tuple[float, ...] | None,
) -> tuple[tuple[str, str], ...]:
    """Track one entry and return the near-duplicate pairs it introduces.

    An entry without an id, content or embedding is skipped: the lifecycle has
    nothing to compare.  A full tracker keeps its existing entries and ignores
    new ones instead of failing the write.
    """

    lifecycle = _lifecycle()
    if lifecycle is None or not memory_id.strip() or not content.strip() or not embedding:
        return ()
    known = any(item.id == memory_id for item in lifecycle.items())
    if not known and len(lifecycle.items()) >= MAX_TRACKED:
        return ()
    try:
        lifecycle.add(MemoryItem(id=memory_id, content=content, embedding=tuple(embedding)))
    except (ValueError, KeyError):
        return ()
    return tuple((pair[0], pair[1]) for pair in lifecycle.merge_candidates())
