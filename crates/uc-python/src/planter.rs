//! Python binding for the PlanTERS relative-safety fence.
//!
//! The policy itself lives in `uc_engine::planters_fence`; this wrapper only
//! translates the tool-class vocabulary and the result tuples. Keeping the
//! policy in Rust means the MCP tool gate and any future Rust tool dispatcher
//! share one implementation.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{PlanterError, PlanterFence, ToolClass, DEFAULT_APPROVAL_BUDGET};

/// A session-scoped PlanTERS fence exposed to the Python MCP server.
#[pyclass(name = "PyPlanterFence")]
pub struct PyPlanterFence {
    inner: PlanterFence,
}

fn to_py_err(error: PlanterError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_tool_class(value: &str) -> PyResult<ToolClass> {
    match value.trim().to_ascii_lowercase().as_str() {
        "read_only" | "read-only" | "readonly" => Ok(ToolClass::ReadOnly),
        "injectable" => Ok(ToolClass::Injectable),
        "side_effect" | "side-effect" | "sideeffect" => Ok(ToolClass::SideEffect),
        other => Err(PyValueError::new_err(format!(
            "unknown tool class: {other}"
        ))),
    }
}

#[pymethods]
impl PyPlanterFence {
    #[new]
    #[pyo3(signature = (approval_budget = None))]
    fn new(approval_budget: Option<u32>) -> Self {
        Self {
            inner: PlanterFence::new(approval_budget.unwrap_or(DEFAULT_APPROVAL_BUDGET)),
        }
    }

    /// Mark the session tainted after an untrusted read.
    fn read_untrusted(&mut self) -> bool {
        self.inner.read_untrusted()
    }

    fn is_tainted(&self) -> bool {
        self.inner.is_tainted()
    }

    /// Return `(allowed, requires_review, reason)` for one tool call.
    fn authorize(&self, tool: &str, class: &str) -> PyResult<(bool, bool, String)> {
        let class = parse_tool_class(class)?;
        match self.inner.authorize(tool, class) {
            Ok(decision) => Ok((decision.allowed, decision.requires_review, decision.reason)),
            Err(error) => Err(to_py_err(error)),
        }
    }

    /// Return `(review_id, tool, reason)` for the single pending review.
    fn request_human_review(
        &mut self,
        tool: &str,
        reason: &str,
    ) -> PyResult<(String, String, String)> {
        match self.inner.request_human_review(tool, reason) {
            Ok(review) => Ok((review.review_id, review.tool, review.reason)),
            Err(error) => Err(to_py_err(error)),
        }
    }

    fn approve_review(&mut self, review_id: &str) -> PyResult<()> {
        self.inner.approve_review(review_id).map_err(to_py_err)
    }

    fn deny_review(&mut self, review_id: &str) -> PyResult<()> {
        self.inner.deny_review(review_id).map_err(to_py_err)
    }

    /// Return `(tainted, reviews_used, reviews_remaining, approved, pending)`.
    fn snapshot(&self) -> (bool, u32, u32, Option<String>, Option<String>) {
        let snapshot = self.inner.snapshot();
        (
            snapshot.tainted,
            snapshot.reviews_used,
            snapshot.reviews_remaining,
            snapshot.approved_tool,
            snapshot.pending_review,
        )
    }
}
