//! Python binding for the dual hard/soft rule auditor (V28 #130).
//!
//! The policy lives in `uc_engine::governance::dual_rule_auditor`; this wrapper
//! exposes rule registration and proposal authorization to the Python MCP
//! dispatch boundary.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::governance::{DualRuleAuditor, DualRuleError, HardRule, Proposal, SoftRule};

fn to_py_err(error: DualRuleError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Deterministic hard/soft policy auditor with a hash-linked audit trail.
#[pyclass(name = "PyDualRuleAuditor")]
pub struct PyDualRuleAuditor {
    inner: DualRuleAuditor,
}

#[pymethods]
impl PyDualRuleAuditor {
    #[new]
    #[pyo3(signature = (soft_threshold = None))]
    fn new(soft_threshold: Option<f64>) -> PyResult<Self> {
        let inner = match soft_threshold {
            Some(threshold) => DualRuleAuditor::new(threshold),
            None => Ok(DualRuleAuditor::default_auditor()),
        }
        .map_err(to_py_err)?;
        Ok(Self { inner })
    }

    /// Add a rule forbidding actions with `prefix`.
    fn add_hard_action_rule(&mut self, id: &str, prefix: &str) -> PyResult<()> {
        self.inner
            .add_hard_rule(HardRule::forbid_action(id, prefix).map_err(to_py_err)?)
            .map_err(to_py_err)
    }

    /// Add a rule protecting targets with `prefix`.
    fn add_hard_target_rule(&mut self, id: &str, prefix: &str) -> PyResult<()> {
        self.inner
            .add_hard_rule(HardRule::protect_target(id, prefix).map_err(to_py_err)?)
            .map_err(to_py_err)
    }

    /// Add a weighted soft rule over suspicious terms.
    fn add_soft_rule(&mut self, id: &str, terms: Vec<String>, weight: f64) -> PyResult<()> {
        self.inner
            .add_soft_rule(SoftRule::new(id, terms, weight).map_err(to_py_err)?)
            .map_err(to_py_err)
    }

    /// Audit one proposal and return `(allowed, reasons, entry_seq)`.
    fn authorize(
        &mut self,
        proposal_id: &str,
        actor: &str,
        action: &str,
        target: &str,
        justification: &str,
    ) -> PyResult<(bool, Vec<String>, u64)> {
        let proposal =
            Proposal::new(proposal_id, actor, action, target, justification).map_err(to_py_err)?;
        let decision = self
            .inner
            .authorize(&proposal, None, None)
            .map_err(to_py_err)?;
        Ok((decision.allowed, decision.reasons, decision.entry_seq))
    }

    /// Verify the hash-linked audit chain.
    fn verify_chain(&self) -> bool {
        self.inner.verify_chain()
    }
}
