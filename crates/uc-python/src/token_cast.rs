//! Python binding for the TokenCast execution-segment budgeter (V16 #57).
//!
//! Exposes the composable segment accounting and deterministic budget action
//! to the Python local harness, which supplies real provider token usage.

use pyo3::prelude::*;

use uc_engine::{BudgetAction, ExecutionSegment, TokenCastBudgeter};

fn parse_segment(segment: (usize, usize, f32)) -> ExecutionSegment {
    ExecutionSegment::new(segment.0, segment.1, segment.2)
}

fn action_label(action: BudgetAction) -> &'static str {
    match action {
        BudgetAction::WithinBudget => "within_budget",
        BudgetAction::Relax => "relax",
        BudgetAction::Compact => "compact",
        BudgetAction::Prune => "prune",
    }
}

/// Forecast over observed usage and a caller-supplied remaining segment list.
#[pyclass(name = "PyTokenForecast")]
#[derive(Clone)]
pub struct PyTokenForecast {
    #[pyo3(get)]
    pub observed_segments: usize,
    #[pyo3(get)]
    pub observed_tokens: f64,
    #[pyo3(get)]
    pub remaining_segments: usize,
    #[pyo3(get)]
    pub remaining_tokens: f64,
    #[pyo3(get)]
    pub predicted_total: f64,
}

impl PyTokenForecast {
    fn from_forecast(forecast: uc_engine::TokenForecast) -> Self {
        Self {
            observed_segments: forecast.observed_segments,
            observed_tokens: forecast.observed_tokens,
            remaining_segments: forecast.remaining_segments,
            remaining_tokens: forecast.remaining_tokens,
            predicted_total: forecast.predicted_total,
        }
    }
}

/// Forecast plus the deterministic budget recommendation.
#[pyclass(name = "PyBudgetDecision")]
#[derive(Clone)]
pub struct PyBudgetDecision {
    #[pyo3(get)]
    pub forecast: PyTokenForecast,
    #[pyo3(get)]
    pub action: String,
    #[pyo3(get)]
    pub headroom: f64,
}

/// Stateful TokenCast budgeter exposed to Python.
#[pyclass(name = "PyTokenCastBudgeter")]
pub struct PyTokenCastBudgeter {
    inner: TokenCastBudgeter,
}

#[pymethods]
impl PyTokenCastBudgeter {
    #[new]
    #[pyo3(signature = (max_segments = None))]
    fn new(max_segments: Option<usize>) -> Self {
        let inner = match max_segments {
            Some(capacity) => TokenCastBudgeter::with_capacity(capacity),
            None => TokenCastBudgeter::new(),
        };
        Self { inner }
    }

    /// Observe one segment `(direct_tokens, context_growth, future_reread_multiplier)`.
    fn observe(
        &mut self,
        direct_tokens: usize,
        context_growth: usize,
        future_reread_multiplier: f32,
    ) -> bool {
        self.inner.observe(parse_segment((
            direct_tokens,
            context_growth,
            future_reread_multiplier,
        )))
    }

    /// Number of accepted observed segments.
    fn observed_segments(&self) -> usize {
        self.inner.observed().len()
    }

    /// Sum of observed segment contributions.
    fn observed_tokens(&self) -> f64 {
        self.inner.observed_tokens()
    }

    /// Forecast the observed prefix plus caller-supplied remaining segments.
    fn forecast(&self, remaining: Vec<(usize, usize, f32)>) -> PyTokenForecast {
        let segments: Vec<ExecutionSegment> = remaining.into_iter().map(parse_segment).collect();
        PyTokenForecast::from_forecast(self.inner.forecast(&segments))
    }

    /// Decide an action from the forecast, budget, and progress in `[0, 1]`.
    fn decide(
        &self,
        remaining: Vec<(usize, usize, f32)>,
        budget: usize,
        progress: f32,
    ) -> PyBudgetDecision {
        let segments: Vec<ExecutionSegment> = remaining.into_iter().map(parse_segment).collect();
        let decision = self.inner.decide(&segments, budget, progress);
        PyBudgetDecision {
            forecast: PyTokenForecast::from_forecast(decision.forecast),
            action: action_label(decision.action).to_string(),
            headroom: decision.headroom,
        }
    }

    fn clear(&mut self) {
        self.inner.clear();
    }
}
