//! Python binding for the three-tier KV residency planner.
//!
//! The plan is a projection over caller-supplied block accesses; this wrapper
//! does not allocate or move real KV blocks.  The harness feeds it the
//! provider-reported prompt/cached-token samples to show what a GPU → DRAM →
//! SSD hierarchy would have reused or recomputed.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    KvPlan, KvStats, KvTier, TripleKvError, TripleKvManager, DEFAULT_DRAM_BLOCKS,
    DEFAULT_GPU_BLOCKS, DEFAULT_SSD_BLOCKS,
};

fn to_py_err(error: TripleKvError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn tier_name(tier: KvTier) -> &'static str {
    match tier {
        KvTier::Gpu => "gpu",
        KvTier::Dram => "dram",
        KvTier::Ssd => "ssd",
    }
}

/// One access plan returned to Python.
#[pyclass(name = "PyKvPlan")]
#[derive(Clone)]
pub struct PyKvPlan {
    #[pyo3(get)]
    pub block_id: String,
    #[pyo3(get)]
    pub hit_tier: Option<String>,
    #[pyo3(get)]
    pub reused_tokens: usize,
    #[pyo3(get)]
    pub recompute_tokens: usize,
    #[pyo3(get)]
    pub evicted: Vec<(String, String)>,
    #[pyo3(get)]
    pub refilled_from_ssd: bool,
}

impl From<KvPlan> for PyKvPlan {
    fn from(plan: KvPlan) -> Self {
        Self {
            block_id: plan.block_id,
            hit_tier: plan.hit_tier.map(|tier| tier_name(tier).to_string()),
            reused_tokens: plan.reused_tokens,
            recompute_tokens: plan.recompute_tokens,
            evicted: plan
                .evicted
                .into_iter()
                .map(|(id, tier)| (id, tier_name(tier).to_string()))
                .collect(),
            refilled_from_ssd: plan.refilled_from_ssd,
        }
    }
}

/// Aggregate counters over the planner's lifetime.
#[pyclass(name = "PyKvStats")]
#[derive(Clone)]
pub struct PyKvStats {
    #[pyo3(get)]
    pub gpu_hits: usize,
    #[pyo3(get)]
    pub dram_hits: usize,
    #[pyo3(get)]
    pub ssd_hits: usize,
    #[pyo3(get)]
    pub misses: usize,
    #[pyo3(get)]
    pub evictions: usize,
    #[pyo3(get)]
    pub ssd_reads: usize,
    #[pyo3(get)]
    pub reused_suffix_tokens: usize,
    #[pyo3(get)]
    pub recomputed_tokens: usize,
}

impl From<&KvStats> for PyKvStats {
    fn from(stats: &KvStats) -> Self {
        Self {
            gpu_hits: stats.gpu_hits,
            dram_hits: stats.dram_hits,
            ssd_hits: stats.ssd_hits,
            misses: stats.misses,
            evictions: stats.evictions,
            ssd_reads: stats.ssd_reads,
            reused_suffix_tokens: stats.reused_suffix_tokens,
            recomputed_tokens: stats.recomputed_tokens,
        }
    }
}

/// A three-tier planner instance.
#[pyclass(name = "PyTripleKvManager")]
pub struct PyTripleKvManager {
    inner: TripleKvManager,
}

#[pymethods]
impl PyTripleKvManager {
    #[new]
    #[pyo3(signature = (gpu_blocks=None, dram_blocks=None, ssd_blocks=None))]
    fn new(
        gpu_blocks: Option<usize>,
        dram_blocks: Option<usize>,
        ssd_blocks: Option<usize>,
    ) -> PyResult<Self> {
        let inner = TripleKvManager::new(
            gpu_blocks.unwrap_or(DEFAULT_GPU_BLOCKS),
            dram_blocks.unwrap_or(DEFAULT_DRAM_BLOCKS),
            ssd_blocks.unwrap_or(DEFAULT_SSD_BLOCKS),
        )
        .map_err(to_py_err)?;
        Ok(Self { inner })
    }

    #[pyo3(signature = (block_id, token_count, cached_prefix_tokens=0))]
    fn access(
        &mut self,
        block_id: &str,
        token_count: usize,
        cached_prefix_tokens: usize,
    ) -> PyResult<PyKvPlan> {
        self.inner
            .access(block_id, token_count, cached_prefix_tokens)
            .map(PyKvPlan::from)
            .map_err(to_py_err)
    }

    fn stats(&self) -> PyKvStats {
        PyKvStats::from(self.inner.stats())
    }

    fn block_count(&self) -> usize {
        self.inner.block_count()
    }

    fn tier_of(&self, block_id: &str) -> Option<String> {
        self.inner
            .tier_of(block_id)
            .map(|tier| tier_name(tier).to_string())
    }

    fn reset_stats(&mut self) {
        self.inner.reset_stats();
    }
}
