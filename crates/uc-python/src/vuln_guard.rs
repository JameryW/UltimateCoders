//! Python binding for the deterministic vulnerability propagation guard (V21 #85).
//!
//! The policy lives in `uc_engine::vuln_guard`; this wrapper exposes memory-file
//! auditing and added-line patch review to the Python worker without changing
//! the guard's pure state machine.

use pyo3::prelude::*;

use uc_engine::{MemoryFile, PatchHunk, VulnGuard};

/// Result of auditing caller-supplied source/memory files.
#[pyclass(name = "PyMemoryAuditReport")]
#[derive(Clone)]
pub struct PyMemoryAuditReport {
    #[pyo3(get)]
    pub files_scanned: usize,
    #[pyo3(get)]
    pub findings: Vec<String>,
    #[pyo3(get)]
    pub clean: bool,
}

/// Result of reviewing added patch lines.
#[pyclass(name = "PyPatchReview")]
#[derive(Clone)]
pub struct PyPatchReview {
    #[pyo3(get)]
    pub blocked: bool,
    #[pyo3(get)]
    pub snippets_considered: usize,
    #[pyo3(get)]
    pub findings: Vec<String>,
}

/// Deterministic vulnerability propagation guard exposed to Python.
#[pyclass(name = "PyVulnGuard")]
pub struct PyVulnGuard {
    inner: VulnGuard,
}

#[pymethods]
impl PyVulnGuard {
    #[new]
    fn new() -> Self {
        Self {
            inner: VulnGuard::new(),
        }
    }

    /// Audit `(path, content)` memory/source files against the built-in CWE rules.
    fn audit_memory(&self, files: Vec<(String, String)>) -> PyMemoryAuditReport {
        let memory_files: Vec<MemoryFile> = files
            .into_iter()
            .map(|(path, content)| MemoryFile::new(path, content))
            .collect();
        let report = self.inner.audit_memory(&memory_files);
        PyMemoryAuditReport {
            files_scanned: report.files_scanned,
            clean: report.clean(),
            findings: report
                .findings
                .into_iter()
                .map(|finding| {
                    format!(
                        "{}: {} [{:?}]: {}",
                        finding.path, finding.rule_id, finding.cwe, finding.evidence
                    )
                })
                .collect(),
        }
    }

    /// Review `(path, symbol, added_lines)` hunks for unsafe patch patterns.
    fn review_patch(&self, hunks: Vec<(String, String, Vec<String>)>) -> PyPatchReview {
        let patch_hunks: Vec<PatchHunk> = hunks
            .into_iter()
            .map(|(path, symbol, lines)| PatchHunk::new(path, symbol, lines))
            .collect();
        let review = self.inner.review_patch(&patch_hunks);
        PyPatchReview {
            blocked: review.blocked,
            snippets_considered: review.snippets_considered,
            findings: review
                .findings
                .into_iter()
                .map(|finding| {
                    format!(
                        "{}:{}:{} [{:?}] ref={} {:?}",
                        finding.path,
                        finding.symbol,
                        finding.line,
                        finding.kind,
                        finding.reference,
                        finding.cwe
                    )
                })
                .collect(),
        }
    }
}
