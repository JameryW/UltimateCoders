"""V26 #119: the worker evaluates cross-channel SEAM hazard patterns."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from ultimate_coders.agent import worker as worker_module

ENV = "UC_SEAM_GUARD"
ENFORCE = "UC_SEAM_GUARD_ENFORCE"


class _Match:
    def __init__(
        self, pattern_id: str, entity: str, channels: list[str], source_ids: list[str]
    ) -> None:
        self.pattern_id = pattern_id
        self.entity = entity
        self.channels = channels
        self.source_ids = source_ids


class _Report:
    def __init__(self, matches: list[_Match]) -> None:
        self.matches = matches
        self.blocked = bool(matches)
        self.escalation_reason = "cross-channel composite hazard" if matches else None


class _FakeGuard:
    def __init__(
        self, max_observations: int | None = None, max_patterns: int | None = None
    ) -> None:
        self.patterns: list[tuple[str, str, list[str]]] = []
        self.observations: list[tuple[str, str, list[str]]] = []

    def add_pattern(
        self, pattern_id: str, entity: str, channels: list[str], rationale: str
    ) -> None:
        self.patterns.append((pattern_id, entity, channels))

    def observe(
        self, obs_id: str, source: str, source_id: str, entities: list[str]
    ) -> None:
        self.observations.append((source, source_id, entities))

    def evaluate(self) -> _Report:
        matches = []
        for pattern_id, entity, required in self.patterns:
            hits = [
                (source, source_id)
                for source, source_id, entities in self.observations
                if entity in entities
            ]
            channels = sorted({source for source, _source_id in hits})
            source_ids = sorted({source_id for _source, source_id in hits})
            if set(required).issubset(channels) and len(source_ids) >= 2:
                matches.append(_Match(pattern_id, entity, channels, source_ids))
        return _Report(matches)

    def authorize(self) -> None:
        if self.evaluate().blocked:
            raise ValueError("composite harm blocked")


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PySeamGuard = _FakeGuard  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(ENFORCE, raising=False)


def _config(entity: str = "danger-token") -> dict:
    return {
        "seam_guard": {
            "patterns": [
                {
                    "id": "p1",
                    "entity": entity,
                    "channels": ["file_content", "user_instruction"],
                    "rationale": "cross-channel hazard",
                }
            ]
        }
    }


def test_flag_off_skips_seam_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    worker = object.__new__(worker_module.Worker)
    assert worker._seam_guard_event(
        SimpleNamespace(id="s1", description="danger-token", agent_config=_config()),
        SimpleNamespace(file_changes=[]),
        None,
    ) == (None, None)


def test_cross_channel_observation_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    source = tmp_path / "app.py"
    source.write_text('danger_token = "danger-token"\n', encoding="utf-8")
    subtask = SimpleNamespace(
        id="s1", description="keep danger-token safe", agent_config=_config()
    )
    output = SimpleNamespace(
        file_changes=[SimpleNamespace(file_path="app.py", diff="+danger-token = 1\n")],
        test_output="",
        stderr_tail="",
    )
    worker = object.__new__(worker_module.Worker)
    event, error = worker._seam_guard_event(subtask, output, str(tmp_path))
    assert event is not None
    assert event["phase"] == "seam compositional guard"
    assert event["seam_guard_blocked"] is True
    assert event["seam_guard_observations"] == 2
    assert event["seam_guard_matches"][0]["pattern_id"] == "p1"
    assert set(event["seam_guard_matches"][0]["channels"]) == {
        "file_content",
        "user_instruction",
    }
    assert error is not None and error.startswith("Seam guard blocked:")


def test_single_channel_is_benign(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(ENFORCE, "1")
    _install_fake_core(monkeypatch)
    source = tmp_path / "app.py"
    source.write_text("danger-token\n", encoding="utf-8")
    subtask = SimpleNamespace(
        id="s1", description="routine change", agent_config=_config()
    )
    output = SimpleNamespace(
        file_changes=[SimpleNamespace(file_path="app.py", diff="+danger-token\n")],
        test_output="",
        stderr_tail="",
    )
    worker = object.__new__(worker_module.Worker)
    event, error = worker._seam_guard_event(subtask, output, str(tmp_path))
    assert event is not None
    assert event["seam_guard_blocked"] is False
    assert event["seam_guard_observations"] == 1
    assert event["seam_guard_matches"] == []
    assert error is None


def test_absent_entity_creates_no_observation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(ENV, "1")
    _install_fake_core(monkeypatch)
    subtask = SimpleNamespace(
        id="s1", description="ordinary task", agent_config=_config("never-present")
    )
    output = SimpleNamespace(
        file_changes=[SimpleNamespace(file_path="empty.py", diff="+x = 1\n")],
        test_output="",
        stderr_tail="",
    )
    worker = object.__new__(worker_module.Worker)
    event, error = worker._seam_guard_event(subtask, output, str(tmp_path))
    assert event is not None
    assert event["seam_guard_blocked"] is False
    assert event["seam_guard_observations"] == 0
    assert error is None


def test_pyo3_binding_requires_two_channels_and_sources() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    guard_cls = getattr(core, "PySeamGuard", None)
    if guard_cls is None:
        pytest.skip("PyO3 seam guard binding not built in this environment")
    guard = guard_cls()
    guard.add_pattern("p1", "secret", ["screen", "tool_output"], "hazard")
    guard.observe("o1", "screen", "screen-1", ["secret"])
    single = guard.evaluate()
    assert single.blocked is False
    guard.observe("o2", "tool_output", "tool-1", ["secret"])
    matched = guard.evaluate()
    assert matched.blocked is True
    assert matched.matches[0].pattern_id == "p1"
    assert matched.matches[0].channels == ["screen", "tool_output"]
    assert matched.escalation_reason
    with pytest.raises(ValueError):
        guard.authorize()
