//! Python binding for Argus runtime and the PMG verifier guard (V19 #77).
//!
//! Exposes persistent fixed-weight strategy wave bookkeeping and deterministic
//! external-verifier / physical-constraint authorization to the worker.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    ArgusError, ArgusRuntime, ArgusStrategy, PhysicalConstraint, PmgDecision, PmgError, PmgGuard,
    S2PMapping,
};

fn argus_err(error: ArgusError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn pmg_err(error: PmgError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn phase_label(phase: uc_engine::ArgusPhase) -> &'static str {
    match phase {
        uc_engine::ArgusPhase::Cold => "cold",
        uc_engine::ArgusPhase::Warm => "warm",
        uc_engine::ArgusPhase::Mature => "mature",
    }
}

fn decision_label(decision: PmgDecision) -> &'static str {
    match decision {
        PmgDecision::Allowed => "allowed",
        PmgDecision::SelfVerificationDenied => "self_verification_denied",
        PmgDecision::UntrustedVerifier => "untrusted_verifier",
        PmgDecision::PhysicalConstraintMissing => "physical_constraint_missing",
    }
}

/// Aggregate wave report from an Argus runtime.
#[pyclass(name = "PyArgusReport")]
#[derive(Clone)]
pub struct PyArgusReport {
    #[pyo3(get)]
    pub waves: u32,
    #[pyo3(get)]
    pub successes: u32,
    #[pyo3(get)]
    pub failures: u32,
    #[pyo3(get)]
    pub phase: String,
    #[pyo3(get)]
    pub token_savings_ratio: f64,
    #[pyo3(get)]
    pub latency_savings_ratio: f64,
}

/// Persistent Argus strategy runtime exposed to Python.
#[pyclass(name = "PyArgusRuntime")]
pub struct PyArgusRuntime {
    inner: ArgusRuntime,
}

#[pymethods]
impl PyArgusRuntime {
    #[new]
    #[pyo3(signature = (max_strategies = None))]
    fn new(max_strategies: Option<usize>) -> Self {
        let inner = match max_strategies {
            Some(capacity) => ArgusRuntime::with_capacity(capacity),
            None => ArgusRuntime::new(),
        };
        Self { inner }
    }

    fn register(&mut self, strategy_id: &str, description: &str) -> PyResult<()> {
        self.inner
            .register(ArgusStrategy::new(strategy_id, description))
            .map_err(argus_err)
    }

    /// Record one observed wave and return its 1-based wave number.
    fn record(
        &mut self,
        strategy_id: &str,
        verified: bool,
        physical_ok: bool,
        token_cost: u64,
        latency_ms: u64,
    ) -> PyResult<u32> {
        self.inner
            .record(strategy_id, verified, physical_ok, token_cost, latency_ms)
            .map(|outcome| outcome.wave)
            .map_err(argus_err)
    }

    fn strategy_count(&self) -> usize {
        self.inner.strategy_count()
    }

    fn wave_count(&self) -> usize {
        self.inner.outcomes().len()
    }

    fn phase(&self) -> String {
        phase_label(self.inner.phase()).to_string()
    }

    fn report(&self) -> PyArgusReport {
        let report = self.inner.report();
        PyArgusReport {
            waves: report.waves,
            successes: report.successes,
            failures: report.failures,
            phase: phase_label(report.phase).to_string(),
            token_savings_ratio: report.token_savings_ratio,
            latency_savings_ratio: report.latency_savings_ratio,
        }
    }
}

/// Physical Mapping Guard exposed to Python.
#[pyclass(name = "PyPmgGuard")]
pub struct PyPmgGuard {
    inner: PmgGuard,
}

#[pymethods]
impl PyPmgGuard {
    #[new]
    fn new(allowed_verifiers: Vec<String>) -> PyResult<Self> {
        let inner = PmgGuard::new(allowed_verifiers).map_err(pmg_err)?;
        Ok(Self { inner })
    }

    /// Authorize an external verifier against declared and observed constraints.
    fn authorize(
        &self,
        agent_id: &str,
        verifier_id: &str,
        constraints: Vec<(String, String)>,
        observed_constraints: Vec<String>,
    ) -> String {
        let mapping = S2PMapping::new(
            constraints
                .into_iter()
                .map(|(id, description)| PhysicalConstraint::new(id, description))
                .collect(),
        );
        let decision = self
            .inner
            .authorize(agent_id, verifier_id, &mapping, &observed_constraints);
        decision_label(decision).to_string()
    }
}
