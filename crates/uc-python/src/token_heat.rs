//! Python binding for the token heat telemetry recorder (V27 #125).
//!
//! Exposes bounded recording of per-call token counts alongside tree hashes so
//! the local harness can report how much model output changed the workspace.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::runtime_metrics::TokenHeatTelemetry;

/// Aggregate token heat report.
#[pyclass(name = "PyTokenHeatReport")]
#[derive(Clone)]
pub struct PyTokenHeatReport {
    #[pyo3(get)]
    pub samples: usize,
    #[pyo3(get)]
    pub heat_tokens: u64,
    #[pyo3(get)]
    pub free_energy_tokens: u64,
    #[pyo3(get)]
    pub heat_ratio: f64,
    #[pyo3(get)]
    pub free_energy_ratio: f64,
    #[pyo3(get)]
    pub threshold: f64,
    #[pyo3(get)]
    pub breach: bool,
}

/// Bounded token heat recorder exposed to Python.
#[pyclass(name = "PyTokenHeatTelemetry")]
pub struct PyTokenHeatTelemetry {
    inner: TokenHeatTelemetry,
}

#[pymethods]
impl PyTokenHeatTelemetry {
    #[new]
    #[pyo3(signature = (max_samples = None, threshold = None))]
    fn new(max_samples: Option<usize>, threshold: Option<f64>) -> PyResult<Self> {
        let max_samples = max_samples.unwrap_or(4096);
        let threshold = threshold.unwrap_or(0.8);
        if max_samples == 0 {
            return Err(PyValueError::new_err("max_samples must be positive"));
        }
        if !threshold.is_finite() || threshold < 0.0 || threshold > 1.0 {
            return Err(PyValueError::new_err("threshold must be in [0, 1]"));
        }
        Ok(Self {
            inner: TokenHeatTelemetry::new(max_samples, threshold),
        })
    }

    /// Record one `(tool, tree_before, tree_after, tokens)` observation.
    fn record(
        &mut self,
        tool: &str,
        tree_before: &str,
        tree_after: &str,
        tokens: u64,
    ) -> PyResult<()> {
        self.inner
            .record(tool, tree_before, tree_after, tokens)
            .map_err(|error| PyValueError::new_err(error.to_string()))
    }

    /// Current bounded report over all recorded samples.
    fn report(&self) -> PyTokenHeatReport {
        let report = self.inner.report();
        PyTokenHeatReport {
            samples: report.samples,
            heat_tokens: report.heat_tokens,
            free_energy_tokens: report.free_energy_tokens,
            heat_ratio: report.heat_ratio,
            free_energy_ratio: report.free_energy_ratio,
            threshold: report.threshold,
            breach: report.breach,
        }
    }

    /// Drop all recorded samples.
    fn reset(&mut self) {
        self.inner.reset();
    }
}
