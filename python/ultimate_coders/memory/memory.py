"""Memory wrappers — Pythonic interface to the layered memory system.

Short-term memory (task-scoped, TiKV-backed): fast KV access for
volatile task context such as code diffs, decisions, and progress.

Long-term memory (project-scoped, Qdrant-backed): persistent knowledge
with semantic search for architecture understanding, decision history,
and pattern accumulation.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ultimate_coders.memory.grepmem_memorix import (
    GrepMemMemorix,
    grepmem_memorix_enabled,
)
from ultimate_coders.memory.mem_sidecar import memsidecar_enabled, select_memory
from ultimate_coders.memory.memoir_tracker import retrieve as retrieve_memoir
from ultimate_coders.memory.memoir_tracker import track as track_memoir
from ultimate_coders.memory.provenance import apply_provenance

logger = logging.getLogger(__name__)

#: Process-wide regex recall journal (v29 #133 wiring).  ``None`` while the
#: feature flag is off, so every call site below stays a no-op by default.
_RECALL_JOURNAL: GrepMemMemorix | None = None
#: Minimum word length used to build the lexical fallback pattern.
_MIN_RECALL_TERM = 3


def recall_journal() -> GrepMemMemorix | None:
    """Return the process-wide recall journal, or ``None`` when disabled.

    The journal is a *projection*: it never replaces the engine write and is
    never the authority for a memory value.  It exists so a worker can still
    recall what it wrote when the semantic index is unavailable -- GrepMem's
    point is that a lossless lexical log has no embedding to lose.
    """

    global _RECALL_JOURNAL
    if not grepmem_memorix_enabled():
        return None
    if _RECALL_JOURNAL is None:
        _RECALL_JOURNAL = GrepMemMemorix()
    return _RECALL_JOURNAL


def reset_recall_journal() -> None:
    """Drop the process-wide journal (tests and long-lived workers)."""

    global _RECALL_JOURNAL
    _RECALL_JOURNAL = None


def _journal_record(entry: MemoryEntry, *, layer: str) -> None:
    """Append one written entry to the recall journal when it is armed."""

    journal = recall_journal()
    if journal is None:
        return
    payload = {
        "id": entry.id,
        "key": {
            "scope": entry.key.scope,
            "key": entry.key.key,
            "task_id": entry.key.task_id,
            "project_id": entry.key.project_id,
        },
        "content": entry.content,
        "content_type": entry.content_type,
        "source_agent": entry.source_agent,
        "importance": entry.importance,
        "tags": list(entry.tags),
    }
    try:
        journal.remember(json.dumps(payload, sort_keys=True), f"memory:{layer}")
    except ValueError:  # journal full: recall degrades, writes never fail
        logger.warning("recall journal is full; dropping one record", exc_info=True)


def _journal_delete(key: MemoryKey) -> None:
    """Append a tombstone so deleted memories cannot return via lex recall."""

    journal = recall_journal()
    if journal is None:
        return
    payload = {
        "op": "delete",
        "key": {
            "scope": key.scope,
            "key": key.key,
            "task_id": key.task_id,
            "project_id": key.project_id,
        },
    }
    try:
        journal.remember(json.dumps(payload, sort_keys=True), f"memory:{key.scope}")
    except ValueError:
        logger.warning("recall journal is full; dropping one tombstone", exc_info=True)


def _recall_entries(
    pattern: str,
    *,
    limit: int,
    scope_type: str | None = None,
    project_id: str | None = None,
) -> list[MemoryEntry]:
    """Regex recall over the current view of the journal.

    The journal is append-only, but search must observe the same scope and
    delete/update semantics as the authoritative engine. Replay records in
    order, keeping only the latest value for each memory key and dropping
    tombstoned keys. ``scope_type``/``project_id`` are supplied by search;
    direct diagnostic ``recall(pattern)`` leaves them unset and sees the
    latest entries across scopes.
    """

    journal = recall_journal()
    if journal is None:
        return []
    try:
        regex = re.compile(pattern)
    except re.error:
        logger.warning("invalid recall pattern %r", pattern, exc_info=True)
        return []
    latest: dict[tuple[str, str, str, str], tuple[int, str, MemoryEntry]] = {}
    for record in journal.log.all():
        try:
            payload = json.loads(record.text)
        except (KeyError, TypeError, ValueError):
            logger.warning("unreadable recall record %d", record.seq, exc_info=True)
            continue
        if not isinstance(payload, dict):
            continue
        key_data = payload.get("key")
        if isinstance(key_data, dict):
            mem_key = MemoryKey(
                scope=str(key_data.get("scope", "global")),
                key=str(key_data.get("key", "")),
                task_id=key_data.get("task_id"),
                project_id=key_data.get("project_id"),
            )
        else:
            mem_key = MemoryKey(scope="global", key=str(key_data or ""))
        identity = (
            mem_key.scope,
            str(mem_key.task_id or ""),
            str(mem_key.project_id or ""),
            mem_key.key,
        )
        if payload.get("op") == "delete":
            latest.pop(identity, None)
            continue
        if payload.get("op", "put") != "put":
            continue
        try:
            entry = MemoryEntry.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            logger.warning("unreadable recall record %d", record.seq, exc_info=True)
            continue
        if entry.key != mem_key:
            entry.key = mem_key
        latest[identity] = (record.seq, record.text, entry)

    entries: list[MemoryEntry] = []
    for _seq, text, entry in sorted(latest.values(), key=lambda item: item[0]):
        if scope_type is not None:
            if entry.key.scope != scope_type:
                continue
            if scope_type == "project" and entry.key.project_id != project_id:
                continue
        if not regex.search(text):
            continue
        entries.append(entry)
        if len(entries) >= limit:
            break
    return entries


def lexical_pattern(query: str) -> str:
    """Build a case-insensitive alternation from the query's significant words."""

    terms = [term for term in re.split(r"\W+", query) if len(term) >= _MIN_RECALL_TERM]
    if not terms:
        return ""
    return "(?i)" + "|".join(re.escape(term) for term in dict.fromkeys(terms))


@dataclass
class MemoryKey:
    """Represents a key in the layered memory system.

    The scope determines which storage layer is used:
    - "task": Short-term memory (TiKV), requires task_id
    - "project": Long-term memory (Qdrant), requires project_id
    - "global": Long-term memory (Qdrant), no scope qualifier
    """

    scope: str
    key: str
    task_id: str | None = None
    project_id: str | None = None

    def validate(self) -> None:
        """Validate that required scope qualifiers are present."""
        if self.scope == "task" and not self.task_id:
            raise ValueError("task_id is required for task-scoped memory")
        if self.scope == "project" and not self.project_id:
            raise ValueError("project_id is required for project-scoped memory")
        if self.scope not in ("task", "project", "global"):
            raise ValueError(
                f"Invalid scope: {self.scope!r}. Must be 'task', 'project', or 'global'."
            )


@dataclass
class MemoryEntry:
    """A memory entry with content and metadata.

    Wraps either a PyMemoryEntry from the Rust extension or a dict.
    """

    id: str = ""
    key: MemoryKey = field(default_factory=lambda: MemoryKey(scope="global", key=""))
    content: str = ""
    content_type: str = "text"
    source_agent: str = ""
    importance: float = 0.5
    tags: list[str] = field(default_factory=list)
    embedding: list[float] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_rust(cls, raw: Any) -> MemoryEntry:
        """Create a MemoryEntry from a PyMemoryEntry (Rust extension).

        PyMemoryEntry exposes FLAT fields (not the old content-enum/key-enum
        shape): ``key_scope``, ``key``, ``task_id``, ``project_id``,
        ``content_type``, ``content``, ``source_agent``, ``importance``,
        ``tags``, ``created_at``/``updated_at`` (i64 epoch millis).
        """
        scope = getattr(raw, "key_scope", "global") or "global"
        mem_key = MemoryKey(
            scope=scope,
            key=getattr(raw, "key", "") or "",
            task_id=getattr(raw, "task_id", None),
            project_id=getattr(raw, "project_id", None),
        )

        # PyMemoryEntry stores created_at/updated_at as i64 epoch millis;
        # MemoryEntry holds datetime|None.
        def _to_dt(millis: Any) -> datetime | None:
            if not isinstance(millis, (int, float)) or millis <= 0:
                return None
            try:
                return datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None

        # ponytail: F61 — the old `x or 0.5` coerced a legitimate
        # importance=0.0 (falsy) to 0.5, shifting long-term promotion
        # behavior. Only a MISSING value falls back to the default.
        raw_imp = getattr(raw, "importance", None)
        importance = 0.5 if raw_imp is None else float(raw_imp)

        return cls(
            id=getattr(raw, "id", "") or "",
            key=mem_key,
            content=getattr(raw, "content", "") or "",
            content_type=getattr(raw, "content_type", "text") or "text",
            source_agent=getattr(raw, "source_agent", "") or "",
            importance=importance,
            tags=list(getattr(raw, "tags", []) or []),
            embedding=list(getattr(raw, "embedding", []) or []) or None,
            created_at=_to_dt(getattr(raw, "created_at", None)),
            updated_at=_to_dt(getattr(raw, "updated_at", None)),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MemoryEntry:
        """Create a MemoryEntry from a dict.

        Args:
            data: Dict with memory entry fields.

        Returns:
            MemoryEntry with extracted fields.
        """
        key_data = data.get("key", {})
        if isinstance(key_data, dict):
            mem_key = MemoryKey(
                scope=key_data.get("scope", "global"),
                key=key_data.get("key", ""),
                task_id=key_data.get("task_id"),
                project_id=key_data.get("project_id"),
            )
        else:
            mem_key = MemoryKey(scope="global", key=str(key_data))

        return cls(
            id=data.get("id", ""),
            key=mem_key,
            content=data.get("content", ""),
            content_type=data.get("content_type", "text"),
            source_agent=data.get("source_agent", ""),
            importance=data.get("importance", 0.5),
            tags=data.get("tags", []),
            embedding=data.get("embedding"),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
        )


class ShortTermMemory:
    """Short-term memory (task-level context).

    Delegates to the Engine for storage operations. Uses the
    "task" key scope which maps to TiKV-backed storage.

    Usage:
        stm = ShortTermMemory(engine)
        stm.write("decisions", "Use PostgreSQL", task_id="t1")
        entry = stm.read("decisions", task_id="t1")
        stm.delete("decisions", task_id="t1")
    """

    def __init__(self, engine: Any):
        """Initialize ShortTermMemory.

        Args:
            engine: Engine instance with read_memory/write_memory/delete_memory.
        """
        self.engine = engine

    def read(
        self,
        key: str,
        task_id: str,
        project_id: str | None = None,
    ) -> MemoryEntry | None:
        """Read a value from short-term memory.

        Args:
            key: The memory key name.
            task_id: Task ID for scoping.
            project_id: Optional project ID.

        Returns:
            MemoryEntry or None if not found.
        """
        raw = self.engine.read_memory(
            key_scope="task",
            key=key,
            task_id=task_id,
            project_id=project_id,
        )
        if raw is None:
            return None
        return self._to_entry(raw)

    def write(
        self,
        key: str,
        content: str,
        task_id: str,
        content_type: str = "text",
        source_agent: str = "python",
        importance: float = 0.5,
        tags: list[str] | None = None,
        project_id: str | None = None,
    ) -> MemoryEntry:
        """Write a value to short-term memory.

        Args:
            key: The memory key name.
            content: Content to store.
            task_id: Task ID for scoping.
            content_type: Content type ("text", "structured", "code", "diff", "reference").
            source_agent: Agent that created this memory.
            importance: Importance score (0.0-1.0).
            tags: Tags for categorization.
            project_id: Optional project ID.

        Returns:
            MemoryEntry with the written data.
        """
        raw = self.engine.write_memory(
            key_scope="task",
            key=key,
            content=content,
            content_type=content_type,
            source_agent=source_agent,
            importance=importance,
            tags=apply_provenance(tags),
            task_id=task_id,
            project_id=project_id,
        )
        entry = self._to_entry(raw)
        _journal_record(entry, layer="task")
        return entry

    def recall(self, pattern: str, *, limit: int = 20) -> list[MemoryEntry]:
        """Regex recall over this process's journal, oldest matches first.

        Armed by ``UC_GREPMEM_MEMORIX``; without the flag this returns an
        empty list and never touches the engine.
        """

        return _recall_entries(pattern, limit=limit)

    def delete(
        self,
        key: str,
        task_id: str,
        project_id: str | None = None,
    ) -> None:
        """Delete a value from short-term memory.

        Args:
            key: The memory key name.
            task_id: Task ID for scoping.
            project_id: Optional project ID.
        """
        self.engine.delete_memory(
            key_scope="task",
            key=key,
            task_id=task_id,
            project_id=project_id,
        )
        _journal_delete(
            MemoryKey(
                scope="task",
                key=key,
                task_id=task_id,
                project_id=project_id,
            )
        )

    def _to_entry(self, raw: Any) -> MemoryEntry:
        """Convert raw engine output to a MemoryEntry."""
        if isinstance(raw, dict):
            return MemoryEntry.from_dict(raw)
        # Try Rust extension type conversion. from_rust reads the flat
        # PyMemoryEntry fields; if raw is some other shape (or a bug
        # regresses the conversion), log + degrade to a text-only entry
        # rather than crashing the caller — but surface the failure so it
        # isn't silently masked.
        try:
            return MemoryEntry.from_rust(raw)
        except Exception:
            logger.warning(
                "MemoryEntry.from_rust failed; degrading to text-only entry",
                exc_info=True,
            )
            return MemoryEntry(content=str(raw))


class LongTermMemory:
    """Long-term memory (project-level knowledge).

    Delegates to the Engine for storage operations. Uses the
    "project" or "global" key scopes which map to Qdrant-backed
    storage with semantic search.

    Usage:
        ltm = LongTermMemory(engine)
        ltm.write("architecture", "Microservices with event sourcing",
                  project_id="my-app", importance=0.8)
        results = ltm.search("event sourcing pattern", project_id="my-app")
    """

    def __init__(self, engine: Any):
        """Initialize LongTermMemory.

        Args:
            engine: Engine instance with memory operations and search_memory.
        """
        self.engine = engine

    def read(
        self,
        key: str,
        project_id: str | None = None,
    ) -> MemoryEntry | None:
        """Read a value from long-term memory.

        Args:
            key: The memory key name.
            project_id: Project ID for project-scoped memory.
                         If None, reads from global scope.

        Returns:
            MemoryEntry or None if not found.
        """
        scope = "project" if project_id else "global"
        raw = self.engine.read_memory(
            key_scope=scope,
            key=key,
            project_id=project_id,
            include_semantic=True,
        )
        if raw is None:
            return None
        return self._to_entry(raw)

    def write(
        self,
        key: str,
        content: str,
        project_id: str | None = None,
        content_type: str = "text",
        source_agent: str = "python",
        importance: float = 0.8,
        tags: list[str] | None = None,
    ) -> MemoryEntry:
        """Write a value to long-term memory.

        Args:
            key: The memory key name.
            content: Content to store.
            project_id: Project ID for project-scoped memory.
                         If None, writes to global scope.
            content_type: Content type.
            source_agent: Agent that created this memory.
            importance: Importance score (0.0-1.0), default higher for long-term.
            tags: Tags for categorization.

        Returns:
            MemoryEntry with the written data.
        """
        scope = "project" if project_id else "global"
        raw = self.engine.write_memory(
            key_scope=scope,
            key=key,
            content=content,
            content_type=content_type,
            source_agent=source_agent,
            importance=importance,
            tags=apply_provenance(tags),
            project_id=project_id,
        )
        entry = self._to_entry(raw)
        _journal_record(entry, layer=scope)
        pairs = track_memoir(entry.id, entry.content, entry.embedding)
        if pairs:
            logger.info(
                "MEMOIR: %s forms %d near-duplicate memory pair(s)", entry.id, len(pairs)
            )
        return entry

    def search(
        self,
        query: str,
        project_id: str | None = None,
        max_results: int = 20,
        min_score: float = 0.5,
        query_vector: list[float] | tuple[float, ...] | None = None,
    ) -> list[MemoryEntry]:
        """Search long-term memory semantically.

        Args:
            query: Search query text.
            project_id: Project ID for project-scoped search.
                         If None, searches global scope.
            max_results: Maximum number of results.
            min_score: Minimum similarity score (0.0-1.0).
            query_vector: Optional query embedding for MEMOIR UCB reranking.
                When omitted, the engine's semantic order is returned unchanged.

        Returns:
            List of MemoryEntry objects ranked by relevance.
        """
        scope_type = "project" if project_id else "global"
        raw_results = self.engine.search_memory(
            query=query,
            scope_type=scope_type,
            project_id=project_id,
            max_results=max_results,
            min_score=min_score,
        )

        entries = []
        top_score: float | None = None
        # ponytail: F61 — engine may return None when unavailable; iterate
        # safely instead of raising TypeError.
        for index, raw in enumerate(raw_results or []):
            if isinstance(raw, dict):
                entry_obj = raw.get("entry", raw)
                score = raw.get("score")
            else:
                # search_memory returns MemorySearchResult objects
                entry_obj = getattr(raw, "entry", None)
                score = getattr(raw, "score", None)
            if entry_obj is not None:
                entries.append(self._to_entry(entry_obj))
            else:
                entries.append(self._to_entry(raw))
            if (
                index == 0
                and isinstance(score, (int, float))
                and not isinstance(score, bool)
                and math.isfinite(float(score))
            ):
                top_score = float(score)
        if not entries:
            # Semantic index empty or unavailable: fall back to the lossless
            # lexical journal so a worker can still recall what it wrote in
            # this process (GrepMem: lexical recall has nothing to lose).
            pattern = lexical_pattern(query)
            if pattern:
                entries = _recall_entries(
                    pattern,
                    limit=max_results,
                    scope_type=scope_type,
                    project_id=project_id,
                )
        elif top_score is not None and memsidecar_enabled():
            pattern = lexical_pattern(query)
            lexical_entries = (
                _recall_entries(
                    pattern,
                    limit=max_results,
                    scope_type=scope_type,
                    project_id=project_id,
                )
                if pattern
                else []
            )
            # Without a lexical candidate the sidecar cannot provide a
            # fallback; keep the verified semantic list instead of dropping it.
            if lexical_entries:
                entries = select_memory(entries, top_score, lexical_entries)
        for entry in entries:
            track_memoir(entry.id, entry.content, entry.embedding)
        if query_vector and entries:
            order = retrieve_memoir(query_vector, k=len(entries))
            if order:
                rank = {memory_id: index for index, memory_id in enumerate(order)}
                entries.sort(key=lambda entry: rank.get(entry.id, len(rank)))
        return entries

    def recall(self, pattern: str, *, limit: int = 20) -> list[MemoryEntry]:
        """Regex recall over this process's write journal (GrepMem fallback)."""

        return _recall_entries(pattern, limit=limit)

    def delete(
        self,
        key: str,
        project_id: str | None = None,
    ) -> None:
        """Delete a value from long-term memory.

        Args:
            key: The memory key name.
            project_id: Project ID for project-scoped memory.
                         If None, deletes from global scope.
        """
        scope = "project" if project_id else "global"
        self.engine.delete_memory(
            key_scope=scope,
            key=key,
            project_id=project_id,
        )
        _journal_delete(
            MemoryKey(
                scope=scope,
                key=key,
                project_id=project_id,
            )
        )

    def _to_entry(self, raw: Any) -> MemoryEntry:
        """Convert raw engine output to a MemoryEntry."""
        if isinstance(raw, dict):
            return MemoryEntry.from_dict(raw)
        try:
            return MemoryEntry.from_rust(raw)
        except Exception:
            return MemoryEntry(content=str(raw))
