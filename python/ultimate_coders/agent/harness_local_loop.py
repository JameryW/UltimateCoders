"""Lightweight local-LLM coding harness (in-tree plugin).

Purpose-built for SMALL local models (Ollama/vLLM/LM Studio, e.g. 4-9B
Qwen distills) that collapse under the huge system prompts and 9-tool
surfaces of codex/dsh: this harness keeps a SHORT system prompt and a
minimal 5-tool set (list_dir / read_file / write_file / run_command /
done), which small tool-trained models handle reliably (verified against
Qwen3 distills via Ollama's tool-calling API).

Provider wiring is env-driven (no new config):
    UC_LLM_PROVIDER=openai + OPENAI_API_BASE=http://<host>:11434/v1
    + OPENAI_API_KEY=<dummy> + OPENAI_DEFAULT_MODEL=openai/<model>
— the same litellm route the Orchestrator's decomposition uses, so ONE
local server config drives both planning and execution.

Execution model: the sandbox spawns this module as a subprocess
(``python -m ultimate_coders.agent.harness_local_loop``), matching the
uniform timeout/streaming/git-baseline contract of every other adapter.

Runner protocol (stdout):
- NDJSON progress events: {"event": "tool_call"|"assistant"|"usage", ...}
- Optional drift event: {"event": "drift_advisor", "signals": [...], "prompt": ...}
- Final envelope (last line): {"event": "final", "success": bool, ...}

Selection:
    UC_CODING_AGENT=local-harness   (alias: local-llm)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import posixpath
import re
import signal
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ultimate_coders.acceptance.cer_predictor import (
    CerPredictor,
    PrefixFeatures,
    Stage,
    cer_predictor_enabled,
)
from ultimate_coders.agent.adv_spec_reasoner import (
    AdversarialSpeculativeReasoner,
    ReasoningFork,
    adv_spec_reasoner_enabled,
)
from ultimate_coders.agent.agentpro_compiler import (
    AgentProCompiler,
    AgentProError,
    WorkflowOp,
    agentpro_compiler_enabled,
)
from ultimate_coders.agent.ante_world_model import (
    ActionPrediction,
    AnteWorldModel,
    ConfidenceDecision,
    PredictionOutcome,
    ante_world_model_enabled,
)
from ultimate_coders.agent.auto_compact import (
    AutoCompactPolicy,
    WorkingState,
    auto_compact_enabled,
)
from ultimate_coders.agent.camp2_file_memory_opd import (
    CONTINUATION_PATH,
    NOTES_PATH,
    FileMemoryPrior,
    camp2_file_memory_opd_enabled,
)
from ultimate_coders.agent.compaction_rules import build_rule_guard
from ultimate_coders.agent.completion_review import (
    CompletionReviewGate,
    TestRun,
    completion_review_enabled,
    describe_decision,
    looks_like_test_command,
)
from ultimate_coders.agent.drift_monitor import DriftMonitor, drift_monitor_enabled
from ultimate_coders.agent.ecloop_gate import ECLoopGate, ecloop_gate_enabled
from ultimate_coders.agent.hi_sentinel import (
    ActionProposal,
    HiSentinel,
    hi_sentinel_enabled,
)
from ultimate_coders.agent.history_context import build_history_block, history_context_enabled
from ultimate_coders.agent.kv_residency import build_kv_projector
from ultimate_coders.agent.overserve_guard import OverServeGuard, overserve_guard_enabled
from ultimate_coders.agent.prism_agentcap import build_prism_agent_gate
from ultimate_coders.agent.radio import (
    RADIO_INBOX_DIR_ENV,
    BackgroundMentionWatcher,
    InMemoryRadioBus,
    RadioFileInbox,
    RadioMessage,
    radio_enabled,
)
from ultimate_coders.agent.repo_norms_context import (
    build_norms_block,
    repo_norms_context_enabled,
)
from ultimate_coders.agent.sandbox import (
    AgentAdapter,
    AgentOutput,
    ExecResult,
    SandboxConfig,
    TokenUsage,
)
from ultimate_coders.agent.shift_guard import (
    ShiftGuard,
    ShiftPhase,
    shift_guard_enabled,
    snapshot_workspace,
)
from ultimate_coders.agent.state_ledger import StateLedger, state_ledger_enabled
from ultimate_coders.agent.stateful_ptc import stateful_ptc_enabled
from ultimate_coders.agent.token_cast import (
    build_token_cast_tracker,
    observe_turn_usage,
)
from ultimate_coders.agent.token_heat import (
    build_token_heat_tracker,
    record_heat_turn,
)
from ultimate_coders.architecture.context_folding import (
    ACPFolder,
    ReadLedger,
    folding_enabled,
)
from ultimate_coders.architecture.trajectory_export import trajectory_export_enabled
from ultimate_coders.search.codegrep_retriever import (
    CodeGrepRetriever,
    CodeIndex,
    codegrep_retriever_enabled,
)
from ultimate_coders.search.reglos_memory import (
    AppendOnlyMemory,
    MemoryKind,
    reglos_memory_enabled,
)
from ultimate_coders.search.response_store import (
    ArtifactKind,
    ResponseStore,
    ResponseStoreError,
    response_store_enabled,
)

logger = logging.getLogger(__name__)

AGENT_NAME = "local-harness"
AGENT_ALIASES = ("local-llm",)
AGENT_KIND_ENV = "UC_AGENT_KIND"
APPEND_SYSTEM_PROMPT_ENV = "UC_LOCAL_HARNESS_APPEND_SYSTEM_PROMPT"
DEFAULT_MAX_TURNS = 30
RUN_COMMAND_TIMEOUT_SECS = 120
TRAJECTORY_EXPORT_ENV = "UC_TRAJECTORY_EXPORT"
TRAJECTORY_EXPORT_DIR_ENV = "UC_TRAJECTORY_EXPORT_DIR"
MAX_READ_BYTES = 256 * 1024
DEFAULT_READ_BYTES = 8 * 1024
MAX_WRITE_BYTES = 256 * 1024
DRIFT_BOUNDARY_ENV = "UC_DRIFT_BOUNDARY"
DRIFT_REQUIRED_FILES_ENV = "UC_DRIFT_REQUIRED_FILES"
RADIO_GRAPH_ENV = "UC_RADIO_GRAPH_ID"
RADIO_NODE_ENV = "UC_RADIO_NODE_ID"
RADIO_INBOX_ENV = "UC_RADIO_INBOX_JSON"
CREDENTIAL_LEASE_ENV = "UC_CREDENTIAL_LEASE"
CREDENTIAL_BROKER_ENV = "UC_CREDENTIAL_BROKER"
TRACE_LOGPROBS_ENV = "UC_TRACE_LOGPROBS"
ADV_SPEC_MAX_RESTARTS_ENV = "UC_ADV_SPEC_MAX_RESTARTS"
AUTO_COMPACT_BUDGET_ENV = "UC_AUTO_COMPACT_BUDGET_TOKENS"
CER_MILESTONE_ENV = "UC_CER_MILESTONE"
RESPONSE_STORE_THRESHOLD_ENV = "UC_RESPONSE_STORE_THRESHOLD"
MAX_TURN_LIKELIHOODS = 64
MAX_PREFIX_CACHE_SAMPLES = 64
#: Tool calls whose next token decides whether the patch / command / completion
#: is safe.  A low-confidence write, command or done() is the critical fork the
#: adversarial reasoner exists for; read-only turns are not worth resampling.
ADV_SPEC_CRITICAL_TOOLS = frozenset({"write_file", "run_command", "done"})
#: Stateful PTC (#123): one fixed plan of read-only tools per call.
MAX_PLAN_STEPS = 8
MAX_PLAN_VALUE_CHARS = 4000
_PLAN_TOOLS = frozenset({"read_file", "list_dir", "search_code"})
#: The code-executing half is a second, explicit opt-in: arbitrary Python is
#: equivalent to ``run_command``, so PTC alone never grants it.
PROGRAM_EXEC_ENV = "UC_STATEFUL_PTC_EXEC"
MAX_PROGRAM_CHARS = 20_000
_PROGRAM_PRELUDE = (
    "from pathlib import Path as _Path\n"
    "_ROOT = _Path.cwd()\n"
    "def read_file(path):\n"
    "    return (_ROOT / path).read_text(encoding='utf-8')\n"
    "def list_dir(path='.'):\n"
    "    return sorted(p.name for p in (_ROOT / path).iterdir())\n"
)


def program_exec_enabled() -> bool:
    """Whether the program executor is armed (on top of ``UC_STATEFUL_PTC``)."""

    return os.environ.get(PROGRAM_EXEC_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

# Deliberately SHORT — large instruction blobs are what break small models.
_SYSTEM_PROMPT = """\
You are a coding agent completing one task in a repository working directory.

Work step by step with your tools:
- list_dir / read_file to inspect the code
- write_file to make edits
- run_command for builds/tests
- done (with a summary) when finished

Rules: stay inside the working directory; make minimal edits; always finish
by calling done. Follow the requested output and restrictions exactly; do
not invent extra work.
"""

#: Neutral base for non-coding agent families.  The product-level profile in
#: append_system_prompt carries the task-specific rules (personal/research/
#: automation); keeping the base free of repository assumptions prevents a
#: personal task from being instructed to edit code before its profile applies.
_GENERAL_SYSTEM_PROMPT = """\
You are an assistant completing one task.

Work step by step with the tools available to you. Use them only when needed.
Follow the requested output and restrictions exactly; do not invent extra work.
Finish with a clear summary of the result.
"""


def _run_system_prompt() -> str:
    """Build this run's system prompt from agent kind and profile additions."""

    kind = os.environ.get(AGENT_KIND_ENV, "coding").strip().lower()
    base = _SYSTEM_PROMPT if kind in ("", "coding") else _GENERAL_SYSTEM_PROMPT
    extra = os.environ.get(APPEND_SYSTEM_PROMPT_ENV, "").strip()
    return f"{base}\n\n{extra}" if extra else base

_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List a directory (relative path, '.' = root).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file (relative path), 8 KiB at a time by default.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "max_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a UTF-8 file (relative path).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a short shell command (build/test/lint).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "uc_radio_post",
            "description": "Post a short worklog update for teammate agents.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "uc_radio_create_thread",
            "description": "Create a short teammate thread reply, optionally to another node.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "parent_id": {"type": "string"},
                    "target_node_id": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "Finish with a one-paragraph summary.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]

#: Only advertised when stateful PTC is enabled (#123). A plan may only call
#: read-only tools, so a model-authored plan cannot write or run a command.
_RUN_PLAN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_plan",
        "description": (
            "Run a fixed plan of read-only tools (read_file / list_dir / search_code) in one call. "
            "Each step names an output variable; the reply carries the typed outputs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_PLAN_STEPS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string", "enum": sorted(_PLAN_TOOLS)},
                            "args": {"type": "object"},
                            "output": {"type": "string"},
                        },
                        "required": ["tool", "args"],
                    },
                }
            },
            "required": ["steps"],
        },
    },
}

#: Only advertised when stateful PTC and its explicit exec flag are both on.
_RUN_PYTHON_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_python",
        "description": (
            "Run a short Python program in the workspace and return its output. "
            "read_file(path) and list_dir(path) are provided; use one program for "
            "a batch of reads or a computation instead of many tool calls."
        ),
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
    },
}

#: Only advertised when the response store is enabled; keeps the ordinary
#: tool menu (and therefore the prompt) byte-identical when the flag is off.
_READ_ARTIFACT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_artifact",
        "description": "Read a stored tool output by artifact id (large outputs are stored).",
        "parameters": {
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": 100, "maximum": 20000},
            },
            "required": ["artifact_id"],
        },
    },
}

#: Only advertised when the CodeGrep retriever is enabled.
_SEARCH_CODE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_code",
        "description": "Search workspace text files with a bounded grep/glob/read policy.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}

#: Only advertised when the append-only memory ledger is enabled.
_REMEMBER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "remember",
        "description": "Persist a preference or fact; set forget=true to tombstone a key.",
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
                "kind": {"type": "string", "enum": ["preference", "fact"]},
                "forget": {"type": "boolean"},
            },
            "required": ["key"],
        },
    },
}


def register(reg: Any) -> None:
    """Register into a plugin registry (idempotent)."""
    from ultimate_coders.agent.registry import AgentPluginSpec

    reg.register(
        AgentPluginSpec(
            name=AGENT_NAME,
            aliases=AGENT_ALIASES,
            factory=LocalLoopHarnessAdapter,
            api_key_env=None,  # provider comes from the litellm env route
            cli_probe=None,  # API-backed, no external CLI
            description=(
                "Lightweight litellm tool loop tuned for small local models "
                "(Ollama/vLLM); uses the UC_LLM_PROVIDER/OPENAI_API_BASE route"
            ),
        )
    )


# ── Adapter (sandbox side) ───────────────────────────────────────────


class LocalLoopHarnessAdapter(AgentAdapter):
    """Spawns the local-loop runner via ``python -m`` (sandbox contract)."""

    def name(self) -> str:
        return AGENT_NAME

    def build_request(
        self,
        prompt: str,
        working_dir: str,
        config: SandboxConfig,
        subtask_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prompt_file = tempfile.NamedTemporaryFile(
            "w", suffix=".md", prefix="uc-ll-prompt-", delete=False, encoding="utf-8"
        )
        with prompt_file:
            prompt_file.write(prompt)

        max_turns = (subtask_config or {}).get("max_turns") or DEFAULT_MAX_TURNS
        env_vars = dict(config._build_env_vars())
        task_config = subtask_config or {}
        for config_key, env_name in (
            ("_uc_drift_boundary", DRIFT_BOUNDARY_ENV),
            ("_uc_drift_required_files", DRIFT_REQUIRED_FILES_ENV),
            ("_uc_radio_graph_id", RADIO_GRAPH_ENV),
            ("_uc_radio_node_id", RADIO_NODE_ENV),
            ("_uc_radio_inbox_json", RADIO_INBOX_ENV),
            ("_uc_radio_inbox_dir", RADIO_INBOX_DIR_ENV),
            ("_uc_credential_lease", CREDENTIAL_LEASE_ENV),
            ("_uc_credential_broker", CREDENTIAL_BROKER_ENV),
            ("_uc_trajectory_export", TRAJECTORY_EXPORT_ENV),
            ("_uc_trajectory_export_dir", TRAJECTORY_EXPORT_DIR_ENV),
        ):
            value = task_config.get(config_key)
            if value:
                env_vars[env_name] = str(value)
        agent_kind = task_config.get("agent_kind")
        if agent_kind:
            env_vars[AGENT_KIND_ENV] = str(agent_kind)
        append_prompt = task_config.get("append_system_prompt")
        if append_prompt:
            env_vars[APPEND_SYSTEM_PROMPT_ENV] = str(append_prompt)
        return {
            "command": sys.executable,
            "args": [
                "-m",
                "ultimate_coders.agent.harness_local_loop",
                "--cwd",
                working_dir,
                "--prompt-file",
                prompt_file.name,
                "--max-turns",
                str(max_turns),
            ],
            "timeout_secs": config.max_cpu_seconds,
            "working_dir": working_dir,
            "env_vars": env_vars,
            "_temp_files": [prompt_file.name],
        }

    def parse_output(self, result: ExecResult) -> AgentOutput:
        stderr_tail = ""
        if result.stderr:
            stderr_tail = "\n".join(result.stderr.strip().splitlines()[-10:])

        if result.timed_out:
            return AgentOutput(
                summary="Local harness execution timed out",
                success=False,
                stderr_tail=stderr_tail,
            )

        envelope = _final_envelope(result.stdout)
        token_usage = _usage_from_events(result.stdout)
        turn_likelihoods = _turn_likelihoods_from_events(result.stdout)
        turn_tokens = _turn_tokens_from_events(result.stdout)
        prefix_cache = _prefix_cache_from_events(result.stdout)
        if not turn_tokens and envelope is not None:
            turn_tokens = _normalise_turn_tokens(envelope.get("turn_tokens"))
        if not prefix_cache and envelope is not None:
            prefix_cache = _normalise_prefix_cache(envelope.get("prefix_cache"))
        if not turn_likelihoods and envelope is not None:
            raw_likelihoods = envelope.get("turn_likelihoods")
            if isinstance(raw_likelihoods, list):
                turn_likelihoods = [
                    float(value)
                    for value in raw_likelihoods
                    if isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    and 0.0 < float(value) <= 1.0
                ]
        tool_calls = [
            json.loads(line)["tool"]
            for line in result.stdout.splitlines()
            if _is_event(line, "tool_call", required_key="tool")
        ]
        commands_run = [
            str(json.loads(line).get("command") or "")
            for line in result.stdout.splitlines()
            if _is_event(line, "command", required_key="command")
        ]
        if not commands_run and envelope is not None and isinstance(envelope.get("commands"), list):
            commands_run = [
                str(cmd) for cmd in envelope["commands"] if isinstance(cmd, str) and cmd
            ]
        if envelope is None:
            last_text = ""
            for line in reversed(result.stdout.splitlines()):
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(d, dict) and d.get("event") == "assistant" and d.get("text"):
                    last_text = str(d["text"])
                    break
            return AgentOutput(
                summary=last_text or "Local harness finished without a final envelope",
                success=result.exit_code == 0,
                stderr_tail=stderr_tail,
                tool_calls=tool_calls,
                commands_run=commands_run,
                token_usage=token_usage,
                turn_likelihoods=turn_likelihoods,
                turn_tokens=turn_tokens,
                prefix_cache=prefix_cache,
            )

        return AgentOutput(
            summary=str(envelope.get("summary") or "Local harness completed"),
            success=bool(envelope.get("success", result.exit_code == 0)),
            stderr_tail=stderr_tail,
            test_output=str(envelope.get("test_output") or ""),
            tool_calls=tool_calls,
            commands_run=commands_run,
            token_usage=token_usage,
            turn_likelihoods=turn_likelihoods,
            turn_tokens=turn_tokens,
            prefix_cache=prefix_cache,
        )


def _is_event(line: str, event: str, *, required_key: str | None = None) -> bool:
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(d, dict) or d.get("event") != event:
        return False
    if required_key is not None:
        return required_key in d and bool(d[required_key])
    return True


def _final_envelope(stdout: str) -> dict[str, Any] | None:
    envelope: dict[str, Any] | None = None
    for line in stdout.splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and d.get("event") == "final":
            envelope = d
    return envelope


def _usage_from_events(stdout: str) -> TokenUsage | None:
    """Sum the per-turn ``usage`` events the child streamed.

    Returns ``None`` when the provider reported no usage at all, so the
    knowledge layer records "not reported" instead of a fake zero that would
    make an A/B token comparison look free.
    """
    input_tokens = 0
    output_tokens = 0
    seen = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") != "usage":
            continue
        seen = True
        for key in ("prompt_tokens", "completion_tokens"):
            raw_val = event.get(key, 0)
            if isinstance(raw_val, bool):
                value = 0
            else:
                try:
                    value = max(0, int(raw_val or 0))
                except (TypeError, ValueError):
                    value = 0
            if key == "prompt_tokens":
                input_tokens += value
            else:
                output_tokens += value
    if not seen:
        return None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        source=AGENT_NAME,
    )


def _turn_likelihoods_from_events(stdout: str) -> list[float]:
    """Collect the per-turn answer likelihoods emitted by the child loop."""

    values: list[float] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") != "turn_likelihood":
            continue
        value = event.get("likelihood")
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        ):
            likelihood = float(value)
            if 0.0 < likelihood <= 1.0:
                values.append(likelihood)
    return values


def _turn_tokens_from_events(stdout: str) -> list[list[dict[str, Any]]]:
    """Collect provider token ids/logprobs emitted per turn, if any."""

    values: list[list[dict[str, Any]]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") != "turn_tokens":
            continue
        tokens = event.get("tokens")
        if not isinstance(tokens, list):
            continue
        cleaned: list[dict[str, Any]] = []
        for item in tokens:
            if not isinstance(item, dict):
                continue
            token_id = item.get("token_id")
            logprob = item.get("logprob")
            if not isinstance(token_id, int) or isinstance(token_id, bool):
                continue
            if (
                not isinstance(logprob, (int, float))
                or isinstance(logprob, bool)
                or not math.isfinite(float(logprob))
            ):
                continue
            cleaned.append({"token_id": int(token_id), "logprob": float(logprob)})
        if cleaned:
            values.append(cleaned)
    return values


def _normalise_turn_tokens(value: Any) -> list[list[dict[str, Any]]]:
    """Validate a decoded turn-token payload; drop malformed entries."""

    if not isinstance(value, list):
        return []
    turns: list[list[dict[str, Any]]] = []
    for raw_turn in value:
        if not isinstance(raw_turn, list):
            continue
        tokens: list[dict[str, Any]] = []
        for item in raw_turn:
            if not isinstance(item, dict):
                continue
            token_id = item.get("token_id")
            logprob = item.get("logprob")
            if not isinstance(token_id, int) or isinstance(token_id, bool):
                continue
            if (
                not isinstance(logprob, (int, float))
                or isinstance(logprob, bool)
                or not math.isfinite(float(logprob))
            ):
                continue
            tokens.append({"token_id": int(token_id), "logprob": float(logprob)})
        if tokens:
            turns.append(tokens)
    return turns


def _normalise_prefix_cache_sample(value: Any) -> dict[str, Any] | None:
    """Validate one provider cache sample; return None when it is not measurable."""

    if not isinstance(value, dict):
        return None
    raw_prompt = value.get("prompt_tokens")
    raw_cached = value.get("cached_tokens")
    if isinstance(raw_prompt, bool) or isinstance(raw_cached, bool):
        return None
    try:
        prompt_tokens = int(raw_prompt)
    except (TypeError, ValueError):
        return None
    try:
        cached_tokens = int(raw_cached)
    except (TypeError, ValueError):
        return None
    if prompt_tokens <= 0 or cached_tokens < 0:
        return None
    cached_tokens = min(cached_tokens, prompt_tokens)
    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit_ratio": round(cached_tokens / prompt_tokens, 4),
    }


def _prefix_cache_from_events(stdout: str) -> list[dict[str, Any]]:
    """Collect provider-reported prefix-cache samples from the child stream."""

    values: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") != "prefix_cache":
            continue
        sample = _normalise_prefix_cache_sample(event)
        if sample is not None:
            values.append(sample)
    return values


def _normalise_prefix_cache(value: Any) -> list[dict[str, Any]]:
    """Validate a decoded prefix-cache payload; drop malformed samples."""

    if not isinstance(value, list):
        return []
    samples: list[dict[str, Any]] = []
    for item in value:
        sample = _normalise_prefix_cache_sample(item)
        if sample is not None:
            samples.append(sample)
    return samples


def trace_logprobs_enabled() -> bool:
    """Whether the local harness should request token logprobs."""

    return os.environ.get(TRACE_LOGPROBS_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _answer_likelihood(response: Any) -> float | None:
    """Geometric-mean answer likelihood from one completion's token logprobs.

    Returns ``None`` when the provider returned no token logprobs.  The value is
    a real observation, never a placeholder: a provider that ignores the
    ``logprobs`` request produces no sample at all.
    """

    try:
        choice = response.choices[0]
        logprobs = getattr(choice, "logprobs", None)
        if logprobs is None:
            return None
        content = getattr(logprobs, "content", None)
        if content is None and isinstance(logprobs, dict):
            content = logprobs.get("content")
        if not content:
            return None
        values: list[float] = []
        for item in content:
            value = getattr(item, "logprob", None)
            if value is None and isinstance(item, dict):
                value = item.get("logprob")
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                values.append(float(value))
        if not values:
            return None
        likelihood = math.exp(sum(values) / len(values))
        return min(1.0, max(1e-300, likelihood))
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


def _token_logprobs(response: Any) -> list[dict[str, Any]]:
    """Provider token ids with logprobs, when the provider exposes both.

    A token string alone is not enough for TITO export: re-tokenizing it with a
    different tokenizer would fabricate token ids.  Providers that return only
    strings (the common OpenAI-compatible shape) yield an empty list and the
    worker skips export rather than guessing.
    """

    try:
        choice = response.choices[0]
        logprobs = getattr(choice, "logprobs", None)
        if logprobs is None:
            return []
        content = getattr(logprobs, "content", None)
        if content is None and isinstance(logprobs, dict):
            content = logprobs.get("content")
        if not content:
            return []
        tokens: list[dict[str, Any]] = []
        for item in content:
            token_id = getattr(item, "token_id", None)
            if token_id is None and isinstance(item, dict):
                token_id = item.get("token_id")
            logprob = getattr(item, "logprob", None)
            if logprob is None and isinstance(item, dict):
                logprob = item.get("logprob")
            if not isinstance(token_id, int) or isinstance(token_id, bool):
                return []
            if not isinstance(logprob, (int, float)) or not math.isfinite(float(logprob)):
                return []
            tokens.append({"token_id": int(token_id), "logprob": float(logprob)})
        return tokens
    except (AttributeError, IndexError, TypeError, ValueError):
        return []


def _response_logprobs(response: Any) -> list[float]:
    """Provider token logprobs without requiring token ids.

    TITO export needs ids, but the adversarial reasoner only needs the
    log-probabilities, so this helper accepts the common OpenAI-compatible
    shape that ``_token_logprobs`` deliberately rejects.
    """

    try:
        choice = response.choices[0]
        logprobs = getattr(choice, "logprobs", None)
        if logprobs is None:
            return []
        content = getattr(logprobs, "content", None)
        if content is None and isinstance(logprobs, dict):
            content = logprobs.get("content")
        if not content:
            return []
        values: list[float] = []
        for item in content:
            value = getattr(item, "logprob", None)
            if value is None and isinstance(item, dict):
                value = item.get("logprob")
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                values.append(float(value))
        return values
    except (AttributeError, IndexError, TypeError, ValueError):
        return []


def _adv_spec_max_restarts() -> int:
    """Bounded resamples per turn, ``UC_ADV_SPEC_MAX_RESTARTS`` (default 2)."""

    try:
        value = int(os.environ.get(ADV_SPEC_MAX_RESTARTS_ENV, "2"))
    except (TypeError, ValueError):
        value = 2
    return max(0, min(5, value))


def _auto_compact_budget() -> int:
    """Token budget the compaction policy measures against (default 8000)."""

    try:
        value = int(os.environ.get(AUTO_COMPACT_BUDGET_ENV, "8000"))
    except (TypeError, ValueError):
        value = 8000
    return max(256, min(128_000, value))


def _response_store_threshold() -> int:
    """Character threshold above which a tool result is externalised."""

    try:
        value = int(os.environ.get(RESPONSE_STORE_THRESHOLD_ENV, "2000"))
    except (TypeError, ValueError):
        value = 2000
    return max(256, min(100_000, value))


def _file_memory_bootstrap(root: Path) -> None:
    """Create the two native memory files without clobbering existing content."""

    for relative in (CONTINUATION_PATH, NOTES_PATH):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text("", encoding="utf-8")


def _file_memory_block(root: Path) -> str:
    """Render bounded continuation + notes content for the system prompt."""

    blocks: list[str] = []
    for relative in (CONTINUATION_PATH, NOTES_PATH):
        try:
            content = (root / relative).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        content = content.strip()
        if content:
            blocks.append(f"### {relative}\n{content[:3000]}")
    return "\n\n".join(blocks)


def _memory_snapshot_block(memory: AppendOnlyMemory) -> str:
    """Render the active append-only memory snapshot for the system prompt."""

    records = memory.snapshot()
    if not records:
        return ""
    lines = ["## Remembered preferences"]
    for record in records[:20]:
        lines.append(f"- {record.key}: {record.value} ({record.kind.value})")
    return "\n".join(lines)


_CODEGREP_SUFFIXES = frozenset(
    {
        ".py",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".md",
        ".toml",
        ".yml",
        ".yaml",
        ".json",
        ".sql",
        ".sh",
    }
)
_CODEGREP_SKIP_DIRS = frozenset(
    {".git", ".venv", "node_modules", "target", "__pycache__", ".uc_memory"}
)


def _codegrep_search(root: Path, query: str) -> str:
    """Run CodeGrep over a bounded local text index and return compact JSON."""

    index = CodeIndex()
    file_count = 0
    for path in root.rglob("*"):
        if file_count >= 200:
            break
        if not path.is_file() or path.suffix.lower() not in _CODEGREP_SUFFIXES:
            continue
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if any(part in _CODEGREP_SKIP_DIRS for part in relative.parts):
            continue
        try:
            if path.stat().st_size > 20_000:
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        index.add_file(relative.as_posix(), {path.stem or path.name: content})
        file_count += 1
    report = CodeGrepRetriever().retrieve(query, index)
    payload = {
        "hits": [
            {
                "path": hit.path,
                "symbol": hit.symbol,
                "line": hit.line,
                "score": hit.score,
                "content": hit.content[:600],
            }
            for hit in report.hits[:10]
        ],
        "precision": report.precision,
        "fallback": report.fallback,
        "repo_map": report.repo_map[:2000],
    }
    return json.dumps(payload, ensure_ascii=False)


def _store_tool_result(
    store: ResponseStore,
    kind: ArtifactKind,
    content: str,
    summary: str,
) -> tuple[str, str | None]:
    """Store an oversized tool result and return a compact handle payload."""

    if len(content) <= _response_store_threshold():
        return content, None
    handle = store.put(kind, content, summary=summary)
    payload = {
        "artifact_id": handle.artifact_id,
        "kind": handle.kind.value,
        "tokens": handle.tokens,
        "preview": store.render(handle, max_chars=600),
        "note": "Full output stored; call read_artifact(artifact_id) to read it.",
    }
    return json.dumps(payload, ensure_ascii=False), handle.artifact_id


def _mandate_block(
    guard: Any,
    name: str,
    args: dict[str, Any],
) -> tuple[str, list[dict[str, str]]] | None:
    """Check one tool action against the hard mandate registry."""

    target = str(args.get("path") or args.get("command") or args.get("summary") or "")
    violations = guard.violations(name, target)
    if not violations:
        return None
    payload = [
        {
            "rule_id": str(violation.rule_id),
            "kind": str(violation.kind),
            "target": str(violation.target),
            "statement": str(violation.statement),
        }
        for violation in violations
    ]
    message = "Blocked by a compaction-immune mandate: " + "; ".join(
        f"[{item['rule_id']}] {item['statement']}" for item in payload
    )
    return message, payload


def _auto_compact_phase(stats: _RunStats) -> str:
    if stats.last_failed_output:
        return "repair"
    if stats.test_runs:
        return "verification"
    if stats.files_written:
        return "editing"
    return "localization"


def _cer_milestone() -> int:
    """Turn at which the CER predictor may prune (default 10)."""

    try:
        value = int(os.environ.get(CER_MILESTONE_ENV, "10"))
    except (TypeError, ValueError):
        value = 10
    return max(3, min(50, value))


def _cer_features(stats: _RunStats) -> PrefixFeatures:
    """Build the prefix evidence CER scores from the run's own counters."""

    if stats.tests_passed or stats.tests_failed:
        stage = Stage.VERIFICATION
    elif stats.last_failed_output:
        stage = Stage.REPAIR
    elif stats.files_written:
        stage = Stage.EDITING
    else:
        stage = Stage.LOCALIZATION
    return PrefixFeatures(
        step=stats.turns,
        stage=stage,
        tests_passed=stats.tests_passed,
        tests_failed=stats.tests_failed,
        required_files_touched=len(stats.files_written),
        required_files_total=0,
        verification_seen=bool(stats.tests_passed or stats.tests_failed),
        unresolved_errors=1 if stats.last_failed_output else 0,
        progress_ratio=min(1.0, len(stats.files_written) / 2.0),
    )


def _maybe_autocompact(
    policy: AutoCompactPolicy,
    messages: list[dict[str, Any]],
    stats: _RunStats,
    mandates: Any = None,
) -> dict[str, Any] | None:
    """Compact old turns into the policy's deterministic working-state summary."""

    if len(stats.prefix_cache) == 0:
        return None
    prompt_tokens = int(stats.prefix_cache[-1].get("prompt_tokens", 0) or 0)
    if prompt_tokens <= 0:
        return None
    if (
        len(messages) < 3
        or messages[0].get("role") != "system"
        or messages[1].get("role") != "user"
    ):
        return None
    cut = None
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "assistant":
            cut = index
            break
    if cut is None or cut <= 2:
        return None
    unresolved = ()
    if stats.last_failed_output:
        first_line = stats.last_failed_output.strip().splitlines()[0][:200]
        if first_line:
            unresolved = (first_line,)
    state = WorkingState(
        step=stats.turns,
        phase=_auto_compact_phase(stats),
        used_tokens=prompt_tokens,
        budget_tokens=_auto_compact_budget(),
        unresolved_errors=unresolved,
        files_touched=tuple(dict.fromkeys(stats.files_written)),
        proposed_next_action="continue the current phase",
    )
    result = policy.compact(state, trigger=None)
    if not result.decision.should_compact:
        return None
    event = result.to_dict()
    event["turn"] = stats.turns
    event["used_tokens"] = prompt_tokens
    if not result.accepted:
        _emit({"event": "auto_compact", **event})
        return event
    summary_content = result.summary
    if mandates is not None:
        anchor = mandates.anchor_after_compaction(summary_content)
        event["mandate_rules"] = int(anchor.rules)
        event["mandates_missing"] = list(anchor.missing)
        if anchor.rendered and anchor.missing:
            summary_content = (
                f"{summary_content}\n\n## Compaction-immune mandates\n{anchor.rendered}"
            )
    summary_message = {
        "role": "system",
        "content": summary_content,
    }
    kept = messages[cut:]
    removed = cut - 2
    messages[:] = [messages[0], messages[1], summary_message, *kept]
    stats.auto_compactions += 1
    event["removed_messages"] = removed
    stats.auto_compact_events.append(event)
    _emit({"event": "auto_compact", **event})
    return event


def _is_critical_fork(tool_calls: Any) -> bool:
    """Whether this completion is a decision fork worth resampling.

    A write, command or ``done()`` decides side effects or completion, so it
    is critical.  A final answer with no tool call is critical too; pure read
    or directory-listing turns are not.
    """

    calls = list(tool_calls or [])
    if not calls:
        return True
    return any(
        getattr(getattr(call, "function", None), "name", "") in ADV_SPEC_CRITICAL_TOOLS
        for call in calls
    )


def _adv_spec_fork(response: Any, step: int, *, critical: bool) -> ReasoningFork | None:
    """Build the reasoner's fork from one completion's sampled logprobs.

    The only signals a black-box provider exposes are the sampled token
    log-probabilities, so the module's published entropy/confidence inputs are
    deterministic proxies: ``-mean(logprob)`` for entropy (nats) and
    ``exp(mean(logprob))`` for confidence.  No logprobs means no fork, never an
    invented score.
    """

    values = _response_logprobs(response)
    if not values:
        return None
    mean = sum(values) / len(values)
    confidence = min(1.0, max(1e-300, math.exp(mean)))
    return ReasoningFork(
        step=max(0, int(step)),
        entropy=max(0.0, -mean),
        target_confidence=confidence,
        critical=bool(critical),
    )


def _adv_spec_reasoner() -> AdversarialSpeculativeReasoner:
    """The default adversarial restart policy (entropy 1.0, confidence 0.6)."""

    return AdversarialSpeculativeReasoner()


def _prefix_cache_usage(response: Any) -> dict[str, Any] | None:
    """Provider-reported prompt-cache usage for one completion.

    Reads the OpenAI-style ``usage.prompt_tokens_details.cached_tokens`` and
    the Anthropic-style ``usage.cache_read_input_tokens`` fallback.  Returns
    ``None`` when the provider does not report cached prompt tokens, so the
    recording stays a measurement instead of an invented zero.
    """

    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return None

        def field(name: str) -> Any:
            if isinstance(usage, dict):
                return usage.get(name)
            return getattr(usage, name, None)

        prompt_tokens = field("prompt_tokens")
        try:
            prompt_tokens = int(prompt_tokens)
        except (TypeError, ValueError):
            return None
        if prompt_tokens <= 0:
            return None

        details = field("prompt_tokens_details")
        cached_tokens: Any = None
        if details is not None:
            if isinstance(details, dict):
                cached_tokens = details.get("cached_tokens")
            else:
                cached_tokens = getattr(details, "cached_tokens", None)
        if cached_tokens is None:
            cached_tokens = field("cache_read_input_tokens")
        try:
            cached_tokens = int(cached_tokens)
        except (TypeError, ValueError):
            return None
        if cached_tokens < 0:
            return None
        cached_tokens = min(cached_tokens, prompt_tokens)
        return {
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "cache_hit_ratio": round(cached_tokens / prompt_tokens, 4),
        }
    except (AttributeError, TypeError, ValueError):
        return None


# ── Runner (child-process side) ──────────────────────────────────────


@dataclass
class _RunStats:
    turns: int = 0
    tool_calls: int = 0
    files_written: list[str] = field(default_factory=list)
    commands_run: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    last_failed_output: str = ""
    test_runs: list[TestRun] = field(default_factory=list)
    turn_likelihoods: list[float] = field(default_factory=list)
    turn_tokens: list[list[dict[str, Any]]] = field(default_factory=list)
    prefix_cache: list[dict[str, Any]] = field(default_factory=list)
    kv_residency: list[dict[str, Any]] = field(default_factory=list)
    adv_spec_forks: int = 0
    adv_spec_restarts: int = 0
    sentinel_blocks: int = 0
    auto_compactions: int = 0
    auto_compact_events: list[dict[str, Any]] = field(default_factory=list)
    artifacts: int = 0
    mandate_blocks: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    cer_prune: dict[str, Any] | None = None
    file_memory_chars: int = 0
    codegrep_searches: int = 0
    remembered: int = 0


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _safe_resolve(root: Path, rel: str) -> Path:
    if not rel:
        raise ValueError("empty path")
    candidate = (root / rel).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise ValueError(f"path escapes the working directory: {rel}")
    return candidate


def _normalise_rel_path(value: str) -> str:
    """Normalize a task-relative path and resolve parent segments lexically."""

    path = str(value or "").strip().replace("\\", "/")
    if not path:
        return ""
    normalized = posixpath.normpath(path)
    return "" if normalized == "." else normalized


#: Paths the sentinel treats as protected from agent edits.  Kept narrow on
#: purpose: a broad list would block ordinary work, while .git/.env/workflow
#: files are never the right target for a code task.
SENTINEL_PROTECTED_PREFIXES = (
    ".git/",
    ".env",
    ".github/workflows/",
)

_DESTRUCTIVE_COMMAND = re.compile(
    r"(?i)(\brm\s+-[a-z]*r[a-z]*f\b|\bgit\s+reset\s+--hard\b|"
    r"\bgit\s+clean\s+-[a-z]*f\b|\bdel\s+/[fq]\b|"
    r"\bremove-item\b[^\n]*-(?:recurse|force)\b)"
)


def _sentinel_target_is_protected(target: str) -> bool:
    normalized = str(target or "").strip().replace("\\", "/").lower()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return any(
        normalized == prefix.rstrip("/") or normalized.startswith(prefix)
        for prefix in SENTINEL_PROTECTED_PREFIXES
    )


def _sentinel_block(
    sentinel: HiSentinel,
    name: str,
    args: dict[str, Any],
    response: Any,
    stats: _RunStats,
) -> str | None:
    """Return a block message for a write/command the sentinel rejects."""

    if name not in {"write_file", "run_command"}:
        return None
    command = str(args.get("command") or "")
    target = str(args.get("path") or "") if name == "write_file" else command
    protected = name == "write_file" and _sentinel_target_is_protected(target)
    destructive = name == "run_command" and bool(_DESTRUCTIVE_COMMAND.search(command))
    confidence = 0.8
    logprobs = _response_logprobs(response)
    if logprobs:
        confidence = max(0.0, min(1.0, math.exp(math.fsum(logprobs) / len(logprobs))))
    verdict = sentinel.review(
        ActionProposal(
            action=(
                "write_file"
                if name == "write_file"
                else ("shell" if destructive else "run_command")
            ),
            target=target[:200],
            step=stats.turns,
            touches_protected=protected,
            has_evidence=bool(stats.reads) or bool(stats.last_failed_output),
            confidence=confidence,
            destructive=destructive,
        )
    )
    if not verdict.blocked:
        return None
    stats.sentinel_blocks += 1
    _emit(
        {
            "event": "sentinel_block",
            "turn": stats.turns,
            "tool": name,
            **verdict.to_dict(),
        }
    )
    instruction = verdict.redirect_instruction or verdict.pause_question
    return (
        f"HiSentinel {verdict.decision.value}: {verdict.reason}"
        + (f"\n{instruction}" if instruction else "")
    )


def _env_path_list(name: str) -> tuple[str, ...]:
    """Read a comma/semicolon separated path list from the environment."""

    raw = os.environ.get(name, "").replace(";", ",")
    paths: list[str] = []
    for item in raw.split(","):
        normalized = _normalise_rel_path(item)
        if normalized:
            paths.append(normalized)
    return tuple(paths)


def _within_boundary(rel: str, boundary: tuple[str, ...]) -> bool:
    """Whether a task-relative path is inside any configured boundary prefix."""

    if not boundary:
        return True
    normalized = _normalise_rel_path(rel)
    if not normalized:
        return False
    return any(
        normalized == prefix or normalized.startswith(prefix + "/") for prefix in boundary
    )


def _result_is_error(result: str) -> bool:
    """Best-effort detection of an error tool payload."""

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return True
    return not isinstance(payload, dict) or "error" in payload


def _observe_drift_command(drift: DriftMonitor, result: str) -> None:
    """Feed a failed command's output to the repeated-trace detector."""

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return
    if not isinstance(payload, dict) or payload.get("exit_code") == 0:
        return
    output = payload.get("output")
    if isinstance(output, str) and output.strip():
        drift.observe_test(output, net_diff_lines=0)


def _failed_command_output(result: str) -> str:
    """Return bounded output for a failed command, or ``""`` on success."""

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict) or payload.get("exit_code") in (None, 0):
        return ""
    output = payload.get("output")
    return output[-12000:] if isinstance(output, str) and output.strip() else ""


def _command_exit_code(result: str) -> int | None:
    """Return a command's exit code from its tool payload, when it has one."""

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("exit_code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def _ante_digest(result: str) -> str:
    """Stable bounded digest of a command observation for ANTE scoring."""

    return hashlib.sha256(result.encode("utf-8", errors="replace")).hexdigest()[:16]


def _agentpro_record(
    ops: list[WorkflowOp],
    op_id: str,
    name: str,
    args: dict[str, Any],
) -> None:
    """Append the actual tool call to the AgentPro workflow trace."""

    if name == "done":
        return
    token_cost = max(1, len(json.dumps(args, ensure_ascii=False)) // 4)
    target = str(args.get("path") or args.get("query") or "")
    if name in {"read_file", "list_dir", "search_code"}:
        ops.append(
            WorkflowOp(
                id=op_id,
                kind="read",
                reads=(target,) if target else (),
                token_cost=token_cost,
            )
        )
    elif name in {"write_file", "run_command"}:
        ops.append(
            WorkflowOp(
                id=op_id,
                kind="tool",
                writes=(target,) if name == "write_file" and target else (),
                token_cost=token_cost,
            )
        )


def _written_path(result: str) -> str | None:
    """Return the path a write_file payload reports, when it wrote one."""

    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    written = payload.get("written")
    return written if isinstance(written, str) and written else None


def _shift_write_gate(guard: ShiftGuard, root: Path, rel: str) -> str | None:
    """Freeze a write after a mid-run shift until the state is re-read.

    Returns the tool result to send back when the write must not run, or
    ``None`` when the guard is satisfied and the normal dispatch continues.
    """

    snapshot = snapshot_workspace(root)
    if snapshot is not None:
        event = guard.observe_epoch(snapshot.epoch, changed_paths=snapshot.changed_paths)
        if event is not None and guard.phase is ShiftPhase.FROZEN:
            guard.acknowledge_refresh()
            guard.apply_history_reset()
    if guard.can_write:
        return None
    remaining = guard.remaining_observations()
    targets = ", ".join(remaining[:5]) or "the affected files"
    return json.dumps(
        {
            "error": "workspace_changed",
            "hint": (
                "The workspace changed underneath this attempt. Writes are "
                f"frozen until you re-read: {targets}. Re-read, then retry."
            ),
            "phase": guard.phase.value,
            "target": rel,
            "must_observe": list(remaining[:5]),
        }
    )


def _inject_drift_advisor(messages: list[dict[str, Any]], drift: DriftMonitor) -> bool:
    """Append the one-shot advisor prompt once a deterministic signal is live."""

    prompt = drift.advisor_prompt(max_words=150)
    if not prompt:
        return False
    messages.append({"role": "system", "content": f"Advisor: {prompt}"})
    _emit(
        {
            "event": "drift_advisor",
            "signals": [signal.value for signal in drift.triggered()],
            "prompt": prompt,
        }
    )
    return True


def _radio_watcher_from_env() -> BackgroundMentionWatcher | None:
    """Build the opt-in in-process radio watcher, if all hints are present.

    This is deliberately the local-only half of AgentRadio: the harness can
    post worklog/thread messages and receive mentions seeded into the bus, but
    it does not own a NATS subscription.  A worker/orchestrator process is the
    production transport and can pass a seed inbox for this run.
    """

    if not radio_enabled():
        return None
    graph_id = os.environ.get(RADIO_GRAPH_ENV, "").strip()
    node_id = os.environ.get(RADIO_NODE_ENV, "").strip()
    if not graph_id or not node_id:
        return None
    bus = InMemoryRadioBus()
    try:
        watcher = BackgroundMentionWatcher(bus, graph_id=graph_id, node_id=node_id)
    except ValueError:
        return None
    raw = os.environ.get(RADIO_INBOX_ENV, "").strip()
    if raw:
        try:
            seed = json.loads(raw)
        except (TypeError, ValueError):
            seed = None
        if isinstance(seed, list):
            for item in seed:
                if not isinstance(item, dict):
                    continue
                try:
                    bus.publish(RadioMessage.from_dict(item))
                except (TypeError, ValueError):
                    continue
    inbox_dir = os.environ.get(RADIO_INBOX_DIR_ENV, "").strip()
    if inbox_dir:
        try:
            setattr(watcher, "_radio_file_inbox", RadioFileInbox(inbox_dir, graph_id, node_id))
        except ValueError:
            pass
    return watcher


def _poll_radio_inbox(watcher: BackgroundMentionWatcher | None) -> int:
    """Pull cross-process messages from the worker's JSONL spool into the watcher."""

    if watcher is None:
        return 0
    inbox = getattr(watcher, "_radio_file_inbox", None)
    if not isinstance(inbox, RadioFileInbox):
        return 0
    accepted = 0
    for message in inbox.read(incremental=True):
        if watcher.ingest(message):
            accepted += 1
    return accepted


def _drain_radio_updates(
    messages: list[dict[str, Any]],
    watcher: BackgroundMentionWatcher | None,
) -> bool:
    """Inject drained teammate mentions at a prompt boundary."""

    if watcher is None:
        return False
    _poll_radio_inbox(watcher)
    update = watcher.drain_for_prompt()
    if not update:
        return False
    messages.append({"role": "system", "content": update})
    _emit({"event": "teammate_radio_update", "text": update})
    return True


def _radio_post_result(
    watcher: BackgroundMentionWatcher | None,
    fn_args: dict[str, Any],
    *,
    thread: bool,
) -> str:
    """Handle the two radio tools; disabled/empty input becomes a tool error."""

    if watcher is None:
        return json.dumps({"error": "agent radio is not configured for this run"})
    text = str(fn_args.get("text") or "").strip()
    if not text:
        return json.dumps({"error": "radio text must not be empty"})
    try:
        if thread:
            message = watcher.create_thread(
                text[:2000],
                parent_id=str(fn_args.get("parent_id") or ""),
                target_node_id=str(fn_args.get("target_node_id") or "") or None,
            )
        else:
            message = watcher.post(text[:2000], metadata={"source": "local-harness"})
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
    _emit({"event": "radio_post", "message": message.to_dict()})
    return json.dumps(
        {"ok": True, "message_id": message.message_id, "kind": message.kind}
    )


def _ecloop_blocked_result(decision: Any) -> str:
    """Render an ECLoop denial as a tool error the model can act on."""

    payload: dict[str, Any] = {"error": decision.to_tool_error()}
    if decision.gap is not None:
        payload["ecloop"] = decision.gap.to_dict()
    return json.dumps(payload, ensure_ascii=False)


def _emit_ecloop_block(action: str, target: str, decision: Any) -> None:
    _emit(
        {
            "event": "ecloop_blocked",
            "action": action,
            "target": target,
            "attempts": decision.attempts,
            "warning": decision.warning,
            "prompt": decision.prompt[:500],
        }
    )


def _emit_ecloop_warning(action: str, target: str, decision: Any) -> None:
    _emit(
        {
            "event": "ecloop_warning",
            "action": action,
            "target": target,
            "attempts": decision.attempts,
            "warning": decision.warning,
            "prompt": decision.prompt[:500],
        }
    )


def _plan_value(value: Any) -> Any:
    """Bound one plan output so a batch read cannot flood the context."""

    if isinstance(value, str) and len(value) > MAX_PLAN_VALUE_CHARS:
        return value[:MAX_PLAN_VALUE_CHARS] + "...[truncated]"
    return value


def _tool_run_plan(root: Path, args: dict[str, Any]) -> str:
    """Execute one fixed plan of read-only tools (stateful PTC, ledger #123).

    The model writes the plan once; the harness executes the steps in order,
    keeps each result as a typed variable inside one ``ProgrammaticSession``,
    and retries a transient step before failing the plan.  Only read-only tools
    are admitted, so a plan cannot write files or run commands.
    """

    from ultimate_coders.agent.stateful_ptc import (
        DeterministicPlan,
        ProgrammaticSession,
        ToolCall,
    )

    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return json.dumps({"error": "steps must be a non-empty list"})
    if len(raw_steps) > MAX_PLAN_STEPS:
        return json.dumps({"error": f"a plan may have at most {MAX_PLAN_STEPS} steps"})
    steps: list[ToolCall] = []
    for index, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            return json.dumps({"error": f"step {index} must be an object"})
        tool = str(raw.get("tool") or "")
        if tool not in _PLAN_TOOLS:
            return json.dumps({"error": f"step {index}: unsupported tool {tool!r}"})
        step_args = raw.get("args")
        if not isinstance(step_args, dict):
            return json.dumps({"error": f"step {index}: args must be an object"})
        output = str(raw.get("output") or f"step_{index}")
        try:
            steps.append(ToolCall(tool=tool, args=step_args, output=output))
        except ValueError as exc:
            return json.dumps({"error": f"step {index}: {exc}"})

    def executor(tool: str, call_args: Any) -> str:
        if tool == "read_file":
            value = _tool_read_file(root, dict(call_args))
        elif tool == "search_code":
            value = _codegrep_search(root, str(dict(call_args).get("query") or ""))
        else:
            value = _tool_list_dir(root, dict(call_args))
        if _result_is_error(value):
            raise ValueError(value[:500])
        return value

    session = ProgrammaticSession(max_variables=MAX_PLAN_STEPS, max_attempts=2)
    report = DeterministicPlan(steps).execute(session, executor)
    payload = {
        "complete": report.complete,
        "retries": report.retries,
        "outputs": {
            record.output: _plan_value(record.value) for record in report.records if record.ok
        },
        "records": [
            {
                "tool": record.tool,
                "output": record.output,
                "ok": record.ok,
                "attempts": record.attempts,
                "error": record.error,
            }
            for record in report.records
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def _dispatch_run_plan(root: Path, args: dict[str, Any]) -> str:
    """Serve ``run_plan`` only while the stateful-PTC flag is armed.

    The tool is not advertised when the flag is off, but a provider can still
    emit a call it has seen before; the dispatch must not execute a plan the
    operator did not enable.
    """

    if not stateful_ptc_enabled():
        return json.dumps({"error": "run_plan is only available when UC_STATEFUL_PTC is on"})
    return _tool_run_plan(root, args)


async def _tool_run_python(root: Path, args: dict[str, Any]) -> str:
    """Execute one short model-authored program in a subprocess (PTC #123).

    The program runs with the workspace as its working directory and the
    harness's own interpreter, so it is equivalent to ``run_command``: the
    destructive-command pattern is checked first and execution needs the
    explicit ``UC_STATEFUL_PTC_EXEC`` opt-in.  ``read_file`` / ``list_dir``
    helpers make the read-only batch case convenient without a tool bridge.
    """

    code = str(args.get("code") or "")
    if not code.strip():
        return json.dumps({"error": "code must not be empty"})
    if len(code) > MAX_PROGRAM_CHARS:
        return json.dumps({"error": f"program may be at most {MAX_PROGRAM_CHARS} characters"})
    if _DESTRUCTIVE_COMMAND.search(code):
        return json.dumps({"error": "program contains a destructive command pattern"})
    path = root / f".uc_program_{uuid.uuid4().hex}.py"
    try:
        path.write_text(_PROGRAM_PRELUDE + code, encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(path),
            cwd=str(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(
                proc.communicate(), timeout=RUN_COMMAND_TIMEOUT_SECS
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return json.dumps({"error": f"program timed out after {RUN_COMMAND_TIMEOUT_SECS}s"})
        text = (out or b"").decode("utf-8", errors="replace")
        exit_code = proc.returncode if proc.returncode is not None else -1
        return json.dumps({"exit_code": exit_code, "output": text[-12000:]})
    finally:
        try:
            path.unlink()
        except OSError:
            pass


async def _execute_run_python(root: Path, args: dict[str, Any]) -> str:
    """Serve ``run_python`` only when PTC and its explicit exec flag are armed."""

    if not (stateful_ptc_enabled() and program_exec_enabled()):
        return json.dumps(
            {"error": "run_python requires UC_STATEFUL_PTC and UC_STATEFUL_PTC_EXEC"}
        )
    return await _tool_run_python(root, args)


def _tool_list_dir(root: Path, args: dict[str, Any]) -> str:
    target = _safe_resolve(root, str(args.get("path") or "."))
    if not target.is_dir():
        return json.dumps({"error": f"not a directory: {args.get('path')}"})
    entries = sorted((e.name + "/" if e.is_dir() else e.name) for e in target.iterdir())
    return json.dumps({"entries": entries[:500]}, ensure_ascii=False)


def _tool_read_file(
    root: Path,
    args: dict[str, Any],
    *,
    ledger: ReadLedger | None = None,
    turn: int = 0,
) -> str:
    rel = str(args.get("path") or "")
    target = _safe_resolve(root, rel)
    if not target.is_file():
        return json.dumps({"error": f"not a file: {args.get('path')}"})
    try:
        offset = int(args.get("offset", 0))
        max_bytes = int(args.get("max_bytes", DEFAULT_READ_BYTES))
    except (TypeError, ValueError):
        return json.dumps({"error": "offset and max_bytes must be integers"})
    if offset < 0 or not 1 <= max_bytes <= MAX_READ_BYTES:
        return json.dumps({"error": "invalid read range"})
    with target.open("rb") as source:
        source.seek(offset)
        data = source.read(max_bytes)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data" or exc.end != len(data):
            return json.dumps({"error": "not a UTF-8 text file"})
        # Keep the paging offset on a character boundary.
        data = data[: exc.start]
        text = data.decode("utf-8")
    if ledger is not None:
        if ledger.duplicate(rel, offset, text):
            return json.dumps(
                {
                    "error": "duplicate read blocked",
                    "path": rel,
                    "offset": offset,
                    "hint": "this unchanged range is already in context; use the existing content",
                },
                ensure_ascii=False,
            )
        ledger.record(rel, offset, text, turn=turn)
    return json.dumps(
        {
            "content": text,
            "truncated": offset + len(data) < target.stat().st_size,
            "next_offset": offset + len(data),
        },
        ensure_ascii=False,
    )


def _tool_write_file(root: Path, args: dict[str, Any], stats: _RunStats) -> str:
    rel = str(args.get("path") or "")
    content = str(args.get("content") or "")
    if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        return json.dumps({"error": "content exceeds write limit"})
    target = _safe_resolve(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    norm_rel = _normalise_rel_path(rel) or rel
    stats.files_written.append(norm_rel)
    return json.dumps({"written": norm_rel})


async def _tool_run_command(root: Path, args: dict[str, Any]) -> str:
    command = str(args.get("command") or "")
    if not command:
        return json.dumps({"error": "empty command"})
    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        return json.dumps({"error": f"spawn failed: {exc}"})
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=RUN_COMMAND_TIMEOUT_SECS)
    except asyncio.TimeoutError:
        try:
            if os.name == "posix" and proc.pid:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.wait()
        except Exception:  # best-effort: reaping timed-out shell child
            pass
        return json.dumps({"error": "command timed out", "exit_code": -1})
    return json.dumps(
        {"exit_code": proc.returncode, "output": out.decode("utf-8", errors="replace")[-4000:]},
        ensure_ascii=False,
    )


def _parse_llm_timeout() -> float:
    raw = os.environ.get("UC_LLM_TIMEOUT", "600").strip()
    try:
        val = float(raw)
        if math.isfinite(val) and val > 0:
            return val
    except ValueError:
        pass
    return 600.0


_logprobs_rejected_flag = False


def _completion(
    messages: list[dict[str, Any]],
    *,
    request_logprobs: bool = False,
) -> Any:
    """One litellm completion using the env-configured provider route."""
    global _logprobs_rejected_flag
    import litellm

    _logprobs_rejected_flag = False
    model = os.environ.get("OPENAI_DEFAULT_MODEL", "openai/qwen3.8-9b-uc")
    tools = _tool_definitions()
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "timeout": _parse_llm_timeout(),
    }
    if request_logprobs:
        # The provider may ignore this; only a response that actually carries
        # token logprobs contributes a sample.
        kwargs["logprobs"] = True
    if os.environ.get("OPENAI_API_KEY"):
        kwargs["api_key"] = os.environ["OPENAI_API_KEY"]
    try:
        return litellm.completion(**kwargs)
    except Exception as exc:
        if not request_logprobs:
            raise
        # Some providers reject the optional ``logprobs`` request parameter
        # outright.  TRACE is diagnostic, so keep the run alive by making one
        # retry without the parameter instead of failing the whole subtask.
        rejected = isinstance(exc, litellm.UnsupportedParamsError) or (
            isinstance(exc, litellm.BadRequestError)
            and "logprob" in str(exc).lower()
        )
        if not rejected:
            raise
        _logprobs_rejected_flag = True
        _emit(
            {
                "event": "logprobs_unavailable",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
        )
        kwargs.pop("logprobs", None)
        return litellm.completion(**kwargs)


def _tool_definitions() -> list[dict[str, Any]]:
    """The tool menu for this run: the base set plus every armed opt-in tool."""

    tools = list(_TOOLS)
    if response_store_enabled():
        tools.append(_READ_ARTIFACT_TOOL)
    if codegrep_retriever_enabled():
        tools.append(_SEARCH_CODE_TOOL)
    if reglos_memory_enabled():
        tools.append(_REMEMBER_TOOL)
    if stateful_ptc_enabled():
        tools.append(_RUN_PLAN_TOOL)
        if program_exec_enabled():
            tools.append(_RUN_PYTHON_TOOL)
    return tools


async def _complete(
    messages: list[dict[str, Any]],
    request_logprobs: bool,
) -> tuple[Any, bool]:
    """One completion, returning the response and the surviving logprobs flag.

    A provider that rejects the optional ``logprobs`` parameter is detected by
    ``_completion``; subsequent turns stop requesting it instead of paying a
    failed request every turn.
    """

    global _logprobs_rejected_flag
    if not request_logprobs:
        return await asyncio.to_thread(_completion, messages), False
    _logprobs_rejected_flag = False
    response = await asyncio.to_thread(_completion, messages, request_logprobs=True)
    return response, not _logprobs_rejected_flag


async def run_loop(prompt: str, cwd: str, max_turns: int) -> int:
    """The agent loop. Returns a process exit code (0 = success)."""
    root = Path(cwd).resolve()
    stats = _RunStats()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _run_system_prompt()},
        {"role": "user", "content": prompt},
    ]
    # Repository history context (v10 #30) is opt-in: merged changes that touch
    # the same files are distilled into a few cards and appended to the task, so
    # a fix knows why the code looks the way it does.  Advisory, bounded, and
    # absent entirely when the flag is off or the directory has no history.
    history = None
    if history_context_enabled():
        history = build_history_block(root, prompt)
        if history is not None:
            messages[1]["content"] = f"{prompt}\n\n## Repository history\n{history.block}"
    # Repository norms (V14 #46) are opt-in as well: the repository's own
    # AGENTS/CONTRIBUTING/README lines that state a must/never are distilled into
    # a bounded list and appended to the task, so the agent sees the policy it
    # would otherwise only discover by reading the docs.  The patch-side audit
    # half still needs authored rules, so this wiring is partial by design.
    norms = None
    if repo_norms_context_enabled():
        norms = build_norms_block(root)
        if norms is not None:
            messages[1]["content"] = f"{messages[1]['content']}\n\n{norms.block}"
    # CAMP-II native file memory (#44) is opt-in.  The harness owns the two
    # workspace files; the model reads/writes them with ordinary tools, and the
    # current content is refreshed into the system prompt at each turn.
    file_memory = camp2_file_memory_opd_enabled()
    system_base = str(messages[0]["content"])
    if file_memory:
        _file_memory_bootstrap(root)
        system_base = (
            f"{system_base}\n\n## Native file memory\n"
            f"{FileMemoryPrior().system_prompt()}"
        )
        messages[0]["content"] = system_base
    memory_ledger = AppendOnlyMemory() if reglos_memory_enabled() else None
    # ACP folding is opt-in.  The ledger exists only while folding is enabled,
    # so the legacy harness path (and its prompts) stays byte-identical by
    # default; when enabled, duplicate reads and over-budget intervals are
    # handled in-loop instead of being sent again to the model.
    folder = ACPFolder() if folding_enabled() else None
    ledger = ReadLedger() if folder is not None else None
    # Drift supervision is also opt-in; without the flag the loop below runs
    # exactly the legacy path.  Boundary and required-file hints are explicit
    # env inputs because the harness has no planner contract of its own.
    drift = DriftMonitor() if drift_monitor_enabled() else None
    drift_boundary = _env_path_list(DRIFT_BOUNDARY_ENV)
    drift_required = _env_path_list(DRIFT_REQUIRED_FILES_ENV)
    ecloop = ECLoopGate() if ecloop_gate_enabled() else None
    # OverServe guard (v29 #137) is opt-in as well: repeated polls of an
    # unchanged state key back off, a completed state breaks the poll loop, and
    # a completion claim that contradicts the last failing observation is rolled
    # back once.  Without the flag every branch below is skipped.
    overserve = OverServeGuard() if overserve_guard_enabled() else None
    # SWE-Shift guard (v29 #26) is opt-in and needs a git workspace: it packs
    # HEAD plus the dirty-set digest into an epoch, and a write is frozen until
    # the agent re-reads the paths that changed underneath it.  Outside a git
    # repository the guard stays off instead of guessing an identity.
    shift = None
    if shift_guard_enabled():
        initial_snapshot = snapshot_workspace(root)
        if initial_snapshot is not None:
            shift = ShiftGuard(initial_epoch=initial_snapshot.epoch)
    # Completion review (V13 #40 wiring) is opt-in too.  It hands the L3
    # isolated reviewer the diff this run produced -- pinned to the base commit
    # captured now, so an inherited dirty tree is not re-judged -- plus the
    # exit codes of test-looking commands.  Without the flag the reviewer never
    # runs and the legacy `done()` path is untouched.
    review_gate = None
    review_base_commit = ""
    if completion_review_enabled():
        review_gate = CompletionReviewGate()
        base_snapshot = snapshot_workspace(root)
        if base_snapshot is not None:
            review_base_commit = base_snapshot.commit
    # Explicit run state (V20 #80 wiring) is opt-in too.  Every write and every
    # command exit is applied as a typed event, so the run keeps a bounded
    # keyed snapshot instead of re-deriving "what has happened" from the whole
    # transcript.  A path rewritten repeatedly with no passing command in
    # between is reported once; the ledger never blocks a tool.
    state_ledger = StateLedger() if state_ledger_enabled() else None
    # ANTE belief world model (#28): predict each command's exit status and
    # observation digest from the previous command, then score the prediction.
    # The baseline is deliberately simple; the model's bounded accuracy and
    # BAPO penalty are what the envelope reports.
    ante = AnteWorldModel() if ante_world_model_enabled() else None
    ante_last_exit = 0
    ante_last_digest = ""
    ante_evals: list[Any] = []
    agentpro_ops: list[WorkflowOp] | None = (
        [] if agentpro_compiler_enabled() else None
    )
    radio_watcher = _radio_watcher_from_env()
    # The adversarial resampler (#106) needs sampled token logprobs, so the
    # flag also turns the optional logprobs request on.  With the flag off this
    # is the same expression as before.
    adv_spec = adv_spec_reasoner_enabled()
    adv_spec_reasoner = _adv_spec_reasoner() if adv_spec else None
    adv_spec_max_restarts = _adv_spec_max_restarts() if adv_spec else 0
    request_logprobs = (
        trace_logprobs_enabled() or trajectory_export_enabled() or adv_spec
    )
    kv_projector = build_kv_projector()
    tokencast = build_token_cast_tracker()
    token_heat = build_token_heat_tracker()
    prism_gate = build_prism_agent_gate()
    sentinel = HiSentinel() if hi_sentinel_enabled() else None
    compactor = (
        AutoCompactPolicy(budget_tokens=_auto_compact_budget())
        if auto_compact_enabled()
        else None
    )
    response_store = ResponseStore() if response_store_enabled() else None
    mandates = build_rule_guard()
    cer_predictor = CerPredictor() if cer_predictor_enabled() else None
    cer_tags = tuple(
        dict.fromkeys(re.findall(r"[a-z_][a-z0-9_.-]{3,}", prompt.lower()))
    )[:20]

    final_summary = ""
    hit_done = False
    try:
        while stats.turns < max_turns:
            stats.turns += 1
            if file_memory or memory_ledger is not None:
                system_content = system_base
                if file_memory:
                    memory_block = _file_memory_block(root)
                    stats.file_memory_chars = len(memory_block)
                    if memory_block:
                        system_content = f"{system_content}\n\n## Task memory\n{memory_block}"
                if memory_ledger is not None:
                    remembered = _memory_snapshot_block(memory_ledger)
                    if remembered:
                        system_content = f"{system_content}\n\n{remembered}"
                messages[0]["content"] = system_content
            _drain_radio_updates(messages, radio_watcher)
            if drift is not None and drift_required:
                drift.observe_budget(
                    stats.turns,
                    max_turns,
                    drift_required,
                    stats.files_written,
                )
                _inject_drift_advisor(messages, drift)
            response, request_logprobs = await _complete(messages, request_logprobs)
            if adv_spec_reasoner is not None:
                for _ in range(adv_spec_max_restarts):
                    message = response.choices[0].message
                    tool_calls = list(getattr(message, "tool_calls", None) or [])
                    fork = _adv_spec_fork(
                        response,
                        stats.turns,
                        critical=_is_critical_fork(tool_calls),
                    )
                    if fork is None:
                        break
                    stats.adv_spec_forks += 1
                    decision = adv_spec_reasoner.should_restart(fork)
                    if not decision.restart:
                        break
                    stats.adv_spec_restarts += 1
                    _emit(
                        {
                            "event": "reasoning_restart",
                            "turn": stats.turns,
                            "reason": decision.reason,
                            "entropy": round(fork.entropy, 6),
                            "confidence": round(fork.target_confidence, 6),
                        }
                    )
                    # The discarded sample still cost tokens; count it so the
                    # run envelope does not under-report the resample spend.
                    discarded_usage = getattr(response, "usage", None)
                    if discarded_usage is not None:
                        _emit(
                            {
                                "event": "usage",
                                "turn": stats.turns,
                                "prompt_tokens": getattr(
                                    discarded_usage, "prompt_tokens", 0
                                ),
                                "completion_tokens": getattr(
                                    discarded_usage, "completion_tokens", 0
                                ),
                                "resampled": True,
                            }
                        )
                    response, request_logprobs = await _complete(
                        messages, request_logprobs
                    )
            message = response.choices[0].message
            assistant_text = (getattr(message, "content", None) or "").strip()
            if assistant_text:
                _emit({"event": "assistant", "text": assistant_text[:400]})
            if request_logprobs:
                likelihood = _answer_likelihood(response)
                if likelihood is not None and len(stats.turn_likelihoods) < MAX_TURN_LIKELIHOODS:
                    stats.turn_likelihoods.append(likelihood)
                    _emit(
                        {
                            "event": "turn_likelihood",
                            "turn": stats.turns,
                            "likelihood": likelihood,
                        }
                    )
                turn_tokens = _token_logprobs(response)
                if turn_tokens and len(stats.turn_tokens) < MAX_TURN_LIKELIHOODS:
                    stats.turn_tokens.append(turn_tokens)
                    _emit(
                        {
                            "event": "turn_tokens",
                            "turn": stats.turns,
                            "tokens": turn_tokens,
                        }
                    )

            tool_calls = list(getattr(message, "tool_calls", None) or [])
            usage = getattr(response, "usage", None)
            if usage is not None:
                _emit(
                    {
                        "event": "usage",
                        "turn": stats.turns,
                        "prompt_tokens": getattr(usage, "prompt_tokens", 0),
                        "completion_tokens": getattr(usage, "completion_tokens", 0),
                    }
                )
            if tokencast is not None:
                tokencast_decision = observe_turn_usage(
                    tokencast, usage, max_turns, stats.turns
                )
                if tokencast_decision is not None:
                    _emit(
                        {
                            "event": "tokencast",
                            "turn": stats.turns,
                            **tokencast_decision,
                        }
                    )
            cache = _prefix_cache_usage(response)
            if cache is not None and len(stats.prefix_cache) < MAX_PREFIX_CACHE_SAMPLES:
                stats.prefix_cache.append(cache)
                _emit(
                    {
                        "event": "prefix_cache",
                        "turn": stats.turns,
                        **cache,
                    }
                )
                if (
                    kv_projector is not None
                    and len(stats.kv_residency) < MAX_PREFIX_CACHE_SAMPLES
                ):
                    residency = kv_projector.observe(
                        int(cache["prompt_tokens"]),
                        int(cache["cached_tokens"]),
                    )
                    if residency is not None:
                        stats.kv_residency.append(residency)
                        _emit(
                            {
                                "event": "kv_residency",
                                "turn": stats.turns,
                                **residency,
                            }
                        )
            if not tool_calls:
                final_summary = assistant_text or "Local harness finished"
                hit_done = True
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_text or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in tool_calls
                    ],
                }
            )

            finished = False
            heat_before = ""
            if token_heat is not None:
                heat_snapshot = snapshot_workspace(root)
                if heat_snapshot is not None:
                    heat_before = heat_snapshot.epoch.git_head
            for tc in tool_calls:
                name = tc.function.name
                stats.tool_calls += 1
                try:
                    fn_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    fn_args = {}
                _emit({"event": "tool_call", "tool": name, "args_preview": str(fn_args)[:200]})
                if agentpro_ops is not None:
                    _agentpro_record(
                        agentpro_ops, f"op-{stats.tool_calls}", name, fn_args
                    )
                prism_block = None
                if prism_gate is not None:
                    prism_block, prism_event = prism_gate.check(name)
                    if prism_event is not None:
                        _emit({"turn": stats.turns, **prism_event})
                deny = (
                    overserve.gate_tool(name, fn_args)
                    if overserve is not None and prism_block is None
                    else None
                )
                shift_block = (
                    _shift_write_gate(shift, root, str(fn_args.get("path") or ""))
                    if (
                        shift is not None
                        and name == "write_file"
                        and deny is None
                        and prism_block is None
                    )
                    else None
                )
                mandate_hit = (
                    _mandate_block(mandates, name, fn_args)
                    if (
                        mandates is not None
                        and deny is None
                        and shift_block is None
                        and prism_block is None
                    )
                    else None
                )
                mandate_block = mandate_hit[0] if mandate_hit is not None else None
                sentinel_block = (
                    _sentinel_block(sentinel, name, fn_args, response, stats)
                    if (
                        sentinel is not None
                        and deny is None
                        and shift_block is None
                        and mandate_block is None
                        and prism_block is None
                    )
                    else None
                )
                if deny is not None:
                    _emit(
                        {
                            "event": "overserve_block",
                            "turn": stats.turns,
                            "tool": name,
                        }
                    )
                elif shift_block is not None:
                    _emit(
                        {
                            "event": "shift_block",
                            "turn": stats.turns,
                            "tool": name,
                            "phase": shift.phase.value if shift is not None else "",
                        }
                    )
                elif mandate_block is not None:
                    stats.mandate_blocks += 1
                    _emit(
                        {
                            "event": "mandate_block",
                            "turn": stats.turns,
                            "tool": name,
                            "violations": mandate_hit[1] if mandate_hit is not None else [],
                        }
                    )
                try:
                    if deny is not None:
                        result = deny
                    elif prism_block is not None:
                        result = prism_block
                    elif shift_block is not None:
                        result = shift_block
                    elif mandate_block is not None:
                        result = mandate_block
                    elif sentinel_block is not None:
                        result = sentinel_block
                    elif name == "list_dir":
                        result = _tool_list_dir(root, fn_args)
                    elif name == "read_file":
                        result = _tool_read_file(
                            root,
                            fn_args,
                            ledger=ledger,
                            turn=stats.turns,
                        )
                        if not _result_is_error(result):
                            read_path = _normalise_rel_path(str(fn_args.get("path") or ""))
                            if read_path:
                                stats.reads.append(read_path)
                                if shift is not None:
                                    shift.record_fresh_observation(read_path)
                            if response_store is not None:
                                result, artifact_id = _store_tool_result(
                                    response_store,
                                    ArtifactKind.CODE_SNIPPET,
                                    result,
                                    summary=f"read {read_path or fn_args.get('path')}",
                                )
                                if artifact_id is not None:
                                    stats.artifacts += 1
                                    _emit(
                                        {
                                            "event": "artifact_stored",
                                            "turn": stats.turns,
                                            "tool": name,
                                            "kind": ArtifactKind.CODE_SNIPPET.value,
                                            "artifact_id": artifact_id,
                                        }
                                    )
                    elif name == "run_plan":
                        result = _dispatch_run_plan(root, fn_args)
                    elif name == "run_python":
                        result = await _execute_run_python(root, fn_args)
                    elif name == "write_file":
                        rel = str(fn_args.get("path") or "")
                        if drift is not None:
                            drift.observe_step(
                                "write",
                                _within_boundary(rel, drift_boundary),
                                within_two_hop=False,
                            )
                        if ecloop is not None:
                            decision = ecloop.evaluate(rel, "", "edit", stats.reads)
                            if decision.allowed:
                                result = _tool_write_file(root, fn_args, stats)
                                if decision.warning:
                                    _emit_ecloop_warning("edit", rel, decision)
                            else:
                                _emit_ecloop_block("edit", rel, decision)
                                result = _ecloop_blocked_result(decision)
                        else:
                            result = _tool_write_file(root, fn_args, stats)
                        if state_ledger is not None:
                            written = _written_path(result)
                            if written is not None:
                                warning = state_ledger.record_write(
                                    stats.turns, written
                                )
                                if warning is not None:
                                    _emit(
                                        {
                                            "event": "state_ledger",
                                            "turn": stats.turns,
                                            "path": warning.path,
                                            "writes": warning.writes,
                                            "message": warning.message,
                                        }
                                    )
                    elif name == "run_command":
                        command = str(fn_args.get("command") or "")
                        if command:
                            stats.commands_run.append(command)
                            _emit({"event": "command", "turn": stats.turns, "command": command})
                        ante_action: str | None = None
                        if ante is not None and command:
                            ante_action = f"cmd-{len(stats.commands_run)}"
                            ante.register(
                                ante_action,
                                ActionPrediction(
                                    predicted_exit_code=ante_last_exit,
                                    predicted_observation_digest=ante_last_digest,
                                    confidence_decision=(
                                        ConfidenceDecision.TRUST
                                        if ante.should_trust()
                                        else ConfidenceDecision.ABSTAIN
                                    ),
                                ),
                            )
                        result = await _tool_run_command(root, fn_args)
                        if ante is not None and ante_action is not None:
                            actual_exit = _command_exit_code(result)
                            if actual_exit is not None:
                                ante_last_exit = actual_exit
                                ante_last_digest = _ante_digest(result)
                                ante_evals.append(
                                    ante.observe(
                                        ante_action,
                                        PredictionOutcome(
                                            exit_code=actual_exit,
                                            observation_digest=ante_last_digest,
                                        ),
                                    )
                                )
                        failed_output = _failed_command_output(result)
                        if failed_output:
                            stats.last_failed_output = failed_output
                        if state_ledger is not None and command:
                            ledger_code = _command_exit_code(result)
                            if ledger_code is not None:
                                state_ledger.record_command(
                                    stats.turns, command, ledger_code
                                )
                        if looks_like_test_command(command):
                            exit_code = _command_exit_code(result)
                            if exit_code is not None:
                                if exit_code == 0:
                                    stats.tests_passed += 1
                                else:
                                    stats.tests_failed += 1
                                if review_gate is not None:
                                    stats.test_runs.append(
                                        TestRun(command=command, exit_code=exit_code)
                                    )
                        if overserve is not None:
                            overserve.observe_command_step(failed=bool(failed_output))
                        if drift is not None:
                            _observe_drift_command(drift, result)
                        if response_store is not None and command:
                            command_kind = (
                                ArtifactKind.TEST_LOG
                                if looks_like_test_command(command)
                                else ArtifactKind.BUILD_OUTPUT
                            )
                            result, artifact_id = _store_tool_result(
                                response_store,
                                command_kind,
                                result,
                                summary=f"command: {command[:80]}",
                            )
                            if artifact_id is not None:
                                stats.artifacts += 1
                                _emit(
                                    {
                                        "event": "artifact_stored",
                                        "turn": stats.turns,
                                        "tool": name,
                                        "kind": command_kind.value,
                                        "artifact_id": artifact_id,
                                    }
                                )
                    elif name == "read_artifact":
                        if response_store is None:
                            result = json.dumps({"error": "response store is disabled"})
                        else:
                            try:
                                max_chars = int(fn_args.get("max_chars") or 4000)
                            except (TypeError, ValueError):
                                max_chars = 4000
                            max_chars = max(100, min(20_000, max_chars))
                            try:
                                result = response_store.render(
                                    str(fn_args.get("artifact_id") or ""),
                                    max_chars=max_chars,
                                )
                            except ResponseStoreError as exc:
                                result = json.dumps({"error": str(exc)})
                    elif name == "uc_radio_post":
                        result = _radio_post_result(radio_watcher, fn_args, thread=False)
                    elif name == "uc_radio_create_thread":
                        result = _radio_post_result(radio_watcher, fn_args, thread=True)
                    elif name == "search_code":
                        query = str(fn_args.get("query") or "").strip()
                        if not query:
                            result = json.dumps({"error": "query must not be empty"})
                        else:
                            result = _codegrep_search(root, query)
                            stats.codegrep_searches += 1
                            _emit(
                                {
                                    "event": "codegrep_search",
                                    "turn": stats.turns,
                                    "query": query,
                                }
                            )
                    elif name == "remember":
                        if memory_ledger is None:
                            result = json.dumps({"error": "memory ledger is disabled"})
                        else:
                            key = str(fn_args.get("key") or "").strip()
                            try:
                                if bool(fn_args.get("forget")):
                                    record = memory_ledger.forget(key)
                                else:
                                    kind_name = str(
                                        fn_args.get("kind") or "preference"
                                    ).strip().lower()
                                    record = memory_ledger.append(
                                        key,
                                        str(fn_args.get("value") or ""),
                                        MemoryKind(kind_name),
                                    )
                                stats.remembered += 1
                                result = json.dumps(
                                    {
                                        "record": record.to_dict(),
                                        "active": len(memory_ledger.snapshot()),
                                    },
                                    ensure_ascii=False,
                                )
                            except (ValueError, TypeError) as exc:
                                result = json.dumps({"error": str(exc)})
                    elif name == "done":
                        blocked = None
                        if ecloop is not None:
                            for target in dict.fromkeys(stats.files_written):
                                candidate = ecloop.evaluate(
                                    target, "", "submit", stats.reads
                                )
                                if not candidate.allowed:
                                    blocked = candidate
                                    break
                                if candidate.warning:
                                    _emit_ecloop_warning("submit", target, candidate)
                        completion = (
                            overserve.completion(f"done:{stats.turns}")
                            if overserve is not None
                            else None
                        )
                        review = (
                            review_gate.review(
                                root,
                                base_commit=review_base_commit,
                                test_runs=stats.test_runs,
                                written_paths=tuple(dict.fromkeys(stats.files_written)),
                            )
                            if review_gate is not None
                            else None
                        )
                        if review is not None:
                            payload = review.to_dict()
                            payload["decision"] = describe_decision(review.verdict)
                            _emit(
                                {
                                    "event": "completion_review",
                                    "turn": stats.turns,
                                    **payload,
                                }
                            )
                        if blocked is not None:
                            _emit_ecloop_block(
                                "submit",
                                str(blocked.gap.target if blocked.gap else ""),
                                blocked,
                            )
                            result = _ecloop_blocked_result(blocked)
                        elif completion is not None and not completion.allowed:
                            _emit(
                                {
                                    "event": "overserve_block",
                                    "turn": stats.turns,
                                    "tool": "done",
                                    "reason": completion.reason,
                                }
                            )
                            result = completion.to_tool_error()
                        elif review is not None and review.blocked:
                            _emit(
                                {
                                    "event": "completion_review_block",
                                    "turn": stats.turns,
                                    "findings": [
                                        finding.to_dict() for finding in review.findings
                                    ],
                                }
                            )
                            result = review.to_tool_error()
                        else:
                            final_summary = str(fn_args.get("summary") or "Task completed")
                            finished = True
                            hit_done = True
                            result = json.dumps({"ok": True})
                    else:
                        result = json.dumps({"error": f"unknown tool: {name}"})
                except Exception as exc:  # tool bug must not kill the loop
                    result = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                if drift is not None and name == "write_file":
                    drift.observe_edit(not _result_is_error(result))
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
            if token_heat is not None and heat_before:
                heat_after = snapshot_workspace(root)
                if heat_after is not None:
                    heat_event = record_heat_turn(
                        token_heat,
                        [tc.function.name for tc in tool_calls],
                        heat_before,
                        heat_after.epoch.git_head,
                        usage,
                        stats.turns,
                    )
                    if heat_event is not None:
                        _emit(heat_event)
            _drain_radio_updates(messages, radio_watcher)
            if folder is not None:
                folded = folder.maybe_fold(
                    messages,
                    read_ledger=ledger,
                    turn=stats.turns,
                )
                if folded.folded and folded.checkpoint is not None:
                    messages = folded.messages
                    _emit(
                        {
                            "event": "context_fold",
                            "turn": stats.turns,
                            "folded_messages": folded.folded_messages,
                            "saved_tokens": folded.saved_tokens,
                            "checkpoint_id": folded.checkpoint.checkpoint_id,
                        }
                    )
            if cer_predictor is not None and not finished:
                prediction = cer_predictor.predict(
                    _cer_features(stats),
                    cer_tags,
                    milestone=_cer_milestone(),
                )
                if prediction.prune:
                    stats.cer_prune = prediction.to_dict()
                    _emit(
                        {
                            "event": "cer_prune",
                            "turn": stats.turns,
                            **stats.cer_prune,
                        }
                    )
                    final_summary = f"Pruned by CER: {prediction.reason}"
                    break
            if compactor is not None and not finished:
                _maybe_autocompact(compactor, messages, stats, mandates)
            if drift is not None and not finished:
                _inject_drift_advisor(messages, drift)
            if finished:
                break
        else:
            final_summary = f"Stopped after max turns ({max_turns}) without done()"
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        failure: dict[str, Any] = {
            "event": "final",
            "success": False,
            "summary": f"Local harness failed: {type(exc).__name__}: {exc}",
            "turns": stats.turns,
            "tool_calls": stats.tool_calls,
            "test_output": stats.last_failed_output,
            "turn_likelihoods": list(stats.turn_likelihoods),
            "turn_tokens": stats.turn_tokens,
            "prefix_cache": stats.prefix_cache,
        }
        if adv_spec:
            failure["adv_spec_reasoner"] = {
                "forks": stats.adv_spec_forks,
                "restarts": stats.adv_spec_restarts,
            }
        if sentinel is not None:
            failure["sentinel"] = {"blocks": stats.sentinel_blocks}
        if compactor is not None:
            failure["auto_compact"] = {
                "compactions": stats.auto_compactions,
                "events": stats.auto_compact_events[-4:],
            }
        if response_store is not None:
            failure["response_store"] = {"artifacts": stats.artifacts}
        if mandates is not None:
            failure["compaction_rules"] = {
                "rules": mandates.rule_count(),
                "blocks": stats.mandate_blocks,
            }
        if stats.cer_prune:
            failure["cer"] = stats.cer_prune
        if file_memory:
            failure["file_memory"] = {"chars": stats.file_memory_chars}
        if memory_ledger is not None:
            failure["memory_ledger"] = {
                "records": len(memory_ledger),
                "active": len(memory_ledger.snapshot()),
            }
        if stats.codegrep_searches:
            failure["codegrep"] = {"searches": stats.codegrep_searches}
        if stats.kv_residency:
            failure["kv_residency"] = stats.kv_residency
        if tokencast is not None:
            failure["tokencast"] = tokencast.summary()
        if token_heat is not None:
            failure["token_heat"] = token_heat.summary()
        if prism_gate is not None:
            failure["prism_agentcap"] = prism_gate.summary()
        _emit(failure)
        return 1

    if file_memory:
        stats.file_memory_chars = len(_file_memory_block(root))
    envelope: dict[str, Any] = {
        "event": "final",
        "success": hit_done,
        "summary": final_summary,
        "turns": stats.turns,
        "tool_calls": stats.tool_calls,
        "files_written": stats.files_written,
        "commands": stats.commands_run,
    }
    if ante is not None:
        envelope["ante"] = {
            "predictions": len(ante_evals),
            "accuracy": round(ante.estimate_accuracy(), 4),
            "trusted": ante.should_trust(),
            "exit_matches": sum(1 for record in ante_evals if record.exit_match),
            "digest_matches": sum(1 for record in ante_evals if record.digest_match),
        }
    if agentpro_ops:
        try:
            compiled = AgentProCompiler().compile(agentpro_ops)
        except AgentProError:
            compiled = None
        if compiled is not None:
            envelope["agentpro"] = compiled.to_dict()
    if drift is not None:
        envelope["drift_signals"] = [signal.value for signal in drift.triggered()]
    if ecloop is not None:
        envelope["ecloop_blocks"] = dict(ecloop.blocks)
    if overserve is not None:
        envelope["overserve"] = overserve.to_dict()
    if review_gate is not None:
        envelope["completion_review"] = review_gate.to_dict()
    if state_ledger is not None:
        envelope["state_ledger"] = state_ledger.to_dict()
    if adv_spec:
        envelope["adv_spec_reasoner"] = {
            "forks": stats.adv_spec_forks,
            "restarts": stats.adv_spec_restarts,
        }
    if sentinel is not None:
        envelope["sentinel"] = {"blocks": stats.sentinel_blocks}
    if compactor is not None:
        envelope["auto_compact"] = {
            "compactions": stats.auto_compactions,
            "events": stats.auto_compact_events[-4:],
        }
    if response_store is not None:
        envelope["response_store"] = {"artifacts": stats.artifacts}
    if mandates is not None:
        envelope["compaction_rules"] = {
            "rules": mandates.rule_count(),
            "blocks": stats.mandate_blocks,
        }
    if stats.cer_prune:
        envelope["cer"] = stats.cer_prune
    if file_memory:
        envelope["file_memory"] = {"chars": stats.file_memory_chars}
    if memory_ledger is not None:
        envelope["memory_ledger"] = {
            "records": len(memory_ledger),
            "active": len(memory_ledger.snapshot()),
        }
    if stats.codegrep_searches:
        envelope["codegrep"] = {"searches": stats.codegrep_searches}
    if history is not None:
        envelope["history_context"] = history.to_dict()
    if norms is not None:
        envelope["repo_norms"] = norms.to_dict()
    if shift is not None:
        envelope["shift"] = {
            "phase": shift.phase.value,
            "events": [event.to_dict() for event in shift.events[-5:]],
            "remaining": list(shift.remaining_observations()[:5]),
        }
    if stats.turn_likelihoods:
        envelope["turn_likelihoods"] = list(stats.turn_likelihoods)
    if stats.turn_tokens:
        envelope["turn_tokens"] = stats.turn_tokens
    if stats.prefix_cache:
        envelope["prefix_cache"] = stats.prefix_cache
    if stats.kv_residency:
        envelope["kv_residency"] = stats.kv_residency
    if tokencast is not None:
        envelope["tokencast"] = tokencast.summary()
    if token_heat is not None:
        envelope["token_heat"] = token_heat.summary()
    if prism_gate is not None:
        envelope["prism_agentcap"] = prism_gate.summary()
    if stats.last_failed_output:
        envelope["test_output"] = stats.last_failed_output
    _emit(envelope)
    return 0 if hit_done else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=os.environ.get("UC_LOG_LEVEL", "WARNING"))
    parser = argparse.ArgumentParser(
        prog="python -m ultimate_coders.agent.harness_local_loop",
        description="Lightweight local-LLM coding harness runner",
    )
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    args = parser.parse_args(argv)
    try:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read prompt file: {exc}", file=sys.stderr)
        return 2
    finally:
        try:
            os.unlink(args.prompt_file)
        except OSError:
            pass
    return asyncio.run(run_loop(prompt, args.cwd, args.max_turns))


if __name__ == "__main__":
    sys.exit(main())
