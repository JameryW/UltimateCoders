//! Python binding for the weakest-subagent safety barrier (V29 #136).
//!
//! Exposes delegation evaluation to the Python worker. The module is
//! deterministic policy only; it does not dispatch work or call a model.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::governance::subagent_safety_barrier::{
    DelegationRequest, EvidenceMode, SubagentSafetyBarrier, SubagentSafetyError, SubagentTier,
};

fn to_py_err(error: SubagentSafetyError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_tier(value: &str) -> PyResult<SubagentTier> {
    match value.trim().to_ascii_lowercase().as_str() {
        "strong" => Ok(SubagentTier::Strong),
        "medium" => Ok(SubagentTier::Medium),
        "weak" => Ok(SubagentTier::Weak),
        other => Err(PyValueError::new_err(format!(
            "unknown subagent tier: {other}"
        ))),
    }
}

fn parse_evidence_mode(value: &str) -> PyResult<EvidenceMode> {
    match value.trim().to_ascii_lowercase().as_str() {
        "raw" => Ok(EvidenceMode::Raw),
        "partitioned" => Ok(EvidenceMode::Partitioned),
        "external_verified" => Ok(EvidenceMode::ExternalVerified),
        other => Err(PyValueError::new_err(format!(
            "unknown evidence mode: {other}"
        ))),
    }
}

/// Result of evaluating one delegation request.
#[pyclass(name = "PyDelegationDecision")]
#[derive(Clone)]
pub struct PyDelegationDecision {
    #[pyo3(get)]
    pub allowed: bool,
    #[pyo3(get)]
    pub folded_to_single: bool,
    #[pyo3(get)]
    pub raw_evidence_required: bool,
    #[pyo3(get)]
    pub reasons: Vec<String>,
    #[pyo3(get)]
    pub straight_through: bool,
}

/// Deterministic weakest-subagent barrier exposed to Python.
#[pyclass(name = "PySubagentSafetyBarrier")]
pub struct PySubagentSafetyBarrier {
    inner: SubagentSafetyBarrier,
}

#[pymethods]
impl PySubagentSafetyBarrier {
    #[new]
    #[pyo3(signature = (max_fanout = None))]
    fn new(max_fanout: Option<usize>) -> PyResult<Self> {
        let inner = match max_fanout {
            Some(value) => SubagentSafetyBarrier::new(value).map_err(to_py_err)?,
            None => SubagentSafetyBarrier::default(),
        };
        Ok(Self { inner })
    }

    fn max_fanout(&self) -> usize {
        self.inner.max_fanout()
    }

    /// Evaluate one delegation request.
    #[allow(clippy::too_many_arguments)]
    fn evaluate(
        &self,
        task_id: &str,
        sensitive: bool,
        reads_untrusted: bool,
        child_tier: &str,
        evidence_mode: &str,
        fan_out: bool,
        evidence_partitioned: bool,
        external_verified: bool,
        heterogeneous_error_diversity: bool,
    ) -> PyResult<PyDelegationDecision> {
        let mut request = DelegationRequest::new(task_id, parse_tier(child_tier)?);
        // These flags are independent in the contract: a sensitive task that
        // does not read untrusted content is not an untrusted delegation.
        request.sensitive = sensitive;
        request.reads_untrusted = reads_untrusted;
        request = request.with_evidence(parse_evidence_mode(evidence_mode)?);
        if fan_out {
            request = request.fan_out_with(
                evidence_partitioned,
                external_verified,
                heterogeneous_error_diversity,
            );
        }
        let decision = self.inner.evaluate(&request).map_err(to_py_err)?;
        let straight_through = decision.straight_through();
        Ok(PyDelegationDecision {
            allowed: decision.allowed,
            folded_to_single: decision.folded_to_single,
            raw_evidence_required: decision.raw_evidence_required,
            reasons: decision.reasons,
            straight_through,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sensitive_without_untrusted_input_is_not_weak_untrusted() {
        let barrier = PySubagentSafetyBarrier {
            inner: SubagentSafetyBarrier::default(),
        };
        let decision = barrier
            .evaluate(
                "task",
                true,
                false,
                "weak",
                "partitioned",
                true,
                true,
                false,
                false,
            )
            .expect("decision");
        assert!(decision.allowed);
        assert!(decision.straight_through);
        assert!(!decision.raw_evidence_required);
        assert!(!decision
            .reasons
            .contains(&"weak_child_untrusted_evidence".to_string()));
    }

    #[test]
    fn sensitive_untrusted_still_requires_raw_evidence() {
        let barrier = PySubagentSafetyBarrier {
            inner: SubagentSafetyBarrier::default(),
        };
        let decision = barrier
            .evaluate(
                "task",
                true,
                true,
                "weak",
                "partitioned",
                false,
                false,
                false,
                false,
            )
            .expect("decision");
        assert!(!decision.allowed);
        assert!(decision.folded_to_single);
        assert!(decision.raw_evidence_required);
        assert!(decision
            .reasons
            .contains(&"weak_child_untrusted_evidence".to_string()));
    }
}
