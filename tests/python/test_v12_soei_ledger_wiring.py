"""V12 #33: worker mutations and test proof feed the Soei hash-chained ledger."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_SOEI_LEDGER"
ENFORCE = "UC_SOEI_LEDGER_ENFORCE"
CAPACITY = "UC_SOEI_LEDGER_CAPACITY"


class _Entry:
    def __init__(self, seq, kind, actor, content_hash, prev_hash, edges):
        self.seq = seq
        self.kind = kind
        self.actor = actor
        self.content_hash = content_hash
        self.prev_hash = prev_hash
        self.entry_hash = f"hash-{seq}-{kind}"
        self.redacted = False
        self.edges = edges


class _FakeLedger:
    fail_verify = False

    def __init__(self, capacity=None):
        self.capacity = capacity or 4096
        self._entries = []
        self.contents = []

    def len(self):
        return len(self._entries)

    def chain_tip(self):
        return self._entries[-1].entry_hash if self._entries else "0"

    def _append(self, kind, actor, content, edges):
        if len(self._entries) >= self.capacity:
            raise ValueError("capacity reached")
        entry = _Entry(
            len(self._entries) + 1,
            kind,
            actor,
            f"digest-{len(self.contents) + 1}",
            self.chain_tip(),
            edges,
        )
        self.contents.append((kind, content))
        self._entries.append(entry)
        return entry

    def record_mutation(self, actor, content):
        return self._append("mutation", actor, content, [])

    def record_proof(self, actor, content, mutation_hash):
        return self._append(
            "proof", actor, content, [("was_derived_from", mutation_hash)]
        )

    def record_claim(self, actor, content, mutation_hashes):
        edges = [("was_derived_from", hash_value) for hash_value in mutation_hashes]
        return self._append("completion_claim", actor, content, edges)

    def verify_chain(self):
        return None

    def verify_claim(self, claim_hash):
        if self.fail_verify:
            raise ValueError("proof chain rejected")
        claim = next(
            entry for entry in self._entries if entry.entry_hash == claim_hash
        )
        if claim.kind != "completion_claim":
            raise ValueError("not a completion claim")
        mutation_hashes = {target for _relation, target in claim.edges}
        proof_after = any(
            entry.kind in {"proof", "verification"}
            and entry.seq < claim.seq
            and any(target in mutation_hashes for _r, target in entry.edges)
            for entry in self._entries
        )
        if not proof_after:
            raise ValueError("missing proof")


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PySoeiLedger = _FakeLedger  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)
    monkeypatch.delenv(CAPACITY, raising=False)
    _FakeLedger.fail_verify = False


def _worker() -> SimpleNamespace:
    worker = object.__new__(worker_module.Worker)
    worker.worker_id = "w1"
    return worker


def _subtask() -> SimpleNamespace:
    return SimpleNamespace(id="subtask-1")


def _output(changes: bool = True) -> SimpleNamespace:
    file_changes = (
        [
            SimpleNamespace(
                file_path="src/a.py",
                change_type="modified",
                diff="@@ -1 +1 @@\n-old\n+new_value",
            )
        ]
        if changes
        else []
    )
    return SimpleNamespace(file_changes=file_changes)


def _test_event(f2p=None, p2p=None, broken=None) -> dict:
    return {
        "test_execution_status": "ok",
        "f2p": ["test_new"] if f2p is None else f2p,
        "p2p": ["test_existing"] if p2p is None else p2p,
        "broken": [] if broken is None else broken,
    }


def test_flag_off_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    event, error = _worker()._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert (event, error) == (None, None)


def test_records_mutation_proof_and_verified_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker()
    event, error = worker._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert error is None
    assert event is not None
    assert event["soei_recorded"] is True
    assert event["soei_proof_recorded"] is True
    assert event["soei_claim_recorded"] is True
    assert event["soei_claim_verified"] is True
    assert event["soei_passed_tests"] == 2
    assert event["soei_entries"] == 3
    ledger = worker._soei_ledger
    assert [kind for kind, _content in ledger.contents] == [
        "mutation",
        "proof",
        "completion_claim",
    ]
    assert "+new_value" in ledger.contents[0][1]
    assert "src/a.py" in ledger.contents[0][1]
    assert "test_new" in ledger.contents[1][1]
    assert "test_existing" in ledger.contents[1][1]
    ledger.verify_claim(event["soei_claim_hash"])


def test_no_mutations_records_no_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker()
    event, error = worker._soei_evidence_event(
        _subtask(), _output(changes=False), _test_event(), True
    )
    assert error is None
    assert event is not None
    assert event["soei_recorded"] is False
    assert event["soei_reason"] == "no file mutations"
    assert worker._soei_ledger.len() == 0


def test_missing_or_broken_test_proof_does_not_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker()
    event, error = worker._soei_evidence_event(
        _subtask(), _output(), _test_event(broken=["test_existing"]), True
    )
    assert error is None
    assert event is not None
    assert event["soei_recorded"] is True
    assert event["soei_proof_recorded"] is False
    assert event["soei_claim_recorded"] is False
    assert event["soei_reason"] == "no verified observed test proof"
    assert worker._soei_ledger.len() == 1


def test_failed_attempt_records_mutation_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    worker = _worker()
    event, error = worker._soei_evidence_event(
        _subtask(), _output(), _test_event(), False
    )
    assert error is None
    assert event is not None
    assert event["soei_recorded"] is True
    assert event["soei_reason"] == "attempt not successful"
    assert event["soei_claim_recorded"] is False


def test_missing_binding_is_visible_and_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", None)
    event, error = _worker()._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert event is not None
    assert event["soei_recorded"] is False
    assert "binding unavailable" in event["soei_error"]
    assert error is None
    monkeypatch.setenv(ENFORCE, "1")
    event, error = _worker()._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert event is not None and event["soei_recorded"] is False
    assert error is not None and "Soei evidence ledger rejected" in error


def test_full_ledger_rotates_at_attempt_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    monkeypatch.setenv(CAPACITY, "4")
    _install_fake_core(monkeypatch)
    worker = _worker()
    first_event, first_error = worker._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert first_error is None
    assert first_event is not None and first_event["soei_claim_verified"] is True
    assert worker._soei_ledger.len() == 3

    second_event, second_error = worker._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert second_error is None
    assert second_event is not None
    assert second_event["soei_claim_verified"] is True
    assert second_event["soei_entries"] == 3
    assert worker._soei_ledger.len() == 3


def test_ledger_failure_can_be_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    _FakeLedger.fail_verify = True
    event, error = _worker()._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert event is not None
    assert event["soei_claim_verified"] is False
    assert event["soei_recorded"] is False
    assert error is not None and "Soei evidence ledger rejected" in error
    monkeypatch.delenv(ENFORCE)
    _event, relaxed = _worker()._soei_evidence_event(
        _subtask(), _output(), _test_event(), True
    )
    assert relaxed is None


def test_pyo3_binding_hash_chain_and_claim_verification() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    ledger_cls = getattr(core, "PySoeiLedger", None)
    if ledger_cls is None:
        pytest.skip("PyO3 Soei ledger binding not built in this environment")
    ledger = ledger_cls(16)
    mutation = ledger.record_mutation("worker", "modified src/a.py\n+new_value")
    proof = ledger.record_proof("test_execution", '{"status":"ok"}', mutation.entry_hash)
    claim = ledger.record_claim("worker", "done", [mutation.entry_hash])
    assert mutation.seq == 1 and mutation.kind == "mutation"
    assert proof.prev_hash == mutation.entry_hash
    assert claim.prev_hash == proof.entry_hash
    assert claim.edges == [("was_derived_from", mutation.entry_hash)]
    assert ledger.len() == 3
    assert ledger.chain_tip() == claim.entry_hash
    assert ledger.entry_by_hash(mutation.entry_hash).seq == 1
    assert ledger.entry_by_hash("missing") is None
    ledger.verify_chain()
    ledger.verify_claim(claim.entry_hash)
    with pytest.raises(ValueError):
        ledger.verify_claim(mutation.entry_hash)
    digest = ledger_cls.content_digest("same-content")
    assert digest == ledger_cls.content_digest("same-content")
    assert len(digest) == 64
