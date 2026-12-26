"""Open-decision clarification for the PerceptionPass spec (V27 #126).

``DecisionClarifier`` asks only about unknown parameters whose value would
change the selected plan, ranked by impact.  The PerceptionPass already
computes eight deterministic mapping checks; a check that is not ``pass`` is an
input the spec could not ground (a target that does not exist, an import that
did not resolve, ...).  This adapter turns those checks into
``DecisionParameter`` values, runs the clarifier and renders one bounded block,
so the implementing agent sees the assumptions it is about to make instead of
discovering them after a failed attempt.

A ``warn`` check is unresolved but does not by itself change the plan, so it is
assumed silently (it still appears in the spec's check list); a ``missing``
check is asked about.  The planner-side inventory - the LLM naming its own
unknowns - remains future work, which is why the map marks this row
``wired (partial)``.

Flag: ``UC_DECISION_CLARIFIER`` and, for the inventory, ``UC_PERCEPTION_PASS``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ultimate_agents.knowledge.decision_clarifier import (
    ClarificationPlan,
    DecisionClarifier,
    DecisionParameter,
    decision_clarifier_enabled,
)

__all__ = [
    "CLARIFIER_ENV",
    "IMPACT_THRESHOLD",
    "MAX_QUESTIONS",
    "clarification_context_enabled",
    "clarification_plan",
    "render_plan",
]

#: The ledger module owns the flag; this adapter reads the same variable.
CLARIFIER_ENV = "UC_DECISION_CLARIFIER"

#: Only a missing mapping check changes the plan; a warn is assumed silently.
IMPACT_THRESHOLD = 0.5
MAX_QUESTIONS = 3
_IMPACT = {"missing": 0.8, "warn": 0.45}


def clarification_context_enabled() -> bool:
    """Whether the spec-derived clarification block is enabled."""

    return decision_clarifier_enabled()


def clarification_plan(
    checks: Iterable[Mapping[str, Any]] | None,
    declared: Iterable[Mapping[str, Any]] | None = None,
) -> ClarificationPlan | None:
    """Turn the spec's mapping checks and declared planner unknowns into a plan.

    ``declared`` is the explicit planner inventory: a sequence of
    ``{name, impact, known, question, options}`` mappings supplied through
    ``agent_config["clarification_parameters"]``.  Malformed entries are
    ignored rather than failing the run.
    """

    if not clarification_context_enabled():
        return None
    parameters: list[DecisionParameter] = []
    for raw in declared or ():
        if not isinstance(raw, Mapping):
            continue
        try:
            options = tuple(
                str(option) for option in raw.get("options", ()) if str(option).strip()
            )
            parameters.append(
                DecisionParameter(
                    name=str(raw["name"]),
                    impact=float(raw["impact"]),
                    known=bool(raw.get("known", False)),
                    question=str(raw["question"]),
                    options=options,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    for check in checks or ():
        status = str(check.get("status") or "")
        impact = _IMPACT.get(status)
        if impact is None:
            continue
        name = str(check.get("name") or "check")
        detail = str(check.get("detail") or check.get("message") or "").strip()
        parameters.append(
            DecisionParameter(
                name=name,
                impact=impact,
                known=False,
                question=(
                    f"{name}: {detail or 'unresolved'} "
                    "Proceed with the current assumption or revise the plan?"
                ),
                options=("proceed", "revise"),
            )
        )
    if not parameters:
        return None
    return DecisionClarifier(
        impact_threshold=IMPACT_THRESHOLD,
        max_questions=MAX_QUESTIONS,
    ).plan(parameters)


def render_plan(plan: ClarificationPlan | None) -> str | None:
    """Render the questions that clear the impact threshold, or nothing."""

    if plan is None or not plan.questions:
        return None
    lines = ["### Open decisions (clarification, impact-ranked)"]
    for question in plan.questions:
        options = " / ".join(question.options) or "proceed"
        lines.append(
            f"- [{question.impact:.2f}] {question.name}: {question.question} ({options})"
        )
    return "\n".join(lines)
