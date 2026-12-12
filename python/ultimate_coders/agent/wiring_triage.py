"""Triage decisions for architecture rows that still have no live caller.

`wiring_status.coverage()` answers *what* is unwired; it cannot say whether an
unwired row is debt, a deliberate library, or a duplicate of something that
already ships.  This module is that judgment, kept as data so a decision
survives the next audit:

- ``wire-next``: real value and the input already exists (nothing here today).
- ``needs-contract``: worth wiring, but the module wants an input UC does not
  produce yet - a policy source, scope metadata, an executor, ...
- ``superseded``: the same mechanism already ships through another wiring.
- ``archive``: needs data or a domain UC does not have; keep the library, stop
  counting it as a wiring backlog item.
- ``library-only``: a Rust/TS library with no flag and no consumer milestone yet.

Rows are keyed by map period and area, and
``tests/python/test_v30_wiring_triage.py`` requires the table and
``wiring_status.coverage()`` to describe exactly the same set.  Wiring a row
therefore fails the test until its decision is removed, instead of leaving a
stale entry behind.

Each decision is also written back into the map's ``State`` cell - an open row
keeps ``module only``, an archived row says ``archived``, a library says
``library only`` and a superseded row says ``superseded by #N`` - so
``wiring_status.coverage()`` reports only the open debt while this module keeps
the full classification.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "DECISIONS",
    "OPEN_DECISIONS",
    "Triage",
    "open_rows",
    "render",
    "summary",
    "triage",
]

#: Decisions that still represent work the ledger intends to wire.
OPEN_DECISIONS = ("wire-next", "needs-contract")

#: Every decision a row may carry.
DECISIONS = ("wire-next", "needs-contract", "superseded", "archive", "library-only")


@dataclass(frozen=True)
class Triage:
    """One decision about one architecture-map row."""

    period: str
    ledger: str
    area: str
    decision: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "period": self.period,
            "ledger": self.ledger,
            "area": self.area,
            "decision": self.decision,
            "reason": self.reason,
        }


_RAW: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "v11-upgrade",
        "#25",
        "Out-of-order speculative execution",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v11-upgrade",
        "#27",
        "LatentSift candidate filter",
        "archive",
        "needs model hidden states; retrieval cannot supply them",
    ),
    (
        "v11-upgrade",
        "#28",
        "ANTE belief world model",
        "needs-contract",
        "no caller emits the predicted exit code and digest",
    ),
    (
        "v12-upgrade",
        "#33",
        "Soei evidence ledger",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v12-upgrade",
        "#35",
        "Speculative Uncertainty gate",
        "superseded",
        "same mechanism as the wired #106 adv-spec-restart",
    ),
    (
        "v12-upgrade",
        "#36",
        "HSE skill evolver",
        "archive",
        "needs a skill corpus and an evolution loop",
    ),
    (
        "v13-upgrade",
        "#37",
        "AsynCodeBench dependency checker",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    ("v13-upgrade", "#38", "Risa sparse-MoE routing", "archive", "needs an MoE routing model"),
    (
        "v13-upgrade",
        "#41",
        "ExLabel trajectory curation",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v13-upgrade",
        "#42",
        "Clean regrade + ProjectGuard",
        "superseded",
        "overlaps the wired #89 requirement audit",
    ),
    (
        "v14-upgrade",
        "#43",
        "HerAgent setup blocks",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v14-upgrade",
        "#46",
        "CrossSWE contract propagation",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v14-upgrade",
        "#47",
        "XRepoSkill evolution",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v14-upgrade",
        "#48",
        "DiDPO / A2Agent credit",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v15-upgrade",
        "#49",
        "SessionFarmer work episodes",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v15-upgrade",
        "#50",
        "NanoHarness component router",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    ("v15-upgrade", "#51", "AttnCompress middleware", "archive", "needs provider attention maps"),
    (
        "v15-upgrade",
        "#52",
        "SWE-Gate verifier",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v15-upgrade",
        "#53",
        "OS-Bench migration gate",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v15-upgrade",
        "#54",
        "SINKFLEX / MAGPIE / PTA-IRT",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v16-upgrade",
        "#55",
        "DSH A.I.G taint guard",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v16-upgrade",
        "#57",
        "TokenCast budgeter",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v16-upgrade",
        "#58",
        "Meta-skill adapter",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v16-upgrade",
        "#59",
        "SchrodingerRepo / ProMax",
        "archive",
        "needs a benchmark harness and reference corpus",
    ),
    (
        "v16-upgrade",
        "#60",
        "Expert rubric calibrator",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v17-upgrade",
        "#61",
        "RiseHarness flipping-task diagnosis",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v17-upgrade",
        "#62",
        "Governed self-evolution gate",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v17-upgrade",
        "#63",
        "SkillForge cold start",
        "archive",
        "needs a skill corpus to cold-start from",
    ),
    (
        "v17-upgrade",
        "#64",
        "T1 token-exact / SAT RL batch",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v17-upgrade",
        "#65",
        "PAIChecker / SWE-DIVE",
        "archive",
        "needs a PAI/SWE-DIVE benchmark harness",
    ),
    (
        "v17-upgrade",
        "#66",
        "Scientific grounding gate",
        "archive",
        "domain-specific to scientific repositories",
    ),
    (
        "v18-upgrade",
        "#68",
        "RST recursive synthesis",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    ("v18-upgrade", "#69", "SetupX LIFO setup", "archive", "needs an environment-setup driver"),
    (
        "v18-upgrade",
        "#71",
        "AgentStepper micro-commits",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v18-upgrade",
        "#72",
        "SWE-CI continuous integration",
        "archive",
        "needs per-repository commit-outcome history",
    ),
    (
        "v19-upgrade",
        "#73",
        "CodeSpec dual specs",
        "needs-contract",
        "the planner emits subtasks, not the sub-requirements it compiles",
    ),
    ("v19-upgrade", "#76", "PerfAgent optimization", "archive", "needs profiler samples per patch"),
    (
        "v19-upgrade",
        "#77",
        "Argus + PMG runtime",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v19-upgrade",
        "#78",
        "Agent Lightning / Self-Harness",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v20-upgrade",
        "#79",
        "Harness awareness routing",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v20-upgrade",
        "#81",
        "MemSidecar scheduling",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v20-upgrade",
        "#82",
        "EvoGroup shared harness",
        "archive",
        "needs trajectory corpora for group selection",
    ),
    (
        "v20-upgrade",
        "#83",
        "SWE-WhatIf replay",
        "archive",
        "needs recorded developer sessions to replay",
    ),
    (
        "v20-upgrade",
        "#84",
        "Behavioral fingerprint",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v21-upgrade",
        "#85",
        "Vulnerability propagation guard",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v21-upgrade",
        "#86",
        "LARK Lean 4 verifier",
        "archive",
        "needs a Lean 4 toolchain and formal specs",
    ),
    (
        "v21-upgrade",
        "#87",
        "Enterprise DSL skill compiler",
        "archive",
        "needs enterprise DSL fixtures",
    ),
    (
        "v21-upgrade",
        "#90",
        "Continuous benchmark calibration",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v22-upgrade",
        "#92",
        "Cooperative swarm RL",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v22-upgrade",
        "#95",
        "Monitor firewall",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v22-upgrade",
        "#96",
        "Loop planner and repository rubric",
        "superseded",
        "overlaps the wired #138 rubric audit",
    ),
    (
        "v23-upgrade",
        "#97",
        "Sandbox residency virtualisation",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v23-upgrade",
        "#98",
        "MCP germline isolation",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v23-upgrade",
        "#99",
        "Causal privilege minimisation",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v23-upgrade",
        "#100",
        "Shadow MCP routing",
        "needs-contract",
        "no source computes the SODS factors; no tool catalog is exposed here",
    ),
    (
        "v23-upgrade",
        "#102",
        "Metal command scheduling",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v25-upgrade",
        "#109",
        "Agent workflow IR compiler",
        "needs-contract",
        "the planner emits a subtask DAG, not the llm/tool/read op sequence",
    ),
    (
        "v25-upgrade",
        "#110",
        "Memory lifecycle and sleep merge",
        "needs-contract",
        "memory writes carry no recall/usage counters for UCB and sleep merge",
    ),
    (
        "v25-upgrade",
        "#111",
        "Verified-trace skill compiler",
        "archive",
        "needs verified traces before skills can be compiled",
    ),
    (
        "v25-upgrade",
        "#112",
        "Safe Rust binding wavefront",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v25-upgrade",
        "#113",
        "Process reward and release gate",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v25-upgrade",
        "#114",
        "Infra RSI and compiler TCB",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v26-upgrade",
        "#115",
        "Harness refinement search",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v26-upgrade",
        "#116",
        "Latent tool-observation compression",
        "archive",
        "needs latent observation vectors from the provider",
    ),
    (
        "v26-upgrade",
        "#117",
        "Active-window note compactor",
        "superseded",
        "overlaps the wired #31 auto-compact",
    ),
    (
        "v26-upgrade",
        "#118",
        "Three-group tree credit",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v26-upgrade",
        "#119",
        "Cross-source compositional-harm guard",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v26-upgrade",
        "#120",
        "Pooled prover and curiosity",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v27-upgrade",
        "#121",
        "System-1 pointer routing",
        "archive",
        "needs pointer logits from a System-1 model",
    ),
    (
        "v27-upgrade",
        "#123",
        "Stateful programmatic tools",
        "needs-contract",
        "harness tools are stateless; PTC needs a typed executor session",
    ),
    (
        "v27-upgrade",
        "#124",
        "Token-level communication and rubric credit",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v27-upgrade",
        "#125",
        "Token heat telemetry",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v27-upgrade",
        "#126",
        "Decision-impact clarification",
        "needs-contract",
        "no in-band channel exists to ask and receive a clarification mid-run",
    ),
    (
        "v28-upgrade",
        "#127",
        "Instruction-level skill evolution",
        "archive",
        "needs a skill corpus and instruction-level traces",
    ),
    (
        "v28-upgrade",
        "#128",
        "Prefix-cache metastability budget",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v28-upgrade",
        "#129",
        "Scoped memory and risk fence",
        "needs-contract",
        "shadow filter lands in MCP; enforcement needs worker risk and Hy-Memory coverage",
    ),
    (
        "v28-upgrade",
        "#130",
        "Hard/soft rule audit and propagation",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
    (
        "v28-upgrade",
        "#131",
        "Serving and compression benchmark",
        "archive",
        "needs GPU serving telemetry",
    ),
    (
        "v28-upgrade",
        "#132",
        "Certificate and formal-proof audit",
        "archive",
        "needs formal certificates attached to deployments",
    ),
    (
        "v29-upgrade",
        "#134",
        "TriGRPO sibling tree credit",
        "library-only",
        "orchestrator RL/harness library; awaits a trainer hook",
    ),
    (
        "v29-upgrade",
        "#136",
        "Weakest-subagent safety barrier",
        "library-only",
        "uc-engine library; awaits an engine consumer milestone",
    ),
)


def triage() -> tuple[Triage, ...]:
    """Every triaged row, in ledger order."""

    return tuple(Triage(*row) for row in _RAW)


def open_rows() -> tuple[Triage, ...]:
    """Rows that still represent intended wiring work."""

    return tuple(row for row in triage() if row.decision in OPEN_DECISIONS)


def summary() -> dict[str, int]:
    """Count the rows per decision."""

    counts = {decision: 0 for decision in DECISIONS}
    for row in triage():
        counts[row.decision] += 1
    return counts


def render() -> str:
    """Render the triage as a summary plus the rows that still want wiring."""

    counts = summary()
    total = len(_RAW)
    open_count = sum(counts[decision] for decision in OPEN_DECISIONS)
    lines = [
        f"{total} triaged architecture row(s): {open_count} open, {total - open_count} closed",
        "open rows keep 'module only' in their map; closed rows carry the decision",
    ]
    for decision in DECISIONS:
        lines.append(f"  {decision:<15} {counts[decision]}")
    for decision in OPEN_DECISIONS:
        selected = [row for row in triage() if row.decision == decision]
        if not selected:
            continue
        lines.append("")
        lines.append(f"{decision}:")
        for row in selected:
            lines.append(f"  {row.ledger:<5} {row.area} - {row.reason}")
    return "\n".join(lines)
