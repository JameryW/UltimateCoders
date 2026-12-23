//! Python binding for MCP germline isolation (V23 #98).
//!
//! Exposes the bounded germline process pool and label-filtering execution
//! plan to the Python MCP server. Each invocation forks a transient token and
//! releases it after dispatch; no OS process is spawned by this binding.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use std::collections::BTreeMap;
use uc_engine::{GermlineError, GermlinePool, SinkKind, ToolInvocation};

fn to_py_err(error: GermlineError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_sink(value: &str) -> PyResult<SinkKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "filesystem" => Ok(SinkKind::Filesystem),
        "network" => Ok(SinkKind::Network),
        "stdout" => Ok(SinkKind::Stdout),
        "database" => Ok(SinkKind::Database),
        other => Err(PyValueError::new_err(format!(
            "unknown germline sink: {other}"
        ))),
    }
}

/// Result of one isolated invocation plan.
#[pyclass(name = "PyGermlineExecution")]
#[derive(Clone)]
pub struct PyGermlineExecution {
    #[pyo3(get)]
    pub fork_id: u64,
    #[pyo3(get)]
    pub tool: String,
    #[pyo3(get)]
    pub sink: String,
    #[pyo3(get)]
    pub delivered_keys: Vec<String>,
    #[pyo3(get)]
    pub denied_keys: Vec<String>,
    #[pyo3(get)]
    pub isolated: bool,
}

/// Bounded germline pool exposed to Python.
#[pyclass(name = "PyGermlinePool")]
pub struct PyGermlinePool {
    inner: GermlinePool,
}

#[pymethods]
impl PyGermlinePool {
    #[new]
    #[pyo3(signature = (capacity = None))]
    fn new(capacity: Option<usize>) -> Self {
        let inner = match capacity {
            Some(capacity) => GermlinePool::new(capacity),
            None => GermlinePool::default(),
        };
        Self { inner }
    }

    fn capacity(&self) -> usize {
        self.inner.capacity()
    }

    fn prewarmed(&self) -> usize {
        self.inner.prewarmed()
    }

    fn active_count(&self) -> usize {
        self.inner.active_count()
    }

    /// Warm idle germline processes and return how many were newly warmed.
    fn prewarm(&mut self, count: usize) -> usize {
        self.inner.prewarm(count)
    }

    /// Filter a payload to the labels allowed for this invocation.
    fn execute(
        &mut self,
        tool: &str,
        sink: &str,
        payload: Vec<(String, String)>,
        allowed_labels: Vec<String>,
    ) -> PyResult<PyGermlineExecution> {
        let payload: BTreeMap<String, String> = payload.into_iter().collect();
        let invocation =
            ToolInvocation::new(tool, parse_sink(sink)?, payload).map_err(to_py_err)?;
        let execution = self
            .inner
            .execute(&invocation, &allowed_labels)
            .map_err(to_py_err)?;
        Ok(PyGermlineExecution {
            fork_id: execution.fork_id,
            tool: execution.tool,
            sink: format!("{:?}", execution.sink).to_ascii_lowercase(),
            delivered_keys: execution.delivered.keys().cloned().collect(),
            denied_keys: execution.denied_keys,
            isolated: execution.isolated,
        })
    }

    /// Release a completed fork.
    fn release(&mut self, fork_id: u64) -> bool {
        self.inner.release(fork_id)
    }
}
