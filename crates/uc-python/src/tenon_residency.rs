//! Python binding for sandbox residency virtualisation (V23 #97).
//!
//! Exposes the deterministic Tenon admission plan to the Python worker's
//! parallel-workflow scheduler. No sandbox is materialized or destroyed here.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{ResidencyAction, SessionDemand, SessionState, TenonError, TenonResidency};

fn to_py_err(error: TenonError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_state(value: &str) -> PyResult<SessionState> {
    match value.trim().to_ascii_lowercase().as_str() {
        "active" => Ok(SessionState::Active),
        "idle" => Ok(SessionState::Idle),
        "tool_call" | "toolcall" => Ok(SessionState::ToolCall),
        other => Err(PyValueError::new_err(format!(
            "unknown session state: {other}"
        ))),
    }
}

fn action_label(action: ResidencyAction) -> &'static str {
    match action {
        ResidencyAction::Keep => "keep",
        ResidencyAction::Materialize => "materialize",
        ResidencyAction::Dematerialize => "dematerialize",
        ResidencyAction::Reject => "reject",
    }
}

/// Admission plan returned by TenonResidency::plan.
#[pyclass(name = "PyTenonPlan")]
#[derive(Clone)]
pub struct PyTenonPlan {
    #[pyo3(get)]
    pub actions: Vec<(String, String)>,
    #[pyo3(get)]
    pub admitted: Vec<String>,
    #[pyo3(get)]
    pub rejected: Vec<String>,
    #[pyo3(get)]
    pub materialized_mb: u64,
    #[pyo3(get)]
    pub oversubscription: f64,
}

#[pymethods]
impl PyTenonPlan {
    fn action_for(&self, session_id: &str) -> Option<String> {
        self.actions
            .iter()
            .find(|(id, _action)| id == session_id)
            .map(|(_id, action)| action.clone())
    }
}

/// Tenon admission policy exposed to Python.
#[pyclass(name = "PyTenonResidency")]
pub struct PyTenonResidency {
    inner: TenonResidency,
}

#[pymethods]
impl PyTenonResidency {
    #[new]
    fn new(budget_mb: u64, max_oversubscription: f64) -> Self {
        Self {
            inner: TenonResidency::new(budget_mb, max_oversubscription),
        }
    }

    fn budget_mb(&self) -> u64 {
        self.inner.budget_mb()
    }

    fn max_oversubscription(&self) -> f64 {
        self.inner.max_oversubscription()
    }

    /// Plan admissions from (session_id, state, memory_mb, last_active_step).
    fn plan(&mut self, demands: Vec<(String, String, u64, u64)>) -> PyResult<PyTenonPlan> {
        let mut parsed = Vec::with_capacity(demands.len());
        for (session_id, state, memory_mb, last_active_step) in demands {
            let demand = SessionDemand::new(
                session_id,
                parse_state(&state)?,
                memory_mb,
                last_active_step,
            )
            .map_err(to_py_err)?;
            parsed.push(demand);
        }
        let plan = self.inner.plan(&parsed).map_err(to_py_err)?;
        Ok(PyTenonPlan {
            actions: plan
                .actions
                .into_iter()
                .map(|(id, action)| (id, action_label(action).to_string()))
                .collect(),
            admitted: plan.admitted,
            rejected: plan.rejected,
            materialized_mb: plan.materialized_mb,
            oversubscription: plan.oversubscription,
        })
    }
}
