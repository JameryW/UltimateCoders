//! Python binding for the SEAM compositional-harm guard (V26 #119).
//!
//! Exposes bounded multi-channel observations and pattern authorization to the
//! Python worker. The guard never calls a model and never executes tools.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{HarmPattern, Observation, SeamGuard, SourceKind};

fn parse_source(value: &str) -> PyResult<SourceKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "screen" => Ok(SourceKind::Screen),
        "tool_output" | "tooloutput" => Ok(SourceKind::ToolOutput),
        "file_content" | "filecontent" => Ok(SourceKind::FileContent),
        "user_instruction" | "userinstruction" => Ok(SourceKind::UserInstruction),
        other => Err(PyValueError::new_err(format!(
            "unknown observation source: {other}"
        ))),
    }
}

fn source_label(source: SourceKind) -> &'static str {
    match source {
        SourceKind::Screen => "screen",
        SourceKind::ToolOutput => "tool_output",
        SourceKind::FileContent => "file_content",
        SourceKind::UserInstruction => "user_instruction",
    }
}

/// One matched cross-channel composite hazard.
#[pyclass(name = "PySeamMatch")]
#[derive(Clone)]
pub struct PySeamMatch {
    #[pyo3(get)]
    pub pattern_id: String,
    #[pyo3(get)]
    pub entity: String,
    #[pyo3(get)]
    pub channels: Vec<String>,
    #[pyo3(get)]
    pub source_ids: Vec<String>,
}

/// Evaluation result over retained observations and registered patterns.
#[pyclass(name = "PySeamReport")]
#[derive(Clone)]
pub struct PySeamReport {
    #[pyo3(get)]
    pub blocked: bool,
    #[pyo3(get)]
    pub matches: Vec<PySeamMatch>,
    #[pyo3(get)]
    pub escalation_reason: Option<String>,
}

/// Deterministic compositional-harm guard exposed to Python.
#[pyclass(name = "PySeamGuard")]
pub struct PySeamGuard {
    inner: SeamGuard,
}

#[pymethods]
impl PySeamGuard {
    #[new]
    #[pyo3(signature = (max_observations = None, max_patterns = None))]
    fn new(max_observations: Option<usize>, max_patterns: Option<usize>) -> Self {
        let inner = match (max_observations, max_patterns) {
            (Some(observations), Some(patterns)) => {
                SeamGuard::with_capacity(observations, patterns)
            }
            _ => SeamGuard::new(),
        };
        Self { inner }
    }

    /// Register a composite pattern that requires at least two channels.
    #[allow(clippy::type_complexity)]
    fn add_pattern(
        &mut self,
        id: &str,
        entity: &str,
        channels: Vec<String>,
        rationale: &str,
    ) -> PyResult<()> {
        let parsed = channels
            .into_iter()
            .map(|channel| parse_source(&channel))
            .collect::<PyResult<Vec<_>>>()?;
        let pattern = HarmPattern::new(id, entity, parsed, rationale)
            .map_err(|error| PyValueError::new_err(error.to_string()))?;
        self.inner
            .add_pattern(pattern)
            .map_err(|error| PyValueError::new_err(error.to_string()))
    }

    /// Record one observation from a named channel and source instance.
    fn observe(
        &mut self,
        id: &str,
        source: &str,
        source_id: &str,
        entities: Vec<String>,
    ) -> PyResult<()> {
        let observation = Observation::new(id, parse_source(source)?, source_id, entities);
        self.inner
            .observe(observation)
            .map_err(|error| PyValueError::new_err(error.to_string()))
    }

    /// Evaluate every registered pattern against the retained observations.
    fn evaluate(&self) -> PySeamReport {
        let report = self.inner.evaluate();
        PySeamReport {
            blocked: report.blocked,
            matches: report
                .matches
                .into_iter()
                .map(|item| PySeamMatch {
                    pattern_id: item.pattern_id,
                    entity: item.entity,
                    channels: item
                        .matched_channels
                        .into_iter()
                        .map(source_label)
                        .map(str::to_string)
                        .collect(),
                    source_ids: item.source_ids,
                })
                .collect(),
            escalation_reason: report.escalation.map(|item| item.reason),
        }
    }

    /// Refuse authorization when any composite hazard matches.
    fn authorize(&self) -> PyResult<()> {
        self.inner
            .authorize()
            .map_err(|error| PyValueError::new_err(error.to_string()))
    }
}
