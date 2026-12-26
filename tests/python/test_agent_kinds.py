"""Product-level agent families: catalogue, profiles and task propagation."""

from __future__ import annotations

import pytest
from ultimate_agents.agent.agent_kinds import (
    AGENT_PROFILES,
    GENERAL_TASK_TEMPLATE,
    AgentKind,
    apply_agent_profile,
    get_agent_profile,
    list_agent_profiles,
    normalize_agent_kind,
)
from ultimate_agents.agent.orchestrator import Orchestrator
from ultimate_agents.agent.types import Subtask, Task, WorkflowStep
from ultimate_agents.agent.worker import _SUBTASK_USER_TEMPLATE, Worker


def test_builtin_catalogue_covers_coding_personal_research_and_automation():
    kinds = {profile["kind"] for profile in list_agent_profiles()}
    assert kinds == {"coding", "personal", "research", "automation"}
    assert AGENT_PROFILES["coding"].requires_repository is True
    assert AGENT_PROFILES["personal"].requires_repository is False
    assert AGENT_PROFILES["personal"].uses_general_task_template is True


def test_normalize_agent_kind_defaults_and_aliases():
    assert normalize_agent_kind(None) == "coding"
    assert normalize_agent_kind("") == "coding"
    assert normalize_agent_kind("Personal") == "personal"
    assert normalize_agent_kind("assistant") == "personal"
    assert normalize_agent_kind(AgentKind.RESEARCH) == "research"
    with pytest.raises(ValueError, match="unknown agent_kind"):
        normalize_agent_kind("kernel-hacker")


def test_coding_profile_is_backward_compatible():
    original = {"agent": "codex", "append_system_prompt": "Keep tests focused."}
    configured = apply_agent_profile(original, "coding")
    assert configured == original
    assert configured is not original
    assert "agent_kind" not in configured


def test_personal_profile_is_additive_idempotent_and_preserves_user_prompt():
    configured = apply_agent_profile({"append_system_prompt": "Prefer short replies."}, "personal")
    assert configured["agent_kind"] == "personal"
    prompt = configured["append_system_prompt"]
    assert prompt.startswith(get_agent_profile("personal").system_prompt)
    assert prompt.endswith("Prefer short replies.")

    again = apply_agent_profile(configured, "personal")
    assert again["append_system_prompt"].count(get_agent_profile("personal").system_prompt) == 1

    switched = apply_agent_profile(again, "research")
    assert switched["agent_kind"] == "research"
    assert get_agent_profile("research").system_prompt in switched["append_system_prompt"]
    assert get_agent_profile("personal").system_prompt not in switched["append_system_prompt"]
    assert "Prefer short replies." in switched["append_system_prompt"]

    back_to_coding = apply_agent_profile(switched, "coding")
    assert back_to_coding["agent_kind"] == "coding"
    assert back_to_coding["append_system_prompt"] == "Prefer short replies."
    assert get_agent_profile("personal").system_prompt not in back_to_coding[
        "append_system_prompt"
    ]
    assert "_applied_agent_kind" not in back_to_coding


async def test_orchestrator_submit_propagates_personal_kind_to_subtasks():
    orchestrator = Orchestrator(llm_client=None)
    task = await orchestrator.submit_task(
        "Plan my week\nSummarize the three priorities",
        agent_kind="personal",
    )

    assert task.agent_kind == "personal"
    assert len(task.subtasks) == 2
    for subtask in task.subtasks:
        assert subtask.agent_kind == "personal"
        assert subtask.agent_config["agent_kind"] == "personal"
        assert "personal assistant" in subtask.agent_config["append_system_prompt"]
        assert subtask.file_constraints == []


async def test_orchestrator_reads_kind_from_agent_config_for_nats_path():
    orchestrator = Orchestrator(llm_client=None)
    task = await orchestrator.submit_task(
        "Draft a project brief",
        project_id="writing",
        agent_config={"agent_kind": "research", "agent": "codex"},
    )
    assert task.agent_kind == "research"
    assert task.subtasks[0].agent_kind == "research"
    assert task.subtasks[0].agent_config["agent"] == "codex"
    assert get_agent_profile("research").system_prompt in task.subtasks[0].agent_config[
        "append_system_prompt"
    ]


async def test_orchestrator_rejects_unknown_kind():
    orchestrator = Orchestrator(llm_client=None)
    with pytest.raises(ValueError, match="unknown agent_kind"):
        await orchestrator.submit_task("do work", agent_kind="unknown-kind")


def test_task_and_subtask_roundtrip_preserve_kind_and_step_config():
    step = WorkflowStep(
        agent="codex",
        prompt="write",
        agent_config={"agent_kind": "personal"},
    )
    task = Task(
        id="t1",
        description="mixed",
        agent_kind="coding",
        subtasks=[Subtask(id="s1", parent_id="t1", agent_kind="personal", steps=[step])],
    )
    restored = Task.from_dict(task.to_dict())
    assert restored.agent_kind == "coding"
    assert restored.subtasks[0].agent_kind == "personal"
    assert restored.subtasks[0].steps[0].agent_config["agent_kind"] == "personal"


def test_worker_resolution_prefers_config_kind_for_nats_subtasks_and_uses_general_template():
    worker = object.__new__(Worker)
    subtask = Subtask(
        id="s1",
        description="Plan my week",
        agent_kind="coding",  # default reconstructed before config is read
        agent_config={"agent_kind": "personal"},
    )
    resolved = worker._resolve_agent_config(subtask)
    assert resolved["agent_kind"] == "personal"
    assert "personal assistant" in resolved["append_system_prompt"]
    assert worker._effective_agent_kind(subtask, resolved) == "personal"
    assert get_agent_profile("personal").uses_general_task_template is True
    assert "Referenced files or context" in GENERAL_TASK_TEMPLATE
    assert worker._task_prompt_template(subtask) == GENERAL_TASK_TEMPLATE
    coding = Subtask(id="c1", description="Fix the parser")
    assert worker._task_prompt_template(coding) == _SUBTASK_USER_TEMPLATE


def test_step_can_override_agent_kind_without_duplicating_profile_prompt():
    worker = object.__new__(Worker)
    subtask = Subtask(id="s1", description="mixed", agent_kind="coding")
    base = worker._resolve_agent_config(subtask)
    merged = {**base, **{"agent_kind": "personal"}}
    resolved = worker._config_with_agent_profile(subtask, merged)
    assert resolved["agent_kind"] == "personal"
    assert resolved["append_system_prompt"].count("You are a personal assistant.") == 1
