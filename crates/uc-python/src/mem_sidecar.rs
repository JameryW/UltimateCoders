//! Python binding for memory retrieval sidecar scheduling (V20 #81).
//!
//! Exposes the deterministic hook/prefetch policy and verified weight/text
//! memory routing to the Python memory layer.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    HookRule, MemSidecar, MemSidecarError, MemoryKind, MemoryRecord, PrefetchPrediction,
};

fn to_py_err(error: MemSidecarError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Result of one memory route decision.
#[pyclass(name = "PyMemRouteReport")]
#[derive(Clone)]
pub struct PyMemRouteReport {
    #[pyo3(get)]
    pub route: String,
    #[pyo3(get)]
    pub memory_id: Option<String>,
    #[pyo3(get)]
    pub reason: String,
    #[pyo3(get)]
    pub tokens: usize,
}

/// Memory retrieval sidecar exposed to Python.
#[pyclass(name = "PyMemSidecar")]
pub struct PyMemSidecar {
    inner: MemSidecar,
}

#[pymethods]
impl PyMemSidecar {
    #[new]
    #[pyo3(signature = (max_prefetch = None, confidence_threshold = None))]
    fn new(max_prefetch: Option<usize>, confidence_threshold: Option<f64>) -> Self {
        let max_prefetch = max_prefetch.unwrap_or(uc_engine::DEFAULT_MAX_PREFETCH);
        let confidence_threshold =
            confidence_threshold.unwrap_or(uc_engine::DEFAULT_CONFIDENCE_THRESHOLD);
        Self {
            inner: MemSidecar::with_limits(max_prefetch, confidence_threshold),
        }
    }

    fn register_hook(&mut self, event: &str, memory_ids: Vec<String>) -> PyResult<()> {
        self.inner
            .register_hook(HookRule::new(event, memory_ids))
            .map_err(to_py_err)
    }

    fn on_event(&mut self, event: &str) -> Vec<String> {
        self.inner.on_event(event)
    }

    fn observe_prediction(
        &mut self,
        event: &str,
        memory_id: &str,
        probability: f64,
    ) -> PyResult<Vec<(String, f64)>> {
        let accepted = self
            .inner
            .observe_prediction(PrefetchPrediction {
                event: event.to_string(),
                memory_id: memory_id.to_string(),
                probability,
            })
            .map_err(to_py_err)?;
        Ok(accepted
            .into_iter()
            .map(|entry| (entry.memory_id, entry.probability))
            .collect())
    }

    fn take_prefetch(&mut self, event: &str) -> Option<(String, f64)> {
        self.inner
            .take_prefetch(event)
            .map(|entry| (entry.memory_id, entry.probability))
    }

    /// Route between an optional verified weight memory and a text fallback.
    #[allow(clippy::type_complexity)]
    fn route(
        &mut self,
        weight_memory: Option<(String, String, f64, usize)>,
        text_memory: Option<(String, String, f64, usize)>,
        verification_passed: bool,
    ) -> PyResult<PyMemRouteReport> {
        let weight = weight_memory.map(|(id, content, confidence, tokens)| {
            MemoryRecord::new(id, content, MemoryKind::Weight, confidence, tokens)
        });
        let text = text_memory.map(|(id, content, confidence, tokens)| {
            MemoryRecord::new(id, content, MemoryKind::Text, confidence, tokens)
        });
        let report = self
            .inner
            .route(weight, text, verification_passed)
            .map_err(to_py_err)?;
        Ok(PyMemRouteReport {
            route: format!("{:?}", report.route).to_ascii_lowercase(),
            memory_id: report.memory_id,
            reason: report.reason,
            tokens: report.tokens,
        })
    }

    fn observe_blocked_ms(&mut self, millis: u64) {
        self.inner.observe_blocked_ms(millis);
    }

    fn prefetched_count(&self) -> usize {
        self.inner.prefetched_count()
    }

    fn stats(&self) -> (usize, usize, usize, usize, u64) {
        let stats = self.inner.stats();
        (
            stats.hook_hits,
            stats.prefetch_hits,
            stats.weight_routes,
            stats.text_routes,
            stats.blocked_ms,
        )
    }
}
