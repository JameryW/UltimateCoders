"""V23 #98: MCP dispatch isolates tool arguments through a germline pool."""

from __future__ import annotations

import sys
import types

import pytest
from ultimate_coders.agent import germline_gate

ENV = germline_gate.GERMLINE_MCP_ENV
POLICY_ENV = germline_gate.GERMLINE_MCP_POLICY_ENV

_POOLS: list = []


class _Execution:
    def __init__(self, fork_id: int, delivered: list[str], denied: list[str]) -> None:
        self.fork_id = fork_id
        self.delivered_keys = delivered
        self.denied_keys = denied
        self.isolated = True


class _FakePool:
    def __init__(self, capacity: int = 8) -> None:
        self.capacity = capacity
        self.prewarmed_count = 0
        self.active: set[int] = set()
        self.next_id = 1
        self.calls: list[tuple] = []
        self.released: list[int] = []
        _POOLS.append(self)

    def prewarm(self, count: int) -> int:
        warmed = min(count, max(0, self.capacity - self.prewarmed_count))
        self.prewarmed_count += warmed
        return warmed

    def execute(
        self,
        tool: str,
        sink: str,
        payload: list[tuple[str, str]],
        allowed_labels: list[str],
    ) -> _Execution:
        if len(self.active) >= self.capacity:
            raise ValueError("germline pool exhausted")
        keys = [key for key, _value in payload]
        delivered = [key for key in keys if key in allowed_labels]
        denied = [key for key in keys if key not in allowed_labels]
        fork_id = self.next_id
        self.next_id += 1
        self.active.add(fork_id)
        self.calls.append((tool, sink, payload, allowed_labels, fork_id))
        return _Execution(fork_id, delivered, denied)

    def release(self, fork_id: int) -> bool:
        self.released.append(fork_id)
        if fork_id in self.active:
            self.active.remove(fork_id)
            return True
        return False


def _install_fake_core(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("ultimate_coders._uc_core")
    module.PyGermlinePool = _FakePool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultimate_coders._uc_core", module)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(POLICY_ENV, raising=False)
    germline_gate.reset_germline_gate()
    _POOLS.clear()


def _install_policy(monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setenv(POLICY_ENV, policy)


def test_flag_off_returns_arguments_without_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    arguments = {"key": "k"}
    filtered, fork_id = germline_gate.begin_invocation("read_memory", arguments)
    assert filtered is arguments
    assert fork_id is None
    assert _POOLS == []


def test_tool_labels_filter_payload_and_release_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_core(monkeypatch)
    _install_policy(
        monkeypatch,
        '{"tools":{"read_memory":["key","project_id"]},'
        '"sinks":{"read_memory":"filesystem"},"prewarm":1}',
    )
    arguments = {"key": "k", "project_id": "p", "secret": "omit", "n": 3}
    filtered, fork_id = germline_gate.begin_invocation("read_memory", arguments)
    assert filtered == {"key": "k", "project_id": "p"}
    assert arguments == {"key": "k", "project_id": "p", "secret": "omit", "n": 3}
    assert fork_id == 1
    pool = _POOLS[-1]
    assert pool.prewarmed_count == 1
    tool, sink, payload, allowed, call_fork = pool.calls[0]
    assert (tool, sink, allowed, call_fork) == (
        "read_memory",
        "filesystem",
        ["key", "project_id"],
        1,
    )
    assert [key for key, _value in payload] == ["key", "project_id", "secret", "n"]
    assert pool.active == {1}
    assert germline_gate.release_invocation(fork_id) is True
    assert pool.active == set()


def test_default_labels_and_database_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_core(monkeypatch)
    _install_policy(
        monkeypatch,
        '{"default":["content"],"sinks":{"write_memory":"database"}}',
    )
    filtered, fork_id = germline_gate.begin_invocation(
        "write_memory", {"key": "k", "content": "body", "extra": "no"}
    )
    assert filtered == {"content": "body"}
    assert fork_id == 1
    assert _POOLS[-1].calls[0][1] == "database"


def test_missing_policy_and_pool_exhaustion_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_core(monkeypatch)
    monkeypatch.setenv(ENV, "1")
    with pytest.raises(germline_gate.GermlineGateError):
        germline_gate.begin_invocation("read_memory", {"key": "k"})
    monkeypatch.setenv(
        POLICY_ENV,
        '{"default":["key"],"pool_size":1}',
    )
    germline_gate.reset_germline_gate()
    _filtered, fork_id = germline_gate.begin_invocation("read_memory", {"key": "k"})
    assert fork_id == 1
    with pytest.raises(germline_gate.GermlineGateError, match="exhausted"):
        germline_gate.begin_invocation("read_memory", {"key": "k2"})
    assert germline_gate.release_invocation(fork_id) is True
    _filtered2, fork_id2 = germline_gate.begin_invocation("read_memory", {"key": "k3"})
    assert fork_id2 == 2


def test_pyo3_binding_filters_labels_and_releases() -> None:
    core = pytest.importorskip("ultimate_coders._uc_core")
    pool_cls = getattr(core, "PyGermlinePool", None)
    if pool_cls is None:
        pytest.skip("PyO3 germline MCP binding not built in this environment")
    pool = pool_cls(2)
    assert pool.capacity() == 2
    assert pool.prewarm(5) == 2
    assert pool.prewarmed() == 2
    execution = pool.execute(
        "fs.read",
        "filesystem",
        [("path", "/tmp/a"), ("secret", "nope")],
        ["path"],
    )
    assert execution.delivered_keys == ["path"]
    assert execution.denied_keys == ["secret"]
    assert execution.isolated is True
    assert execution.sink == "filesystem"
    assert pool.active_count() == 1
    assert pool.release(execution.fork_id) is True
    assert pool.active_count() == 0
    second = pool.execute(
        "net.get",
        "network",
        [("url", "https://example.test")],
        ["url"],
    )
    assert pool.active_count() == 1
    third = pool.execute(
        "db.query",
        "database",
        [("sql", "select 1")],
        ["sql"],
    )
    assert pool.active_count() == 2
    with pytest.raises(ValueError, match="exhausted"):
        pool.execute("fs.read", "filesystem", [("path", "/tmp/b")], ["path"])
    assert pool.release(second.fork_id) is True
    assert pool.release(third.fork_id) is True
