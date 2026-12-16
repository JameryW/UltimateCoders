//! Python binding for the three-channel A.I.G taint guard (V16 #55).
//!
//! The policy lives in `uc_engine::dsh_aig_taint_guard`; this wrapper exposes
//! the deterministic sanitizer to the Python MCP boundary so tool results pass
//! through the same implementation as Rust callers.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{AigTaintGuard, TaintChannel, TaintKind, TaintReport};

fn parse_channel(value: &str) -> PyResult<TaintChannel> {
    match value.trim().to_ascii_lowercase().replace('-', "_").as_str() {
        "tool_result" | "toolresult" => Ok(TaintChannel::ToolResult),
        "additional_context" | "context" => Ok(TaintChannel::AdditionalContext),
        "skill_file" | "skill" => Ok(TaintChannel::SkillFile),
        other => Err(PyValueError::new_err(format!(
            "unknown taint channel: {other}"
        ))),
    }
}

fn kind_label(kind: TaintKind) -> &'static str {
    match kind {
        TaintKind::HiddenUnicode => "hidden_unicode",
        TaintKind::ZeroWidthControl => "zero_width_control",
        TaintKind::FakeCompletion => "fake_completion",
        TaintKind::PrivilegeInstruction => "privilege_instruction",
    }
}

/// Bounded sanitizer result for one Payload.
#[pyclass(name = "PyTaintReport")]
#[derive(Clone)]
pub struct PyTaintReport {
    #[pyo3(get)]
    pub sanitized: String,
    #[pyo3(get)]
    pub blocked: bool,
    #[pyo3(get)]
    pub hidden_chars_removed: usize,
    #[pyo3(get)]
    pub findings: Vec<String>,
}

impl From<TaintReport> for PyTaintReport {
    fn from(report: TaintReport) -> Self {
        Self {
            sanitized: report.sanitized,
            blocked: report.blocked,
            hidden_chars_removed: report.hidden_chars_removed,
            findings: report
                .findings
                .into_iter()
                .map(|finding| format!("{}: {}", kind_label(finding.kind), finding.evidence))
                .collect(),
        }
    }
}

/// Deterministic three-channel taint guard exposed to Python.
#[pyclass(name = "PyAigTaintGuard")]
pub struct PyAigTaintGuard {
    inner: AigTaintGuard,
}

#[pymethods]
impl PyAigTaintGuard {
    #[new]
    #[pyo3(signature = (max_bytes = None))]
    fn new(max_bytes: Option<usize>) -> Self {
        Self {
            inner: match max_bytes {
                Some(limit) => AigTaintGuard::with_max_bytes(limit),
                None => AigTaintGuard::new(),
            },
        }
    }

    /// Sanitize one payload for `channel` and return its report.
    fn sanitize(&self, channel: &str, content: &str) -> PyResult<PyTaintReport> {
        let channel = parse_channel(channel)?;
        Ok(self.inner.sanitize(channel, content).into())
    }
}
