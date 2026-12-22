//! Python binding for PRISM causal privilege minimisation (V23 #99).
//!
//! Exposes the deterministic minimizer to the local harness so a configured
//! role policy can be projected onto the real tool calls the model emits.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::prism_agentcap::{PrismError, PrismMinimizer, ToolPrivilege};

fn to_py_err(error: PrismError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Result of minimizing one role's tool privileges.
#[pyclass(name = "PyMinimizedRole")]
#[derive(Clone)]
pub struct PyMinimizedRole {
    #[pyo3(get)]
    pub role: String,
    #[pyo3(get)]
    pub kept: Vec<String>,
    #[pyo3(get)]
    pub removed: Vec<String>,
    #[pyo3(get)]
    pub compression_ratio: f64,
    #[pyo3(get)]
    pub blast_radius: f64,
}

/// Deterministic PRISM privilege minimizer exposed to Python.
#[pyclass(name = "PyPrismMinimizer")]
pub struct PyPrismMinimizer {
    inner: PrismMinimizer,
}

#[pymethods]
impl PyPrismMinimizer {
    #[new]
    #[pyo3(signature = (necessity_threshold = None))]
    fn new(necessity_threshold: Option<f64>) -> Self {
        let inner = match necessity_threshold {
            Some(value) => PrismMinimizer::new(value),
            None => PrismMinimizer::default(),
        };
        Self { inner }
    }

    /// Minimize a role from `(tool, required, necessity, blast_radius)` tuples.
    fn minimize(
        &self,
        role: &str,
        privileges: Vec<(String, bool, f64, f64)>,
    ) -> PyResult<PyMinimizedRole> {
        let mut built = Vec::with_capacity(privileges.len());
        for (tool, required, necessity, blast_radius) in privileges {
            built.push(
                ToolPrivilege::new(tool, required, necessity, blast_radius).map_err(to_py_err)?,
            );
        }
        let minimized = self.inner.minimize(role, &built).map_err(to_py_err)?;
        Ok(PyMinimizedRole {
            role: minimized.role,
            kept: minimized.kept,
            removed: minimized.removed,
            compression_ratio: minimized.compression_ratio,
            blast_radius: minimized.blast_radius,
        })
    }
}
