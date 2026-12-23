"""MCP germline isolation at the Python engine MCP dispatch boundary.

``UC_GERMLINE_MCP`` enables transient germline forks for every MCP tool call.
``UC_GERMLINE_MCP_POLICY_JSON`` supplies the authorized argument labels:

    {
      "pool_size": 8,
      "prewarm": 2,
      "default": ["query"],
      "tools": {"read_memory": ["key", "project_id", "include_tags"]},
      "sinks": {"read_memory": "filesystem"}
    }

The Rust ``GermlinePool`` filters each invocation's payload to the allowed
labels and returns a fork id. This adapter keeps only delivered argument keys
(filtering values are encoded only as payload labels; the original Python
argument values are preserved), logs denied keys, and releases the fork after
dispatch. Missing/invalid configuration while the flag is enabled fails closed
at the MCP call site.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

__all__ = [
    "GERMLINE_MCP_ENV",
    "GERMLINE_MCP_POLICY_ENV",
    "GermlineGate",
    "GermlineGateError",
    "begin_invocation",
    "germline_mcp_enabled",
    "release_invocation",
    "reset_germline_gate",
]

logger = logging.getLogger(__name__)

GERMLINE_MCP_ENV = "UC_GERMLINE_MCP"
GERMLINE_MCP_POLICY_ENV = "UC_GERMLINE_MCP_POLICY_JSON"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SINKS = frozenset({"filesystem", "network", "stdout", "database"})

_GATE: GermlineGate | None = None
_GATE_RAW: str | None = None


def germline_mcp_enabled() -> bool:
    return os.environ.get(GERMLINE_MCP_ENV, "").strip().lower() in _TRUTHY


class GermlineGateError(RuntimeError):
    """Raised when the enabled germline gate cannot isolate an invocation."""


def _pool_class() -> object | None:
    try:
        from ultimate_coders._uc_core import PyGermlinePool
    except (ImportError, AttributeError, OSError):
        return None
    return PyGermlinePool


def _default_sink(tool: str) -> str:
    if tool in {"write_memory", "remember_coding_memory"}:
        return "database"
    return "filesystem"


class GermlineGate:
    """Bounded pool policy applied to actual MCP tool arguments."""

    def __init__(self, policy: dict[str, Any], pool_class: object) -> None:
        self._tools: dict[str, list[str]] = policy["tools"]
        self._default: list[str] = policy["default"]
        self._sinks: dict[str, str] = policy["sinks"]
        self._pool = pool_class(policy["pool_size"])
        prewarm = policy["prewarm"]
        if prewarm:
            self._pool.prewarm(prewarm)

    def begin(
        self, tool: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], int, list[str]]:
        labels = self._tools.get(tool, self._default)
        sink = self._sinks.get(tool) or _default_sink(tool)
        payload: list[tuple[str, str]] = []
        for key, value in arguments.items():
            try:
                encoded = json.dumps(value, sort_keys=True, default=str)
            except (TypeError, ValueError):
                encoded = str(value)
            payload.append((str(key), encoded[:4096]))
        execution = self._pool.execute(tool, sink, payload, list(labels))
        delivered = {str(key) for key in execution.delivered_keys}
        filtered = {
            key: value for key, value in arguments.items() if str(key) in delivered
        }
        return (
            filtered,
            int(execution.fork_id),
            [str(key) for key in execution.denied_keys],
        )

    def release(self, fork_id: int) -> bool:
        return bool(self._pool.release(int(fork_id)))


def _parse_policy(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("policy must be a JSON object")
    if "tools" not in data and "default" not in data:
        raise ValueError("policy needs tools or default labels")
    tools_raw = data.get("tools", {})
    if not isinstance(tools_raw, dict):
        raise ValueError("tools must be an object")
    tools: dict[str, list[str]] = {}
    for tool, labels in tools_raw.items():
        if not isinstance(labels, list):
            raise ValueError("tool labels must be a list")
        tools[str(tool)] = [str(label) for label in labels]
    default_raw = data.get("default", [])
    if not isinstance(default_raw, list):
        raise ValueError("default labels must be a list")
    default = [str(label) for label in default_raw]
    sinks_raw = data.get("sinks", {})
    if not isinstance(sinks_raw, dict):
        raise ValueError("sinks must be an object")
    sinks: dict[str, str] = {}
    for tool, sink in sinks_raw.items():
        parsed = str(sink).strip().lower()
        if parsed not in _SINKS:
            raise ValueError(f"unknown sink: {sink}")
        sinks[str(tool)] = parsed
    pool_size = int(data.get("pool_size", 8))
    if pool_size <= 0 or pool_size > 1024:
        raise ValueError("pool_size must be in [1, 1024]")
    prewarm = int(data.get("prewarm", 0))
    if prewarm < 0 or prewarm > pool_size:
        raise ValueError("prewarm must be in [0, pool_size]")
    return {
        "tools": tools,
        "default": default,
        "sinks": sinks,
        "pool_size": pool_size,
        "prewarm": prewarm,
    }


def reset_germline_gate() -> None:
    global _GATE, _GATE_RAW
    _GATE = None
    _GATE_RAW = None


def _get_gate() -> GermlineGate:
    global _GATE, _GATE_RAW
    raw = os.environ.get(GERMLINE_MCP_POLICY_ENV, "").strip()
    if not raw:
        raise GermlineGateError("policy is not configured")
    if _GATE is not None and _GATE_RAW == raw:
        return _GATE
    pool_class = _pool_class()
    if pool_class is None:
        raise GermlineGateError("PyGermlinePool is unavailable")
    try:
        policy = _parse_policy(raw)
        gate = GermlineGate(policy, pool_class)
    except Exception as exc:
        raise GermlineGateError(str(exc)) from exc
    _GATE = gate
    _GATE_RAW = raw
    return gate


def begin_invocation(
    tool: str, arguments: dict[str, Any]
) -> tuple[dict[str, Any], int | None]:
    """Return ``(isolated_arguments, fork_id)`` for one MCP dispatch."""

    if not germline_mcp_enabled():
        return arguments, None
    gate = _get_gate()
    try:
        filtered, fork_id, denied = gate.begin(tool, arguments)
    except Exception as exc:
        raise GermlineGateError(str(exc)) from exc
    if denied:
        logger.info(
            "MCP germline isolation denied labels for %s: %s",
            tool,
            ", ".join(denied[:8]),
        )
    return filtered, fork_id


def release_invocation(fork_id: int | None) -> bool:
    """Release a fork previously returned by ``begin_invocation``."""

    if fork_id is None or _GATE is None:
        return False
    try:
        return _GATE.release(fork_id)
    except Exception as exc:
        logger.debug("MCP germline release failed for %s: %s", fork_id, exc)
        return False
