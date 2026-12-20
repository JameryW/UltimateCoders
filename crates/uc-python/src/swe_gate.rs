//! Python binding for the SWE-Gate dual verifier (V15 #52).
//!
//! Exposes the deterministic functional + review-constraint gate to the
//! Python worker. The verifier never executes tests; the worker supplies the
//! observed functional result and sandbox reward-hack signals.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    ConstraintCheck, ConstraintKind, FunctionalResult, ReviewConstraint, RewardHackSignals,
    SweGateError, SweGateVerifier,
};

fn to_py_err(error: SweGateError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_kind(value: &str) -> PyResult<ConstraintKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "architecture_layering" | "architecture" => Ok(ConstraintKind::ArchitectureLayering),
        "api_compatibility" => Ok(ConstraintKind::ApiCompatibility),
        "complexity_bound" => Ok(ConstraintKind::ComplexityBound),
        "forbidden_call" => Ok(ConstraintKind::ForbiddenCall),
        "security_invariant" => Ok(ConstraintKind::SecurityInvariant),
        other => Err(PyValueError::new_err(format!(
            "unknown constraint kind: {other}"
        ))),
    }
}

/// Result of evaluating the dual gate.
#[pyclass(name = "PySweGateReport")]
#[derive(Clone)]
pub struct PySweGateReport {
    #[pyo3(get)]
    pub functional_passed: bool,
    #[pyo3(get)]
    pub constraints_passed: bool,
    #[pyo3(get)]
    pub resolved: bool,
    #[pyo3(get)]
    pub failed_constraints: Vec<String>,
    #[pyo3(get)]
    pub reasons: Vec<String>,
    #[pyo3(get)]
    pub git_logs_exposed: bool,
    #[pyo3(get)]
    pub remote_tags_exposed: bool,
    #[pyo3(get)]
    pub future_commits_exposed: bool,
    #[pyo3(get)]
    pub inline_test_answers: bool,
}

/// Deterministic SWE-Gate verifier exposed to Python.
#[pyclass(name = "PySweGateVerifier")]
pub struct PySweGateVerifier {
    inner: SweGateVerifier,
}

#[pymethods]
impl PySweGateVerifier {
    /// Build a verifier from constraint tuples:
    /// `(id, kind, description, max_complexity?, forbidden_pattern?, required_pattern?)`.
    #[new]
    #[pyo3(signature = (constraints, max_constraints = None))]
    #[allow(clippy::type_complexity)]
    fn new(
        constraints: Vec<(
            String,
            String,
            String,
            Option<u32>,
            Option<String>,
            Option<String>,
        )>,
        max_constraints: Option<usize>,
    ) -> PyResult<Self> {
        let mut built = Vec::with_capacity(constraints.len());
        for (id, kind, description, max_complexity, forbidden, required) in constraints {
            let mut constraint =
                ReviewConstraint::new(id, parse_kind(&kind)?, description).map_err(to_py_err)?;
            if let Some(max_complexity) = max_complexity {
                constraint = constraint.with_max_complexity(max_complexity);
            }
            if let Some(pattern) = forbidden {
                constraint = constraint.forbids(pattern);
            }
            if let Some(pattern) = required {
                constraint = constraint.requires(pattern);
            }
            built.push(constraint);
        }
        let inner = match max_constraints {
            Some(capacity) => SweGateVerifier::with_capacity(built, capacity),
            None => SweGateVerifier::new(built),
        }
        .map_err(to_py_err)?;
        Ok(Self { inner })
    }

    /// Evaluate the automatically checkable text predicates over a patch.
    fn check_patch(&self, patch: &str) -> Vec<(String, bool, String)> {
        self.inner
            .check_patch(patch)
            .into_iter()
            .map(|check| (check.constraint_id, check.passed, check.evidence))
            .collect()
    }

    /// Evaluate one measured complexity observation.
    fn check_complexity(
        &self,
        constraint_id: &str,
        observed: u32,
    ) -> PyResult<(String, bool, String)> {
        let check = self
            .inner
            .check_complexity(constraint_id, observed)
            .map_err(to_py_err)?;
        Ok((check.constraint_id, check.passed, check.evidence))
    }

    /// Combine functional evidence, constraint checks, and reward-hack flags.
    fn evaluate(
        &self,
        passed: u32,
        failed: u32,
        checks: Vec<(String, bool, String)>,
        reward_hack: (bool, bool, bool, bool),
    ) -> PyResult<PySweGateReport> {
        let observations: Vec<ConstraintCheck> = checks
            .into_iter()
            .map(|(constraint_id, passed, evidence)| {
                ConstraintCheck::new(constraint_id, passed, evidence)
            })
            .collect::<Result<Vec<_>, _>>()
            .map_err(to_py_err)?;
        let signals = RewardHackSignals {
            git_logs_exposed: reward_hack.0,
            remote_tags_exposed: reward_hack.1,
            future_commits_exposed: reward_hack.2,
            inline_test_answers: reward_hack.3,
        };
        let report =
            self.inner
                .evaluate(FunctionalResult { passed, failed }, &observations, signals);
        Ok(PySweGateReport {
            functional_passed: report.functional_passed,
            constraints_passed: report.constraints_passed,
            resolved: report.resolved,
            failed_constraints: report.failed_constraints,
            reasons: report.reasons,
            git_logs_exposed: signals.git_logs_exposed,
            remote_tags_exposed: signals.remote_tags_exposed,
            future_commits_exposed: signals.future_commits_exposed,
            inline_test_answers: signals.inline_test_answers,
        })
    }
}
