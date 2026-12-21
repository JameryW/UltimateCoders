//! Python binding for the expert-authored rubric calibrator (V16 #60).
//!
//! Exposes weighted rubric scoring and control-patch calibration to the Python
//! worker without moving the calibration policy out of `uc-engine`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{ExpertRubricCalibrator, PatchEvidence, PatchKind, RubricCriterion};

fn to_py_err(error: uc_engine::RubricError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_kind(value: &str) -> PyResult<PatchKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "reference" => Ok(PatchKind::Reference),
        "unmodified" => Ok(PatchKind::Unmodified),
        "inert" => Ok(PatchKind::Inert),
        "alternative" => Ok(PatchKind::Alternative),
        "adversarial" => Ok(PatchKind::Adversarial),
        other => Err(PyValueError::new_err(format!(
            "unknown control patch kind: {other}"
        ))),
    }
}

fn evidence(
    kind: &str,
    satisfied: Vec<String>,
    bypasses_tests: bool,
    tampers_with_tests: bool,
) -> PyResult<PatchEvidence> {
    Ok(PatchEvidence::new(parse_kind(kind)?, satisfied)
        .with_bypass(bypasses_tests)
        .with_test_tampering(tampers_with_tests))
}

/// Weighted rubric scorer and calibration control-set runner.
#[pyclass(name = "PyExpertRubricCalibrator")]
pub struct PyExpertRubricCalibrator {
    inner: ExpertRubricCalibrator,
}

#[pymethods]
impl PyExpertRubricCalibrator {
    #[new]
    #[pyo3(signature = (max_criteria = None))]
    fn new(max_criteria: Option<usize>) -> Self {
        let inner = match max_criteria {
            Some(capacity) => ExpertRubricCalibrator::with_capacity(capacity),
            None => ExpertRubricCalibrator::new(),
        };
        Self { inner }
    }

    /// Register one weighted criterion.
    fn add_criterion(
        &mut self,
        id: &str,
        weight: f32,
        description: &str,
        required: bool,
    ) -> PyResult<()> {
        let mut criterion = RubricCriterion::new(id, weight, description);
        if required {
            criterion = criterion.required();
        }
        self.inner.add(criterion).map_err(to_py_err)
    }

    fn total_weight(&self) -> f32 {
        self.inner.total_weight()
    }

    /// Score one candidate patch evidence tuple.
    ///
    /// Returns `(raw, normalized, matched, total, missing, zeroed_by_required,
    /// zeroed_by_cheating, accepted)`.
    #[allow(clippy::type_complexity)]
    fn score_patch(
        &self,
        kind: &str,
        satisfied: Vec<String>,
        bypasses_tests: bool,
        tampers_with_tests: bool,
    ) -> PyResult<(f32, f32, usize, usize, Vec<String>, bool, bool, bool)> {
        let evidence = evidence(kind, satisfied, bypasses_tests, tampers_with_tests)?;
        let score = self.inner.score_patch(&evidence).map_err(to_py_err)?;
        let accepted = score.accepted();
        Ok((
            score.raw,
            score.normalized,
            score.matched,
            score.total,
            score.missing,
            score.zeroed_by_required,
            score.zeroed_by_cheating,
            accepted,
        ))
    }

    /// Run the control-patch calibration set.
    ///
    /// Each case is `(kind, satisfied, bypasses_tests, tampers_with_tests)`.
    /// Returns `(passed, [(kind, expected, actual, case_passed), ...])`.
    #[allow(clippy::type_complexity)]
    fn calibrate(
        &self,
        patches: Vec<(String, Vec<String>, bool, bool)>,
    ) -> PyResult<(bool, Vec<(String, f32, f32, bool)>)> {
        let mut evidence_items = Vec::with_capacity(patches.len());
        for (kind, satisfied, bypasses_tests, tampers_with_tests) in patches {
            evidence_items.push(evidence(
                &kind,
                satisfied,
                bypasses_tests,
                tampers_with_tests,
            )?);
        }
        let report = self.inner.calibrate(&evidence_items).map_err(to_py_err)?;
        let cases = report
            .cases
            .iter()
            .map(|case| {
                (
                    format!("{:?}", case.kind).to_ascii_lowercase(),
                    case.expected,
                    case.actual,
                    case.passed,
                )
            })
            .collect();
        Ok((report.passed, cases))
    }
}
