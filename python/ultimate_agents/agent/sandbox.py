"""Sandbox management for agent execution.

Provides Python wrappers for creating and managing sandbox environments
that execute coding agents (Grok Build, Claude Code, Codex, DeepSeek
harness, ...) in isolated settings.

Agents are plugin-registry driven — see ``ultimate_agents.agent.registry``
for adding new ones without modifying this module (in-tree plugins,
installed entry-point packages, or ``UC_AGENT_PLUGINS`` file paths).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ultimate_agents.agent.deepseek_web import (
    DEEPSEEK_WEB_ENV_ALLOWLIST as _DEEPSEEK_WEB_ENV_ALLOWLIST,
)
from ultimate_agents.agent.hy_memory import HY_MEMORY_ENV_ALLOWLIST as _HY_MEMORY_ENV_ALLOWLIST
from ultimate_agents.agent.landlock import (
    LandlockError,
    apply_landlock_argv,
    landlock_enforce_enabled,
    plan_landlock,
)
from ultimate_agents.agent.network_mode import (
    NetworkModeError,
    apply_network_argv,
    network_mode_enforce_enabled,
    plan_network_mode,
    plan_restricted_allowlist,
    set_restricted_applicator,
)
from ultimate_agents.agent.types import ChangeType, FileChange, StepUsage, SubtaskUsage

logger = logging.getLogger(__name__)

DEFAULT_CODING_AGENT = "grok-build"
GROK_AGENT_ALIASES = ("grok-build", "grok")
INFERENCE_CANCEL_GRACE_SECONDS = 8

# asyncio's StreamReader default is 64 KiB. A single Claude Code
# `--output-format stream-json` line can exceed that (large tool results),
# which aborts the step with "Separator is found, but chunk is longer than
# limit". Keep a generous default and let operators tune it.
DEFAULT_STREAM_LIMIT_BYTES = 64 * 1024 * 1024
STREAM_LIMIT_ENV_VAR = "UC_STREAM_LIMIT_BYTES"


def _stream_limit_bytes() -> int:
    """Return the stdout StreamReader limit for agent subprocesses."""
    raw = os.environ.get(STREAM_LIMIT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_STREAM_LIMIT_BYTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Ignoring invalid %s=%r; using %d",
            STREAM_LIMIT_ENV_VAR,
            raw,
            DEFAULT_STREAM_LIMIT_BYTES,
        )
        return DEFAULT_STREAM_LIMIT_BYTES
    if value <= 0:
        logger.warning(
            "Ignoring non-positive %s=%r; using %d",
            STREAM_LIMIT_ENV_VAR,
            raw,
            DEFAULT_STREAM_LIMIT_BYTES,
        )
        return DEFAULT_STREAM_LIMIT_BYTES
    return value

# ── T11 #653 (D11 #648) — deny-by-default environment allowlist ──────
#
# Every agent subprocess used to inherit the FULL host environment
# (``env = dict(os.environ)``). Workers are deployed across hosts
# (UC_SCALE_HOSTS), so the host env shape cannot be assumed trusted: any
# unrelated secret sitting in the supervisor's environment leaked into
# every coding-agent process.
#
# The lists below are the allowlist. A name ending in ``*`` is a prefix
# match (``LC_*`` covers LC_ALL/LC_CTYPE/...); everything else is an exact
# name, compared case-insensitively (Windows env is case-insensitive).

#: Always-safe system variables needed for a process to start at all.
BASE_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "SHELL",
    "TERM",
    "TMPDIR",
    "PWD",
    "LANG",
    "LC_*",
    # Windows: without SYSTEMROOT/SYSTEMDRIVE/PATHEXT the loader and
    # cmd.exe-based CLIs cannot start.
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "USERNAME",
    "COMPUTERNAME",
)

#: Shared by every adapter: the UC_* control plane plus proxy routing.
SHARED_ENV_ALLOWLIST: tuple[str, ...] = (
    "UC_*",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

#: Hy-Memory backend variables (see ultimate_agents.agent.hy_memory). These
#: are shared infrastructure, not per-agent credentials: any sandboxed agent
#: whose in-sandbox MCP tools talk to the coding-memory backend needs them,
#: exactly like the UC_* control plane. The tuple is imported from the
#: integration module so the two copies can never drift apart.
SHARED_ENV_ALLOWLIST = (
    *SHARED_ENV_ALLOWLIST,
    *_HY_MEMORY_ENV_ALLOWLIST,
    # DeepSeek Search/Fetch MCP tools (engine_mcp) need the key on every
    # coding-agent subprocess, not only deepseek-harness / dsec.
    *_DEEPSEEK_WEB_ENV_ALLOWLIST,
)

#: DeepSeek credential/endpoint variables for the harness / dsec adapters.
#: Same names as DEEPSEEK_WEB_ENV_ALLOWLIST; kept as an alias so adapter
#: entries stay explicit and never drift from the shared web-tool list.
_DEEPSEEK_ENV_ALLOWLIST: tuple[str, ...] = _DEEPSEEK_WEB_ENV_ALLOWLIST

#: Per-adapter credential / endpoint extensions, keyed by CANONICAL agent
#: name (aliases are normalised through the plugin registry first).
ADAPTER_ENV_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "grok-build": ("XAI_API_KEY", "GROK_API_KEY"),
    "claude-code": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
    ),
    # The decompose helper shells out to the same Claude CLI.
    "claude-code-decompose": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
    ),
    "codex": ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_DEFAULT_MODEL"),
    # Each CLI receives only the MiMo / DeepSeek credentials used by its
    # configured provider. The OMP adapter maps MIMO_API_KEY to the provider's
    # XIAOMI_API_KEY name before launching the child.
    "opencode": ("MIMO_API_KEY",),
    "oh-my-pi": ("XIAOMI_API_KEY", "DEEPSEEK_API_KEY"),
    "mimo-code": ("MIMO_API_KEY",),
    # In-tree plugins: `dsh` reads its own key/base-url; the local litellm
    # loop registers api_key_env=None but reads OPENAI_* inside the child,
    # so only an explicit entry can cover it.
    "deepseek-harness": _DEEPSEEK_ENV_ALLOWLIST,
    # The dsec sandbox environment selects the same dsh adapter under its
    # own canonical name (see ultimate_agents.agent.sandbox_dsec).
    "dsec": _DEEPSEEK_ENV_ALLOWLIST,
    "local-harness": (
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_DEFAULT_MODEL",
    ),
}

#: Escape hatch: comma-separated extra names/prefixes (`*` suffix allowed).
ENV_EXTRA_ENV_VAR = "UC_SANDBOX_ENV_EXTRA"


def _canonical_agent_name(agent: str) -> str:
    """Map an agent alias to its registered canonical name.

    Falls back to ``agent`` unchanged when the registry has no spec (unknown
    or not-yet-discovered plugin) or when the registry is unavailable.
    """
    try:
        from ultimate_agents.agent.registry import ensure_builtin_plugins, registry

        ensure_builtin_plugins()
        spec = registry.get_spec(agent)
        if spec is not None:
            return spec.name
    except Exception:  # pragma: no cover - registry is always importable here
        logger.debug("Agent name resolution failed for %s", agent, exc_info=True)
    return agent


class NetworkMode:
    """Network access modes for sandbox execution."""

    NONE = "none"
    RESTRICTED = "restricted"
    FULL = "full"


@dataclass
class SandboxConfig:
    """Configuration for sandbox agent execution.

    Args:
        agent: Which coding agent to use — any name registered in the
            plugin registry (built-ins: "grok-build", "claude-code",
            "codex"; in-tree plugin: "deepseek-harness"; plus whatever
            external plugins register — see ultimate_agents.agent.registry).
        project_path: Path to the project directory.
        api_key: API key for the agent (optional, can use env var).
        max_cpu_seconds: Maximum CPU time in seconds.
        max_memory_mb: Maximum memory in MB.
        max_output_bytes: Maximum output size in bytes.
        max_file_size_mb: Maximum file size in MB.
        network: Network access mode.
        warm_pool_size: Number of pre-warmed sandbox instances.
        max_pool_size: Maximum total sandbox instances.
        working_dir: Working directory inside the sandbox.
        env_vars: Additional environment variables.
        tools: Tool list for the selected agent's tools flag.
        allowed_tools: Allowed tool patterns for the selected agent.
        disallowed_tools: Disallowed tool patterns for the selected agent.
        mcp_configs: MCP server config file paths or inline server mappings.
        append_system_prompt: Extra rules/system prompt for the selected agent.
        agent_name: Custom agent name for --agent.
        agents_json: JSON string defining custom agents for --agents.

    Agent subprocesses run with a deny-by-default environment allowlist
    (T11 #653): only base system variables, ``UC_*``, proxy variables and
    the selected agent's own credentials are inherited from the host — see
    ``child_env_allowlist`` / ``build_child_env``. ``env_vars`` is layered
    on top of the filtered base and may add or override child values; it is
    not a way to re-widen the host set. Use ``UC_SANDBOX_ENV_EXTRA`` for
    that (logged at SandboxManager construction).
    """

    agent: str = field(
        default_factory=lambda: os.environ.get("UC_CODING_AGENT", DEFAULT_CODING_AGENT)
    )
    project_path: str = ""
    api_key: str | None = None
    max_cpu_seconds: int = 3600
    max_memory_mb: int = 8192
    max_output_bytes: int = 50 * 1024 * 1024  # 50 MB
    max_file_size_mb: int = 500
    network: str = NetworkMode.FULL
    warm_pool_size: int = 2
    max_pool_size: int = 10
    working_dir: str = ""
    env_vars: dict[str, str] = field(default_factory=dict)
    # Agent customization (translated to the selected CLI's flags/config)
    tools: list[str] | None = None  # --tools (e.g. ["default", "mcp__codegraph__*"])
    allowed_tools: list[str] | None = None  # --allowedTools
    disallowed_tools: list[str] | None = None  # --disallowedTools
    mcp_configs: list[str | dict[str, Any]] | None = None
    append_system_prompt: str | None = None
    agent_name: str | None = None  # --agent (custom agent name)
    agents_json: str | None = None  # --agents JSON string

    def to_engine_config(self) -> dict[str, Any]:
        """Convert to a dict suitable for passing to the Rust engine."""
        result: dict[str, Any] = {
            "project_path": self.project_path,
            "working_dir": self.working_dir or self.project_path,
            "env_vars": self._build_env_vars(),
            "resource_limits": {
                "max_cpu_seconds": self.max_cpu_seconds,
                "max_memory_mb": self.max_memory_mb,
                "max_output_bytes": self.max_output_bytes,
                "max_file_size_mb": self.max_file_size_mb,
            },
            "network": self.network,
        }
        # Agent customization fields (flow through to Rust SandboxConfig)
        if self.tools is not None:
            result["tools"] = self.tools
        if self.allowed_tools is not None:
            result["allowed_tools"] = self.allowed_tools
        if self.disallowed_tools is not None:
            result["disallowed_tools"] = self.disallowed_tools
        if self.mcp_configs is not None:
            result["mcp_configs"] = self.mcp_configs
        if self.append_system_prompt is not None:
            result["append_system_prompt"] = self.append_system_prompt
        if self.agent_name is not None:
            result["agent_name"] = self.agent_name
        if self.agents_json is not None:
            result["agents_json"] = self.agents_json
        return result

    def _build_env_vars(self) -> dict[str, str]:
        """Build environment variables including API keys."""
        env = dict(self.env_vars)
        if self.api_key:
            # ponytail: plugin-driven key mapping — the registry knows which
            # env var each registered agent reads (XAI_API_KEY, ANTHROPIC_API_KEY,
            # DEEPSEEK_API_KEY, ...). Unknown agents get no key injection and
            # rely on their own env handling.
            from ultimate_agents.agent.registry import api_key_env_for

            key_env = api_key_env_for(self.agent)
            if key_env:
                env[key_env] = self.api_key
        return env

    def env_extra_names(self) -> tuple[str, ...]:
        """Extra allowlist names from ``UC_SANDBOX_ENV_EXTRA`` (comma-separated).

        ``*``-suffixed entries behave as prefix matches, exactly like the
        built-in lists. Values are taken verbatim — this is an operator escape
        hatch, not a place to validate anything.
        """
        raw = os.environ.get(ENV_EXTRA_ENV_VAR, "")
        return tuple(part.strip() for part in raw.split(",") if part.strip())

    def child_env_allowlist(self, agent: str | None = None) -> tuple[str, ...]:
        """Deny-by-default allowlist of env names for one agent.

        Mirrors the plugin registry: aliases are normalised to the canonical
        agent name, and the credential variable the registry maps for that
        agent is always added — so an external plugin declaring
        ``api_key_env`` keeps working without core-code changes.

        Args:
            agent: Agent name/alias. None = this config's ``agent``.

        Returns:
            Exact names and ``*``-suffixed prefixes.
        """
        canonical = _canonical_agent_name(agent or self.agent)
        names: list[str] = [
            *BASE_ENV_ALLOWLIST,
            *SHARED_ENV_ALLOWLIST,
            *ADAPTER_ENV_ALLOWLIST.get(canonical, ()),
        ]
        try:
            from ultimate_agents.agent.registry import api_key_env_for

            key_env = api_key_env_for(canonical)
        except Exception:  # pragma: no cover - registry is always importable
            key_env = None
        if key_env and key_env not in names:
            names.append(key_env)
        names.extend(self.env_extra_names())
        return tuple(names)

    def build_child_env(
        self,
        host_env: Any,
        overlay: Any = None,
        agent: str | None = None,
    ) -> dict[str, str]:
        """Build the environment for one agent subprocess.

        Only allowlisted names survive from ``host_env``; ``overlay`` (the
        per-request ``env_vars`` built by the adapter) is applied on top and
        may add or override child values.

        The overlay is deliberately **not** a bypass: it can introduce names
        the caller chose explicitly (an injected API key, a temp GROK_HOME),
        but it can never make the rest of the host environment come along —
        the base is already filtered.

        Args:
            host_env: Host environment mapping (``os.environ``).
            overlay: Per-request env vars applied on top (may be None).
            agent: Agent name/alias for the per-adapter extension list.

        Returns:
            The filtered child environment.
        """
        allow = self.child_env_allowlist(agent)
        exact = {name.upper() for name in allow if not name.endswith("*")}
        prefixes = tuple(name.upper()[:-1] for name in allow if name.endswith("*"))

        # Known host-infrastructure secrets under the UC_* namespace must never
        # inherit automatically into untrusted agent subprocesses (explicit
        # adapter overlays may still supply a short-lived broker lease).
        host_only_uc_secrets = frozenset(
            {
                "UC_GIT_TOKEN",
                "UC_DATABASE_URL",
                "UC_PG_URL",
                "UC_POSTGRES_URL",
                "UC_DASHBOARD_TOKEN",
                "UC_GITHUB_WEBHOOK_SECRET",
                "UC_VOYAGE_API_KEY",
                "UC_QDRANT_API_KEY",
                "UC_QDRANT_URL",
                "UC_NATS_URL",
                "UC_CREDENTIAL_LEASE",
            }
        )
        overlay_dict = dict(overlay) if overlay else {}
        overlay_upper = {k.upper(): v for k, v in overlay_dict.items()}
        broker_active = bool(
            str(overlay_upper.get("UC_CREDENTIAL_LEASE", "")).strip()
            and str(overlay_upper.get("UC_CREDENTIAL_BROKER", "")).strip()
        )
        raw_provider_keys = frozenset(
            {
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "XAI_API_KEY",
                "GROK_API_KEY",
                "DEEPSEEK_API_KEY",
            }
        )

        env: dict[str, str] = {}
        for key, value in dict(host_env).items():
            upper = key.upper()
            if upper in host_only_uc_secrets:
                continue
            if broker_active and upper in raw_provider_keys:
                continue
            if upper in exact or (prefixes and upper.startswith(prefixes)):
                env[key] = value
        for key, value in overlay_dict.items():
            env[key] = value
        return env


@dataclass
class SandboxHandle:
    """Handle to a sandbox instance."""

    id: str = ""
    status: str = "ready"
    created_at: int = 0


@dataclass
class ExecResult:
    """Result of executing a command in a sandbox."""

    exit_code: int = -1
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False

    def is_success(self) -> bool:
        """Whether the execution succeeded."""
        return self.exit_code == 0 and not self.timed_out


@dataclass
class AgentOutput:
    """Structured output from an agent adapter."""

    summary: str = ""
    file_changes: list[FileChange] = field(default_factory=list)
    token_usage: TokenUsage | None = None
    success: bool = True
    retryable: bool = True
    cleanup_pending: bool = False
    # Optional structured evidence from a domain execution backend.
    domain_result: dict[str, Any] | None = None
    # Failure context
    stderr_tail: str = ""  # last ~10 lines of stderr (for diagnostics)
    # Bounded output of the most recent failed shell command. Only adapters
    # that execute commands themselves (the local harness) can report this;
    # the SWE-Doctor diagnosis parser consumes it on a failed run.
    test_output: str = ""
    # List of tool call names extracted from the agent output
    tool_calls: list[str] = field(default_factory=list)
    # Exact shell commands reported by an adapter that can observe them (the
    # local harness does).  Acceptance gates use this to distinguish "a test
    # was authored" from "a test command actually ran"; other adapters leave
    # it empty rather than guessing.
    commands_run: list[str] = field(default_factory=list)
    # Per-turn answer likelihoods (geometric mean token probability) for
    # adapters whose provider returns token logprobs.  Only the local harness
    # can populate this today; every other adapter leaves it empty rather than
    # fabricating likelihoods.  TRACE turn credit (#20) consumes it after the
    # worker forwards it as a progress event.
    turn_likelihoods: list[float] = field(default_factory=list)
    # Per-turn generated tokens for TITO export when (and only when) the
    # provider returns stable token ids alongside each log-probability.  A token
    # string alone is not enough: re-tokenizing it with a different tokenizer
    # would fabricate ids.  Adapters that cannot observe ids leave this empty.
    turn_tokens: list[list[dict[str, Any]]] = field(default_factory=list)
    # Provider-reported prompt-cache samples (one per completion) when the
    # provider exposes cached prompt tokens.  These are measurements, not
    # estimates: an empty list means the provider did not report cache usage.
    prefix_cache: list[dict[str, Any]] = field(default_factory=list)
    had_failed_step: bool = False
    failed_file_changes: list[FileChange] = field(default_factory=list)
    # Per-step usage records for a multi-agent workflow (T18 #668).
    #
    # An adapter never sets this: it describes the *chain*, not one adapter's
    # output, so only ``Worker._execute_steps`` populates it — and it does so
    # on the AgentOutput it returns, next to the `file_changes` it already
    # accumulates across the chain for the same reason ("the SubtaskResult
    # reflects every file touched"). Empty on every adapter-produced output and
    # on an output whose caller collected nothing.
    step_usages: list[StepUsage] = field(default_factory=list)


@dataclass
class TokenUsage:
    """Token usage from an LLM API call."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_cost_usd: float | None = None
    # Which adapter parsed this out of the agent's stdout. The adapter is the
    # only party that statically knows its own identity at the parse site, so
    # it stamps it there. (Rust's counterpart takes `source` as a parameter
    # instead — its `TokenUsage` has no live producer left to fill a field.)
    source: str | None = None


def subtask_usage_from_token_usage(
    usage: TokenUsage | None,
    source: str | None = None,
) -> SubtaskUsage | None:
    """Convert adapter-side ``TokenUsage`` into the shared report type (T15 #660).

    Mirror of ``uc_engine::sandbox::subtask_usage_from_token_usage``. This is
    the **wiring point** between "the adapter parsed a number" and "the report
    contract carries it": the two hops that kept ``execution_events.cost`` /
    ``tokens`` NULL were (1) ``SubtaskResult`` having nowhere to put usage, and
    (2) the only INSERT never binding the columns. T15 closed both.

    Returns ``None`` for an absent block — "not reported", which the gateway
    must keep distinct from zero. An all-zero block that *was* produced stays a
    real measurement: ``TokenUsage`` defaults its sub-fields to ``0`` rather
    than ``None``, so a partial report is indistinguishable from a zero one at
    this layer (fidelity note also recorded on the Rust helper). What this
    function must never do is invent a block no adapter produced.

    ``source`` names the adapter; it falls back to whatever the parse site
    stamped on ``usage.source``.
    """
    if usage is None:
        return None
    return SubtaskUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        total_cost_usd=usage.total_cost_usd,
        source=source or usage.source,
    )


def _kill_process_tree(proc: Any) -> None:
    """Kill a subprocess and everything it spawned.

    T7 #643 cooperative cancel: the agent CLI spawns tool subprocesses, so
    killing only the direct child orphans the rest of the tree. Spawns use
    ``start_new_session`` on POSIX, making the child a group leader — one
    ``killpg`` reaps it. Windows has no process groups, but it does have tree
    termination (``taskkill /T``); without it a timed-out agent left its tool
    subprocesses running, which is the orphan class this helper exists to
    prevent — and the very reason a timed-out slot stayed busy.
    """
    import os
    import signal
    import subprocess

    if proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    elif os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


class SandboxManager:
    """Manages sandbox creation, execution, and cleanup.

    Provides a high-level interface for:
    - Acquiring sandbox instances from a pool
    - Executing agent commands in sandboxes
    - Tracking file changes via git diff
    - Releasing sandboxes back to the pool

    Usage:
        config = SandboxConfig(
            agent="grok-build",
            project_path="/path/to/project",
            api_key="xai-...",
        )
        manager = SandboxManager(config)
        output = await manager.execute("Fix the bug in main.rs")
    """

    def __init__(
        self,
        config: SandboxConfig,
        engine: Any = None,
    ):
        """Initialize the SandboxManager.

        Args:
            config: Sandbox configuration.
            engine: Optional engine instance for Rust-backed execution.
        """
        self.config = config
        self.engine = engine
        # T16 — register Restricted allowlist-preflight applicator (used only
        # when UC_NETWORK_MODE_ENFORCE is on and network=restricted). Empty
        # allowlist / missing intended hosts still fail closed. NATS/Gateway
        # are not on the child allowlist requirement.
        set_restricted_applicator(plan_restricted_allowlist)
        # T11 #653 — surface the env allowlist escape hatch at startup: an
        # operator widening the list should see it in the logs every run
        # (the widening is otherwise invisible and permanent).
        extra_names = config.env_extra_names()
        if extra_names:
            logger.info(
                "Sandbox env allowlist extended by %s: %s",
                ENV_EXTRA_ENV_VAR,
                ", ".join(extra_names),
            )
        self._pool: list[SandboxHandle] = []
        self._active: dict[str, SandboxHandle] = {}
        self._adapter = self._create_adapter(config.agent)
        # T7 #643 — live agent subprocesses keyed by (task_id, node_id) so
        # the cooperative-cancel control events can kill the right process
        # group. Registered by _execute_subprocess when the request carries
        # a cancel_key; popped when the process settles.
        self._active_procs: dict[tuple[str, str], Any] = {}
        self._cancel_files: dict[tuple[str, str], str] = {}
        self._stopping: dict[int, Any] = {}
        self._process_trees: dict[int, Any] = {}

    def _create_adapter(self, agent: str) -> AgentAdapter:
        """Create an agent adapter via the plugin registry."""
        return create_adapter(agent)

    def kill_group(self, cancel_key: tuple[str, str]) -> bool:
        """T7 #643 cooperative cancel: kill the agent subprocess group
        registered under (task_id, node_id).

        Returns True when a live process was found and killed. A late result
        from the killed execution stays fenced on the graph plane
        (commit_once), so it can never commit.
        """
        proc = self._active_procs.pop(cancel_key, None)
        if proc is None:
            return False
        killed = proc.returncode is None
        cancel_file = self._cancel_files.get(cancel_key)
        if cancel_file:
            self._start_stopping(proc, cancel_file, self._process_trees.get(proc.pid))
        else:
            _kill_process_tree(proc)
        return killed

    def _start_stopping(self, proc: Any, cancel_file: str | None, tree: Any = None) -> Any:
        """Give domain runners a bounded chance to stop remote work and roll back."""
        import asyncio
        from pathlib import Path

        pending = self._stopping.get(proc.pid)
        if pending is not None:
            return pending

        async def stop() -> None:
            try:
                if cancel_file and proc.returncode is None:
                    Path(cancel_file).touch()
                    try:
                        await asyncio.wait_for(proc.wait(), INFERENCE_CANCEL_GRACE_SECONDS)
                        return
                    except asyncio.TimeoutError:
                        logger.error("Inference cancellation grace expired; forcing termination")
                if tree is not None:
                    tree.close()
                else:
                    _kill_process_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), 2)
                except asyncio.TimeoutError:
                    logger.error("Subprocess did not settle after forced termination")
            finally:
                self._stopping.pop(proc.pid, None)

        pending = asyncio.create_task(stop())
        self._stopping[proc.pid] = pending
        return pending

    async def acquire(self) -> SandboxHandle:
        """Acquire a sandbox instance from the pool or create a new one.

        Returns:
            SandboxHandle for the acquired instance.
        """
        # Try to take from pool
        if self._pool:
            handle = self._pool.pop()
            handle.status = "busy"
            self._active[handle.id] = handle
            return handle

        # Create a new sandbox
        if self.engine is not None and hasattr(self.engine, "create_sandbox"):
            config_dict = self.config.to_engine_config()
            handle_dict = self.engine.create_sandbox(**config_dict)
            handle = SandboxHandle(
                id=handle_dict.get("id", ""),
                status=handle_dict.get("status", "busy"),
                created_at=handle_dict.get("created_at", 0),
            )
        else:
            # Pure Python fallback: create a pseudo-handle
            import uuid

            handle = SandboxHandle(
                id=str(uuid.uuid4()),
                status="busy",
                created_at=0,
            )

        self._active[handle.id] = handle
        return handle

    async def execute(
        self,
        prompt: str,
        working_dir: str | None = None,
        on_stdout_line: Any | None = None,
        subtask_config: dict[str, Any] | None = None,
        agent: str | None = None,
        cancel_key: tuple[str, str] | None = None,
    ) -> AgentOutput:
        """Execute an agent prompt in a sandbox.

        Args:
            prompt: The prompt/instruction for the agent.
            working_dir: Working directory (defaults to config.project_path).
            on_stdout_line: Optional async callback ``async (line: str) -> None``
                called for each stdout line during execution. Used for real-time
                streaming of tool_call/file_modified events to TUI/Dashboard.
            subtask_config: Per-subtask agent config overrides (tools, mcp, etc.)
            agent: Override the agent adapter for this call (e.g. "codex" while
                the manager's default is "grok-build"). Used by multi-step
                workflows where each step may run a different agent. None = use
                the manager's configured adapter (default behavior).
            cancel_key: Optional (task_id, node_id) identity for the T7
                cooperative-cancel registry — makes the spawned subprocess
                group killable by kill_group() while it runs.

        Returns:
            AgentOutput with summary, file changes, and success status.
        """
        handle = await self.acquire()
        wd = working_dir or self.config.working_dir or self.config.project_path
        temp_files: list[str] = []

        # ponytail: per-call adapter override for multi-step workflows; falls
        # back to the manager's default adapter when not specified.
        adapter = self._create_adapter(agent) if agent else self._adapter

        try:
            # Create baseline for file tracking
            if self.engine is not None and hasattr(self.engine, "create_baseline"):
                await self.engine.create_baseline(wd)

            # Build and execute the agent command
            exec_request = adapter.build_request(
                prompt,
                wd,
                self.config,
                subtask_config=subtask_config,
            )
            temp_files = exec_request.pop("_temp_files", [])
            cancel_file = exec_request.pop("_cancel_file", None)

            # T15 / T17 / D8 — when NetworkMode or Landlock enforce is on,
            # never bypass Python spawn via engine.execute_in_sandbox: Rust
            # SubprocessSandbox does not apply those isolations (would
            # silently run Full / unrestricted FS).
            use_engine_sandbox = (
                not cancel_file
                and self.engine is not None
                and hasattr(self.engine, "execute_in_sandbox")
                and not network_mode_enforce_enabled()
                and not landlock_enforce_enabled()
            )
            if use_engine_sandbox:
                result_dict = await self.engine.execute_in_sandbox(
                    handle_id=handle.id,
                    **exec_request,
                )
                result = ExecResult(
                    exit_code=result_dict.get("exit_code", -1),
                    stdout=result_dict.get("stdout", ""),
                    stderr=result_dict.get("stderr", ""),
                    duration_ms=result_dict.get("duration_ms", 0),
                    timed_out=result_dict.get("timed_out", False),
                )
            else:
                # Pure Python fallback: run subprocess with streaming.
                # T11 #653 — the adapter that built the request is the
                # authoritative agent identity (covers per-call overrides and
                # alias normalisation).
                exec_request["cancel_key"] = cancel_key
                exec_request["_cancel_file"] = cancel_file
                result = await self._execute_subprocess(
                    exec_request,
                    on_stdout_line=on_stdout_line,
                    agent=adapter.name(),
                )

            # Parse output
            output = adapter.parse_output(result)

            # Attach stderr tail for failure diagnostics
            if result.stderr and not output.success:
                lines = result.stderr.rstrip().splitlines()
                output.stderr_tail = "\n".join(lines[-10:])

            # Get file changes via git diff (if baseline was created)
            if self.engine is not None and hasattr(self.engine, "get_changes_and_reset"):
                changes = await self.engine.get_changes_and_reset(wd)
                if changes:
                    output.file_changes = changes

            return output

        except Exception as e:
            logger.error("Sandbox execution failed: %s", e, exc_info=True)
            return AgentOutput(
                summary=f"Sandbox execution error: {e}",
                success=False,
            )

        finally:
            # Clean up temp files/directories (inline MCP configs, agent config).
            for path in temp_files:
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.unlink(path)
                except OSError:
                    pass
            await self.release(handle)

    async def release(self, handle: SandboxHandle) -> None:
        """Release a sandbox back to the pool.

        Args:
            handle: The sandbox handle to release.
        """
        self._active.pop(handle.id, None)
        handle.status = "ready"

        # Keep in pool if below warm size; only stop handles we actually discard
        if len(self._pool) < self.config.warm_pool_size:
            self._pool.append(handle)
        elif self.engine is not None and hasattr(self.engine, "stop_sandbox"):
            try:
                await self.engine.stop_sandbox(handle_id=handle.id)
            except Exception:
                logger.debug("Failed to stop sandbox %s", handle.id)

    async def warm_up(self) -> None:
        """Pre-warm sandbox instances for fast allocation."""
        while len(self._pool) < self.config.warm_pool_size:
            try:
                handle = await self.acquire()
                await self.release(handle)
            except Exception as e:
                logger.warning("Failed to warm up sandbox: %s", e)
                break

    async def execute_decompose(
        self,
        request: dict[str, Any],
        agent: str | None = None,
    ) -> ExecResult:
        """Execute a decomposition request as a subprocess.

        Unlike ``execute()``, this does NOT acquire/release a sandbox
        handle or track file changes — decomposition is read-only and
        doesn't need baseline tracking.  Use this for task decomposition
        prompts; use ``execute()`` for coding tasks that modify files.

        Args:
            request: Execution request dict with command, args, etc.
                Typically built by ``DecomposeAdapter.build_request()``.
            agent: T11 #653 — optional agent identity for the env allowlist;
                None falls back to ``request["agent"]`` (set by
                DecomposeAdapter) and then to the configured agent.

        Returns:
            ExecResult with the process output.
        """
        return await self._execute_subprocess(request, agent=agent)

    async def _execute_subprocess(
        self,
        request: dict[str, Any],
        on_stdout_line: Any | None = None,
        agent: str | None = None,
    ) -> ExecResult:
        """Execute a command as a subprocess with optional stdout streaming.

        Args:
            request: Execution request dict with command, args, etc.
            on_stdout_line: Optional async callback ``async (line: str) -> None``
                called for each stdout line during execution.
            agent: T11 #653 — agent identity selecting the env allowlist.
                Resolution order: this argument, then ``request["agent"]``
                (set by adapters reached without an adapter instance, e.g.
                DecomposeAdapter), then ``self.config.agent``.

        Returns:
            ExecResult with the process output.
        """
        import asyncio
        import os
        import time

        command = request.get("command", "")
        args = request.get("args", [])
        timeout_secs = request.get("timeout_secs", self.config.max_cpu_seconds)
        env_vars = request.get("env_vars", {})
        working_dir = request.get("working_dir", self.config.project_path)
        # T7 #643 — (task_id, node_id) identity for the cancel registry.
        cancel_key: tuple[str, str] | None = request.get("cancel_key")
        cancel_file: str | None = request.get("_cancel_file")
        # T11 #653 — agent identity for the env allowlist.
        agent_name: str = agent or request.get("agent") or self.config.agent

        # Log the command being executed (truncate long prompts)
        display_args = []
        for a in args:
            if len(a) > 200:
                display_args.append(a[:200] + "...")
            else:
                display_args.append(a)
        logger.info(
            "Sandbox subprocess: %s %s (timeout=%ds, cwd=%s)",
            command,
            " ".join(display_args),
            timeout_secs,
            working_dir,
        )

        # T11 #653 — deny-by-default allowlist. This is the single choke
        # point for every agent subprocess (execute(), execute_decompose(),
        # all adapters, streaming and non-streaming), so filtering here is
        # enough: the adapter's env_vars overlay still adds/overrides child
        # values, but the host environment outside the allowlist stays out.
        env = self.config.build_child_env(os.environ, env_vars, agent=agent_name)

        # T15 + T17 / D8 — child-only isolation at spawn. Plan both first
        # (fail closed before any wrap). Apply Landlock **inner**, then
        # NetworkMode **outer**: Landlock sets PR_SET_NO_NEW_PRIVS, which
        # breaks a subsequent ``unshare --map-root-user`` uid_map write.
        # Final shape when both active:
        #   unshare … -- python landlock.py … -- <agent>
        # Worker NATS/Gateway sockets are never wrapped.
        try:
            net_plan = plan_network_mode(self.config.network)
        except NetworkModeError as exc:
            logger.error("NetworkMode enforce refused spawn: %s", exc)
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                duration_ms=0,
                timed_out=False,
            )
        except ValueError as exc:
            logger.error("Invalid SandboxConfig.network: %s", exc)
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                duration_ms=0,
                timed_out=False,
            )
        try:
            ll_plan = plan_landlock(working_dir, environ=env)
        except LandlockError as exc:
            logger.error("Landlock enforce refused spawn: %s", exc)
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                duration_ms=0,
                timed_out=False,
            )
        if net_plan.argv_prefix:
            logger.info(
                "NetworkMode enforce: mode=%s backend=%s prefix=%s",
                net_plan.mode,
                net_plan.backend,
                " ".join(net_plan.argv_prefix),
            )
        elif net_plan.backend not in ("noop",):
            # T16 allowlist_preflight: honest log that policy passed with no
            # kernel selective-egress wrap.
            logger.info(
                "NetworkMode enforce: mode=%s backend=%s "
                "(no argv wrap; policy preflight only)",
                net_plan.mode,
                net_plan.backend,
            )
        if ll_plan.argv_prefix:
            logger.info(
                "Landlock enforce: backend=%s prefix=%s",
                ll_plan.backend,
                " ".join(ll_plan.argv_prefix[:6])
                + (" …" if len(ll_plan.argv_prefix) > 6 else ""),
            )
        # Inner Landlock, then outer NetworkMode (unshare before NNP).
        command, args = apply_landlock_argv(command, list(args), ll_plan)
        command, args = apply_network_argv(command, list(args), net_plan)

        proc = None
        tree = None
        stderr_task = None
        stream_limit = _stream_limit_bytes()
        try:
            start = time.monotonic()
            if cancel_file:
                from ultimate_agents.inference.process import spawn_command

                proc, tree = await spawn_command(
                    [command, *args],
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=working_dir,
                    env=env,
                    limit=stream_limit,
                )
                self._process_trees[proc.pid] = tree
            else:
                proc = await asyncio.create_subprocess_exec(
                    command,
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=working_dir,
                    env=env,
                    limit=stream_limit,
                    # T7 #643 — own process group on POSIX so a cooperative
                    # cancel can kill the agent AND its children (the coding
                    # CLI spawns tool subprocesses) with one killpg. Windows
                    # has no process groups; the single-process kill in the
                    # cancel path is the documented fallback.
                    start_new_session=(os.name == "posix"),
                )
            if cancel_key is not None:
                self._active_procs[cancel_key] = proc
                if cancel_file:
                    self._cancel_files[cancel_key] = cancel_file

            try:
                # Stream stdout line-by-line if callback provided
                if on_stdout_line is not None and proc.stdout is not None:
                    stdout_lines: list[str] = []
                    stdout_bytes_kept = 0
                    stdout_truncated = False
                    stderr_chunks: list[bytes] = []
                    stderr_bytes_kept = 0

                    async def _read_stderr() -> bytes:
                        """Read stderr in background (bounded in memory, drained to EOF)."""
                        nonlocal stderr_bytes_kept
                        if proc.stderr is None:
                            return b""
                        while True:
                            chunk = await proc.stderr.read(4096)
                            if not chunk:
                                break
                            remaining_cap = stream_limit - stderr_bytes_kept
                            if remaining_cap > 0:
                                piece = chunk[:remaining_cap]
                                stderr_chunks.append(piece)
                                stderr_bytes_kept += len(piece)
                        return b"".join(stderr_chunks)

                    stderr_task = asyncio.create_task(_read_stderr())

                    # `timeout_secs` is the whole command's budget, exactly as the
                    # non-streaming path applies it to `communicate()`. Waiting that
                    # long *per line* made the limit an idle timeout: a command that
                    # keeps printing reset the clock on every line and ran forever,
                    # holding the worker slot the budget exists to bound.
                    deadline = start + timeout_secs
                    try:
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise asyncio.TimeoutError
                            line_bytes = await asyncio.wait_for(
                                proc.stdout.readline(),
                                timeout=remaining,
                            )
                            if not line_bytes:
                                break
                            line = line_bytes.decode("utf-8", errors="replace").rstrip("\n\r")
                            if not stdout_truncated:
                                next_size = stdout_bytes_kept + len(line_bytes)
                                if next_size <= stream_limit:
                                    stdout_lines.append(line)
                                    stdout_bytes_kept = next_size
                                else:
                                    stdout_truncated = True
                            # Emit streaming event
                            try:
                                await on_stdout_line(line)
                            except Exception:
                                logger.debug("stdout_line callback error", exc_info=True)
                    except asyncio.TimeoutError:
                        await asyncio.shield(self._start_stopping(proc, cancel_file, tree))
                        stderr_task.cancel()
                        elapsed = time.monotonic() - start
                        logger.error("Sandbox subprocess timed out during streaming")
                        return ExecResult(
                            exit_code=-1,
                            stdout="\n".join(stdout_lines),
                            stderr=f"Command timed out after {timeout_secs}s",
                            duration_ms=int(elapsed * 1000),
                            timed_out=True,
                        )

                    await proc.wait()
                    try:
                        await stderr_task
                    except Exception:  # best-effort: stderr drain is diagnostics only
                        pass

                    elapsed = time.monotonic() - start
                    stderr_bytes = b"".join(stderr_chunks) if stderr_chunks else b""

                    result = ExecResult(
                        exit_code=proc.returncode if proc.returncode is not None else -1,
                        stdout="\n".join(stdout_lines),
                        stderr=stderr_bytes.decode("utf-8", errors="replace"),
                        duration_ms=int(elapsed * 1000),
                        timed_out=False,
                    )
                else:
                    # No streaming callback — use original communicate() path
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(),
                        timeout=timeout_secs,
                    )
                    elapsed = time.monotonic() - start

                    result = ExecResult(
                        exit_code=proc.returncode if proc.returncode is not None else -1,
                        stdout=stdout.decode("utf-8", errors="replace"),
                        stderr=stderr.decode("utf-8", errors="replace"),
                        duration_ms=int(elapsed * 1000),
                        timed_out=False,
                    )

                logger.info(
                    "Sandbox subprocess completed: exit=%d, time=%.1fs, stdout=%dB, stderr=%dB",
                    result.exit_code,
                    elapsed,
                    len(result.stdout),
                    len(result.stderr),
                )
                if result.exit_code != 0:
                    logger.warning(
                        "Sandbox subprocess stderr: %s",
                        result.stderr[:500] if result.stderr else "(empty)",
                    )
                return result

            except asyncio.TimeoutError:
                elapsed = time.monotonic() - start
                await asyncio.shield(self._start_stopping(proc, cancel_file, tree))
                logger.error(
                    "Sandbox subprocess timed out after %.1fs (limit=%ds)",
                    elapsed,
                    timeout_secs,
                )
                return ExecResult(
                    exit_code=-1,
                    stdout="",
                    stderr=f"Command timed out after {timeout_secs}s",
                    duration_ms=int(elapsed * 1000),
                    timed_out=True,
                )

        except Exception as e:
            logger.error("Sandbox subprocess failed: %s", e, exc_info=True)
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr=str(e),
                duration_ms=0,
                timed_out=False,
            )
        finally:
            # Cancellation safety: if the outer wait_for (worker.execute_subtask
            # timeout) cancels this coroutine, CancelledError propagates without
            # hitting any TimeoutError handler above (it's BaseException, not
            # Exception). Without this, the OS subprocess (the coding agent)
            # keeps running as an orphan — consuming CPU/memory and eventually
            # OOM-killing the worker (an OMP session-interruption cause).
            if cancel_key is not None:
                registered = self._active_procs.get(cancel_key)
                if registered is proc:
                    self._active_procs.pop(cancel_key, None)
                if registered is proc or (
                    registered is None and self._cancel_files.get(cancel_key) == cancel_file
                ):
                    self._cancel_files.pop(cancel_key, None)
            if proc is not None and proc.returncode is None:
                await asyncio.shield(self._start_stopping(proc, cancel_file, tree))
            if tree is not None:
                self._process_trees.pop(proc.pid, None)
                tree.close()
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)


class AgentAdapter(ABC):
    """Base class for agent adapters."""

    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def parse_output(self, result: ExecResult) -> AgentOutput: ...


class DecomposeAdapter(AgentAdapter):
    """Adapter for using Claude Code CLI for task decomposition.

    Unlike ClaudeCodeAdapter (which executes coding subtasks with many turns),
    this adapter is optimized for decomposition: single-turn, strict JSON output.
    """

    def name(self) -> str:
        return "claude-code-decompose"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        timeout = min(config.max_cpu_seconds, 300)
        env_vars = config._build_env_vars()
        # Decomposition remains Claude-specific for backward compatibility;
        # the coding-agent default does not change its API-key contract.
        if config.api_key:
            env_vars.setdefault("ANTHROPIC_API_KEY", config.api_key)
        logger.info(
            "DecomposeAdapter: building request (timeout=%ds, cwd=%s, prompt_len=%d)",
            timeout,
            working_dir,
            len(prompt),
        )
        return {
            "command": "claude",
            "args": [
                "-p",
                prompt,
                "--output-format",
                "json",
                "--max-turns",
                "1",
                "--dangerously-skip-permissions",
            ],
            "timeout_secs": timeout,
            "working_dir": working_dir,
            "env_vars": env_vars,
            # T11 #653 — decomposition runs through _execute_subprocess only
            # (never the engine branch), so the request can carry the agent
            # identity itself: execute_decompose() holds no adapter instance
            # and would otherwise fall back to the config's coding agent and
            # pick the wrong env allowlist.
            "agent": self.name(),
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        """Parse Claude Code decomposition output into a summary.

        The actual Subtask list is extracted by
        ``parse_decomposition_output()`` which is called separately
        by the Orchestrator.
        """
        if result.timed_out:
            logger.error(
                "DecomposeAdapter: timed out after %dms",
                result.duration_ms,
            )
            return AgentOutput(
                summary=f"Task decomposition timed out after {result.duration_ms}ms",
                success=False,
            )

        if result.exit_code != 0:
            logger.error(
                "DecomposeAdapter: exit=%d, stderr=%s",
                result.exit_code,
                result.stderr[:500],
            )
            return AgentOutput(
                summary=f"Decomposition failed (exit {result.exit_code}): {result.stderr[:200]}",
                success=False,
            )

        output = result.stdout.strip()
        logger.info(
            "DecomposeAdapter: success, stdout_len=%d, duration=%dms",
            len(output),
            result.duration_ms,
        )
        logger.debug("DecomposeAdapter raw output: %s", output[:2000])
        return AgentOutput(
            summary=truncate_str(output, 1000) if output else "Decomposition completed",
            success=True,
        )


def truncate_str(s: str, max_len: int) -> str:
    """Truncate a string to max_len with ellipsis."""
    if len(s) <= max_len:
        return s
    return s[: max_len - 3] + "..."


def parse_decomposition_output(raw_stdout: str) -> list[dict[str, Any]]:
    """Parse Claude Code JSON output into a list of subtask dicts.

    Accepts the raw stdout from a ``DecomposeAdapter`` invocation and
    extracts the JSON array of subtask objects.  Handles common
    wrapping patterns (markdown code blocks, nested ``result`` key).

    Returns:
        List of dicts with keys: description, depends_on, file_constraints,
        expected_output.
    """
    import json

    text = raw_stdout.strip()
    logger.info("parse_decomposition_output: input length=%d", len(text))

    # The Claude Code JSON output may wrap the actual content in a
    # top-level object like {"type": "result", "result": "..."} or
    # {"result": "..."}.
    try:
        outer = json.loads(text)
        if isinstance(outer, dict):
            # Extract the text content from the response envelope
            if "result" in outer and isinstance(outer["result"], str):
                text = outer["result"]
                logger.info(
                    "parse_decomposition_output: extracted 'result' key (len=%d)",
                    len(text),
                )
    except json.JSONDecodeError:
        pass  # Not wrapped — proceed with raw text

    # Strip markdown code fences if present
    if "```" in text:
        lines = text.split("\n")
        json_lines: list[str] = []
        in_block = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("```"):
                in_block = not in_block
                continue
            if in_block:
                json_lines.append(line)
        text = "\n".join(json_lines)
        logger.info(
            "parse_decomposition_output: stripped markdown fences, remaining len=%d",
            len(text),
        )

    try:
        items = json.loads(text)
    except json.JSONDecodeError as e:
        logger.error(
            "Failed to parse decomposition JSON: %s\nText preview: %s",
            e,
            text[:1000],
        )
        logger.debug("Full raw output: %s", raw_stdout[:2000])
        raise ValueError(f"Failed to parse decomposition output: {e}") from e

    if not isinstance(items, list):
        logger.error("Decomposition output is not a JSON array: %s", type(items).__name__)
        raise ValueError(f"Expected JSON array, got {type(items).__name__}")

    logger.info("parse_decomposition_output: parsed %d subtasks", len(items))
    return items


def _merge_agent_config(
    config: SandboxConfig,
    subtask_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge SandboxConfig agent fields with per-subtask overrides.

    Subtask-level values take precedence. Lists (tools, allowed_tools, etc.)
    are replaced, not merged — subtask config defines the full set.
    """
    result: dict[str, Any] = {}
    for key in (
        "tools",
        "allowed_tools",
        "disallowed_tools",
        "mcp_configs",
        "append_system_prompt",
        "agent_name",
        "agents_json",
    ):
        val = getattr(config, key, None)
        if val is not None:
            result[key] = val
    # Subtask overrides take precedence
    if subtask_config:
        result.update(subtask_config)
    return result


def _resolve_mcp_configs(
    mcp_configs: list[str | dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Resolve MCP configs: file paths pass through, inline JSON writes temp files.

    Returns (resolved_paths, temp_file_paths) — caller must clean up temp_file_paths.
    ponytail: temp files per-execution — upgrade path is a shared cache keyed by content hash.
    """
    resolved: list[str] = []
    temp_paths: list[str] = []
    for entry in mcp_configs:
        if isinstance(entry, dict):
            # Inline MCP config — write to temp file
            content = json.dumps({"mcpServers": entry}, indent=2)
            fd, path = tempfile.mkstemp(suffix=".mcp.json", prefix="uc-mcp-")
            with os.fdopen(fd, "w") as f:
                f.write(content)
            resolved.append(path)
            temp_paths.append(path)
        elif isinstance(entry, str):
            resolved.append(entry)
        else:
            logger.warning("Skipping invalid mcp_config entry: %r", entry)
    return resolved, temp_paths


def _codex_mcp_server_toml(name: str, cfg: dict[str, Any]) -> str:
    """Convert a single MCP server config dict to Codex config.toml section.

    Handles both stdio and streamable-http transports.
    ponytail: minimal toml — only command/args/url, no OAuth or per-tool overrides.
    """

    def _toml_escape(s: Any) -> str:
        """Escape a string for TOML double-quoted value."""
        return (
            str(s)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "\\r")
            .replace("\n", "\\n")
        )

    lines = [f'[mcp_servers."{_toml_escape(name)}"]']
    if "url" in cfg:
        lines.append(f'url = "{_toml_escape(cfg["url"])}"')
        if "bearer_token_env_var" in cfg:
            lines.append(f'bearer_token_env_var = "{_toml_escape(cfg["bearer_token_env_var"])}"')
    else:
        # stdio transport
        if "command" in cfg:
            lines.append(f'command = "{_toml_escape(cfg["command"])}"')
        if "args" in cfg:
            args_str = ", ".join(f'"{_toml_escape(a)}"' for a in cfg["args"])
            lines.append(f"args = [{args_str}]")
        if "env" in cfg and isinstance(cfg["env"], dict):
            env_pairs = ", ".join(
                f'{json.dumps(str(k), ensure_ascii=False)} = "{_toml_escape(v)}"'
                for k, v in cfg["env"].items()
            )
            lines.append(f"env = {{{env_pairs}}}")
    if "enabled_tools" in cfg:
        tools_str = ", ".join(f'"{_toml_escape(t)}"' for t in cfg["enabled_tools"])
        lines.append(f"enabled_tools = [{tools_str}]")
    if "disabled_tools" in cfg:
        tools_str = ", ".join(f'"{_toml_escape(t)}"' for t in cfg["disabled_tools"])
        lines.append(f"disabled_tools = [{tools_str}]")
    return "\n".join(lines)


def _grok_toml_value(value: Any) -> str:
    """Serialize the small set of TOML values used by Grok MCP configs."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_grok_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        pairs = [
            f"{json.dumps(str(key), ensure_ascii=False)} = {_grok_toml_value(item)}"
            for key, item in value.items()
        ]
        return "{ " + ", ".join(pairs) + " }"
    return json.dumps(str(value), ensure_ascii=False)


def _grok_mcp_server_toml(name: str, cfg: dict[str, Any]) -> str:
    """Convert an MCP server mapping to Grok Build's TOML configuration."""
    lines = [
        f"[mcp_servers.{json.dumps(str(name), ensure_ascii=False)}]",
    ]
    # These keys are shared by the Claude/Cursor MCP JSON shape and Grok's
    # native TOML shape. Keeping the translation explicit prevents arbitrary
    # user input from becoming a TOML table/key.
    for key in (
        "command",
        "args",
        "env",
        "url",
        "headers",
        "bearer_token_env_var",
        "enabled_tools",
        "disabled_tools",
        "enabled",
        "startup_timeout_sec",
        "tool_timeout_sec",
    ):
        if key in cfg:
            lines.append(f"{key} = {_grok_toml_value(cfg[key])}")
    return "\n".join(lines)


def _grok_mcp_config_toml(
    mcp_configs: list[str | dict[str, Any]],
) -> str:
    """Load MCP JSON entries and return a Grok ``config.toml`` fragment."""
    sections: list[str] = []
    for entry in mcp_configs:
        data: Any = entry
        if isinstance(entry, str):
            if not os.path.isfile(entry):
                logger.warning("Grok MCP config does not exist: %s", entry)
                continue
            try:
                with open(entry, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to read Grok MCP config %s: %s", entry, exc)
                continue

        if not isinstance(data, dict):
            logger.warning("Skipping invalid Grok MCP config entry: %r", entry)
            continue

        # Accept native project mappings as well as the common JSON formats.
        servers = data.get(
            "mcpServers",
            data.get("mcp_servers", data.get("servers", data)),
        )
        if not isinstance(servers, dict):
            logger.warning("Skipping Grok MCP config without server mappings: %r", entry)
            continue
        for name, server_cfg in servers.items():
            if isinstance(server_cfg, dict):
                sections.append(_grok_mcp_server_toml(str(name), server_cfg))
            else:
                logger.warning("Skipping invalid Grok MCP server %s", name)

    return "\n\n".join(sections) + ("\n" if sections else "")


def _grok_tool_name(value: Any) -> str | None:
    """Extract a tool name from a Grok streaming event, if present."""
    if isinstance(value, dict):
        for key in ("name", "tool_name", "toolName"):
            if isinstance(value.get(key), str) and value[key]:
                return value[key]
        for key in ("tool_call", "toolCall", "tool_use", "toolUse", "function"):
            nested = value.get(key)
            name = _grok_tool_name(nested)
            if name:
                return name
    return None


def _grok_text(value: Any, *, _depth: int = 0) -> str:
    """Extract human-readable text from Grok JSON/streaming-json values."""
    if _depth > 5:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_grok_text(item, _depth=_depth + 1) for item in value]
        return " ".join(part for part in parts if part)
    if not isinstance(value, dict):
        return ""

    for key in (
        "result",
        "output_text",
        "text",
        "summary",
        "response",
        "message",
        "content",
        "output",
    ):
        if key in value:
            text = _grok_text(value[key], _depth=_depth + 1)
            if text:
                return text

    messages = value.get("messages")
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") in (None, "assistant"):
                text = _grok_text(message, _depth=_depth + 1)
                if text:
                    return text
    return ""


def _grok_usage(value: Any, source: str | None = None) -> TokenUsage | None:
    """Extract token usage from a Grok result envelope.

    ``source`` names the adapter that produced the number (T15 #660) so the
    gateway can populate ``usage_source`` instead of guessing; it stays ``None``
    when the caller does not know.
    """
    if not isinstance(value, dict):
        return None
    usage = value.get("usage", value.get("token_usage"))
    if not isinstance(usage, dict):
        return None

    def _int(*keys: str) -> int:
        for key in keys:
            try:
                return int(usage.get(key, 0) or 0)
            except (TypeError, ValueError):
                continue
        return 0

    cost = usage.get("total_cost_usd", usage.get("cost_usd"))
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None
    return TokenUsage(
        input_tokens=_int("input_tokens", "prompt_tokens"),
        output_tokens=_int("output_tokens", "completion_tokens"),
        total_cost_usd=cost,
        source=source,
    )


def _parse_agent_file_changes(output: str) -> list[FileChange]:
    """Parse the conventional Created/Modified/Deleted lines from output."""
    changes: list[FileChange] = []
    change_types = {
        "Created:": ChangeType.CREATED,
        "Modified:": ChangeType.MODIFIED,
        "Deleted:": ChangeType.DELETED,
    }
    for line in output.splitlines():
        trimmed = line.strip()
        for keyword, change_type in change_types.items():
            if trimmed.startswith(keyword):
                path = trimmed[len(keyword) :].strip()
                if path:
                    changes.append(
                        FileChange(
                            file_path=path,
                            change_type=change_type,
                            diff="",
                        )
                    )
                break
    return changes


class GrokBuildAdapter(AgentAdapter):
    """Adapter for the xAI Grok Build terminal coding agent."""

    def name(self) -> str:
        return "grok-build"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = _merge_agent_config(config, subtask_config)
        args = [
            "--no-auto-update",
            "--no-alt-screen",
            "--always-approve",
            "--cwd",
            working_dir,
            "--output-format",
            "streaming-json",
            "-p",
            prompt,
        ]

        if cfg.get("tools"):
            tools = cfg["tools"] if isinstance(cfg["tools"], list) else [cfg["tools"]]
            # Claude-compatible MCP names are mcp__server__tool; Grok names
            # the same tools server__tool.
            normalized = [
                str(tool)[len("mcp__") :] if str(tool).startswith("mcp__") else str(tool)
                for tool in tools
            ]
            args += ["--tools", ",".join(normalized)]
        if cfg.get("allowed_tools"):
            allowed = (
                cfg["allowed_tools"]
                if isinstance(cfg["allowed_tools"], list)
                else [cfg["allowed_tools"]]
            )
            for rule in allowed:
                args += ["--allow", str(rule)]
        if cfg.get("disallowed_tools"):
            denied = (
                cfg["disallowed_tools"]
                if isinstance(cfg["disallowed_tools"], list)
                else [cfg["disallowed_tools"]]
            )
            args += ["--disallowed-tools", ",".join(str(rule) for rule in denied)]
        if cfg.get("append_system_prompt"):
            args += ["--rules", str(cfg["append_system_prompt"])]
        if cfg.get("agent_name"):
            args += ["--agent", str(cfg["agent_name"])]
        if cfg.get("agents_json"):
            agents_json = cfg["agents_json"]
            if not isinstance(agents_json, str):
                agents_json = json.dumps(agents_json, ensure_ascii=False)
            args += ["--agents", agents_json]

        env_vars = config._build_env_vars()
        # A workflow may select Grok for one step while the manager was
        # constructed with another adapter. Preserve the explicit API key in
        # that case without changing the manager-wide environment.
        if config.api_key:
            env_vars.setdefault("XAI_API_KEY", config.api_key)

        temp_files: list[str] = []
        mcp_configs = cfg.get("mcp_configs")
        if mcp_configs:
            mcp_toml = _grok_mcp_config_toml(mcp_configs)
            if mcp_toml:
                grok_home = tempfile.mkdtemp(prefix="uc-grok-")
                source_home = env_vars.get(
                    "GROK_HOME",
                    os.environ.get("GROK_HOME", os.path.expanduser("~/.grok")),
                )
                auth_path = os.path.join(source_home, "auth.json")
                if os.path.isfile(auth_path):
                    try:
                        shutil.copy2(auth_path, os.path.join(grok_home, "auth.json"))
                    except OSError as exc:
                        logger.warning("Could not copy Grok auth cache: %s", exc)
                with open(os.path.join(grok_home, "config.toml"), "w", encoding="utf-8") as f:
                    f.write(mcp_toml)
                env_vars["GROK_HOME"] = grok_home
                temp_files.append(grok_home)

        return {
            "command": "grok",
            "args": args,
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": temp_files,
        }

    @staticmethod
    def _json_events(output: str) -> list[dict[str, Any]]:
        """Decode either a single JSON envelope or newline-delimited events."""
        if not output:
            return []
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict):
                return [parsed]
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            pass

        events: list[dict[str, Any]] = []
        for line in output.splitlines():
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events

    def parse_output(self, result: ExecResult) -> AgentOutput:
        stderr_tail = ""
        if result.stderr:
            stderr_tail = "\n".join(result.stderr.strip().splitlines()[-10:])

        if result.timed_out:
            return AgentOutput(
                summary="Grok Build execution timed out",
                success=False,
                stderr_tail=stderr_tail,
            )
        if result.exit_code != 0:
            return AgentOutput(
                summary=f"Grok Build exited with code {result.exit_code}: {result.stderr[:200]}",
                success=False,
                stderr_tail=stderr_tail,
            )

        output = result.stdout.strip()
        events = self._json_events(output)
        if not events:
            return AgentOutput(
                summary=output[:1000] if output else "Grok Build completed",
                file_changes=_parse_agent_file_changes(output),
                success=True,
                stderr_tail=stderr_tail,
            )

        final_summary = ""
        last_summary = ""
        message_chunks: list[str] = []
        tool_calls: list[str] = []
        token_usage: TokenUsage | None = None
        for event in events:
            event_type = str(event.get("type", event.get("event", event.get("kind", "")))).lower()
            tool_name = _grok_tool_name(event)
            if tool_name and ("tool" in event_type or "call" in event_type):
                tool_calls.append(tool_name)

            usage = _grok_usage(event, source=self.name())
            if usage is not None:
                token_usage = usage

            text = _grok_text(event)
            if not text:
                continue
            if "thought" in event_type or "tool" in event_type:
                continue
            if "chunk" in event_type and "message" in event_type:
                message_chunks.append(text)
            elif event_type in ("result", "final", "completion", "done") or "result" in event:
                final_summary = text
            else:
                last_summary = text

        summary = final_summary or ("".join(message_chunks) if message_chunks else last_summary)
        return AgentOutput(
            summary=truncate_str(summary, 1000) if summary else "Grok Build completed",
            file_changes=_parse_agent_file_changes(output),
            token_usage=token_usage,
            success=True,
            stderr_tail=stderr_tail,
            tool_calls=tool_calls[-5:],
        )


class ClaudeCodeAdapter(AgentAdapter):
    """Adapter for Claude Code CLI."""

    def name(self) -> str:
        return "claude-code"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Merge config-level and subtask-level agent overrides
        cfg = _merge_agent_config(config, subtask_config)

        max_turns = cfg.get("max_turns", 20)
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            logger.warning("Ignoring invalid max_turns=%r; using 20", max_turns)
            max_turns = 20

        args = [
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            # Claude Code requires verbose mode when stream-json is used with
            # --print; without this flag current releases exit before making
            # an API call.
            "--verbose",
            "--max-turns",
            str(max_turns),
            "--dangerously-skip-permissions",
        ]

        temp_files: list[str] = []

        if cfg.get("tools"):
            args += ["--tools"] + cfg["tools"]
        if cfg.get("allowed_tools"):
            args += ["--allowedTools"] + cfg["allowed_tools"]
        if cfg.get("disallowed_tools"):
            args += ["--disallowedTools"] + cfg["disallowed_tools"]
        if cfg.get("mcp_configs"):
            # Resolve inline JSON MCP configs to temp files
            resolved, temps = _resolve_mcp_configs(cfg["mcp_configs"])
            temp_files.extend(temps)
            args += ["--mcp-config"] + resolved
        if cfg.get("append_system_prompt"):
            args += ["--append-system-prompt", cfg["append_system_prompt"]]
        if cfg.get("agent_name"):
            args += ["--agent", cfg["agent_name"]]
        if cfg.get("agents_json"):
            args += ["--agents", cfg["agents_json"]]

        return {
            "command": "claude",
            "args": args,
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": config._build_env_vars(),
            "_temp_files": temp_files,
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        # ponytail: extract last 10 lines of stderr for failure diagnostics
        stderr_tail = ""
        if result.stderr:
            stderr_lines = result.stderr.strip().splitlines()
            stderr_tail = "\n".join(stderr_lines[-10:])

        if result.timed_out:
            return AgentOutput(
                summary="Claude Code execution timed out",
                success=False,
                stderr_tail=stderr_tail,
            )

        if result.exit_code != 0:
            failure_detail = (result.stderr.strip() or result.stdout.strip())[-500:]
            return AgentOutput(
                summary=f"Claude Code exited with code {result.exit_code}: {failure_detail}",
                success=False,
                stderr_tail=stderr_tail or failure_detail,
            )

        import json

        output = result.stdout.strip()

        # ── Try stream-json format (one JSON event per line) ──────
        # When using --output-format stream-json, stdout is a series of
        # newline-delimited JSON events.  The final event has type "result".
        # Earlier events are tool_use / tool_result / assistant messages.
        if output.startswith("{") and "\n{" in output:
            summary = ""
            tool_calls: list[str] = []
            token_usage = None
            stream_is_error = False

            for line in output.splitlines():
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                evt_type = obj.get("type", "")
                if evt_type == "result":
                    if obj.get("is_error") is True:
                        stream_is_error = True
                    summary = str(obj.get("result", ""))[:500]
                    u = obj.get("usage")
                    if isinstance(u, dict):
                        token_usage = TokenUsage(
                            input_tokens=u.get("input_tokens", 0),
                            output_tokens=u.get("output_tokens", 0),
                            total_cost_usd=u.get("total_cost_usd"),
                            source=self.name(),
                        )
                elif evt_type == "assistant":
                    msg_obj = obj.get("message")
                    content = msg_obj.get("content", []) if isinstance(msg_obj, dict) else []
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                tool_calls.append(block.get("name", "unknown"))
                        if not summary:
                            texts = [
                                b.get("text", "")
                                for b in content
                                if isinstance(b, dict) and b.get("type") == "text"
                            ]
                            if texts:
                                summary = " ".join(texts)[:500]

            if not summary:
                summary = "Claude Code failed" if stream_is_error else "Claude Code completed"

            return AgentOutput(
                summary=summary,
                token_usage=token_usage,
                success=not stream_is_error,
                stderr_tail=stderr_tail,
                tool_calls=tool_calls[-5:],
            )

        # ── Try single-JSON format (legacy --output-format json) ───
        try:
            parsed = json.loads(output)
            if not isinstance(parsed, dict):
                return AgentOutput(
                    summary=output[:1000] if output else "Claude Code completed",
                    success=True,
                    stderr_tail=stderr_tail,
                )
            is_error = parsed.get("is_error") is True
            summary = ""
            if "result" in parsed:
                summary = str(parsed["result"])[:500]
            elif "message" in parsed:
                summary = str(parsed["message"])[:500]
            elif isinstance(parsed.get("messages"), list):
                # Take last assistant message
                for msg in reversed(parsed["messages"]):
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        content = msg.get("content", "")
                        if isinstance(content, list):
                            texts = [b.get("text", "") for b in content if isinstance(b, dict)]
                            summary = " ".join(texts)[:500]
                        else:
                            summary = str(content)[:500]
                        break

            if not summary:
                summary = "Claude Code failed" if is_error else "Claude Code completed"

            # Extract tool call names from messages for failure context
            tool_calls: list[str] = []
            if isinstance(parsed.get("messages"), list):
                for msg in parsed["messages"]:
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        content = msg.get("content", "")
                        if isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict) and block.get("type") == "tool_use":
                                    tool_calls.append(block.get("name", "unknown"))

            # Extract token usage
            token_usage = None
            usage = parsed.get("usage")
            if isinstance(usage, dict):
                token_usage = TokenUsage(
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    total_cost_usd=usage.get("total_cost_usd"),
                    source=self.name(),
                )

            return AgentOutput(
                summary=summary,
                token_usage=token_usage,
                success=not is_error,
                stderr_tail=stderr_tail,
                tool_calls=tool_calls[-5:],  # ponytail: keep last 5 tool calls
            )

        except json.JSONDecodeError:
            return AgentOutput(
                summary=output[:1000] if output else "Claude Code completed",
                success=True,
                stderr_tail=stderr_tail,
            )


class CodexAdapter(AgentAdapter):
    """Adapter for OpenAI Codex CLI.

    Codex extends tools via config.toml (not CLI flags like Claude Code).
    This adapter writes a temporary config.toml with MCP servers and tool
    settings derived from subtask_config, then cleans up after execution.
    """

    def name(self) -> str:
        return "codex"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Merge config-level and subtask-level agent overrides
        cfg = _merge_agent_config(config, subtask_config)

        temp_files: list[str] = []

        # Build temporary config.profile if any agent customization is needed
        # Codex --profile flag: layers $CODEX_HOME/<name>.config.toml on top of base config.
        # We write a temp .config.toml in CODEX_HOME and pass the stem as --profile <name>.
        codex_home = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
        config_content = self._build_config_toml(cfg)
        profile_name: str | None = None
        env_vars = config._build_env_vars()
        if config_content:
            # Must place the file in CODEX_HOME and name it <name>.config.toml
            # so that --profile <name> resolves to $CODEX_HOME/<name>.config.toml
            target_dir = (
                codex_home if os.path.isdir(codex_home) and os.access(codex_home, os.W_OK) else None
            )
            try:
                fd, config_path = tempfile.mkstemp(
                    suffix=".config.toml",
                    prefix="uc-codex-",
                    dir=target_dir,
                )
            except OSError:
                # A read-only CODEX_HOME is common in managed workers. Put the
                # profile in a writable temp directory and point this process
                # at it so --profile still resolves correctly.
                fd, config_path = tempfile.mkstemp(
                    suffix=".config.toml",
                    prefix="uc-codex-",
                )
                target_dir = None
            with os.fdopen(fd, "w") as f:
                f.write(config_content)
            temp_files.append(config_path)
            if target_dir is None:
                env_vars["CODEX_HOME"] = os.path.dirname(config_path)
            # Extract profile name: filename without .config.toml suffix
            basename = os.path.basename(config_path)
            profile_name = basename[: -len(".config.toml")]

        # `codex <prompt>` starts the interactive TUI. Workers are
        # non-interactive subprocesses, so use the explicit `exec` command;
        # otherwise a headless worker fails with "stdin is not a terminal".
        # `--skip-git-repo-check` keeps empty/non-git mounted workspaces
        # executable while the workspace-write sandbox still limits edits.
        args = [
            "exec",
            "--json",
            "--sandbox",
            "workspace-write",
            "--skip-git-repo-check",
            prompt,
        ]
        if profile_name:
            args += ["--profile", profile_name]

        return {
            "command": "codex",
            "args": args,
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": temp_files,
        }

    @staticmethod
    def _build_config_toml(
        cfg: dict[str, Any],
    ) -> str:
        """Build Codex config.toml content from merged agent config.

        Returns empty string if no customization is needed.
        ponytail: minimal toml — only MCP servers and tool settings.
        """
        sections: list[str] = []

        # MCP servers from mcp_configs
        mcp_configs = cfg.get("mcp_configs", [])
        if mcp_configs:
            for entry in mcp_configs:
                if isinstance(entry, str):
                    # File path — read and merge
                    if os.path.isfile(entry):
                        try:
                            with open(entry) as f:
                                data = json.load(f)
                            for name, server_cfg in data.get("mcpServers", {}).items():
                                sections.append(_codex_mcp_server_toml(name, server_cfg))
                        except (json.JSONDecodeError, OSError):
                            logger.warning("Failed to read MCP config: %s", entry)
                elif isinstance(entry, dict):
                    # Inline config — each key is a server name
                    for name, server_cfg in entry.items():
                        sections.append(_codex_mcp_server_toml(name, server_cfg))

        # Tool allow/deny lists — Codex only supports per-MCP-server tool filters,
        # not global allow/deny. Log a warning if global filters are specified.
        allowed = cfg.get("allowed_tools", [])
        disallowed = cfg.get("disallowed_tools", [])
        if allowed or disallowed:
            logger.warning(
                "Codex adapter does not support global allowed/disallowed_tools; "
                "use per-MCP-server enabled_tools/disabled_tools in mcp_configs instead. "
                "allowed=%s disallowed=%s",
                allowed,
                disallowed,
            )

        if not sections:
            return ""

        return "\n".join(sections) + "\n"

    def parse_output(self, result: ExecResult) -> AgentOutput:
        if result.timed_out:
            return AgentOutput(
                summary="Codex execution timed out",
                success=False,
            )

        if result.exit_code != 0:
            failure_detail = (result.stderr.strip() or result.stdout.strip())[-500:]
            return AgentOutput(
                summary=f"Codex exited with code {result.exit_code}: {failure_detail}",
                success=False,
                stderr_tail=failure_detail,
            )

        output = result.stdout.strip()
        final_messages: list[str] = []
        failures: list[str] = []
        json_events = False
        turn_failed = False
        event_kinds: list[str] = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or "type" not in event:
                continue
            json_events = True
            item = event.get("item")
            item_kind = item.get("type") if isinstance(item, dict) else None
            event_kinds.append(f"{event['type']}:{item_kind}" if item_kind else str(event["type"]))
            if event.get("type") == "turn.failed":
                turn_failed = True
                error = event.get("error")
                if isinstance(error, dict):
                    error = error.get("message", "")
                failures.append(str(error or "Codex turn failed"))
            if event.get("type") == "error":
                message = event.get("message")
                if isinstance(message, str) and message.strip():
                    failures.append(message.strip())
            if event.get("type") == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    message = item.get("text")
                    if isinstance(message, str) and message.strip():
                        final_messages.append(message.strip())
                elif isinstance(item, dict) and item.get("type") == "error":
                    message = item.get("message")
                    if isinstance(message, str) and message.strip():
                        failures.append(message.strip())

        if json_events:
            if turn_failed or not final_messages:
                logger.warning(
                    "Codex JSON stream had no successful final answer: events=%s reason=%s",
                    event_kinds[-20:],
                    (failures[-1] if failures else "unknown")[:200],
                )
                return AgentOutput(
                    summary=(
                        "Codex turn failed: " if turn_failed else "Codex produced no final answer: "
                    )
                    + (failures[-1] if failures else "unknown reason")[:500],
                    success=False,
                )
            return AgentOutput(
                summary=final_messages[-1],
                success=True,
            )

        summary_lines = []
        file_changes = []

        for line in output.split("\n"):
            trimmed = line.strip()
            # Look for file path patterns
            for keyword in ("Created:", "Modified:", "Deleted:"):
                if trimmed.startswith(keyword):
                    path = trimmed[len(keyword) :].strip()
                    if path:
                        change_type_map = {
                            "Created:": ChangeType.CREATED,
                            "Modified:": ChangeType.MODIFIED,
                            "Deleted:": ChangeType.DELETED,
                        }
                        file_changes.append(
                            FileChange(
                                file_path=path,
                                change_type=change_type_map[keyword],
                                diff="",
                            )
                        )
                    break
            else:
                if trimmed:
                    summary_lines.append(trimmed)

        summary = "\n".join(summary_lines[:5]) if summary_lines else "Codex completed execution"

        return AgentOutput(
            summary=summary,
            file_changes=file_changes,
            success=True,
        )


def _jsonl_events(output: str) -> list[dict[str, Any]]:
    """Decode JSONL output without assuming a vendor-specific event schema."""
    events: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
        elif isinstance(value, list):
            events.extend(item for item in value if isinstance(item, dict))
    if not events and output.strip():
        try:
            value = json.loads(output)
        except json.JSONDecodeError:
            return []
        if isinstance(value, dict):
            events.append(value)
        elif isinstance(value, list):
            events.extend(item for item in value if isinstance(item, dict))
    return events


def _event_text(value: Any) -> list[str]:
    """Extract visible assistant text from common JSONL envelope shapes."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_event_text(item))
        return result
    if not isinstance(value, dict):
        return []

    role = str(value.get("role", "")).lower()
    kind = str(value.get("type", value.get("event", ""))).lower()
    if role and role not in ("assistant", "model"):
        return []
    if any(marker in kind for marker in ("thinking", "reasoning", "tool", "error")):
        return []

    result: list[str] = []
    # OMP and MiMo Code carry text in {part:{type:"text", text:"..."}};
    # OpenCode V2 can use {type:"text", text:"..."} or message envelopes.
    part = value.get("part")
    if isinstance(part, dict) and str(part.get("type", "text")).lower() == "text":
        result.extend(_event_text(part.get("text")))
    if kind in ("text", "message", "agent_message", "assistant_message", "result", "final"):
        result.extend(_event_text(value.get("text")))
    content = value.get("content")
    if isinstance(content, (str, list)):
        result.extend(_event_text(content))
    for key in ("message", "item", "properties", "parts"):
        nested = value.get(key)
        if isinstance(nested, (dict, list)):
            result.extend(_event_text(nested))
    return result


def _output_from_jsonl(
    result: ExecResult,
    *,
    agent_label: str,
) -> AgentOutput:
    """Apply process status first, then extract a readable JSONL summary."""
    stderr_tail = "\n".join(result.stderr.rstrip().splitlines()[-10:])
    if result.timed_out:
        return AgentOutput(
            summary=f"{agent_label} execution timed out after {result.duration_ms}ms",
            success=False,
            stderr_tail=stderr_tail,
        )
    if result.exit_code != 0:
        detail = (result.stderr.strip() or result.stdout.strip())[-500:]
        return AgentOutput(
            summary=f"{agent_label} exited with code {result.exit_code}: {detail}",
            success=False,
            stderr_tail=stderr_tail,
        )

    events = _jsonl_events(result.stdout)
    chunks: list[str] = []
    for event in events:
        chunks.extend(_event_text(event))
    # Remove adjacent duplicate text snapshots emitted by streaming APIs.
    unique_chunks: list[str] = []
    for chunk in chunks:
        normalized = chunk.strip()
        if normalized and (not unique_chunks or unique_chunks[-1] != normalized):
            unique_chunks.append(normalized)
    summary = "\n".join(unique_chunks).strip()
    if not summary:
        summary = result.stdout.strip()[:1000] or f"{agent_label} completed"
    return AgentOutput(summary=truncate_str(summary, 2000), success=True, stderr_tail=stderr_tail)


def _warn_unsupported_config(
    agent: str,
    cfg: dict[str, Any],
    supported: set[str],
) -> None:
    """Make generic config fields that cannot map to a CLI visible in logs."""
    unsupported = sorted(key for key, value in cfg.items() if value and key not in supported)
    if unsupported:
        logger.warning(
            "%s adapter does not support generic agent_config fields: %s",
            agent,
            ", ".join(unsupported),
        )


def _config_values(value: Any) -> list[Any]:
    """Return a scalar-or-list config value as a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _mcp_server_entries(
    mcp_configs: Any,
    *,
    agent: str,
) -> dict[str, dict[str, Any]]:
    """Load generic MCP config entries into one server-name mapping."""
    entries: dict[str, dict[str, Any]] = {}
    values = mcp_configs if isinstance(mcp_configs, list) else [mcp_configs]
    for entry in values:
        data: Any = entry
        if isinstance(entry, str):
            try:
                with open(entry, encoding="utf-8") as source:
                    data = json.load(source)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("%s adapter could not read MCP config %s: %s", agent, entry, exc)
                continue
        if not isinstance(data, dict):
            logger.warning("%s adapter skipped unsupported MCP config value: %r", agent, entry)
            continue
        servers = data.get("mcpServers", data.get("servers", data))
        if not isinstance(servers, dict):
            logger.warning("%s adapter skipped MCP config without a server mapping", agent)
            continue
        for name, server in servers.items():
            if isinstance(name, str) and isinstance(server, dict):
                entries[name] = server
            else:
                logger.warning("%s adapter skipped malformed MCP server %r", agent, name)
    return entries


def _opencode_mcp_servers(mcp_configs: Any) -> dict[str, dict[str, Any]]:
    """Translate common stdio/HTTP MCP entries to OpenCode V2 config."""
    converted: dict[str, dict[str, Any]] = {}
    for name, server in _mcp_server_entries(mcp_configs, agent="OpenCode").items():
        result: dict[str, Any]
        command = server.get("command")
        url = server.get("url")
        if command:
            command_argv = command if isinstance(command, list) else [command]
            extra_args = server.get("args") or []
            if not isinstance(extra_args, list):
                logger.warning("OpenCode MCP server %s has non-list args; they were ignored", name)
                extra_args = []
            command_argv = [*command_argv, *extra_args]
            result = {"type": "local", "command": command_argv}
            environment = server.get("environment", server.get("env"))
            if isinstance(environment, dict):
                result["environment"] = environment
            elif environment:
                logger.warning(
                    "OpenCode MCP server %s has a non-mapping environment; it was ignored",
                    name,
                )
            if server.get("cwd"):
                result["cwd"] = server["cwd"]
        elif isinstance(url, str) and url:
            result = {"type": "remote", "url": url}
            if isinstance(server.get("headers"), dict):
                result["headers"] = server["headers"]
            token_env = server.get("bearer_token_env_var")
            if isinstance(token_env, str) and token_env:
                result.setdefault("headers", {})["Authorization"] = f"Bearer {{env:{token_env}}}"
        else:
            logger.warning("OpenCode adapter skipped MCP server %s: expected command or url", name)
            continue
        if server.get("disabled") is not None:
            result["disabled"] = bool(server["disabled"])
        if server.get("timeout"):
            timeout = server["timeout"]
            try:
                result["timeout"] = (
                    timeout if isinstance(timeout, dict) else {"execution": int(timeout)}
                )
            except (TypeError, ValueError):
                logger.warning(
                    "OpenCode MCP server %s has an invalid timeout; it was ignored",
                    name,
                )
        unsupported = sorted(
            key
            for key in server
            if key
            not in {
                "type",
                "command",
                "args",
                "env",
                "environment",
                "cwd",
                "url",
                "headers",
                "bearer_token_env_var",
                "disabled",
                "timeout",
            }
        )
        if unsupported:
            logger.warning(
                "OpenCode MCP server %s ignored fields: %s",
                name,
                ", ".join(unsupported),
            )
        converted[name] = result
    return converted


_OMP_BUILTIN_TOOLS = {
    "read",
    "bash",
    "edit",
    "ast_grep",
    "ast_edit",
    "ask",
    "debug",
    "eval",
    "ssh",
    "github",
    "find",
    "search",
    "lsp",
    "inspect_image",
    "browser",
    "checkpoint",
    "rewind",
    "task",
    "job",
    "irc",
    "todo",
    "web_search",
    "search_tool_bm25",
    "write",
    "memory_edit",
    "retain",
    "recall",
    "reflect",
    "learn",
    "manage_skill",
}

_MIMOCODE_TOOL_ALIASES = {
    "read": "read",
    "edit": "edit",
    "write": "write",
    "notebookedit": "notebook_edit",
    "bash": "bash",
    "glob": "glob",
    "grep": "grep",
    "list": "list",
    "patch": "patch",
    "task": "task",
    "webfetch": "webfetch",
    "websearch": "websearch",
    "skill": "skill",
    "question": "question",
    "lsp": "lsp",
    "todowrite": "todowrite",
}
_MIMOCODE_BUILTIN_TOOLS = set(_MIMOCODE_TOOL_ALIASES.values())


def _mimocode_tool_rule(value: Any, *, agent: str) -> tuple[str | None, str | None]:
    """Map a generic tool selector to a MiMo Code tool and optional resource."""
    text = str(value).strip()
    if text.startswith("mcp__"):
        server, separator, tool = text[len("mcp__") :].partition("__")
        if server and separator and tool:
            normalized_server = "".join(
                char if char.isalnum() or char in "_-" else "_" for char in server
            )
            normalized_tool = "".join(
                char if char.isalnum() or char in "_-" else "_" for char in tool
            )
            action = (
                f"{normalized_server}_*"
                if normalized_tool == "*"
                else f"{normalized_server}_{normalized_tool}"
            )
            return action, None
        logger.warning("%s cannot map incomplete MCP tool rule %r; ignored", agent, value)
        return None, None
    resource: str | None = None
    if "(" in text and text.endswith(")"):
        text, resource = text.split("(", 1)
        resource = resource[:-1]
    tool = _MIMOCODE_TOOL_ALIASES.get(text.lower())
    if tool is None:
        logger.warning("%s cannot map generic tool rule %r; ignored", agent, value)
    return tool, resource


def _mimocode_mcp_tools(mcp_configs: Any) -> set[str]:
    """Return MiMo Code tool wildcards for the configured MCP server names."""
    names: set[str] = set()
    for name in _mcp_server_entries(mcp_configs, agent="MiMo Code"):
        normalized = "".join(char if char.isalnum() or char in "_-" else "_" for char in name)
        names.add(f"{normalized}_*")
    return names


class OpenCodeAdapter(AgentAdapter):
    """Headless OpenCode V2 adapter configured for direct MiMo API access."""

    def name(self) -> str:
        return "opencode"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = _merge_agent_config(config, subtask_config)
        supported = {
            "tools",
            "allowed_tools",
            "disallowed_tools",
            "mcp_configs",
            "append_system_prompt",
            "agent_name",
        }
        _warn_unsupported_config(self.name(), cfg, supported)
        # OpenCode's V2 run command is non-interactive: unmatched permissions
        # resolve to ``ask`` and have no terminal client to answer them. Grant
        # the ordinary worker actions and keep filesystem escape denied; the
        # generic per-agent rules below are appended last and therefore win.
        default_actions = (
            "read",
            "edit",
            "shell",
            "glob",
            "grep",
            "subagent",
            "skill",
            "execute",
            "question",
            "webfetch",
            "websearch",
        )
        default_permissions: list[dict[str, str]] = [
            {"action": action, "resource": "*", "effect": "allow"} for action in default_actions
        ]
        default_permissions.append(
            {"action": "external_directory", "resource": "*", "effect": "deny"}
        )
        allowed_values = _config_values(cfg.get("allowed_tools"))
        has_allowlist = cfg.get("allowed_tools") is not None
        permissions = (
            [{"action": "*", "resource": "*", "effect": "deny"}]
            if has_allowlist
            else list(default_permissions)
        )
        action_aliases = {
            "read": "read",
            "edit": "edit",
            "write": "edit",
            "notebookedit": "edit",
            "bash": "shell",
            "glob": "glob",
            "grep": "grep",
            "task": "subagent",
            "webfetch": "webfetch",
            "websearch": "websearch",
            "skill": "skill",
        }

        def add_permission(value: Any, effect: str) -> None:
            text = str(value).strip()
            if not text:
                return
            action: str | None = None
            resource = "*"
            if text.startswith("mcp__"):
                server, separator, tool = text[len("mcp__") :].partition("__")
                normalized_server = "".join(
                    char if char.isalnum() or char in "_-" else "_" for char in server
                )
                normalized_tool = "".join(
                    char if char.isalnum() or char in "_-" else "_" for char in tool
                )
                if normalized_server and separator and normalized_tool:
                    action = (
                        f"{normalized_server}_*"
                        if normalized_tool == "*"
                        else f"{normalized_server}_{normalized_tool}"
                    )
            elif "(" in text and text.endswith(")"):
                tool_name, resource = text.split("(", 1)
                action = action_aliases.get(tool_name.lower())
                resource = resource[:-1]
            else:
                action = action_aliases.get(text.lower())
            if action is None:
                logger.warning("OpenCode cannot map generic tool rule %r; ignored", text)
                return
            permissions.append({"action": action, "resource": resource, "effect": effect})

        if has_allowlist and any(str(item).strip().lower() == "default" for item in allowed_values):
            for action in default_actions:
                permissions.append({"action": action, "resource": "*", "effect": "allow"})
        for item in allowed_values:
            if str(item).strip().lower() != "default":
                add_permission(item, "allow")
        for item in _config_values(cfg.get("disallowed_tools")):
            add_permission(item, "deny")

        tool_aliases = {
            "read": "read",
            "edit": "edit",
            "write": "write",
            "notebookedit": "notebookedit",
            "bash": "bash",
            "glob": "glob",
            "grep": "grep",
            "task": "task",
            "webfetch": "webfetch",
            "websearch": "websearch",
            "skill": "skill",
        }
        if cfg.get("tools") is not None:
            tool_values = _config_values(cfg.get("tools"))
            has_default_tools = any(str(item).strip().lower() == "default" for item in tool_values)
            tool_flags: dict[str, bool] = {}
            if not has_default_tools:
                tool_flags.update({name: False for name in tool_aliases.values()})
            mcp_names = _opencode_mcp_servers(cfg.get("mcp_configs", [])).keys()
            if tool_values is not None:
                tool_flags.update({f"{name}_*": False for name in mcp_names})
            for item in tool_values:
                text = str(item).strip()
                if text.lower() == "default":
                    continue
                if text.startswith("mcp__"):
                    name, _resource = _mimocode_tool_rule(text, agent="OpenCode")
                    if name:
                        tool_flags[name] = True
                    continue
                name = tool_aliases.get(text.lower())
                if name is None:
                    logger.warning("OpenCode cannot map generic tool selector %r; ignored", text)
                    continue
                tool_flags[name] = True
            if tool_flags:
                document_tools = tool_flags
            else:
                document_tools = {}
        else:
            document_tools = {}

        # OpenCode V2 merges project configuration after its global config.
        # Its pinned CLI does not provide a verified way to suppress that
        # discovery, so make the override risk visible when a worktree or one
        # of its ancestors contains project config.
        project_configs: list[str] = []
        directory = os.path.abspath(working_dir)
        while True:
            for relative_path in (
                "opencode.json",
                "opencode.jsonc",
                os.path.join(".opencode", "opencode.json"),
                os.path.join(".opencode", "opencode.jsonc"),
            ):
                config_path = os.path.join(directory, relative_path)
                if os.path.isfile(config_path):
                    project_configs.append(config_path)
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
        if project_configs:
            logger.warning(
                "OpenCode V2 merges project config after its worker-scoped config; "
                "matching MiMo provider or permission values may be overridden: %s",
                ", ".join(project_configs),
            )

        temp_home = tempfile.mkdtemp(prefix="uc-opencode-")
        temp_files = [temp_home]
        config_dir = os.path.join(temp_home, ".config", "opencode")
        os.makedirs(config_dir, exist_ok=True)
        provider: dict[str, Any] = {
            "name": "Xiaomi MiMo direct",
            "env": ["MIMO_API_KEY"],
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": "https://api.xiaomimimo.com/v1"},
            "models": {
                "mimo-v2.6-flash": {
                    "modelID": "mimo-v2.6-flash",
                    "name": "MiMo V2.6 Flash",
                    "capabilities": {"tools": True, "input": ["text", "image"], "output": ["text"]},
                    "limit": {"context": 1048576, "output": 131072},
                },
            },
        }
        document: dict[str, Any] = {
            "$schema": "https://opencode.ai/config.json",
            "providers": {"mimo-direct": provider},
        }
        if cfg.get("mcp_configs"):
            servers = _opencode_mcp_servers(cfg["mcp_configs"])
            if servers:
                # V2 expects the server-name mapping directly under `mcp`.
                document["mcp"] = servers
                if not has_allowlist:
                    for server_name in servers:
                        normalized_name = "".join(
                            char if char.isalnum() or char in "_-" else "_" for char in server_name
                        )
                        permissions.append(
                            {
                                "action": f"{normalized_name}_*",
                                "resource": "*",
                                "effect": "allow",
                            }
                        )
        if document_tools:
            document["tools"] = document_tools
        document["permissions"] = permissions
        agent_name = cfg.get("agent_name")
        append_prompt = cfg.get("append_system_prompt")
        if append_prompt:
            profile_name = str(agent_name or "build")
            document["agents"] = {profile_name: {"system": str(append_prompt)}}
            agent_name = profile_name

        config_path = os.path.join(config_dir, "opencode.json")
        with open(config_path, "w", encoding="utf-8") as target:
            json.dump(document, target, ensure_ascii=False)
        args = ["run", "--standalone", "--model", "mimo-direct/mimo-v2.6-flash", "--format", "json"]
        if agent_name:
            args += ["--agent", str(agent_name)]
        args.append(prompt)
        env_vars = config._build_env_vars()
        if config.api_key:
            env_vars.setdefault("MIMO_API_KEY", config.api_key)
        env_vars["HOME"] = temp_home
        env_vars["XDG_CONFIG_HOME"] = os.path.join(temp_home, ".config")
        return {
            "command": "opencode",
            "args": args,
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": temp_files,
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        return _output_from_jsonl(result, agent_label="OpenCode")


class OhMyPiAdapter(AgentAdapter):
    """Headless OMP CLI adapter with native MiMo → DeepSeek fallback."""

    def name(self) -> str:
        return "oh-my-pi"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = _merge_agent_config(config, subtask_config)
        supported = {
            "tools",
            "allowed_tools",
            "disallowed_tools",
            "mcp_configs",
            "append_system_prompt",
        }
        _warn_unsupported_config(self.name(), cfg, supported)
        temp_dir = tempfile.mkdtemp(prefix="uc-omp-")
        temp_files = [temp_dir]
        agent_dir = os.path.join(temp_dir, "agent")
        os.makedirs(agent_dir, exist_ok=True)
        models = {
            "providers": {
                "xiaomi": {
                    "baseUrl": "https://api.xiaomimimo.com/v1",
                    "api": "openai-completions",
                    "apiKey": "XIAOMI_API_KEY",
                    "models": [{"id": "mimo-v2.6-flash", "name": "MiMo V2.6 Flash"}],
                },
            },
        }
        with open(os.path.join(agent_dir, "models.yml"), "w", encoding="utf-8") as target:
            json.dump(models, target, ensure_ascii=False)
        overlay: dict[str, Any] = {
            "modelRoles": {"default": "xiaomi/mimo-v2.6-flash"},
            "retry": {
                "enabled": True,
                "modelFallback": True,
                "fallbackRevertPolicy": "never",
                "fallbackChains": {"default": ["deepseek/deepseek-v4-flash"]},
            },
        }
        tool_approval: dict[str, str] = {}
        omp_tool_aliases = {
            "read": "read",
            "edit": "edit",
            "write": "write",
            "bash": "bash",
            "task": "task",
            "websearch": "web_search",
            "web_search": "web_search",
            "find": "find",
            "search": "search",
            "ask": "ask",
            "browser": "browser",
            "lsp": "lsp",
            "github": "github",
            "ssh": "ssh",
            "todo": "todo",
        }
        allowed_mcp_servers: set[str] = set()
        selected_mcp_servers: set[str] = set()
        denied_mcp_servers: set[str] = set()
        unsupported_allowed_mcp_servers: set[str] = set()
        unsupported_selected_mcp_servers: set[str] = set()

        def parse_omp_mcp_selector(value: Any) -> tuple[str, str] | None:
            text = str(value).strip()
            if not text.startswith("mcp__"):
                return None
            server, separator, tool = text[len("mcp__") :].partition("__")
            if not server or not separator or not tool:
                logger.warning("OMP cannot map incomplete MCP tool rule %r", value)
                return None
            return server, tool

        def map_omp_policy(
            values: Any,
            effect: str,
            *,
            mcp_allow_target: set[str] | None = None,
            mcp_unsupported_target: set[str] | None = None,
        ) -> list[str]:
            mapped: list[str] = []
            items = _config_values(values)
            for item in items:
                rule = str(item).strip()
                mcp_selector = parse_omp_mcp_selector(rule)
                if mcp_selector:
                    server, mcp_tool = mcp_selector
                    if effect == "allow" and mcp_tool == "*":
                        # OMP can isolate MCP access by server, but cannot
                        # restrict an individual server's tools.
                        (
                            mcp_allow_target
                            if mcp_allow_target is not None
                            else allowed_mcp_servers
                        ).add(server)
                    elif effect == "deny":
                        # Fail closed for the whole MCP server when a generic
                        # deny targets only one of its tools.
                        denied_mcp_servers.add(server)
                        if mcp_tool != "*":
                            logger.warning(
                                "OMP cannot deny one MCP tool; skipping MCP server %s",
                                server,
                            )
                    else:
                        (
                            mcp_unsupported_target
                            if mcp_unsupported_target is not None
                            else unsupported_allowed_mcp_servers
                        ).add(server)
                        logger.warning(
                            "OMP cannot enforce per-tool MCP allowlist %r; skipping MCP server %s",
                            rule,
                            server,
                        )
                    continue
                if "(" in rule:
                    logger.warning(
                        "OMP cannot enforce argument-specific tool rule %r; "
                        "only exact tool policies are supported",
                        rule,
                    )
                    continue
                name = omp_tool_aliases.get(rule.lower())
                if name is None:
                    logger.warning("OMP cannot map generic tool rule %r; ignored", rule)
                    continue
                tool_approval[name] = effect
                mapped.append(name)
            return mapped

        allowed_values = _config_values(cfg.get("allowed_tools"))
        has_allowlist = cfg.get("allowed_tools") is not None
        allow_default = any(str(item).strip().lower() == "default" for item in allowed_values)
        allowed = map_omp_policy(
            [item for item in allowed_values if str(item).strip().lower() != "default"],
            "allow",
        )
        denied = map_omp_policy(cfg.get("disallowed_tools", []) or [], "deny")
        if has_allowlist and not allow_default:
            for name in _OMP_BUILTIN_TOOLS:
                tool_approval.setdefault(name, "deny")
            for name in allowed:
                tool_approval[name] = "allow"
        for name in denied:
            tool_approval[name] = "deny"
        if tool_approval:
            overlay["tools"] = {"approvalMode": "yolo", "approval": tool_approval}
        args = [
            "--cwd",
            working_dir,
            "--config",
            os.path.join(temp_dir, "settings.yml"),
            "--mode",
            "json",
            "--max-time",
            str(max(config.max_cpu_seconds, 1)),
            "--approval-mode",
            "yolo",
            "--no-session",
            "--no-extensions",
            "-p",
        ]
        tool_values = _config_values(cfg.get("tools"))
        has_default_tools = any(str(item).strip().lower() == "default" for item in tool_values)
        has_tool_selection = cfg.get("tools") is not None and not has_default_tools
        valid_tools: list[str] = []
        for item in tool_values:
            name = str(item).strip().lower()
            if name == "default":
                continue
            if parse_omp_mcp_selector(item):
                map_omp_policy(
                    [item],
                    "allow",
                    mcp_allow_target=selected_mcp_servers,
                    mcp_unsupported_target=unsupported_selected_mcp_servers,
                )
                continue
            if name in _OMP_BUILTIN_TOOLS:
                valid_tools.append(name)
            else:
                logger.warning("OMP does not recognize generic tool %r; it was not enabled", item)
        if valid_tools:
            args += ["--tools", ",".join(valid_tools)]
        elif has_tool_selection and not has_allowlist:
            for name in _OMP_BUILTIN_TOOLS:
                tool_approval.setdefault(name, "deny")
            overlay["tools"] = {"approvalMode": "yolo", "approval": tool_approval}
        if cfg.get("append_system_prompt"):
            args += ["--append-system-prompt", str(cfg["append_system_prompt"])]
        with open(os.path.join(temp_dir, "settings.yml"), "w", encoding="utf-8") as target:
            json.dump(overlay, target, ensure_ascii=False)

        mcp_selection_constraints: list[set[str]] = []
        if cfg.get("tools") is not None:
            mcp_selection_constraints.append(selected_mcp_servers)
        if has_allowlist:
            mcp_selection_constraints.append(allowed_mcp_servers)
        selected_mcp_server_intersection = (
            set.intersection(*mcp_selection_constraints) if mcp_selection_constraints else None
        )
        if cfg.get("mcp_configs") and selected_mcp_server_intersection == set():
            logger.warning(
                "OMP cannot enforce generic tool allowlists against MCP tools; "
                "configured MCP servers are skipped to fail closed"
            )
        if cfg.get("mcp_configs"):
            servers = _mcp_server_entries(cfg["mcp_configs"], agent="OMP")
            if selected_mcp_server_intersection is not None:
                servers = {
                    name: server
                    for name, server in servers.items()
                    if name in selected_mcp_server_intersection
                }
            servers = {
                name: server
                for name, server in servers.items()
                if name not in denied_mcp_servers
                and name not in unsupported_allowed_mcp_servers
                and name not in unsupported_selected_mcp_servers
            }
            if servers:
                mcp_path = os.path.join(agent_dir, "mcp.json")
                with open(mcp_path, "w", encoding="utf-8") as target:
                    json.dump({"mcpServers": servers}, target, ensure_ascii=False)

        env_vars = config._build_env_vars()
        if config.api_key:
            env_vars.setdefault("XIAOMI_API_KEY", config.api_key)
        # UC and operator config commonly use MIMO_API_KEY; OMP's built-in
        # Xiaomi provider reads XIAOMI_API_KEY. Keep only that provider name in
        # the OMP child, alongside the explicitly configured fallback secret.
        xiaomi_key = env_vars.get("XIAOMI_API_KEY") or os.environ.get("XIAOMI_API_KEY")
        mimo_key = env_vars.get("MIMO_API_KEY") or os.environ.get("MIMO_API_KEY")
        if xiaomi_key or mimo_key:
            env_vars["XIAOMI_API_KEY"] = xiaomi_key or mimo_key or ""
        env_vars.pop("MIMO_API_KEY", None)
        env_vars["PI_CODING_AGENT_DIR"] = agent_dir
        return {
            "command": "omp",
            "args": [*args, prompt],
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": temp_files,
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        return _output_from_jsonl(result, agent_label="oh-my-pi")


class MiMoCodeAdapter(AgentAdapter):
    """Headless MiMo Code adapter using an isolated direct-API profile."""

    def name(self) -> str:
        return "mimo-code"

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = _merge_agent_config(config, subtask_config)
        supported = {"tools", "allowed_tools", "disallowed_tools", "mcp_configs", "agent_name"}
        _warn_unsupported_config(self.name(), cfg, supported)
        temp_home = tempfile.mkdtemp(prefix="uc-mimocode-")
        temp_files = [temp_home]
        config_dir = os.path.join(temp_home, "config")
        os.makedirs(config_dir, exist_ok=True)
        document = {
            "$schema": "https://mimo.xiaomi.com/mimocode/config.json",
            "model": "mimo/mimo-v2.6-flash",
            "provider": {
                "mimo": {
                    "name": "MiMo API",
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {
                        "baseURL": "https://api.xiaomimimo.com/v1",
                        "headers": {"api-key": "{env:MIMO_API_KEY}"},
                    },
                    "models": {"mimo-v2.6-flash": {"name": "MiMo V2.6 Flash"}},
                },
            },
        }
        servers = _opencode_mcp_servers(cfg.get("mcp_configs", []))
        if servers:
            # MiMo Code (an OpenCode fork) loads MCP mappings directly under
            # `mcp` from MIMOCODE_HOME/config/mimocode.jsonc.
            document["mcp"] = servers

        tool_values = cfg.get("tools")
        allowed_values = cfg.get("allowed_tools")
        tool_restrictions = tool_values is not None or allowed_values is not None
        server_tools = _mimocode_mcp_tools(cfg.get("mcp_configs", []))
        if tool_restrictions:

            def expand_tool_set(values: Any) -> set[str]:
                result: set[str] = set()
                for item in _config_values(values):
                    if str(item).strip().lower() == "default":
                        result.update(_MIMOCODE_BUILTIN_TOOLS)
                        continue
                    name, _resource = _mimocode_tool_rule(item, agent="MiMo Code")
                    if name:
                        result.add(name)
                return result

            selected_sets = [
                expand_tool_set(value)
                for value in (tool_values, allowed_values)
                if value is not None
            ]
            selected_tools = set.intersection(*selected_sets) if selected_sets else set()
            # Include every configured server wildcard so an allowlist can
            # hide servers that were configured but not selected.
        else:
            selected_tools = set()

        tool_flags: dict[str, bool] = {}
        if tool_restrictions:
            tool_flags.update({name: name in selected_tools for name in _MIMOCODE_BUILTIN_TOOLS})
            tool_flags.update({name: name in selected_tools for name in server_tools})
            tool_flags.update(
                {
                    name: True
                    for name in selected_tools
                    if name not in _MIMOCODE_BUILTIN_TOOLS and name not in server_tools
                }
            )

        permission: dict[str, Any] = {}
        allowed_values = _config_values(allowed_values)
        for item in allowed_values:
            if str(item).strip().lower() == "default":
                continue
            name, resource = _mimocode_tool_rule(item, agent="MiMo Code")
            if name and resource and name in {"bash", "edit", "webfetch", "task"}:
                rules = permission.setdefault(name, {"*": "deny"})
                if isinstance(rules, dict):
                    rules[resource] = "allow"

        for item in _config_values(cfg.get("disallowed_tools")):
            name, resource = _mimocode_tool_rule(item, agent="MiMo Code")
            if not name:
                continue
            if not resource:
                tool_flags[name] = False
            if resource:
                rules = permission.setdefault(name, {})
                if isinstance(rules, dict):
                    rules[resource] = "deny"
                else:
                    logger.warning(
                        "MiMo Code cannot combine argument rule %r with a global %s denial",
                        item,
                        name,
                    )
            elif name in {"edit", "bash", "webfetch", "task"}:
                permission[name] = "deny"
        if permission:
            document["permission"] = permission
        if tool_flags:
            document["tools"] = tool_flags

        with open(os.path.join(config_dir, "mimocode.jsonc"), "w", encoding="utf-8") as target:
            json.dump(document, target, ensure_ascii=False)
        args = [
            "run",
            "--dir",
            working_dir,
            "--model",
            "mimo/mimo-v2.6-flash",
            "--format",
            "json",
            "--dangerously-skip-permissions",
        ]
        if cfg.get("agent_name"):
            args += ["--agent", str(cfg["agent_name"])]
        args.append(prompt)
        env_vars = config._build_env_vars()
        if config.api_key:
            env_vars.setdefault("MIMO_API_KEY", config.api_key)
        env_vars.update(
            {
                "MIMOCODE_HOME": temp_home,
                "MIMOCODE_DISABLE_PROJECT_CONFIG": "1",
                "MIMOCODE_MIMO_ONLY": "0",
            }
        )
        return {
            "command": "mimo",
            "args": args,
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": temp_files,
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        return _output_from_jsonl(result, agent_label="MiMo Code")


def available_agents() -> list[str]:
    """List available agent adapter names (plugin registry, built-ins + external)."""
    from ultimate_agents.agent.registry import available_agents as _registry_agents

    return _registry_agents()


def create_adapter(name: str) -> AgentAdapter:
    """Create an agent adapter by name (plugin registry).

    Args:
        name: The agent adapter name or alias.

    Returns:
        An AgentAdapter instance.

    Raises:
        ValueError: If the agent name is not recognized.
    """
    from ultimate_agents.agent.registry import create_adapter as _registry_create

    return _registry_create(name)
