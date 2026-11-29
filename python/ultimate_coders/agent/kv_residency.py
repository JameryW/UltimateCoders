"""Projected three-tier KV residency for harness prefix-cache samples (#103).

The planner in ``crates/uc-engine/src/triple_kv_manager.rs`` models a GPU →
DRAM → SSD block hierarchy.  This adapter does not allocate or move KV blocks;
it splits the provider-reported prompt into fixed token segments, asks the
Rust planner what tier would hold each segment, and reports the projected
reuse/recompute/eviction counts for that turn.

``UC_KV_RESIDENCY`` is opt-in.  The projection requires the PyO3
``PyTripleKvManager`` binding; when the extension is missing the projector is
unavailable and the harness simply records the raw prefix-cache sample.
"""

from __future__ import annotations

import logging
import os

__all__ = [
    "KV_BLOCK_TOKENS_ENV",
    "KV_DRAM_BLOCKS_ENV",
    "KV_GPU_BLOCKS_ENV",
    "KV_RESIDENCY_ENV",
    "KV_SSD_BLOCKS_ENV",
    "KvResidencyProjector",
    "build_kv_projector",
    "kv_residency_enabled",
]

logger = logging.getLogger(__name__)

KV_RESIDENCY_ENV = "UC_KV_RESIDENCY"
KV_BLOCK_TOKENS_ENV = "UC_KV_BLOCK_TOKENS"
KV_GPU_BLOCKS_ENV = "UC_KV_GPU_BLOCKS"
KV_DRAM_BLOCKS_ENV = "UC_KV_DRAM_BLOCKS"
KV_SSD_BLOCKS_ENV = "UC_KV_SSD_BLOCKS"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def kv_residency_enabled() -> bool:
    """Return whether the KV residency projection is enabled."""

    return os.environ.get(KV_RESIDENCY_ENV, "").strip().lower() in _TRUTHY


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def block_tokens() -> int:
    """Token size of one projected KV block (default 1024)."""

    return _bounded_int(KV_BLOCK_TOKENS_ENV, 1024, 128, 8192)


def _rust_manager_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyTripleKvManager
    except (ImportError, AttributeError, OSError):
        return None
    return PyTripleKvManager


class KvResidencyProjector:
    """Feed observed prompt/cache samples through the Rust tier planner."""

    def __init__(self, block_tokens_value: int | None = None) -> None:
        self.block_tokens = block_tokens_value or block_tokens()
        manager_class = _rust_manager_class()
        self.available = manager_class is not None
        self._manager = (
            manager_class(
                _bounded_int(KV_GPU_BLOCKS_ENV, 64, 1, 4096),
                _bounded_int(KV_DRAM_BLOCKS_ENV, 256, 1, 16384),
                _bounded_int(KV_SSD_BLOCKS_ENV, 1024, 1, 65536),
            )
            if manager_class is not None
            else None
        )
        if not self.available:
            logger.debug(
                "PyTripleKvManager is unavailable; KV residency projection is off"
            )

    def observe(self, prompt_tokens: int, cached_tokens: int) -> dict[str, object] | None:
        """Project one completed prompt onto the tier planner."""

        if self._manager is None:
            return None
        prompt = max(0, int(prompt_tokens))
        cached = max(0, min(int(cached_tokens), prompt))
        if prompt <= 0:
            return None

        hits = {"gpu": 0, "dram": 0, "ssd": 0, "miss": 0}
        reused = 0
        recompute = 0
        evictions = 0
        refilled = False
        blocks = 0
        for index, start in enumerate(range(0, prompt, self.block_tokens)):
            end = min(prompt, start + self.block_tokens)
            token_count = end - start
            cached_overlap = max(0, min(end, cached) - start)
            plan = self._manager.access(f"prefix:{index}", token_count, cached_overlap)
            hits[plan.hit_tier or "miss"] += 1
            reused += int(plan.reused_tokens)
            recompute += int(plan.recompute_tokens)
            evictions += len(plan.evicted)
            refilled = refilled or bool(plan.refilled_from_ssd)
            blocks += 1

        stats = self._manager.stats()
        return {
            "blocks": blocks,
            "block_tokens": self.block_tokens,
            "hit_tiers": hits,
            "reused_tokens": reused,
            "recompute_tokens": recompute,
            "evictions": evictions,
            "refilled_from_ssd": refilled,
            "resident_blocks": int(self._manager.block_count()),
            "stats": {
                "gpu_hits": int(stats.gpu_hits),
                "dram_hits": int(stats.dram_hits),
                "ssd_hits": int(stats.ssd_hits),
                "misses": int(stats.misses),
                "evictions": int(stats.evictions),
                "ssd_reads": int(stats.ssd_reads),
                "reused_suffix_tokens": int(stats.reused_suffix_tokens),
                "recomputed_tokens": int(stats.recomputed_tokens),
            },
        }


def build_kv_projector() -> KvResidencyProjector | None:
    """Build the projector only when the flag is on and the binding exists."""

    if not kv_residency_enabled():
        return None
    projector = KvResidencyProjector()
    return projector if projector.available else None
