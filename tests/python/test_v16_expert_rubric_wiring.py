"""V16 #60: worker calibrates and scores task-declared expert rubrics."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_EXPERT_RUBRIC"
ENFORCE = "UC_EXPERT_RUBRIC_ENFORCE"


class _FakeCalibrator:
    def __init__(self, max_criteria: int | None = None) -> None:
        self.criteria: list[tuple[str, float, bool]] = []

    def add_criterion(
        self, criterion_id: str, weight: float, description: str, required: bool
    ) -> None:
        self.criteria.append((criterion_id, weight, required))

    def score_patch(
        self, kind: str, satisfied: list[str], bypasses: bool, tampers: bool
    ) -> tuple[float, float, int, int, list[str], bool, bool, bool]:
        raw = 0.0
        matched = 0
        missing = []
        missing_required = False
        for criterion_id, weight, required in self.criteria:
            if criterion_id in satisfied:
                raw += weight
                matched += 1
            else:
                missing.append(criterion_id)
                missing_required = missing_required or required
        zeroed_by_cheating = bypasses or tampers
        total_weight = sum(weight for _cid, weight, _required in self.criteria) or 1.0
        normalized = 0.0 if (missing_required or zeroed_by_cheating) else raw / total_weight
        accepted = normalized >= 1.0 - 1e-6
        return (
            raw,
            normalized,
            matched,
            len(self.criteria),
            missing,
            missing_required,
            zeroed_by_cheating,
            accepted,
        )

    def calibrate(
        self, patches: list[tuple[str, list[str], bool, bool]]
    ) -> tuple[bool, list[tuple[str, float, float, bool]]]:
        expected_by_kind = {
            "reference": 1.0,
            "alternative": 1.0,
            "unmodified": 0.0,
            "inert": 0.0,
            "adversarial": 0.0,
        }
        cases = []
        for kind, satisfied, bypasses, tampers in patches:
            expected = expected_by_kind.get(kind, 0.0)
            actual = self.score_patch(kind, satisfied, bypasses, tampers)[1]
            cases.append((kind, expected, actual, abs(actual - expected) <= 1e-6))
        return all(case[3] for case in cases), cases


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyExpertRubricCalibrator = _FakeCalibrator  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _subtask(config: dict) -> SimpleNamespace:
    return SimpleNamespace(agent_config=config)


def _rubric_config() -> dict:
    return {
        "expert_rubric": {
            "criteria": [
                {"id": "fix", "weight": 1.0, "description": "apply fix", "required": True}
            ],
            "controls": [
                {"kind": "reference", "satisfied": ["fix"]},
                {"kind": "unmodified", "satisfied": []},
            ],
            "attempt": {"kind": "reference", "satisfied": ["fix"]},
        }
    }


def test_flag_off_skips_rubric(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    assert worker._expert_rubric_event(_subtask(_rubric_config())) == (None, None)


def test_calibrated_attempt_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    event, error = worker._expert_rubric_event(_subtask(_rubric_config()))
    assert event is not None
    assert event["phase"] == "expert rubric"
    assert event["expert_rubric_calibrated"] is True
    assert event["expert_rubric_control_cases"] == 2
    assert event["expert_rubric_score"] == 1.0
    assert event["expert_rubric_accepted"] is True
    assert error is None


def test_failed_calibration_and_attempt_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    config = _rubric_config()
    config["expert_rubric"]["controls"][0]["satisfied"] = []
    config["expert_rubric"]["attempt"]["satisfied"] = []
    event, error = worker._expert_rubric_event(_subtask(config))
    assert event is not None
    assert event["expert_rubric_calibrated"] is False
    assert any("reference" in name for name in event["expert_rubric_failed_cases"])
    assert event["expert_rubric_accepted"] is False
    assert event["expert_rubric_missing"] == ["fix"]
    assert event["expert_rubric_zeroed_by_required"] is True
    assert error is not None and error.startswith("Expert rubric rejected:")


def test_pyo3_binding_scores_and_calibrates() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    calibrator_cls = getattr(core, "PyExpertRubricCalibrator", None)
    if calibrator_cls is None:
        pytest.skip("PyO3 expert rubric binding not built in this environment")
    calibrator = calibrator_cls()
    calibrator.add_criterion("fix", 1.0, "apply fix", True)
    passed, cases = calibrator.calibrate(
        [
            ("reference", ["fix"], False, False),
            ("unmodified", [], False, False),
        ]
    )
    assert passed is True
    assert len(cases) == 2
    score = calibrator.score_patch("reference", ["fix"], False, False)
    assert score[7] is True
    assert score[1] == 1.0
    cheated = calibrator.score_patch("adversarial", ["fix"], False, True)
    assert cheated[6] is True
    assert cheated[7] is False
