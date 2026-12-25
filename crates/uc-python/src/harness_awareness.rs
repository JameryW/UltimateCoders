//! Python binding for harness-awareness telemetry routing (V20 #79).
//!
//! Exposes verified endpoint health windows and minimum-regret candidate
//! routing to the worker retry path.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{HarnessAwarenessError, HarnessAwarenessRouter, ToolCandidate, ToolObservation};

fn to_py_err(error: HarnessAwarenessError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Health snapshot for one observed endpoint.
#[pyclass(name = "PyToolHealthSnapshot")]
#[derive(Clone)]
pub struct PyToolHealthSnapshot {
    #[pyo3(get)]
    pub endpoint: String,
    #[pyo3(get)]
    pub samples: usize,
    #[pyo3(get)]
    pub success_rate: f64,
    #[pyo3(get)]
    pub p95_latency_ms: f64,
    #[pyo3(get)]
    pub fault_injected: bool,
    #[pyo3(get)]
    pub healthy: bool,
}

/// One scored endpoint candidate.
#[pyclass(name = "PyAwarenessScore")]
#[derive(Clone)]
pub struct PyAwarenessScore {
    #[pyo3(get)]
    pub endpoint: String,
    #[pyo3(get)]
    pub success_probability: f64,
    #[pyo3(get)]
    pub expected_latency_ms: f64,
    #[pyo3(get)]
    pub expected_regret_ms: f64,
}

/// Routing decision over candidate endpoints.
#[pyclass(name = "PyAwarenessDecision")]
#[derive(Clone)]
pub struct PyAwarenessDecision {
    #[pyo3(get)]
    pub selected: String,
    #[pyo3(get)]
    pub reason: String,
    #[pyo3(get)]
    pub scores: Vec<PyAwarenessScore>,
}

/// Verified tool-health router exposed to Python.
#[pyclass(name = "PyHarnessAwarenessRouter")]
pub struct PyHarnessAwarenessRouter {
    inner: HarnessAwarenessRouter,
}

#[pymethods]
impl PyHarnessAwarenessRouter {
    #[new]
    #[pyo3(signature = (window_capacity = None))]
    fn new(window_capacity: Option<usize>) -> Self {
        let inner = match window_capacity {
            Some(capacity) => HarnessAwarenessRouter::with_capacity(capacity),
            None => HarnessAwarenessRouter::new(),
        };
        Self { inner }
    }

    /// Record one tool observation; unverified observations are ignored by Rust.
    fn record(
        &mut self,
        endpoint: &str,
        success: bool,
        latency_ms: f64,
        fault_injected: bool,
        verified: bool,
    ) -> PyResult<()> {
        let observation = ToolObservation::new(endpoint, success, latency_ms, verified)
            .with_fault(fault_injected);
        self.inner.record(observation).map_err(to_py_err)
    }

    fn snapshot(&self, endpoint: &str) -> PyToolHealthSnapshot {
        let snapshot = self.inner.snapshot(endpoint);
        PyToolHealthSnapshot {
            endpoint: snapshot.endpoint,
            samples: snapshot.samples,
            success_rate: snapshot.success_rate,
            p95_latency_ms: snapshot.p95_latency_ms,
            fault_injected: snapshot.fault_injected,
            healthy: snapshot.healthy,
        }
    }

    /// Pick the candidate with minimum expected policy regret.
    fn route(&self, candidates: Vec<(String, f64)>) -> PyResult<PyAwarenessDecision> {
        let built: Vec<ToolCandidate> = candidates
            .into_iter()
            .map(|(endpoint, base_latency_ms)| ToolCandidate::new(endpoint, base_latency_ms))
            .collect();
        let decision = self.inner.route(&built).map_err(to_py_err)?;
        Ok(PyAwarenessDecision {
            selected: decision.selected,
            reason: decision.reason,
            scores: decision
                .scores
                .into_iter()
                .map(|score| PyAwarenessScore {
                    endpoint: score.endpoint,
                    success_probability: score.success_probability,
                    expected_latency_ms: score.expected_latency_ms,
                    expected_regret_ms: score.expected_regret_ms,
                })
                .collect(),
        })
    }
}
