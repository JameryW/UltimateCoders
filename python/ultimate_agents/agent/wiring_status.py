"""Inventory of the opt-in execution wirings and whether each one is armed.

Every ledger upgrade that reaches a live run does so through a feature flag, and the flags are
deliberately off by default. That makes a repository where a dozen improvements exist but nobody
can see them: the only way to learn that ``UC_COMPLETION_REVIEW`` exists is to read the commit
that added it.

This module is the one place to look. ``python -m ultimate_agents.agent.wiring_status`` prints
every wiring with its ledger item, its surface (harness loop, worker, memory layer), the exact
environment variables involved, the events it contributes, and its current state:

``on``
    The flag is truthy and every prerequisite is truthy, so the wiring is live.
``blocked``
    The flag is truthy but a prerequisite is off, so nothing happens — the usual cause when a
    wiring "does not seem to work".
``off``
    The flag is false; the wiring is dormant.

The registry is pure data: no imports of the modules it describes, no model calls, no I/O beyond
reading the environment. ``tests/python/test_v30_wiring_status.py`` checks every row against the
source tree (the module exists, it really assigns that string to a module-level constant, and the
surface really imports it), so a rename cannot silently leave a stale row behind.

Feature flag: none. This is a read-only report and stays available whether or not any wiring is on.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "SURFACES",
    "WIRINGS",
    "Wiring",
    "WiringStatus",
    "coverage",
    "main",
    "partials",
    "render",
    "render_coverage",
    "render_partials",
    "status",
    "wiring_enabled",
]

_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Surface name -> the file that performs the wiring, relative to the repository root.
SURFACES: dict[str, str] = {
    "harness": "python/ultimate_agents/agent/harness_local_loop.py",
    "worker": "python/ultimate_agents/agent/worker.py",
    "memory": "python/ultimate_agents/memory/memory.py",
    "engine_mcp": "python/ultimate_agents/agent/engine_mcp.py",
    "orchestrator": "python/ultimate_agents/agent/orchestrator.py",
}

STATE_ON = "on"
STATE_BLOCKED = "blocked"
STATE_OFF = "off"


@dataclass(frozen=True)
class Wiring:
    """One opt-in upgrade that has a live caller.

    Attributes:
        wiring_id: Stable kebab-case name, used in ``--json`` output.
        ledger: Ledger item this wiring implements, e.g. ``#137``.
        surface: Key into :data:`SURFACES` naming the file that calls it.
        module: Dotted import path of the module that owns the flag.
        env: Environment variable that arms this wiring.
        requires: Further variables that must also be truthy; the module's own
            ``*_enabled()`` helper enforces the same set.
        events: Event names or envelope keys visible in a run, so an operator can grep
            for them. Empty when the wiring only changes a stored value or a prompt.
        summary: One sentence on what turning this on actually changes.
    """

    wiring_id: str
    ledger: str
    surface: str
    module: str
    env: str
    requires: tuple[str, ...]
    events: tuple[str, ...]
    summary: str

    @property
    def flags(self) -> tuple[str, ...]:
        """Every variable that has to be truthy for this wiring to run."""
        return (self.env, *self.requires)

    @property
    def surface_path(self) -> str:
        """Repository-relative path of the file that calls this wiring."""
        return SURFACES[self.surface]

    def to_dict(self, *, state: str | None = None) -> dict[str, object]:
        """Serialize the row; ``state`` is filled in by :func:`status`."""
        payload: dict[str, object] = {
            "id": self.wiring_id,
            "ledger": self.ledger,
            "surface": self.surface,
            "surface_path": self.surface_path,
            "module": self.module,
            "flags": list(self.flags),
            "env": self.env,
            "requires": list(self.requires),
            "events": list(self.events),
            "summary": self.summary,
        }
        if state is not None:
            payload["state"] = state
        return payload


#: Every opt-in upgrade with a live caller, oldest ledger item first.
WIRINGS: tuple[Wiring, ...] = (
    Wiring(
        wiring_id="shift-guard",
        ledger="#26",
        surface="harness",
        module="ultimate_agents.agent.shift_guard",
        env="UC_SHIFT_GUARD",
        requires=(),
        events=("shift_block", "shift"),
        summary="Freezes writes after the workspace shifts underneath an attempt.",
    ),
    Wiring(
        wiring_id="ante-world-model",
        ledger="#28",
        surface="harness",
        module="ultimate_agents.agent.ante_world_model",
        env="UC_ANTE_WORLD_MODEL",
        requires=(),
        events=(),
        summary="Predicts and scores each command's exit status and observation digest.",
    ),
    Wiring(
        wiring_id="history-context",
        ledger="#30",
        surface="harness",
        module="ultimate_agents.agent.history_context",
        env="UC_HISTORY_CONTEXT",
        requires=("UC_CHRONOS_PR_GRAPH",),
        events=("history_context",),
        summary="Mines `git log` into change cards and appends them to the harness prompt.",
    ),
    Wiring(
        wiring_id="auto-compact",
        ledger="#31",
        surface="harness",
        module="ultimate_agents.agent.auto_compact",
        env="UC_AUTO_COMPACT",
        requires=(),
        events=("auto_compact",),
        summary="Folds old turns into a deterministic audited working-state summary.",
    ),
    Wiring(
        wiring_id="hi-sentinel",
        ledger="#32",
        surface="harness",
        module="ultimate_agents.agent.hi_sentinel",
        env="UC_HI_SENTINEL",
        requires=(),
        events=("sentinel_block",),
        summary="Redirects risky writes and destructive commands that lack evidence.",
    ),
    Wiring(
        wiring_id="cer-prune",
        ledger="#34",
        surface="harness",
        module="ultimate_agents.acceptance.cer_predictor",
        env="UC_CER_PREDICTOR",
        requires=(),
        events=("cer_prune",),
        summary="Prunes unproductive harness prefixes at the configured milestone.",
    ),
    Wiring(
        wiring_id="completion-review",
        ledger="#40",
        surface="harness",
        module="ultimate_agents.agent.completion_review",
        env="UC_COMPLETION_REVIEW",
        requires=(),
        events=("completion_review", "completion_review_block"),
        summary="Reviews the run diff and this run's test exits before accepting done().",
    ),
    Wiring(
        wiring_id="file-memory",
        ledger="#44",
        surface="harness",
        module="ultimate_agents.agent.camp2_file_memory_opd",
        env="UC_CAMP2_FILE_MEMORY_OPD",
        requires=(),
        events=(),
        summary="Refreshes .uc_memory notes and continuation into the system prompt.",
    ),
    Wiring(
        wiring_id="repo-norms-context",
        ledger="#46",
        surface="harness",
        module="ultimate_agents.agent.repo_norms_context",
        env="UC_REPONORM_COMPLIANCE",
        requires=(),
        events=("repo_norms",),
        summary="Appends repository guidance and audits patches against authored rules.",
    ),
    Wiring(
        wiring_id="codegrep-search",
        ledger="#75",
        surface="harness",
        module="ultimate_agents.search.codegrep_retriever",
        env="UC_CODEGREP_RETRIEVER",
        requires=(),
        events=("codegrep_search",),
        summary="Adds a bounded workspace grep/glob/read search tool.",
    ),
    Wiring(
        wiring_id="state-ledger",
        ledger="#80",
        surface="harness",
        module="ultimate_agents.agent.state_ledger",
        env="UC_STATE_LEDGER",
        requires=("UC_STATE_FILTER",),
        events=("state_ledger",),
        summary="Keeps a bounded explicit run-state ledger and reports rewrite thrash.",
    ),
    Wiring(
        wiring_id="response-store",
        ledger="#88",
        surface="harness",
        module="ultimate_agents.search.response_store",
        env="UC_RESPONSE_STORE",
        requires=(),
        events=("artifact_stored",),
        summary="Externalises oversized tool outputs behind read_artifact handles.",
    ),
    Wiring(
        wiring_id="append-memory",
        ledger="#93",
        surface="harness",
        module="ultimate_agents.search.reglos_memory",
        env="UC_REGLOS_MEMORY",
        requires=(),
        events=(),
        summary="Adds a remember/forget tool and injects the active preference ledger.",
    ),
    Wiring(
        wiring_id="kv-residency",
        ledger="#103",
        surface="harness",
        module="ultimate_agents.agent.kv_residency",
        env="UC_KV_RESIDENCY",
        requires=(),
        events=("kv_residency",),
        summary="Projects provider prefix-cache samples onto the three-tier KV planner.",
    ),
    Wiring(
        wiring_id="adv-spec-restart",
        ledger="#106",
        surface="harness",
        module="ultimate_agents.agent.adv_spec_reasoner",
        env="UC_ADV_SPEC_REASONER",
        requires=(),
        events=("reasoning_restart",),
        summary="Resamples low-confidence critical turns before applying their tool calls.",
    ),
    Wiring(
        wiring_id="agentpro-compile",
        ledger="#109",
        surface="harness",
        module="ultimate_agents.agent.agentpro_compiler",
        env="UC_AGENTPRO_COMPILER",
        requires=(),
        events=(),
        summary="Compiles the executed tool trace into guarded regions and redundant-read savings.",
    ),
    Wiring(
        wiring_id="compaction-mandates",
        ledger="#122",
        surface="harness",
        module="ultimate_agents.agent.compaction_rules",
        env="UC_COMPACTION_RULE_GUARD",
        requires=(),
        events=("mandate_block",),
        summary="Keeps hard mandates outside compacted history and gates tool actions.",
    ),
    Wiring(
        wiring_id="stateful-plan-tool",
        ledger="#123",
        surface="harness",
        module="ultimate_agents.agent.stateful_ptc",
        env="UC_STATEFUL_PTC",
        requires=(),
        events=(),
        summary="Runs a fixed plan or a short program in one bounded PTC call.",
    ),
    Wiring(
        wiring_id="overserve-guard",
        ledger="#137",
        surface="harness",
        module="ultimate_agents.agent.overserve_guard",
        env="UC_OVERSERVE_GUARD",
        requires=(),
        events=("overserve", "overserve_block"),
        summary="Throttles repeated polls of unchanged state and blocks unsupported completions.",
    ),
    Wiring(
        wiring_id="memoir-lifecycle",
        ledger="#110",
        surface="memory",
        module="ultimate_agents.memory.memoir_tracker",
        env="UC_MEMOIR_LIFECYCLE",
        requires=(),
        events=(),
        summary="Tracks long-term entries and reports MEMOIR near-duplicate memories.",
    ),
    Wiring(
        wiring_id="memory-recall-journal",
        ledger="#133",
        surface="memory",
        module="ultimate_agents.memory.grepmem_memorix",
        env="UC_GREPMEM_MEMORIX",
        requires=(),
        events=(),
        summary="Journals every memory write and backfills long-term search lexically.",
    ),
    Wiring(
        wiring_id="mcp-polling-guard",
        ledger="#100",
        surface="engine_mcp",
        module="ultimate_agents.agent.shadow_mcp_router",
        env="UC_SHADOW_MCP_ROUTER",
        requires=(),
        events=(),
        summary="Guards memory polling and gates MCP calls on a deterministic SODS score.",
    ),
    Wiring(
        wiring_id="planters-fence",
        ledger="#105",
        surface="engine_mcp",
        module="ultimate_agents.agent.planters_fence",
        env="UC_PLANTERS_FENCE",
        requires=(),
        events=("planter fence",),
        summary="Revokes injectable and side-effect MCP tools after an untrusted read.",
    ),
    Wiring(
        wiring_id="memory-scope-shadow",
        ledger="#129",
        surface="engine_mcp",
        module="ultimate_agents.memory.mixua_scope_guard",
        env="UC_MIXUA_SCOPE_GUARD",
        requires=("UC_MEMORY_USER_ID", "UC_MEMORY_AGENT_ID", "UC_MEMORY_RISK"),
        events=(),
        summary="Shadows the scope/risk fence on MCP reads and logs would-blocks.",
    ),
    Wiring(
        wiring_id="parallact-conflict-gate",
        ledger="#91",
        surface="orchestrator",
        module="ultimate_agents.agent.parallact_mesh",
        env="UC_PARALLACT_MESH",
        requires=(),
        events=(),
        summary="Serializes pending subtasks whose declared file scopes overlap active work.",
    ),
    Wiring(
        wiring_id="diff-bisect-failure",
        ledger="#107",
        surface="orchestrator",
        module="ultimate_agents.acceptance.diff_bisect_fuzzer",
        env="UC_DIFF_BISECT_FUZZER",
        requires=(),
        events=("task_failure_bisect",),
        summary="Localizes the first divergent subtask when a task graph fails.",
    ),
    Wiring(
        wiring_id="repo-atlas-view",
        ledger="#39",
        surface="worker",
        module="ultimate_agents.search.repo_atlas_view",
        env="UC_REPO_ATLAS_VIEW",
        requires=(),
        events=(),
        summary="Projects scored search hits into a compact source-index view.",
    ),
    Wiring(
        wiring_id="residual-audit",
        ledger="#45",
        surface="worker",
        module="ultimate_agents.acceptance.foresight_residual_auditor",
        env="UC_FORESIGHT_RESIDUAL_AUDITOR",
        requires=(),
        events=(),
        summary="Re-anchors dirty inherited workspaces and synthesizes anticipation tests.",
    ),
    Wiring(
        wiring_id="decomposition-reanchor",
        ledger="#56",
        surface="worker",
        module="ultimate_agents.agent.decomposition_tax_controller",
        env="UC_DECOMPOSITION_TAX_CONTROLLER",
        requires=(),
        events=(),
        summary="Re-anchors the original issue after every lossy workflow-step hand-off.",
    ),
    Wiring(
        wiring_id="chain-scope-audit",
        ledger="#67",
        surface="worker",
        module="ultimate_agents.agent.chain_editor",
        env="UC_CHAIN_EDITOR",
        requires=(),
        events=(),
        summary="Audits completed patches against the subtask's declared change boundary.",
    ),
    Wiring(
        wiring_id="probe-brief",
        ledger="#70",
        surface="worker",
        module="ultimate_agents.agent.probe_brief",
        env="UC_PROBE_BRIEF",
        requires=("UC_PROBE_RECOVERY",),
        events=("failure_diagnosis",),
        summary="Hands a failed step's next attempt a bounded structured failure brief.",
    ),
    Wiring(
        wiring_id="codespec-coverage",
        ledger="#73",
        surface="worker",
        module="ultimate_agents.agent.codespec_compiler",
        env="UC_CODESPEC_COMPILER",
        requires=(),
        events=(),
        summary="Checks that every declared file constraint was touched by the patch.",
    ),
    Wiring(
        wiring_id="stair-plan-reuse",
        ledger="#74",
        surface="worker",
        module="ultimate_agents.agent.plan_reuse",
        env="UC_PLAN_REUSE",
        requires=("UC_STAIR_TREE",),
        events=("stair_plan",),
        summary="Renders the prior attempt as a three-level reusable repair plan.",
    ),
    Wiring(
        wiring_id="requirement-audit",
        ledger="#89",
        surface="worker",
        module="ultimate_agents.agent.requirement_audit",
        env="UC_REQUIREMENT_AUDIT",
        requires=("UC_REQUIREMENT_TRACKER",),
        events=("requirement audit",),
        summary="Checks each acceptance bullet against the patch and reports coverage.",
    ),
    Wiring(
        wiring_id="case-safeguard-context",
        ledger="#94",
        surface="worker",
        module="ultimate_agents.search.case_safeguard_ctx",
        env="UC_CASE_SAFEGUARD_CTX",
        requires=(),
        events=(),
        summary="Hoists auth, sanitisation and bounds guards above the code they protect.",
    ),
    Wiring(
        wiring_id="skill-intent-audit",
        ledger="#101",
        surface="worker",
        module="ultimate_agents.search.skill_intent_scanner",
        env="UC_SKILL_INTENT_SCANNER",
        requires=("UC_SKILL_CURRICULUM",),
        events=(),
        summary="Rejects malicious third-party skill cards before injection.",
    ),
    Wiring(
        wiring_id="adaptive-code-view",
        ledger="#104",
        surface="worker",
        module="ultimate_agents.search.adaptive_code_view",
        env="UC_ADAPTIVE_CODE_VIEW",
        requires=(),
        events=("adaptive code view",),
        summary="Projects retrieval hits into task-appropriate code views before prompting.",
    ),
    Wiring(
        wiring_id="cache-graft",
        ledger="#108",
        surface="worker",
        module="ultimate_agents.search.cache_graft",
        env="UC_CACHE_GRAFT",
        requires=(),
        events=(),
        summary="Caps retrieved documents to the shared context token budget before shaping.",
    ),
    Wiring(
        wiring_id="spec-clarification",
        ledger="#126",
        surface="worker",
        module="ultimate_agents.agent.clarification_context",
        env="UC_DECISION_CLARIFIER",
        requires=("UC_PERCEPTION_PASS",),
        events=(),
        summary="Asks the spec's unresolved mapping checks before implementation.",
    ),
    Wiring(
        wiring_id="focus-resumption",
        ledger="#135",
        surface="worker",
        module="ultimate_agents.agent.focus_context",
        env="UC_FOCUS_CONTEXT",
        requires=("UC_FOCUS_RESUMPTION",),
        events=("focus resumption",),
        summary="Shows a subtask which sibling subtasks are still in flight in the same repo.",
    ),
    Wiring(
        wiring_id="rubric-audit",
        ledger="#138",
        surface="worker",
        module="ultimate_agents.agent.rubric_audit",
        env="UC_RUBRIC_AUDIT",
        requires=("UC_REPO_RUBRIC_SCORER",),
        events=("rubric audit",),
        summary="Scores the attempt against a frozen repository rubric, advisers only.",
    ),
)


@dataclass(frozen=True)
class WiringStatus:
    """The evaluated state of one wiring."""

    wiring: Wiring
    state: str
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Serialize the row, including which prerequisites are missing."""
        payload = self.wiring.to_dict(state=self.state)
        payload["missing"] = list(self.missing)
        return payload


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def wiring_enabled(wiring: Wiring) -> bool:
    """Whether every flag this wiring needs is truthy."""
    return all(_truthy(name) for name in wiring.flags)


def evaluate(wiring: Wiring) -> WiringStatus:
    """Classify one wiring as on, blocked (a prerequisite is missing), or off."""
    missing = tuple(name for name in wiring.flags if not _truthy(name))
    if not missing:
        return WiringStatus(wiring=wiring, state=STATE_ON)
    if missing[0] != wiring.env:
        # Its own flag is on; a prerequisite is not, so nothing will run.
        return WiringStatus(wiring=wiring, state=STATE_BLOCKED, missing=missing)
    return WiringStatus(wiring=wiring, state=STATE_OFF, missing=missing)


def status() -> list[WiringStatus]:
    """Evaluate every registered wiring, in registry order."""
    return [evaluate(wiring) for wiring in WIRINGS]


def render(rows: list[WiringStatus] | None = None) -> str:
    """Render the inventory as an aligned table plus a one-line summary."""
    evaluated = status() if rows is None else rows
    rendered = [(" + ".join(row.wiring.flags), row) for row in evaluated]
    width = max([len("flags"), *(len(flags) for flags, _ in rendered)])
    events_width = max([len("events"), *(len(", ".join(row.wiring.events)) for _, row in rendered)])
    lines = [
        f"{'state':<8} {'ledger':<6} {'surface':<8} {('flags'):<{width}} events",
        f"{'-' * 8} {'-' * 6} {'-' * 8} {'-' * width} {'-' * events_width}",
    ]
    for flags, row in rendered:
        events = ", ".join(row.wiring.events) or "(stored only)"
        lines.append(
            f"{row.state:<8} {row.wiring.ledger:<6} {row.wiring.surface:<8} "
            f"{flags:<{width}} {events}"
        )
    lines.append("")

    for row in evaluated:
        if row.state == STATE_BLOCKED:
            missing = ", ".join(row.missing)
            lines.append(f"{row.wiring.wiring_id}: armed but missing {missing}")
        elif row.state == STATE_ON:
            lines.append(f"{row.wiring.wiring_id}: {row.wiring.summary}")

    counts = {
        state: sum(1 for row in evaluated if row.state == state)
        for state in (STATE_ON, STATE_BLOCKED, STATE_OFF)
    }
    lines.append(
        f"{len(evaluated)} wiring(s): {counts[STATE_ON]} on, "
        f"{counts[STATE_BLOCKED]} blocked, {counts[STATE_OFF]} off"
    )
    return "\n".join(lines)


def architecture_rows(docs_root: Path | None = None) -> list[dict[str, str]]:
    """Every architecture-map status row, with the state it claims.

    Only the five-column status table under
    ``docs/architecture/v*-upgrade/map.md`` is parsed; the modules a row names
    are never imported.  ``coverage()`` is the ``module only`` subset, and
    ``wiring_triage`` requires the classified states (``archived``,
    ``library only``, ``superseded by #N``) to agree with its decisions.
    """

    root = docs_root if docs_root is not None else _repo_root() / "docs" / "architecture"
    rows: list[dict[str, str]] = []
    for map_path in sorted(root.glob("v*-upgrade/map.md")):
        period = map_path.parent.name
        try:
            lines = map_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        in_status = False
        for line in lines:
            stripped = line.strip()
            if not stripped.startswith("|"):
                in_status = False
                continue
            parts = [part.strip() for part in stripped.strip("|").split("|")]
            if not in_status:
                in_status = len(parts) >= 5 and parts[0].lower() == "area"
                continue
            if len(parts) < 5 or not parts[4] or set(parts[4]) <= {"-", ":"}:
                continue
            rows.append(
                {
                    "period": period,
                    "area": parts[0],
                    "modules": parts[1],
                    "flag": parts[2],
                    "wired_at": parts[3],
                    "state": parts[4],
                }
            )
    return rows


def coverage(docs_root: Path | None = None) -> list[dict[str, str]]:
    """The open wiring debt: rows still marked ``module only``.

    Triaged rows carry their decision in the map's state column instead
    (``archived``, ``library only``, ``superseded by #N``), so this view stays
    the small, real backlog instead of the whole library inventory.
    """

    return [row for row in architecture_rows(docs_root) if row["state"] == "module only"]


def render_coverage(rows: list[dict[str, str]] | None = None) -> str:
    """Render the remaining module-only rows grouped by architecture period."""

    remaining = coverage() if rows is None else rows
    lines = [f"{len(remaining)} module-only upgrade row(s)"]
    by_period: dict[str, list[dict[str, str]]] = {}
    for row in remaining:
        by_period.setdefault(row["period"], []).append(row)
    for period in sorted(by_period):
        lines.append(f"{period}: {len(by_period[period])}")
        for row in by_period[period]:
            flag = row["flag"] or "n/a"
            lines.append(f"  {row['area']} | {row['modules']} | {flag}")
    return "\n".join(lines)


def partials(docs_root: Path | None = None) -> list[dict[str, str]]:
    """Rows whose map state is ``wired (partial)``.

    These are not open debt — a caller exists — but each row names a capability
    that still needs an external input or an explicit safety boundary.
    """

    return [
        row
        for row in architecture_rows(docs_root)
        if row["state"].startswith("wired (partial")
    ]


def render_partials(rows: list[dict[str, str]] | None = None) -> str:
    """Render the partial wirings grouped by architecture period."""

    remaining = partials() if rows is None else rows
    lines = [f"{len(remaining)} partial wiring row(s)"]
    by_period: dict[str, list[dict[str, str]]] = {}
    for row in remaining:
        by_period.setdefault(row["period"], []).append(row)
    for period in sorted(by_period):
        lines.append(f"{period}: {len(by_period[period])}")
        for row in by_period[period]:
            lines.append(f"  {row['area']} | {row['wired_at']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Print the inventory. ``--json`` emits machine-readable rows, ``--coverage``
    lists the architecture-map rows that are still module-only, ``--partials``
    lists wired rows with a remaining capability, and ``--triage`` says which
    unwired rows are debt versus archived libraries."""
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        print(
            "usage: python -m ultimate_agents.agent.wiring_status "
            "[--json | --coverage | --partials | --triage]"
        )
        print("Lists the opt-in execution wirings and whether each one is armed.")
        print("--coverage lists architecture-map rows still marked module only (open debt).")
        print("--partials lists wired rows whose map state is wired (partial).")
        print("--triage classifies unwired rows as open debt or archived libraries.")
        return 0
    if args and args not in (["--json"], ["--coverage"], ["--partials"], ["--triage"]):
        print(f"unknown argument(s): {' '.join(args)}", file=sys.stderr)
        return 2

    if args == ["--coverage"]:
        print(render_coverage())
        return 0
    if args == ["--partials"]:
        print(render_partials())
        return 0
    if args == ["--triage"]:
        from ultimate_agents.agent.wiring_triage import render as render_triage

        print(render_triage())
        return 0
    rows = status()
    if args == ["--json"]:
        print(json.dumps([row.to_dict() for row in rows], indent=2, sort_keys=True))
    else:
        print(render(rows))
    return 0


def _repo_root() -> Path:
    """Repository root, for callers that want to resolve ``module`` to a file."""
    return Path(__file__).resolve().parents[3]


if __name__ == "__main__":
    sys.exit(main())
