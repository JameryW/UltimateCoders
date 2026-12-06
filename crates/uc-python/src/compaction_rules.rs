//! Python binding for compaction-immune mandate rules.
//!
//! The guard keeps hard governance rules outside the compacted summary.  The
//! harness re-anchors them after AutoCompact and checks each write/command
//! against the same registry; no rule is ever executed or rewritten.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::governance::{
    CompactionAnchor, CompactionRuleError, CompactionRuleGuard, MandateRule, RuleViolation,
    RuleViolationKind, DEFAULT_MAX_RULES,
};

fn to_py_err(error: CompactionRuleError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// One boundary rejection returned to Python.
#[pyclass(name = "PyRuleViolation")]
#[derive(Clone)]
pub struct PyRuleViolation {
    #[pyo3(get)]
    pub rule_id: String,
    #[pyo3(get)]
    pub kind: String,
    #[pyo3(get)]
    pub target: String,
    #[pyo3(get)]
    pub statement: String,
}

impl From<RuleViolation> for PyRuleViolation {
    fn from(violation: RuleViolation) -> Self {
        let (kind, target) = match &violation.kind {
            RuleViolationKind::ForbiddenAction { action } => ("forbidden_action", action.clone()),
            RuleViolationKind::ProtectedPath { path } => ("protected_path", path.clone()),
        };
        Self {
            rule_id: violation.rule_id,
            kind: kind.to_string(),
            target,
            statement: violation.statement,
        }
    }
}

/// Result of re-anchoring after one compaction.
#[pyclass(name = "PyCompactionAnchor")]
#[derive(Clone)]
pub struct PyCompactionAnchor {
    #[pyo3(get)]
    pub rules: usize,
    #[pyo3(get)]
    pub missing: Vec<String>,
    #[pyo3(get)]
    pub anchored: bool,
    #[pyo3(get)]
    pub rendered: String,
}

impl From<CompactionAnchor> for PyCompactionAnchor {
    fn from(anchor: CompactionAnchor) -> Self {
        Self {
            rules: anchor.rules,
            missing: anchor.missing,
            anchored: anchor.anchored,
            rendered: anchor.rendered,
        }
    }
}

/// Registry of non-negotiable rules.
#[pyclass(name = "PyCompactionRuleGuard")]
pub struct PyCompactionRuleGuard {
    inner: CompactionRuleGuard,
}

#[pymethods]
impl PyCompactionRuleGuard {
    #[new]
    #[pyo3(signature = (max_rules=None))]
    fn new(max_rules: Option<usize>) -> Self {
        Self {
            inner: CompactionRuleGuard::new(max_rules.unwrap_or(DEFAULT_MAX_RULES)),
        }
    }

    #[pyo3(signature = (rule_id, statement, forbidden_actions=None, protected_paths=None))]
    fn add_rule(
        &mut self,
        rule_id: &str,
        statement: &str,
        forbidden_actions: Option<Vec<String>>,
        protected_paths: Option<Vec<String>>,
    ) -> PyResult<()> {
        let mut rule = MandateRule::new(rule_id, statement);
        rule.forbidden_actions = forbidden_actions.unwrap_or_default();
        rule.protected_paths = protected_paths.unwrap_or_default();
        self.inner.register(rule).map_err(to_py_err)
    }

    fn anchor_after_compaction(&self, summary: &str) -> PyCompactionAnchor {
        self.inner.anchor_after_compaction(summary).into()
    }

    fn violations(&self, action: &str, target: &str) -> Vec<PyRuleViolation> {
        self.inner
            .violations(action, target)
            .into_iter()
            .map(PyRuleViolation::from)
            .collect()
    }

    fn rule_count(&self) -> usize {
        self.inner.rules().len()
    }
}
