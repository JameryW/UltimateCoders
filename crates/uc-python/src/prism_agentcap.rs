//! Python binding for PRISM causal privilege minimisation (V23 #99).
//!
//! Exposes the deterministic minimizer to the local harness so a configured
//! role policy can be projected onto the real tool calls the model emits.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::prism_agentcap::{
    AgentCapVerifier, CapabilityIssuer, CapabilityToken, PrismError, PrismMinimizer, ToolPrivilege,
};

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

/// One session/tool capability token.
#[pyclass(name = "PyCapabilityToken")]
#[derive(Clone)]
pub struct PyCapabilityToken {
    inner: CapabilityToken,
}

#[pymethods]
impl PyCapabilityToken {
    #[new]
    fn new(
        token_id: &str,
        session_id: &str,
        tool: &str,
        budget: u32,
        ttl_seconds: u64,
        now: u64,
    ) -> PyResult<Self> {
        if token_id.trim().is_empty() || session_id.trim().is_empty() || tool.trim().is_empty() {
            return Err(PyValueError::new_err(
                "token id, session id, and tool must not be empty",
            ));
        }
        Ok(Self {
            inner: CapabilityToken {
                token_id: token_id.to_string(),
                session_id: session_id.to_string(),
                tool: tool.to_string(),
                budget,
                ttl_seconds,
                parent_budget: budget,
                issued_at: now,
                expires_at: now.saturating_add(ttl_seconds),
                revoked: false,
            },
        })
    }

    #[getter]
    fn token_id(&self) -> &str {
        &self.inner.token_id
    }

    #[getter]
    fn session_id(&self) -> &str {
        &self.inner.session_id
    }

    #[getter]
    fn tool(&self) -> &str {
        &self.inner.tool
    }

    #[getter]
    fn budget(&self) -> u32 {
        self.inner.budget
    }

    #[getter]
    fn ttl_seconds(&self) -> u64 {
        self.inner.ttl_seconds
    }

    #[getter]
    fn issued_at(&self) -> u64 {
        self.inner.issued_at
    }

    #[getter]
    fn expires_at(&self) -> u64 {
        self.inner.expires_at
    }

    #[getter]
    fn revoked(&self) -> bool {
        self.inner.revoked
    }

    /// Mark this token revoked.
    fn revoke(&mut self) {
        self.inner.revoked = true;
    }
}

/// Issues child tokens whose budget and TTL cannot exceed the parent.
#[pyclass(name = "PyCapabilityIssuer")]
pub struct PyCapabilityIssuer;

#[pymethods]
impl PyCapabilityIssuer {
    #[staticmethod]
    fn issue(
        parent: PyRef<'_, PyCapabilityToken>,
        token_id: &str,
        budget: u32,
        ttl_seconds: u64,
        now: u64,
    ) -> PyResult<PyCapabilityToken> {
        let inner = CapabilityIssuer::issue(&parent.inner, token_id, budget, ttl_seconds, now)
            .map_err(to_py_err)?;
        Ok(PyCapabilityToken { inner })
    }
}

/// Verifies revocation, expiry, session, tool, and requested budget.
#[pyclass(name = "PyAgentCapVerifier")]
pub struct PyAgentCapVerifier;

#[pymethods]
impl PyAgentCapVerifier {
    #[staticmethod]
    fn verify(
        token: PyRef<'_, PyCapabilityToken>,
        session_id: &str,
        tool: &str,
        now: u64,
        requested_budget: u32,
    ) -> PyResult<()> {
        AgentCapVerifier::verify(&token.inner, session_id, tool, now, requested_budget)
            .map_err(to_py_err)
    }
}
