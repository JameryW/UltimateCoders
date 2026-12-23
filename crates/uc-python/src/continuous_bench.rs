//! Python binding for continuous benchmark calibration (V21 #90).
//!
//! Exposes budget fingerprinting, result recording, and calibration reports to
//! the Python inference benchmark harness.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    BenchmarkBudget, BenchmarkResult, BenchmarkSpec, ContinuousBench, ContinuousBenchError,
};

fn to_py_err(error: ContinuousBenchError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Calibration summary for one registered benchmark spec.
#[pyclass(name = "PyBenchCalibrationReport")]
#[derive(Clone)]
pub struct PyBenchCalibrationReport {
    #[pyo3(get)]
    pub spec_name: String,
    #[pyo3(get)]
    pub spec_version: String,
    #[pyo3(get)]
    pub budget_fingerprint: String,
    #[pyo3(get)]
    pub result_count: usize,
    #[pyo3(get)]
    pub mismatched_results: usize,
    #[pyo3(get)]
    pub mean_score: f64,
}

/// Continuous benchmark budget and result ledger exposed to Python.
#[pyclass(name = "PyContinuousBench")]
pub struct PyContinuousBench {
    inner: ContinuousBench,
}

#[pymethods]
impl PyContinuousBench {
    #[new]
    #[pyo3(signature = (max_specs = None, max_results = None))]
    fn new(max_specs: Option<usize>, max_results: Option<usize>) -> Self {
        let inner = match (max_specs, max_results) {
            (Some(specs), Some(results)) => ContinuousBench::with_capacity(specs, results),
            _ => ContinuousBench::new(),
        };
        Self { inner }
    }

    /// Register a versioned budget spec and its assumptions.
    #[allow(clippy::too_many_arguments)]
    fn register_spec(
        &mut self,
        name: &str,
        version: &str,
        wall_clock_ms: u64,
        cpu_cores: f64,
        memory_mb: u64,
        gpu_count: u32,
        assumptions: Vec<String>,
    ) -> PyResult<()> {
        let budget = BenchmarkBudget::new(wall_clock_ms, cpu_cores, memory_mb, gpu_count)
            .map_err(to_py_err)?;
        let spec = BenchmarkSpec::new(name, version, budget, assumptions).map_err(to_py_err)?;
        self.inner.register_spec(spec).map_err(to_py_err)
    }

    /// Stable BLAKE3 fingerprint for a registered spec's budget.
    fn budget_fingerprint(&self, name: &str) -> PyResult<String> {
        self.inner.budget_fingerprint(name).map_err(to_py_err)
    }

    /// Record one measured result against a registered budget fingerprint.
    #[allow(clippy::too_many_arguments)]
    fn record(
        &mut self,
        spec_name: &str,
        model: &str,
        harness: &str,
        passed: u32,
        total: u32,
        wall_clock_ms: u64,
        budget_fingerprint: &str,
    ) -> PyResult<()> {
        let result = BenchmarkResult::new(
            model,
            harness,
            passed,
            total,
            wall_clock_ms,
            budget_fingerprint,
        )
        .map_err(to_py_err)?;
        self.inner.record(spec_name, result).map_err(to_py_err)
    }

    /// Aggregate mean score and budget mismatches for a spec.
    fn calibrate(&self, name: &str) -> PyResult<PyBenchCalibrationReport> {
        let report = self.inner.calibrate(name).map_err(to_py_err)?;
        Ok(PyBenchCalibrationReport {
            spec_name: report.spec_name,
            spec_version: report.spec_version,
            budget_fingerprint: report.budget_fingerprint,
            result_count: report.result_count,
            mismatched_results: report.mismatched_results,
            mean_score: report.mean_score,
        })
    }

    fn result_count(&self) -> usize {
        self.inner.results().len()
    }
}
