//! PyO3 Python binding for UltimateAgents engine.
//!
//! Exposes a single `Engine` class that switches between
//! LocalEngine (PyO3 FFI) and GrpcEngineClient (tonic) at construction time.

mod argus_pmg;
mod async_support;
mod compaction_rules;
mod continuous_bench;
mod dual_rule;
mod engine;
mod expert_rubric;
mod germline_mcp;
mod harness_awareness;
mod kv;
mod kv_metastability;
mod mem_sidecar;
mod monitor_firewall;
mod planter;
mod prism_agentcap;
mod scheduler;
mod seam_guard;
mod soei_ledger;
mod subagent_safety_barrier;
mod swe_gate;
mod taint_guard;
mod tenon_residency;
mod token_cast;
mod token_heat;
mod types;
mod vuln_guard;

use pyo3::prelude::*;

/// Python module: `ultimate_coders._uc_core`
#[pymodule]
fn _uc_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<engine::PyEngine>()?;
    // Governance policy wrappers
    m.add_class::<planter::PyPlanterFence>()?;
    // KV residency planning wrappers
    m.add_class::<kv::PyTripleKvManager>()?;
    m.add_class::<kv::PyKvPlan>()?;
    m.add_class::<kv::PyKvStats>()?;
    // Compaction-immune mandate wrappers
    m.add_class::<compaction_rules::PyCompactionRuleGuard>()?;
    m.add_class::<compaction_rules::PyCompactionAnchor>()?;
    m.add_class::<compaction_rules::PyRuleViolation>()?;
    // Health types
    m.add_class::<types::PyHealthStatus>()?;
    m.add_class::<types::PyComponentHealth>()?;
    // Search types
    m.add_class::<types::PySearchQuery>()?;
    m.add_class::<types::PySearchResult>()?;
    m.add_class::<types::PySearchResultItem>()?;
    m.add_class::<types::PyAstQuery>()?;
    // Memory types
    m.add_class::<types::PyMemoryEntry>()?;
    m.add_class::<types::PyMemorySearchResult>()?;
    m.add_class::<types::PyMemoryReplayResult>()?;
    // Index types
    m.add_class::<types::PyIndexResponse>()?;
    m.add_class::<types::PyRepoIndexState>()?;
    m.add_class::<types::PyIndexState>()?;
    // Task types
    m.add_class::<types::PyTask>()?;
    m.add_class::<types::PyAgentEvent>()?;
    // Scheduler types
    m.add_class::<scheduler::PySchedulerService>()?;
    m.add_class::<scheduler::PyScheduledTask>()?;
    m.add_class::<scheduler::PyExecutionHistory>()?;
    // A.I.G taint guard wrappers
    m.add_class::<taint_guard::PyAigTaintGuard>()?;
    m.add_class::<taint_guard::PyTaintReport>()?;
    // Vulnerability propagation guard wrappers
    m.add_class::<vuln_guard::PyVulnGuard>()?;
    m.add_class::<vuln_guard::PyMemoryAuditReport>()?;
    m.add_class::<vuln_guard::PyPatchReview>()?;
    // Dual hard/soft rule auditor
    m.add_class::<dual_rule::PyDualRuleAuditor>()?;
    // SWE-Gate verifier wrappers
    m.add_class::<swe_gate::PySweGateVerifier>()?;
    m.add_class::<swe_gate::PySweGateReport>()?;
    // Monitor firewall wrappers
    m.add_class::<monitor_firewall::PyMonitorFirewall>()?;
    m.add_class::<monitor_firewall::PyMonitorVerdict>()?;
    // TokenCast budgeter wrappers
    m.add_class::<token_cast::PyTokenCastBudgeter>()?;
    m.add_class::<token_cast::PyTokenForecast>()?;
    m.add_class::<token_cast::PyBudgetDecision>()?;
    // Expert rubric calibrator wrapper
    m.add_class::<expert_rubric::PyExpertRubricCalibrator>()?;
    // Token heat telemetry wrappers
    m.add_class::<token_heat::PyTokenHeatTelemetry>()?;
    m.add_class::<token_heat::PyTokenHeatReport>()?;
    // SEAM compositional-harm guard wrappers
    m.add_class::<seam_guard::PySeamGuard>()?;
    m.add_class::<seam_guard::PySeamMatch>()?;
    m.add_class::<seam_guard::PySeamReport>()?;
    // MCP germline isolation wrappers
    m.add_class::<germline_mcp::PyGermlinePool>()?;
    m.add_class::<germline_mcp::PyGermlineExecution>()?;
    // Continuous benchmark calibration wrappers
    m.add_class::<continuous_bench::PyContinuousBench>()?;
    m.add_class::<continuous_bench::PyBenchCalibrationReport>()?;
    // Argus runtime and PMG guard wrappers
    m.add_class::<argus_pmg::PyArgusRuntime>()?;
    m.add_class::<argus_pmg::PyArgusReport>()?;
    m.add_class::<argus_pmg::PyPmgGuard>()?;
    // Harness-awareness routing wrappers
    m.add_class::<harness_awareness::PyHarnessAwarenessRouter>()?;
    m.add_class::<harness_awareness::PyToolHealthSnapshot>()?;
    m.add_class::<harness_awareness::PyAwarenessDecision>()?;
    m.add_class::<harness_awareness::PyAwarenessScore>()?;
    // Weakest-subagent safety barrier wrappers
    m.add_class::<subagent_safety_barrier::PySubagentSafetyBarrier>()?;
    m.add_class::<subagent_safety_barrier::PyDelegationDecision>()?;
    // MemSidecar wrappers
    m.add_class::<mem_sidecar::PyMemSidecar>()?;
    m.add_class::<mem_sidecar::PyMemRouteReport>()?;
    // Tenon residency wrappers
    m.add_class::<tenon_residency::PyTenonResidency>()?;
    m.add_class::<tenon_residency::PyTenonPlan>()?;
    // Soei evidence ledger wrappers
    m.add_class::<soei_ledger::PySoeiLedger>()?;
    m.add_class::<soei_ledger::PySoeiEntry>()?;
    // Prefix-cache metastability budgeter wrappers
    m.add_class::<kv_metastability::PyKvMetastabilityBudgeter>()?;
    m.add_class::<kv_metastability::PyKvBudgetPlan>()?;
    // PRISM privilege minimisation wrappers
    m.add_class::<prism_agentcap::PyPrismMinimizer>()?;
    m.add_class::<prism_agentcap::PyMinimizedRole>()?;
    m.add_class::<prism_agentcap::PyCapabilityToken>()?;
    m.add_class::<prism_agentcap::PyCapabilityIssuer>()?;
    m.add_class::<prism_agentcap::PyAgentCapVerifier>()?;
    Ok(())
}
