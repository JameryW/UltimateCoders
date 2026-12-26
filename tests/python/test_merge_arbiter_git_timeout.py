"""MergeArbiter git operations are bounded and timed-out pushes are ambiguous."""

from __future__ import annotations

import asyncio

from ultimate_agents.agent import merge_arbiter as arbiter_module
from ultimate_agents.agent.merge_arbiter import MergeArbiter


class _HungProc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = False

    async def communicate(self):
        await asyncio.sleep(3600)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode or 0


async def test_hung_merge_arbiter_git_call_is_bounded_and_killed(tmp_path, monkeypatch):
    arbiter = MergeArbiter(project_path=str(tmp_path), remote_url="https://example.invalid/r.git")
    hung = _HungProc()

    async def fake_exec(*args, **kwargs):
        return hung

    monkeypatch.setattr(arbiter_module, "GIT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    result = await arbiter._git(["fetch", "origin", "main"])

    assert result["exit_code"] == -1
    assert result["timed_out"] is True
    assert hung.killed is True


async def test_timed_out_base_push_is_unknown_without_ledger(tmp_path):
    arbiter = MergeArbiter(project_path=str(tmp_path), remote_url="https://example.invalid/r.git")

    async def fake_git(args, cwd=""):
        if args[:1] == ["push"]:
            return {
                "exit_code": -1,
                "stdout": "",
                "stderr": "git push timed out after 120s",
                "timed_out": True,
            }
        return {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}

    arbiter._git = fake_git  # type: ignore[assignment]

    result = await arbiter._push_base_branch({"status": "merged"})

    assert result["status"] == "failed"
    assert result["push_status"] == "unknown"
