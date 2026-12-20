//! Python binding for the structured-evidence monitor firewall (V22 #95).
//!
//! Exposes evidence admission and digest checks to the Python worker so a
//! supervisor can reject free-text influence while consuming deterministic
//! diff/test/SAST evidence.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    admit_message, EvidenceKind, MonitorFirewall, MonitorFirewallError, MonitorRequest,
    StructuredEvidence,
};

fn to_py_err(error: MonitorFirewallError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_kind(value: &str) -> PyResult<EvidenceKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "diff_ast" | "diffast" => Ok(EvidenceKind::DiffAst),
        "test_exit" | "testexit" => Ok(EvidenceKind::TestExit),
        "sast_summary" | "sastsummary" => Ok(EvidenceKind::SastSummary),
        other => Err(PyValueError::new_err(format!(
            "unknown evidence kind: {other}"
        ))),
    }
}

/// Result of admitting a monitor request.
#[pyclass(name = "PyMonitorVerdict")]
#[derive(Clone)]
pub struct PyMonitorVerdict {
    #[pyo3(get)]
    pub approved: bool,
    #[pyo3(get)]
    pub decision: String,
    #[pyo3(get)]
    pub reasons: Vec<String>,
    #[pyo3(get)]
    pub evidence_digest: String,
}

/// Deterministic monitor firewall exposed to Python.
#[pyclass(name = "PyMonitorFirewall")]
pub struct PyMonitorFirewall {
    inner: MonitorFirewall,
}

#[pymethods]
impl PyMonitorFirewall {
    #[new]
    #[pyo3(signature = (required_kinds = None))]
    fn new(required_kinds: Option<Vec<String>>) -> PyResult<Self> {
        let inner = match required_kinds {
            Some(kinds) => {
                let mut parsed = Vec::with_capacity(kinds.len());
                for kind in kinds {
                    parsed.push(parse_kind(&kind)?);
                }
                MonitorFirewall::with_required_kinds(parsed)
            }
            None => MonitorFirewall::new(),
        };
        Ok(Self { inner })
    }

    /// Review `(kind, payload)` tuples with an optional free-text field.
    fn review(
        &self,
        agent_id: &str,
        evidence: Vec<(String, String)>,
        free_text: &str,
    ) -> PyResult<PyMonitorVerdict> {
        let mut items = Vec::with_capacity(evidence.len());
        for (kind, payload) in evidence {
            items.push(StructuredEvidence::new(parse_kind(&kind)?, payload).map_err(to_py_err)?);
        }
        let request = MonitorRequest::new(agent_id, items).with_free_text(free_text);
        let verdict = self.inner.review(&request).map_err(to_py_err)?;
        Ok(PyMonitorVerdict {
            approved: verdict.approved(),
            decision: format!("{:?}", verdict.decision).to_ascii_lowercase(),
            reasons: verdict.reasons,
            evidence_digest: verdict.evidence_digest,
        })
    }

    /// Free-text messages are admissible only when empty.
    #[staticmethod]
    fn admit_message(text: &str) -> bool {
        admit_message(text)
    }
}
