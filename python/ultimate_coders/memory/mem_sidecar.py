"""MemSidecar routing for long-term memory retrieval.

``UC_MEMSIDECAR`` enables a deterministic route decision between the engine's
verified semantic search result (mapped to the sidecar's primary "weight"
memory route) and the local lexical recall journal (the text fallback).
``UC_MEMSIDECAR_CONFIDENCE`` overrides the default 0.6 confidence floor.

The engine semantic score is used as the primary record's confidence. The
lexical journal entry is used when the primary is below the floor or when the
semantic result has no score/id. No memory content is synthesized here.
"""

from __future__ import annotations

import logging
import os
from typing import Any

__all__ = [
    "MEM_SIDECAR_ENV",
    "MEM_SIDECAR_CONFIDENCE_ENV",
    "DEFAULT_CONFIDENCE",
    "memsidecar_enabled",
    "select_memory",
]

logger = logging.getLogger(__name__)

MEM_SIDECAR_ENV = "UC_MEMSIDECAR"
MEM_SIDECAR_CONFIDENCE_ENV = "UC_MEMSIDECAR_CONFIDENCE"
DEFAULT_CONFIDENCE = 0.6
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def memsidecar_enabled() -> bool:
    """Whether long-term memory search should route through MemSidecar."""

    return os.environ.get(MEM_SIDECAR_ENV, "").strip().lower() in _TRUTHY


def _confidence_threshold() -> float:
    try:
        value = float(os.environ.get(MEM_SIDECAR_CONFIDENCE_ENV, str(DEFAULT_CONFIDENCE)))
    except (TypeError, ValueError):
        return DEFAULT_CONFIDENCE
    return value if 0.0 <= value <= 1.0 else DEFAULT_CONFIDENCE


def _sidecar_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyMemSidecar
    except (ImportError, AttributeError, OSError):
        return None
    return PyMemSidecar


def _entry_id(entry: Any) -> str:
    entry_id = str(getattr(entry, "id", "") or "").strip()
    if entry_id:
        return entry_id
    key = getattr(entry, "key", None)
    return str(getattr(key, "key", "") or "").strip()


def _record(entry: Any) -> tuple[str, str, float, int] | None:
    entry_id = _entry_id(entry)
    content = str(getattr(entry, "content", "") or "")
    if not entry_id or not content.strip():
        return None
    return entry_id, content, 0.0, 0


def select_memory(
    semantic_entries: list[Any],
    top_score: float,
    lexical_entries: list[Any],
) -> list[Any]:
    """Choose semantic or lexical entries through the sidecar route."""

    if not memsidecar_enabled() or not semantic_entries:
        return list(semantic_entries)
    try:
        score = float(top_score)
    except (TypeError, ValueError):
        return list(semantic_entries)
    if not 0.0 <= score <= 1.0:
        return list(semantic_entries)
    sidecar_class = _sidecar_class()
    if sidecar_class is None:
        logger.warning("UC_MEMSIDECAR is set but PyMemSidecar is unavailable")
        return list(semantic_entries)
    weight_base = _record(semantic_entries[0])
    if weight_base is None:
        return list(semantic_entries)
    weight = (weight_base[0], weight_base[1], score, weight_base[3])
    text = _record(lexical_entries[0]) if lexical_entries else None
    try:
        sidecar = sidecar_class(None, _confidence_threshold())
        report = sidecar.route(weight, text, True)
    except Exception as exc:
        logger.warning("MemSidecar route failed: %s", exc)
        return list(semantic_entries)
    route = str(getattr(report, "route", "")).lower()
    if route == "weight":
        return list(semantic_entries)
    if route == "text":
        return list(lexical_entries)
    return []
