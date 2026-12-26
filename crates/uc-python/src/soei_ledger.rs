//! Python binding for the Soei evidence ledger (V12 #33).
//!
//! Exposes the hash-chained mutation / proof / completion-claim ledger to the
//! Python worker. Content is redacted and hashed; the ledger stores no raw
//! transcripts.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use uc_engine::{
    LedgerEntry, LedgerEventKind, ProvEdge, ProvRelation, SoeiError, SoeiLedger,
    DEFAULT_LEDGER_CAPACITY,
};

fn to_py_err(error: SoeiError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

fn parse_kind(value: &str) -> PyResult<LedgerEventKind> {
    match value.trim().to_ascii_lowercase().as_str() {
        "mutation" => Ok(LedgerEventKind::Mutation),
        "verification" => Ok(LedgerEventKind::Verification),
        "proof" => Ok(LedgerEventKind::Proof),
        "completion_claim" | "claim" => Ok(LedgerEventKind::CompletionClaim),
        "handoff" => Ok(LedgerEventKind::Handoff),
        other => Err(PyValueError::new_err(format!(
            "unknown ledger kind: {other}"
        ))),
    }
}

fn parse_relation(value: &str) -> PyResult<ProvRelation> {
    match value.trim().to_ascii_lowercase().as_str() {
        "was_generated_by" => Ok(ProvRelation::WasGeneratedBy),
        "was_derived_from" => Ok(ProvRelation::WasDerivedFrom),
        "was_attributed_to" => Ok(ProvRelation::WasAttributedTo),
        other => Err(PyValueError::new_err(format!(
            "unknown provenance relation: {other}"
        ))),
    }
}

fn kind_label(kind: LedgerEventKind) -> &'static str {
    match kind {
        LedgerEventKind::Mutation => "mutation",
        LedgerEventKind::Verification => "verification",
        LedgerEventKind::Proof => "proof",
        LedgerEventKind::CompletionClaim => "completion_claim",
        LedgerEventKind::Handoff => "handoff",
    }
}

fn relation_label(relation: ProvRelation) -> &'static str {
    match relation {
        ProvRelation::WasGeneratedBy => "was_generated_by",
        ProvRelation::WasDerivedFrom => "was_derived_from",
        ProvRelation::WasAttributedTo => "was_attributed_to",
    }
}

fn entry_to_py(entry: &LedgerEntry) -> PySoeiEntry {
    PySoeiEntry {
        seq: entry.seq,
        kind: kind_label(entry.kind).to_string(),
        actor: entry.actor.clone(),
        content_hash: entry.content_hash.clone(),
        prev_hash: entry.prev_hash.clone(),
        entry_hash: entry.entry_hash.clone(),
        redacted: entry.redacted,
        edges: entry
            .edges
            .iter()
            .map(|edge| {
                (
                    relation_label(edge.relation).to_string(),
                    edge.target.clone(),
                )
            })
            .collect(),
    }
}

/// One committed Soei ledger entry (content hash only).
#[pyclass(name = "PySoeiEntry")]
#[derive(Clone)]
pub struct PySoeiEntry {
    #[pyo3(get)]
    pub seq: u64,
    #[pyo3(get)]
    pub kind: String,
    #[pyo3(get)]
    pub actor: String,
    #[pyo3(get)]
    pub content_hash: String,
    #[pyo3(get)]
    pub prev_hash: String,
    #[pyo3(get)]
    pub entry_hash: String,
    #[pyo3(get)]
    pub redacted: bool,
    #[pyo3(get)]
    pub edges: Vec<(String, String)>,
}

/// Hash-chained Soei evidence ledger exposed to Python.
#[pyclass(name = "PySoeiLedger")]
pub struct PySoeiLedger {
    inner: SoeiLedger,
}

#[pymethods]
impl PySoeiLedger {
    #[new]
    #[pyo3(signature = (capacity = None))]
    fn new(capacity: Option<usize>) -> Self {
        Self {
            inner: SoeiLedger::new(capacity.unwrap_or(DEFAULT_LEDGER_CAPACITY)),
        }
    }

    fn len(&self) -> usize {
        self.inner.len()
    }

    fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    fn chain_tip(&self) -> String {
        self.inner.chain_tip().to_string()
    }

    fn pending_len(&self) -> usize {
        self.inner.pending_len()
    }

    fn entries(&self) -> Vec<PySoeiEntry> {
        self.inner.entries().iter().map(entry_to_py).collect()
    }

    fn entry_by_hash(&self, hash: &str) -> Option<PySoeiEntry> {
        self.inner.entry_by_hash(hash).map(entry_to_py)
    }

    #[staticmethod]
    fn content_digest(content: &str) -> String {
        uc_engine::soei_ledger::content_digest(content)
    }

    /// Record any ledger event kind with optional provenance edges.
    fn record(
        &mut self,
        kind: &str,
        actor: &str,
        content: &str,
        edges: Vec<(String, String)>,
    ) -> PyResult<PySoeiEntry> {
        let parsed_edges = edges
            .into_iter()
            .map(|(relation, target)| Ok(ProvEdge::new(parse_relation(&relation)?, target)))
            .collect::<PyResult<Vec<_>>>()?;
        let entry = self
            .inner
            .record(parse_kind(kind)?, actor, content, parsed_edges)
            .map_err(to_py_err)?;
        Ok(entry_to_py(&entry))
    }

    fn record_mutation(&mut self, actor: &str, content: &str) -> PyResult<PySoeiEntry> {
        let entry = self
            .inner
            .record(LedgerEventKind::Mutation, actor, content, Vec::new())
            .map_err(to_py_err)?;
        Ok(entry_to_py(&entry))
    }

    fn record_proof(
        &mut self,
        actor: &str,
        content: &str,
        mutation_hash: &str,
    ) -> PyResult<PySoeiEntry> {
        let entry = self
            .inner
            .record_proof(actor, content, mutation_hash)
            .map_err(to_py_err)?;
        Ok(entry_to_py(&entry))
    }

    fn record_claim(
        &mut self,
        actor: &str,
        content: &str,
        mutation_hashes: Vec<String>,
    ) -> PyResult<PySoeiEntry> {
        let hashes: Vec<&str> = mutation_hashes.iter().map(String::as_str).collect();
        let entry = self
            .inner
            .record_claim(actor, content, &hashes)
            .map_err(to_py_err)?;
        Ok(entry_to_py(&entry))
    }

    fn verify_chain(&self) -> PyResult<()> {
        self.inner.verify_chain().map_err(to_py_err)
    }

    fn verify_claim(&self, claim_hash: &str) -> PyResult<()> {
        self.inner.verify_claim(claim_hash).map_err(to_py_err)
    }
}
