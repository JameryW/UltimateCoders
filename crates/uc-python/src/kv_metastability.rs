//! Python binding for the prefix-cache metastability budgeter (V28 #128).
//!
//! Exposes deterministic admission/suspension planning over caller-supplied
//! resident KV demand to the Python worker's parallel workflow scheduler.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::scheduler::kv_metastability_budgeter::{
    BudgetPlan, KvBudgetError, KvMetastabilityBudgeter, SessionDemand,
};

fn to_py_err(error: KvBudgetError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// One planned admission decision for an active KV session.
#[pyclass(name = "PyKvBudgetPlan")]
#[derive(Clone)]
pub struct PyKvBudgetPlan {
    #[pyo3(get)]
    pub admitted: Vec<String>,
    #[pyo3(get)]
    pub suspended: Vec<String>,
    #[pyo3(get)]
    pub rejected: Option<String>,
    #[pyo3(get)]
    pub resident_mb: f64,
    #[pyo3(get)]
    pub capacity_mb: f64,
    #[pyo3(get)]
    pub limit_mb: f64,
    #[pyo3(get)]
    pub saturated: bool,
}

#[pymethods]
impl PyKvBudgetPlan {
    fn clean(&self) -> bool {
        self.suspended.is_empty() && self.rejected.is_none()
    }
}

fn build_demand(
    session_id: String,
    resident_kv_mb: f64,
    shared_prefix_tokens: u64,
    priority: u8,
) -> PyResult<SessionDemand> {
    SessionDemand::new(session_id, resident_kv_mb, shared_prefix_tokens, priority)
        .map_err(to_py_err)
}

fn plan_to_py(plan: BudgetPlan) -> PyKvBudgetPlan {
    PyKvBudgetPlan {
        admitted: plan.admitted,
        suspended: plan.suspended,
        rejected: plan.rejected,
        resident_mb: plan.resident_mb,
        capacity_mb: plan.capacity_mb,
        limit_mb: plan.limit_mb,
        saturated: plan.saturated,
    }
}

/// Prefix-cache admission budgeter exposed to Python.
#[pyclass(name = "PyKvMetastabilityBudgeter")]
pub struct PyKvMetastabilityBudgeter {
    inner: KvMetastabilityBudgeter,
}

#[pymethods]
impl PyKvMetastabilityBudgeter {
    #[new]
    fn new(capacity_mb: f64, safety_ratio: f64) -> PyResult<Self> {
        let inner = KvMetastabilityBudgeter::new(capacity_mb, safety_ratio).map_err(to_py_err)?;
        Ok(Self { inner })
    }

    fn capacity_mb(&self) -> f64 {
        self.inner.capacity_mb()
    }

    fn safety_ratio(&self) -> f64 {
        self.inner.safety_ratio()
    }

    fn limit_mb(&self) -> f64 {
        self.inner.limit_mb()
    }

    /// Plan existing sessions plus an optional incoming session.
    /// Each tuple is (session_id, resident_kv_mb, shared_prefix_tokens, priority).
    #[allow(clippy::type_complexity)]
    fn plan(
        &self,
        sessions: Vec<(String, f64, u64, u8)>,
        incoming: Option<(String, f64, u64, u8)>,
    ) -> PyResult<PyKvBudgetPlan> {
        let existing = sessions
            .into_iter()
            .map(|(id, mb, tokens, priority)| build_demand(id, mb, tokens, priority))
            .collect::<PyResult<Vec<_>>>()?;
        let incoming = incoming
            .map(|(id, mb, tokens, priority)| build_demand(id, mb, tokens, priority))
            .transpose()?;
        let plan = self
            .inner
            .plan(&existing, incoming.as_ref())
            .map_err(to_py_err)?;
        Ok(plan_to_py(plan))
    }
}
