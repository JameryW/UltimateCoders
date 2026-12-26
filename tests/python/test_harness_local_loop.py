"""Tests for the lightweight local-LLM harness plugin.

Covers adapter request building, parse_output (envelope/tool-call/timeout/
fallback paths), the runner tool implementations (path safety, roundtrips),
and the full agent loop with a stubbed completion function (done path and
max-turns exhaustion).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from ultimate_agents.agent import harness_local_loop as hll
from ultimate_agents.agent.harness_local_loop import (
    LocalLoopHarnessAdapter,
    _final_envelope,
    _normalise_rel_path,
    _safe_resolve,
    _tool_list_dir,
    _tool_read_file,
    _tool_write_file,
    _within_boundary,
)
from ultimate_agents.agent.radio import RadioFileInbox, RadioMessage
from ultimate_agents.agent.registry import ensure_builtin_plugins, registry
from ultimate_agents.agent.sandbox import ExecResult, SandboxConfig


class TestRegistration:
    def test_builtin_registered_with_alias(self) -> None:
        ensure_builtin_plugins()
        assert registry.get_spec("local-harness") is not None
        assert registry.get_spec("local-llm") is registry.get_spec("local-harness")
        spec = registry.get_spec("local-harness")
        assert spec is not None and spec.cli_probe is None  # API-backed


class TestAdapterRequest:
    def test_build_request_shape(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request("do it", str(tmp_path), cfg)

        assert request["command"] == sys.executable
        idx = request["args"].index("-m")
        assert request["args"][idx + 1] == "ultimate_agents.agent.harness_local_loop"
        assert "--cwd" in request["args"]
        prompt_file = request["args"][request["args"].index("--prompt-file") + 1]
        with open(prompt_file, encoding="utf-8") as f:
            assert f.read() == "do it"
        assert prompt_file in request["_temp_files"]
        os.unlink(prompt_file)

    def test_subtask_max_turns_override(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request(
            "p", str(tmp_path), cfg, subtask_config={"max_turns": 7}
        )
        args = request["args"]
        assert args[args.index("--max-turns") + 1] == "7"
        os.unlink(request["_temp_files"][0])

    def test_drift_task_hints_become_child_env(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request(
            "p",
            str(tmp_path),
            cfg,
            subtask_config={
                "_uc_drift_boundary": "src/a.py,src/b.py",
                "_uc_drift_required_files": "src/a.py",
            },
        )
        assert request["env_vars"]["UC_DRIFT_BOUNDARY"] == "src/a.py,src/b.py"
        assert request["env_vars"]["UC_DRIFT_REQUIRED_FILES"] == "src/a.py"
        os.unlink(request["_temp_files"][0])

    def test_radio_inbox_dir_becomes_child_env(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request(
            "p",
            str(tmp_path),
            cfg,
            subtask_config={
                "_uc_radio_graph_id": "graph-1",
                "_uc_radio_node_id": "node-1",
                "_uc_radio_inbox_dir": str(tmp_path / "radio"),
            },
        )
        assert request["env_vars"]["UC_RADIO_GRAPH_ID"] == "graph-1"
        assert request["env_vars"]["UC_RADIO_NODE_ID"] == "node-1"
        assert request["env_vars"]["UC_RADIO_INBOX_DIR"] == str(tmp_path / "radio")
        os.unlink(request["_temp_files"][0])

    def test_credential_lease_becomes_child_env(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request(
            "p",
            str(tmp_path),
            cfg,
            subtask_config={
                "_uc_credential_lease": "lease-token",
                "_uc_credential_broker": "https://broker.internal",
            },
        )
        assert request["env_vars"]["UC_CREDENTIAL_LEASE"] == "lease-token"
        assert request["env_vars"]["UC_CREDENTIAL_BROKER"] == "https://broker.internal"
        os.unlink(request["_temp_files"][0])

    def test_agent_profile_becomes_child_env(self, tmp_path: Path) -> None:
        cfg = SandboxConfig(agent="local-harness", project_path=str(tmp_path))
        request = LocalLoopHarnessAdapter().build_request(
            "p",
            str(tmp_path),
            cfg,
            subtask_config={
                "agent_kind": "personal",
                "append_system_prompt": "You are a personal assistant.",
            },
        )
        assert request["env_vars"]["UC_AGENT_KIND"] == "personal"
        assert (
            request["env_vars"]["UC_LOCAL_HARNESS_APPEND_SYSTEM_PROMPT"]
            == "You are a personal assistant."
        )
        os.unlink(request["_temp_files"][0])

    def test_non_coding_run_uses_neutral_base_and_profile(self, monkeypatch) -> None:
        monkeypatch.setenv("UC_AGENT_KIND", "personal")
        monkeypatch.setenv("UC_LOCAL_HARNESS_APPEND_SYSTEM_PROMPT", "Personal profile rules.")
        prompt = hll._run_system_prompt()
        assert prompt.startswith("You are an assistant completing one task.")
        assert "coding agent" not in prompt
        assert prompt.endswith("Personal profile rules.")

    def test_coding_run_keeps_legacy_system_prompt(self, monkeypatch) -> None:
        monkeypatch.delenv("UC_AGENT_KIND", raising=False)
        monkeypatch.delenv("UC_LOCAL_HARNESS_APPEND_SYSTEM_PROMPT", raising=False)
        assert hll._run_system_prompt() == hll._SYSTEM_PROMPT


class TestAdapterParse:
    def _parse(self, stdout: str, **kw: object) -> object:
        return LocalLoopHarnessAdapter().parse_output(
            ExecResult(stdout=stdout, exit_code=kw.get("exit_code", 0))
        )

    def test_final_envelope_success(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"event": "tool_call", "tool": "read_file"}),
                json.dumps({"event": "tool_call", "tool": "write_file"}),
                json.dumps({"event": "final", "success": True, "summary": "all done"}),
            ]
        )
        out = self._parse(stdout)
        assert out.success is True
        assert out.summary == "all done"
        assert out.tool_calls == ["read_file", "write_file"]

    def test_turn_likelihoods_are_forwarded(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"event": "turn_likelihood", "turn": 1, "likelihood": 0.8}),
                json.dumps({"event": "turn_likelihood", "turn": 2, "likelihood": 0.25}),
                json.dumps(
                    {
                        "event": "final",
                        "success": True,
                        "summary": "done",
                        "turn_likelihoods": [0.9],
                    }
                ),
            ]
        )
        out = self._parse(stdout)
        assert out.turn_likelihoods == [0.8, 0.25]

    def test_prefix_cache_samples_are_forwarded(self) -> None:
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "event": "prefix_cache",
                        "turn": 1,
                        "prompt_tokens": 100,
                        "cached_tokens": 80,
                    }
                ),
                json.dumps(
                    {
                        "event": "final",
                        "success": True,
                        "summary": "done",
                        "prefix_cache": [
                            {"prompt_tokens": 200, "cached_tokens": 50}
                        ],
                    }
                ),
            ]
        )
        out = self._parse(stdout)
        assert out.prefix_cache == [
            {"prompt_tokens": 100, "cached_tokens": 80, "cache_hit_ratio": 0.8}
        ]

    def test_answer_likelihood_averages_token_logprobs(self) -> None:
        out = _resp([("done", {"summary": "ok"})], logprobs=[-0.2, -0.4])
        assert hll._answer_likelihood(out) == pytest.approx(math.exp(-0.3))
        assert hll._answer_likelihood(_resp([("done", {"summary": "ok"})])) is None

    def test_final_envelope_failure(self) -> None:
        stdout = json.dumps({"event": "final", "success": False, "summary": "boom"})
        out = self._parse(stdout, exit_code=1)
        assert out.success is False
        assert out.summary == "boom"

    def test_no_envelope_falls_back_to_assistant_text(self) -> None:
        stdout = json.dumps({"event": "assistant", "text": "partial"})
        out = self._parse(stdout, exit_code=1)
        assert out.summary == "partial"
        assert out.success is False

    def test_timeout(self) -> None:
        out = LocalLoopHarnessAdapter().parse_output(
            ExecResult(stdout="", exit_code=-1, timed_out=True)
        )
        assert out.success is False
        assert "timed out" in out.summary.lower()

    def test_final_envelope_takes_last(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"event": "final", "success": True, "summary": "first"}),
                json.dumps({"event": "final", "success": False, "summary": "second"}),
            ]
        )
        envelope = _final_envelope(stdout)
        assert envelope is not None and envelope["summary"] == "second"

    def test_usage_events_are_summed(self) -> None:
        stdout = "\n".join(
            [
                json.dumps(
                    {"event": "usage", "turn": 1, "prompt_tokens": 11, "completion_tokens": 3}
                ),
                json.dumps({"event": "tool_call", "tool": "read_file"}),
                json.dumps(
                    {"event": "usage", "turn": 2, "prompt_tokens": 7, "completion_tokens": 2}
                ),
                json.dumps({"event": "final", "success": True, "summary": "done"}),
            ]
        )
        out = self._parse(stdout)
        assert out.token_usage is not None
        assert out.token_usage.input_tokens == 18
        assert out.token_usage.output_tokens == 5
        assert out.token_usage.source == "local-harness"

    def test_missing_usage_is_not_reported_as_zero(self) -> None:
        out = self._parse(json.dumps({"event": "final", "success": True, "summary": "done"}))
        assert out.token_usage is None


class TestRunnerTools:
    def test_boundary_paths_resolve_parent_segments(self) -> None:
        assert _normalise_rel_path("./src\\a.py") == "src/a.py"
        assert _within_boundary("src/sub/a.py", ("src",)) is True
        assert _within_boundary("src/../other/a.py", ("src",)) is False
        assert _within_boundary("../outside.py", ("src",)) is False
        assert _within_boundary("anything.py", ()) is True

    def test_safe_resolve_rejects_escape(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="escapes"):
            _safe_resolve(tmp_path, "../x")

    def test_safe_resolve_rejects_empty(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            _safe_resolve(tmp_path, "")

    def test_write_read_list_roundtrip(self, tmp_path: Path) -> None:
        from ultimate_agents.agent.harness_local_loop import _RunStats

        stats = _RunStats()
        payload = {"path": "src/app.py", "content": "print(1)\n"}
        assert json.loads(_tool_write_file(tmp_path, payload, stats))["written"] == "src/app.py"
        read = json.loads(_tool_read_file(tmp_path, {"path": "src/app.py"}))
        assert read["content"] == "print(1)\n"
        listing = json.loads(_tool_list_dir(tmp_path, {"path": "."}))
        assert "src/" in listing["entries"]

    def test_read_missing_file(self, tmp_path: Path) -> None:
        assert "error" in json.loads(_tool_read_file(tmp_path, {"path": "nope"}))

    def test_read_large_file_in_utf8_safe_pages(self, tmp_path: Path) -> None:
        (tmp_path / "readme.md").write_bytes(("# Heading\n" + "界" * 4000).encode("utf-8"))
        first = json.loads(_tool_read_file(tmp_path, {"path": "readme.md"}))
        assert first["content"].startswith("# Heading\n")
        assert first["truncated"] is True
        assert len(first["content"].encode()) <= 8192
        second = json.loads(
            _tool_read_file(
                tmp_path,
                {"path": "readme.md", "offset": first["next_offset"]},
            )
        )
        assert second["truncated"] is False
        expected = (tmp_path / "readme.md").read_text(encoding="utf-8")
        assert first["content"] + second["content"] == expected

    def test_read_ledger_blocks_an_unchanged_repeat_but_allows_changed_content(
        self, tmp_path: Path
    ) -> None:
        from ultimate_agents.architecture.context_folding import ReadLedger

        (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
        ledger = ReadLedger()
        first = json.loads(_tool_read_file(tmp_path, {"path": "a.txt"}, ledger=ledger, turn=1))
        assert first["content"] == "alpha"

        duplicate = json.loads(
            _tool_read_file(tmp_path, {"path": "a.txt"}, ledger=ledger, turn=2)
        )
        assert duplicate["error"] == "duplicate read blocked"

        (tmp_path / "a.txt").write_text("beta", encoding="utf-8")
        changed = json.loads(
            _tool_read_file(tmp_path, {"path": "a.txt"}, ledger=ledger, turn=3)
        )
        assert changed["content"] == "beta"


def _resp(
    tool_calls: list[tuple[str, dict]],
    text: str = "",
    logprobs: list[float] | None = None,
    token_ids: list[int] | None = None,
    prompt_tokens: int = 1,
    completion_tokens: int = 1,
    cached_tokens: int | None = None,
) -> SimpleNamespace:
    calls = [
        SimpleNamespace(
            id=f"c{i}",
            function=SimpleNamespace(name=n, arguments=json.dumps(a)),
        )
        for i, (n, a) in enumerate(tool_calls)
    ]
    choice = SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls))
    if logprobs is not None:
        content: list[SimpleNamespace] = []
        for index, value in enumerate(logprobs):
            item = SimpleNamespace(logprob=value)
            if token_ids is not None:
                item.token_id = token_ids[index]
            content.append(item)
        choice.logprobs = SimpleNamespace(content=content)
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    if cached_tokens is not None:
        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=cached_tokens)
    return SimpleNamespace(choices=[choice], usage=usage)


class TestRunnerLoop:
    def test_full_loop_until_done(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        responses = iter(
            [
                _resp([("list_dir", {"path": "."})], text="looking"),
                _resp([("write_file", {"path": "out.txt", "content": "hi"})]),
                _resp([("done", {"summary": "wrote out.txt"})], text="finishing"),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 10))
        assert code == 0
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hi"

        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        tools = [ln["tool"] for ln in lines if ln.get("event") == "tool_call"]
        assert tools == ["list_dir", "write_file", "done"]
        usage = [ln for ln in lines if ln.get("event") == "usage"]
        assert [row["turn"] for row in usage] == [1, 2, 3]
        assert sum(row["prompt_tokens"] for row in usage) == 3
        assert sum(row["completion_tokens"] for row in usage) == 3
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["success"] is True
        assert final["files_written"] == ["out.txt"]
        assert final["turns"] == 3

    def test_trace_logprobs_are_opt_in_and_forwarded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_TRACE_LOGPROBS", "1")
        responses = iter(
            [
                _resp(
                    [("write_file", {"path": "out.txt", "content": "hi"})],
                    logprobs=[-0.2, -0.4],
                ),
                _resp([("done", {"summary": "wrote out.txt"})], logprobs=[-1.0]),
            ]
        )
        requests: list[bool] = []

        def completion(messages, *, request_logprobs=False):
            requests.append(request_logprobs)
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 10))
        assert code == 0
        assert requests == [True, True]

        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        likelihoods = [ln for ln in lines if ln.get("event") == "turn_likelihood"]
        assert [row["likelihood"] for row in likelihoods] == pytest.approx(
            [math.exp(-0.3), math.exp(-1.0)]
        )
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["turn_likelihoods"] == pytest.approx([math.exp(-0.3), math.exp(-1.0)])

    def test_prefix_cache_usage_is_reported(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        responses = iter(
            [
                _resp(
                    [("write_file", {"path": "out.txt", "content": "hi"})],
                    prompt_tokens=100,
                    completion_tokens=5,
                    cached_tokens=80,
                ),
                _resp(
                    [("done", {"summary": "wrote out.txt"})],
                    prompt_tokens=120,
                    completion_tokens=5,
                    cached_tokens=0,
                ),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 10))
        assert code == 0

        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        samples = [ln for ln in lines if ln.get("event") == "prefix_cache"]
        assert samples == [
            {
                "event": "prefix_cache",
                "turn": 1,
                "prompt_tokens": 100,
                "cached_tokens": 80,
                "cache_hit_ratio": 0.8,
            },
            {
                "event": "prefix_cache",
                "turn": 2,
                "prompt_tokens": 120,
                "cached_tokens": 0,
                "cache_hit_ratio": 0.0,
            },
        ]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["prefix_cache"] == [
            {"prompt_tokens": 100, "cached_tokens": 80, "cache_hit_ratio": 0.8},
            {"prompt_tokens": 120, "cached_tokens": 0, "cache_hit_ratio": 0.0},
        ]

    def test_rejected_logprobs_retry_without_the_parameter(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        import litellm

        monkeypatch.setenv("OPENAI_API_KEY", "test")
        calls: list[dict[str, object]] = []

        def completion(**kwargs: object) -> str:
            calls.append(kwargs)
            if len(calls) == 1:
                raise litellm.BadRequestError(
                    "logprobs unsupported",
                    model="test-model",
                    llm_provider="test-provider",
                )
            return "ok"

        monkeypatch.setattr(litellm, "completion", completion)
        assert hll._completion([], request_logprobs=True) == "ok"
        assert len(calls) == 2
        assert "logprobs" in calls[0]
        assert "logprobs" not in calls[1]
        events = [
            json.loads(line) for line in capsys.readouterr().out.strip().splitlines()
        ]
        assert any(event["event"] == "logprobs_unavailable" for event in events)

    def test_trace_logprobs_are_not_requested_by_default(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_TRACE_LOGPROBS", raising=False)
        requests: list[bool] = []

        def completion(messages, *, request_logprobs=False):
            requests.append(request_logprobs)
            return _resp([("done", {"summary": "ok"})])

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 2))
        assert code == 0
        assert requests == [False]

    def test_provider_token_ids_are_forwarded_for_tito(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_TRACE_LOGPROBS", "1")
        responses = iter(
            [
                _resp(
                    [("write_file", {"path": "out.txt", "content": "hi"})],
                    logprobs=[-0.1, -0.2],
                    token_ids=[10, 11],
                ),
                _resp(
                    [("done", {"summary": "done"})],
                    text="done",
                    logprobs=[-0.3],
                    token_ids=[12],
                ),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda *a, **k: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        token_events = [event for event in events if event.get("event") == "turn_tokens"]
        assert token_events == [
            {
                "event": "turn_tokens",
                "turn": 1,
                "tokens": [
                    {"token_id": 10, "logprob": -0.1},
                    {"token_id": 11, "logprob": -0.2},
                ],
            },
            {
                "event": "turn_tokens",
                "turn": 2,
                "tokens": [{"token_id": 12, "logprob": -0.3}],
            },
        ]
        final = [event for event in events if event.get("event") == "final"][-1]
        assert final["turn_tokens"] == [event["tokens"] for event in token_events]

    def test_provider_token_strings_do_not_become_token_ids(self) -> None:
        response = _resp([], logprobs=[-0.1])
        assert hll._token_logprobs(response) == []

    def test_max_turns_exhaustion(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        endless = _resp([("list_dir", {"path": "."})])
        with patch.object(hll, "_completion", side_effect=lambda m: endless):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 2))
        assert code == 1
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["success"] is False
        assert "max turns" in final["summary"]

    def test_loop_exception_emits_failure_envelope(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
    ) -> None:
        def boom(messages):
            raise RuntimeError("api down")

        with patch.object(hll, "_completion", side_effect=boom):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 1
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["success"] is False
        assert "api down" in final["summary"]

    def test_acp_folding_emits_event_and_blocks_duplicate_read(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_ACP_FOLDING", "1")
        monkeypatch.setenv("UC_ACP_CONTEXT_TOKENS", "512")
        monkeypatch.setenv("UC_ACP_FOLD_THRESHOLD", "0.5")
        monkeypatch.setenv("UC_ACP_KEEP_TAIL", "2")
        (tmp_path / "large.txt").write_text("x" * 4000, encoding="utf-8")
        responses = iter(
            [
                _resp([("read_file", {"path": "large.txt"})]),
                _resp([("read_file", {"path": "large.txt"})]),
                _resp([("done", {"summary": "read it"})]),
            ]
        )
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 10))
        assert code == 0
        # The second read was already answered by the first one, so the model
        # sees an error instead of a duplicate copy of the file.
        duplicated = [
            message
            for call in seen[2:]
            for message in call
            if message.get("role") == "tool" and "duplicate read blocked" in str(message)
        ]
        assert duplicated
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        folds = [ln for ln in lines if ln.get("event") == "context_fold"]
        assert folds
        assert folds[0]["saved_tokens"] > 0
        assert folds[0]["checkpoint_id"]

    def test_drift_monitor_advises_after_repeated_edit_failures(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("UC_DRIFT_MONITOR", "1")
        responses = iter(
            [
                _resp([("write_file", {"path": "../bad-1.txt", "content": "x"})]),
                _resp([("write_file", {"path": "../bad-2.txt", "content": "x"})]),
                _resp([("write_file", {"path": "../bad-3.txt", "content": "x"})]),
                _resp([("done", {"summary": "stopped"})]),
            ]
        )
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 6))
        assert code == 0
        assert any(
            message.get("role") == "system"
            and str(message.get("content", "")).startswith("Advisor:")
            for message in seen[3]
        )
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        advisor = [ln for ln in lines if ln.get("event") == "drift_advisor"]
        assert advisor
        assert "edit_failures" in advisor[0]["signals"]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert "edit_failures" in final["drift_signals"]

    def test_drift_monitor_reports_outside_boundary_edits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("UC_DRIFT_MONITOR", "1")
        monkeypatch.setenv("UC_DRIFT_BOUNDARY", "allowed/")
        responses = iter(
            [
                _resp([("write_file", {"path": "other/a.txt", "content": "a"})]),
                _resp([("write_file", {"path": "other/b.txt", "content": "b"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 6))
        assert code == 0
        assert (tmp_path / "other" / "a.txt").read_text(encoding="utf-8") == "a"
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        advisor = [ln for ln in lines if ln.get("event") == "drift_advisor"]
        assert advisor
        assert "outside_boundary" in advisor[0]["signals"]

    def test_drift_monitor_injects_budget_advisor_before_last_turn(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("UC_DRIFT_MONITOR", "1")
        monkeypatch.setenv("UC_DRIFT_REQUIRED_FILES", "required.py")
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return _resp([("done", {"summary": "no coverage"})])

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 1))
        assert code == 0
        assert any(
            message.get("role") == "system"
            and str(message.get("content", "")).startswith("Advisor:")
            for message in seen[0]
        )
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        advisor = [ln for ln in lines if ln.get("event") == "drift_advisor"]
        assert advisor
        assert "budget_zero_coverage" in advisor[0]["signals"]

    def test_ecloop_gate_blocks_unread_edit_then_allows_after_read(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("UC_ECLOOP_GATE", "1")
        (tmp_path / "notes.txt").write_text("context", encoding="utf-8")
        responses = iter(
            [
                _resp([("write_file", {"path": "out.txt", "content": "value"})]),
                _resp([("read_file", {"path": "notes.txt"})]),
                _resp([("write_file", {"path": "out.txt", "content": "value"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 6))
        assert code == 0
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "value"
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        blocked = [ln for ln in lines if ln.get("event") == "ecloop_blocked"]
        assert blocked
        assert blocked[0]["action"] == "edit"
        assert "Missing:" in blocked[0]["prompt"]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert final["ecloop_blocks"] == {"out.txt": 1}

    def test_agent_radio_tools_and_mentions_are_drained_at_boundaries(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("UC_AGENT_RADIO", "1")
        monkeypatch.setenv("UC_RADIO_GRAPH_ID", "graph-1")
        monkeypatch.setenv("UC_RADIO_NODE_ID", "node-1")
        monkeypatch.setenv(
            "UC_RADIO_INBOX_JSON",
            json.dumps(
                [
                    {
                        "message_id": "seed-1",
                        "graph_id": "graph-1",
                        "node_id": "node-1",
                        "kind": "mention",
                        "text": "peer update",
                        "created_at": 0,
                        "metadata": {},
                    }
                ]
            ),
        )
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return next(responses)

        responses = iter(
            [
                _resp([("uc_radio_post", {"text": "working on it"})]),
                _resp(
                    [
                        (
                            "uc_radio_create_thread",
                            {"text": "acknowledged", "parent_id": "seed-1"},
                        )
                    ]
                ),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        assert any(
            "peer update" in str(message.get("content", ""))
            for message in seen[0]
            if message.get("role") == "system"
        )
        assert any(
            "acknowledged" in str(message.get("content", ""))
            for message in seen[2]
            if message.get("role") == "system"
        )
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        assert len([ln for ln in lines if ln.get("event") == "radio_post"]) == 2
        assert any(ln.get("event") == "teammate_radio_update" for ln in lines)

    def test_agent_radio_file_inbox_is_polled_for_cross_process_mentions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("UC_AGENT_RADIO", "1")
        monkeypatch.setenv("UC_RADIO_GRAPH_ID", "graph-1")
        monkeypatch.setenv("UC_RADIO_NODE_ID", "node-1")
        inbox_dir = tmp_path / "radio-inbox"
        monkeypatch.setenv("UC_RADIO_INBOX_DIR", str(inbox_dir))
        inbox = RadioFileInbox(inbox_dir, "graph-1", "node-1")
        inbox.append(
            RadioMessage(
                message_id="m-remote",
                graph_id="graph-1",
                node_id="node-1",
                kind="mention",
                text="cross-process ping",
            )
        )
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return _resp([("done", {"summary": "done"})])

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert any(
            "cross-process ping" in str(message.get("content", ""))
            for message in seen[0]
            if message.get("role") == "system"
        )

    def test_agent_radio_tools_fail_closed_when_not_configured(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
    ) -> None:
        seen: list[list[dict]] = []

        def completion(messages):
            seen.append([dict(message) for message in messages])
            return next(responses)

        responses = iter(
            [
                _resp([("uc_radio_post", {"text": "hello"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert any(
            "agent radio is not configured" in str(message.get("content", ""))
            for message in seen[1]
            if message.get("role") == "tool"
        )
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        assert not [ln for ln in lines if ln.get("event") == "radio_post"]

    def test_failed_command_output_is_reported_for_runtime_diagnosis(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
    ) -> None:
        (tmp_path / "bad.py").write_text(
            "print('_' * 3 + ' test_add ' + '_' * 3)\n"
            "print('bad.py:3: in test_add')\n"
            "print('    assert 1 == 2')\n"
            "print('E   assert 1 == 2')\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        responses = iter(
            [
                _resp([("run_command", {"command": f'"{sys.executable}" bad.py'})]),
                _resp([("done", {"summary": "ran the test"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 4))
        assert code == 0
        lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
        final = [ln for ln in lines if ln.get("event") == "final"][-1]
        assert "test_add" in final["test_output"]
        assert "E   assert 1 == 2" in final["test_output"]

    def test_runner_main_deletes_prompt_file(self, tmp_path: Path) -> None:
        prompt = tmp_path / "p.md"
        prompt.write_text("hello", encoding="utf-8")
        code = hll.main(["--prompt-file", str(prompt), "--cwd", str(tmp_path), "--max-turns", "1"])
        assert not prompt.exists()
        # No API key configured path may vary; main itself must return an int.
        assert isinstance(code, int)


class TestAdversarialSpeculativeReasonerWiring:
    """Ledger #106: low-confidence critical turns are resampled once, bounded."""

    def test_fork_uses_sampled_logprobs(self) -> None:
        response = _resp(
            [("write_file", {"path": "out.txt", "content": "x"})],
            logprobs=[-0.2, -0.4],
        )
        fork = hll._adv_spec_fork(response, 3, critical=True)
        assert fork is not None
        assert fork.step == 3
        assert fork.entropy == pytest.approx(0.3)
        assert fork.target_confidence == pytest.approx(math.exp(-0.3))
        assert fork.critical

    def test_no_logprobs_means_no_fork(self) -> None:
        response = _resp([("write_file", {"path": "out.txt", "content": "x"})])
        assert hll._adv_spec_fork(response, 1, critical=True) is None

    def test_critical_fork_definition(self) -> None:
        def call(name: str) -> SimpleNamespace:
            return SimpleNamespace(function=SimpleNamespace(name=name))

        assert hll._is_critical_fork([])
        assert hll._is_critical_fork([call("write_file")])
        assert hll._is_critical_fork([call("run_command")])
        assert hll._is_critical_fork([call("done")])
        assert not hll._is_critical_fork([call("read_file")])
        assert not hll._is_critical_fork([call("list_dir")])

    def test_max_restarts_is_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(hll.ADV_SPEC_MAX_RESTARTS_ENV, "99")
        assert hll._adv_spec_max_restarts() == 5
        monkeypatch.setenv(hll.ADV_SPEC_MAX_RESTARTS_ENV, "nope")
        assert hll._adv_spec_max_restarts() == 2

    def test_low_confidence_write_is_resampled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_ADV_SPEC_REASONER", "1")
        monkeypatch.setenv(hll.ADV_SPEC_MAX_RESTARTS_ENV, "1")
        responses = iter(
            [
                _resp(
                    [("write_file", {"path": "out.txt", "content": "hi"})],
                    logprobs=[-2.0, -2.0],
                ),
                _resp(
                    [("write_file", {"path": "out.txt", "content": "hi"})],
                    logprobs=[-0.1],
                ),
                _resp([("done", {"summary": "wrote out.txt"})], logprobs=[-0.1]),
            ]
        )
        requests: list[bool] = []

        def completion(messages, *, request_logprobs=False):
            requests.append(request_logprobs)
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 10))
        assert code == 0
        assert requests == [True, True, True]
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hi"

        events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        restarts = [event for event in events if event.get("event") == "reasoning_restart"]
        assert len(restarts) == 1
        assert restarts[0]["turn"] == 1
        final = [event for event in events if event.get("event") == "final"][-1]
        assert final["adv_spec_reasoner"] == {"forks": 2, "restarts": 1}

    def test_restart_is_bounded_to_the_configured_count(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_ADV_SPEC_REASONER", "1")
        monkeypatch.setenv(hll.ADV_SPEC_MAX_RESTARTS_ENV, "1")
        responses = iter(
            [
                _resp([("done", {"summary": "first"})], logprobs=[-2.0]),
                _resp([("done", {"summary": "second"})], logprobs=[-2.0]),
            ]
        )
        calls = 0

        def completion(messages, *, request_logprobs=False):
            nonlocal calls
            calls += 1
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        assert calls == 2

    def test_provider_without_logprobs_never_restarts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_ADV_SPEC_REASONER", "1")
        calls = 0

        def completion(messages, *, request_logprobs=False):
            nonlocal calls
            calls += 1
            return _resp([("done", {"summary": "ok"})])

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert calls == 1

    def test_wiring_inventory_lists_the_reasoner(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "adv-spec-restart"
        )
        assert row.ledger == "#106"
        assert row.surface == "harness"
        assert row.env == "UC_ADV_SPEC_REASONER"


class TestKvResidencyProjection:
    """Ledger #103: observed prefix-cache samples become a tier projection."""

    def test_block_tokens_are_clamped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ultimate_agents.agent import kv_residency as kvres

        monkeypatch.setenv(kvres.KV_BLOCK_TOKENS_ENV, "99")
        assert kvres.block_tokens() == 128
        monkeypatch.setenv(kvres.KV_BLOCK_TOKENS_ENV, "99999")
        assert kvres.block_tokens() == 8192
        monkeypatch.setenv(kvres.KV_BLOCK_TOKENS_ENV, "nope")
        assert kvres.block_tokens() == 1024

    def test_missing_binding_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ultimate_agents.agent import kv_residency as kvres

        monkeypatch.setattr(kvres, "_rust_manager_class", lambda: None)
        projector = kvres.KvResidencyProjector()
        assert projector.available is False
        assert projector.observe(2048, 1024) is None

    def test_projection_reuses_the_same_blocks_across_turns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        try:
            from ultimate_agents._uc_core import PyTripleKvManager  # noqa: F401
        except (ImportError, AttributeError):
            pytest.skip("PyTripleKvManager is not exported by this build")

        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_KV_RESIDENCY", "1")
        monkeypatch.setenv("UC_KV_BLOCK_TOKENS", "1024")
        responses = iter(
            [
                _resp(
                    [("list_dir", {"path": "."})],
                    prompt_tokens=2048,
                    completion_tokens=5,
                    cached_tokens=0,
                ),
                _resp(
                    [("done", {"summary": "done"})],
                    prompt_tokens=2048,
                    completion_tokens=5,
                    cached_tokens=2048,
                ),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0

        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        residency = [event for event in lines if event.get("event") == "kv_residency"]
        assert len(residency) == 2
        assert residency[0]["hit_tiers"]["miss"] == 2
        assert residency[0]["recompute_tokens"] == 2048
        assert residency[1]["hit_tiers"]["gpu"] == 2
        assert residency[1]["reused_tokens"] == 2048
        assert residency[1]["recompute_tokens"] == 0
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert len(final["kv_residency"]) == 2

    def test_wiring_inventory_lists_the_kv_projection(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "kv-residency"
        )
        assert row.ledger == "#103"
        assert row.surface == "harness"
        assert row.env == "UC_KV_RESIDENCY"


class TestHiSentinelWiring:
    """Ledger #32: pre-execution triage blocks unsupported writes/commands."""

    def _run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        responses: list[Any],
        capsys: pytest.CaptureFixture,
    ) -> tuple[int, list[dict[str, Any]]]:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_HI_SENTINEL", "1")
        with patch.object(hll, "_completion", side_effect=lambda m: responses.pop(0)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        return code, lines

    def test_write_without_evidence_is_redirected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        code, lines = self._run(
            tmp_path,
            monkeypatch,
            [
                _resp([("write_file", {"path": "a.py", "content": "print(1)"})]),
                _resp([("done", {"summary": "done"})]),
            ],
            capsys,
        )
        assert code == 0
        assert not (tmp_path / "a.py").exists()
        blocks = [event for event in lines if event.get("event") == "sentinel_block"]
        assert len(blocks) == 1
        assert blocks[0]["decision"] == "redirect"
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["sentinel"]["blocks"] == 1

    def test_read_establishes_evidence_for_a_write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        (tmp_path / "a.py").write_text("print(0)\n", encoding="utf-8")
        code, lines = self._run(
            tmp_path,
            monkeypatch,
            [
                _resp([("read_file", {"path": "a.py"})]),
                _resp([("write_file", {"path": "a.py", "content": "print(1)\n"})]),
                _resp([("done", {"summary": "done"})]),
            ],
            capsys,
        )
        assert code == 0
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "print(1)\n"
        assert not [event for event in lines if event.get("event") == "sentinel_block"]

    def test_protected_path_is_redirected_even_with_evidence(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        (tmp_path / "a.py").write_text("print(0)\n", encoding="utf-8")
        (tmp_path / ".git").mkdir()
        code, lines = self._run(
            tmp_path,
            monkeypatch,
            [
                _resp([("read_file", {"path": "a.py"})]),
                _resp([("write_file", {"path": ".git/config", "content": "x"})]),
                _resp([("done", {"summary": "done"})]),
            ],
            capsys,
        )
        assert code == 0
        assert not (tmp_path / ".git" / "config").exists()
        blocks = [event for event in lines if event.get("event") == "sentinel_block"]
        assert len(blocks) == 1
        assert blocks[0]["tool"] == "write_file"

    def test_destructive_command_without_evidence_is_redirected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        code, lines = self._run(
            tmp_path,
            monkeypatch,
            [
                _resp([("run_command", {"command": "rm -rf build"})]),
                _resp([("done", {"summary": "done"})]),
            ],
            capsys,
        )
        assert code == 0
        blocks = [event for event in lines if event.get("event") == "sentinel_block"]
        assert len(blocks) == 1
        assert blocks[0]["tool"] == "run_command"
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["commands"] == []

    def test_benign_command_without_evidence_is_allowed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        code, lines = self._run(
            tmp_path,
            monkeypatch,
            [
                _resp([("run_command", {"command": "python -c \"print(1)\""})]),
                _resp([("done", {"summary": "done"})]),
            ],
            capsys,
        )
        assert code == 0
        assert not [event for event in lines if event.get("event") == "sentinel_block"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert len(final["commands"]) == 1

    def test_wiring_inventory_lists_the_sentinel(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "hi-sentinel"
        )
        assert row.ledger == "#32"
        assert row.surface == "harness"
        assert row.env == "UC_HI_SENTINEL"


class TestAutoCompactWiring:
    """Ledger #31: old turns fold into a deterministic working-state summary."""

    def test_budget_is_clamped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "1")
        assert hll._auto_compact_budget() == 256
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "999999")
        assert hll._auto_compact_budget() == 128_000
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "nope")
        assert hll._auto_compact_budget() == 8000

    def test_budget_pressure_compacts_old_turns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_AUTO_COMPACT", "1")
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "1000")
        responses = iter(
            [
                _resp(
                    [("read_file", {"path": "missing.py"})],
                    prompt_tokens=100,
                    cached_tokens=0,
                ),
                _resp(
                    [("write_file", {"path": "a.py", "content": "x"})],
                    prompt_tokens=900,
                    cached_tokens=0,
                ),
                _resp([("done", {"summary": "done"})], prompt_tokens=900, cached_tokens=0),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0

        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        compactions = [event for event in lines if event.get("event") == "auto_compact"]
        assert len(compactions) == 1
        assert compactions[0]["accepted"] is True
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["auto_compact"]["compactions"] == 1

        assert seen[2][1] == {"role": "user", "content": "task"}
        assert seen[2][2]["role"] == "system"
        assert "# Auto Context Summary" in seen[2][2]["content"]
        assert "a.py" in seen[2][2]["content"]

    def test_flag_off_keeps_the_legacy_history(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_AUTO_COMPACT", raising=False)
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "1000")
        responses = iter(
            [
                _resp(
                    [("read_file", {"path": "missing.py"})],
                    prompt_tokens=900,
                    cached_tokens=0,
                ),
                _resp([("done", {"summary": "done"})], prompt_tokens=900, cached_tokens=0),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert not [event for event in lines if event.get("event") == "auto_compact"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "auto_compact" not in final
        assert seen[1][2]["role"] == "assistant"

    def test_wiring_inventory_lists_the_compactor(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "auto-compact"
        )
        assert row.ledger == "#31"
        assert row.surface == "harness"
        assert row.env == "UC_AUTO_COMPACT"


class TestResponseStoreWiring:
    """Ledger #88: large tool outputs become compact retrievable handles."""

    def test_threshold_is_clamped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("UC_RESPONSE_STORE_THRESHOLD", "1")
        assert hll._response_store_threshold() == 256
        monkeypatch.setenv("UC_RESPONSE_STORE_THRESHOLD", "999999")
        assert hll._response_store_threshold() == 100_000
        monkeypatch.setenv("UC_RESPONSE_STORE_THRESHOLD", "nope")
        assert hll._response_store_threshold() == 2000

    def test_large_command_output_is_stored_and_retrievable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_RESPONSE_STORE", "1")
        monkeypatch.setenv("UC_RESPONSE_STORE_THRESHOLD", "300")

        async def fake_run(root: Path, args: dict[str, Any]) -> str:
            return json.dumps({"exit_code": 0, "output": "x" * 1000})

        responses = iter(
            [
                _resp([("run_command", {"command": "python -c \"print(1)\""})]),
                _resp([("read_artifact", {"artifact_id": "artifact-1"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with (
            patch.object(hll, "_tool_run_command", new=fake_run),
            patch.object(hll, "_completion", side_effect=completion),
        ):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0

        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        stored = [event for event in lines if event.get("event") == "artifact_stored"]
        assert len(stored) == 1
        assert stored[0]["artifact_id"] == "artifact-1"
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["response_store"]["artifacts"] == 1
        tool_contents = [
            message.get("content", "") for message in seen[2] if message["role"] == "tool"
        ]
        assert any("x" * 100 in content for content in tool_contents)

    def test_flag_off_keeps_the_full_output(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_RESPONSE_STORE", raising=False)
        monkeypatch.setenv("UC_RESPONSE_STORE_THRESHOLD", "300")

        async def fake_run(root: Path, args: dict[str, Any]) -> str:
            return json.dumps({"exit_code": 0, "output": "y" * 1000})

        responses = iter(
            [
                _resp([("run_command", {"command": "python -c \"print(1)\""})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with (
            patch.object(hll, "_tool_run_command", new=fake_run),
            patch.object(hll, "_completion", side_effect=completion),
        ):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert not [event for event in lines if event.get("event") == "artifact_stored"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "response_store" not in final
        tool_contents = [
            message.get("content", "") for message in seen[1] if message["role"] == "tool"
        ]
        assert any("y" * 100 in content for content in tool_contents)

    def test_unknown_artifact_returns_an_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_RESPONSE_STORE", "1")
        responses = iter(
            [
                _resp([("read_artifact", {"artifact_id": "missing"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["response_store"]["artifacts"] == 0

    def test_wiring_inventory_lists_the_store(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "response-store"
        )
        assert row.ledger == "#88"
        assert row.surface == "harness"
        assert row.env == "UC_RESPONSE_STORE"


class TestCompactionMandateWiring:
    """Ledger #122: hard mandates survive compaction and gate tools."""

    def _set_rules(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rules: list[dict[str, Any]],
    ) -> None:
        monkeypatch.setenv("UC_COMPACTION_RULE_GUARD", "1")
        monkeypatch.setenv("UC_COMPACTION_RULES_JSON", json.dumps(rules))

    def test_protected_write_is_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        self._set_rules(
            monkeypatch,
            [
                {
                    "id": "no-ci",
                    "statement": "Never modify CI workflows",
                    "protected_paths": [".github/workflows"],
                }
            ],
        )
        responses = iter(
            [
                _resp(
                    [
                        (
                            "write_file",
                            {"path": ".github/workflows/ci.yml", "content": "x"},
                        )
                    ]
                ),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        assert not (tmp_path / ".github" / "workflows" / "ci.yml").exists()
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        blocks = [event for event in lines if event.get("event") == "mandate_block"]
        assert len(blocks) == 1
        assert blocks[0]["violations"][0]["rule_id"] == "no-ci"
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["compaction_rules"] == {"rules": 1, "blocks": 1}

    def test_forbidden_command_is_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        self._set_rules(
            monkeypatch,
            [
                {
                    "id": "no-command",
                    "statement": "Do not run shell commands",
                    "forbidden_actions": ["run_command"],
                }
            ],
        )
        responses = iter(
            [
                _resp([("run_command", {"command": "python -c \"print(1)\""})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert [event for event in lines if event.get("event") == "mandate_block"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["commands"] == []

    def test_autocompact_reanchors_the_mandates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_AUTO_COMPACT", "1")
        monkeypatch.setenv("UC_AUTO_COMPACT_BUDGET_TOKENS", "1000")
        self._set_rules(
            monkeypatch,
            [
                {
                    "id": "no-ci",
                    "statement": "Never modify CI workflows",
                    "protected_paths": [".github/workflows"],
                }
            ],
        )
        responses = iter(
            [
                _resp(
                    [("read_file", {"path": "missing.py"})],
                    prompt_tokens=100,
                    cached_tokens=0,
                ),
                _resp(
                    [("write_file", {"path": "a.py", "content": "x"})],
                    prompt_tokens=900,
                    cached_tokens=0,
                ),
                _resp([("done", {"summary": "done"})], prompt_tokens=900, cached_tokens=0),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        compactions = [event for event in lines if event.get("event") == "auto_compact"]
        assert len(compactions) == 1
        assert compactions[0]["mandate_rules"] == 1
        assert compactions[0]["mandates_missing"] == ["no-ci"]
        assert "## Compaction-immune mandates" in seen[2][2]["content"]
        assert "- [no-ci] Never modify CI workflows" in seen[2][2]["content"]

    def test_invalid_rules_json_disables_the_guard(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_COMPACTION_RULE_GUARD", "1")
        monkeypatch.setenv("UC_COMPACTION_RULES_JSON", "{not json")
        responses = iter(
            [
                _resp([("write_file", {"path": "a.py", "content": "x"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        assert (tmp_path / "a.py").exists()
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "compaction_rules" not in final

    def test_wiring_inventory_lists_the_guard(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring
            for wiring in wiring_status.WIRINGS
            if wiring.wiring_id == "compaction-mandates"
        )
        assert row.ledger == "#122"
        assert row.surface == "harness"
        assert row.env == "UC_COMPACTION_RULE_GUARD"


class TestCerPrefixPruning:
    """Ledger #34: CER prunes a low-reward prefix with no passing test."""

    def test_unproductive_prefix_is_pruned(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CER_PREDICTOR", "1")
        monkeypatch.setenv("UC_CER_MILESTONE", "3")
        responses = iter(
            [
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("read_file", {"path": "missing.py"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 1
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        prunes = [event for event in lines if event.get("event") == "cer_prune"]
        assert len(prunes) == 1
        assert prunes[0]["turn"] == 3
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["success"] is False
        assert final["cer"]["prune"] is True

    def test_passing_test_prevents_pruning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CER_PREDICTOR", "1")
        monkeypatch.setenv("UC_CER_MILESTONE", "3")

        async def fake_run(root: Path, args: dict[str, Any]) -> str:
            return json.dumps({"exit_code": 0, "output": "1 passed"})

        responses = iter(
            [
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("run_command", {"command": "pytest -q"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with (
            patch.object(hll, "_tool_run_command", new=fake_run),
            patch.object(hll, "_completion", side_effect=lambda m: next(responses)),
        ):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert not [event for event in lines if event.get("event") == "cer_prune"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["success"] is True

    def test_flag_off_never_prunes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_CER_PREDICTOR", raising=False)
        responses = iter(
            [
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("read_file", {"path": "missing.py"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 5))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert not [event for event in lines if event.get("event") == "cer_prune"]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "cer" not in final

    def test_wiring_inventory_lists_the_predictor(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "cer-prune"
        )
        assert row.ledger == "#34"
        assert row.surface == "harness"
        assert row.env == "UC_CER_PREDICTOR"


class TestCamp2FileMemoryWiring:
    """Ledger #44: native .uc_memory files are refreshed into the prompt."""

    def test_bootstrap_and_native_instruction(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CAMP2_FILE_MEMORY_OPD", "1")
        responses = iter([_resp([("done", {"summary": "done"})])])
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert (tmp_path / ".uc_memory" / "notes.md").exists()
        assert (tmp_path / ".uc_memory" / "continuation.md").exists()
        assert "Native file memory" in seen[0][0]["content"]
        assert ".uc_memory/notes.md" in seen[0][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["file_memory"]["chars"] == 0

    def test_written_notes_are_refreshed_into_the_next_prompt(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CAMP2_FILE_MEMORY_OPD", "1")
        responses = iter(
            [
                _resp(
                    [
                        (
                            "write_file",
                            {
                                "path": ".uc_memory/notes.md",
                                "content": "# Decision\nuse the parser guard\n",
                            },
                        )
                    ]
                ),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert "## Task memory" in seen[1][0]["content"]
        assert "use the parser guard" in seen[1][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["file_memory"]["chars"] > 0

    def test_flag_off_creates_no_memory_directory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_CAMP2_FILE_MEMORY_OPD", raising=False)
        responses = iter([_resp([("done", {"summary": "done"})])])
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert not (tmp_path / ".uc_memory").exists()
        assert "Native file memory" not in seen[0][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "file_memory" not in final

    def test_wiring_inventory_lists_the_memory(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "file-memory"
        )
        assert row.ledger == "#44"
        assert row.surface == "harness"
        assert row.env == "UC_CAMP2_FILE_MEMORY_OPD"


class TestCodeGrepToolWiring:
    """Ledger #75: the harness exposes a bounded CodeGrep search tool."""

    def test_search_code_returns_workspace_hits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CODEGREP_RETRIEVER", "1")
        (tmp_path / "a.py").write_text(
            "def parse_config(path):\n    return path\n", encoding="utf-8"
        )
        responses = iter(
            [
                _resp([("search_code", {"query": "parse_config"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        tool_contents = [
            message.get("content", "") for message in seen[1] if message["role"] == "tool"
        ]
        assert any("a.py" in content and "parse_config" in content for content in tool_contents)
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        events = [event for event in lines if event.get("event") == "codegrep_search"]
        assert len(events) == 1
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["codegrep"]["searches"] == 1

    def test_empty_query_is_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_CODEGREP_RETRIEVER", "1")
        responses = iter(
            [
                _resp([("search_code", {"query": "  "})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        tool_contents = [
            message.get("content", "") for message in seen[1] if message["role"] == "tool"
        ]
        assert any("query must not be empty" in content for content in tool_contents)
        final = [
            json.loads(line)
            for line in capsys.readouterr().out.strip().splitlines()
            if line
        ][-1]
        assert "codegrep" not in final

    def test_wiring_inventory_lists_the_search(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "codegrep-search"
        )
        assert row.ledger == "#75"
        assert row.surface == "harness"
        assert row.env == "UC_CODEGREP_RETRIEVER"


class TestAppendOnlyMemoryWiring:
    """Ledger #93: append-only preferences are remembered and injected."""

    def test_remembered_preference_reaches_the_next_prompt(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_REGLOS_MEMORY", "1")
        responses = iter(
            [
                _resp(
                    [
                        (
                            "remember",
                            {"key": "indent", "value": "use tabs", "kind": "preference"},
                        )
                    ]
                ),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert "Remembered preferences" in seen[1][0]["content"]
        assert "indent: use tabs" in seen[1][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["memory_ledger"] == {"records": 1, "active": 1}

    def test_forget_removes_the_active_preference(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_REGLOS_MEMORY", "1")
        responses = iter(
            [
                _resp([("remember", {"key": "indent", "value": "use tabs"})]),
                _resp([("remember", {"key": "indent", "forget": True})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 4))
        assert code == 0
        assert "indent: use tabs" not in seen[2][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["memory_ledger"] == {"records": 2, "active": 0}

    def test_flag_off_has_no_memory_prompt(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_REGLOS_MEMORY", raising=False)
        responses = iter([_resp([("done", {"summary": "done"})])])
        seen: list[list[dict[str, Any]]] = []

        def completion(messages: list[dict[str, Any]]) -> Any:
            seen.append([dict(message) for message in messages])
            return next(responses)

        with patch.object(hll, "_completion", side_effect=completion):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        assert "Remembered preferences" not in seen[0][0]["content"]
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "memory_ledger" not in final

    def test_wiring_inventory_lists_the_memory(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "append-memory"
        )
        assert row.ledger == "#93"
        assert row.surface == "harness"
        assert row.env == "UC_REGLOS_MEMORY"


class TestAnteWorldModelWiring:
    """Ledger #28: command predictions are scored after execution."""

    def test_command_prediction_is_scored(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_ANTE_WORLD_MODEL", "1")
        responses = iter(
            [
                _resp([("run_command", {"command": "python -c \"print(1)\""})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )

        async def fake_run(root: Path, args: dict[str, Any]) -> str:
            return json.dumps({"exit_code": 0, "output": "ok"})

        with (
            patch.object(hll, "_tool_run_command", new=fake_run),
            patch.object(hll, "_completion", side_effect=lambda m: next(responses)),
        ):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["ante"]["predictions"] == 1
        assert final["ante"]["exit_matches"] == 1
        assert final["ante"]["digest_matches"] == 0

    def test_flag_off_emits_no_ante(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_ANTE_WORLD_MODEL", raising=False)
        responses = iter([_resp([("done", {"summary": "done"})])])
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "ante" not in final

    def test_wiring_inventory_lists_the_model(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "ante-world-model"
        )
        assert row.ledger == "#28"
        assert row.surface == "harness"
        assert row.env == "UC_ANTE_WORLD_MODEL"


class TestAgentProCompilerWiring:
    """Ledger #109: the executed tool trace is compiled for redundant reads."""

    def test_repeated_read_is_eliminated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("UC_AGENTPRO_COMPILER", "1")
        (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
        responses = iter(
            [
                _resp([("write_file", {"path": "a.txt", "content": "hello\n"})]),
                _resp([("read_file", {"path": "a.txt"})]),
                _resp([("done", {"summary": "done"})]),
            ]
        )
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 4))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert final["agentpro"]["removed_reads"] == ["a.txt"]
        assert final["agentpro"]["original_tokens"] > final["agentpro"]["compiled_tokens"]

    def test_flag_off_emits_no_agentpro(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.delenv("UC_AGENTPRO_COMPILER", raising=False)
        responses = iter([_resp([("done", {"summary": "done"})])])
        with patch.object(hll, "_completion", side_effect=lambda m: next(responses)):
            code = asyncio.run(hll.run_loop("task", str(tmp_path), 3))
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        final = [event for event in lines if event.get("event") == "final"][-1]
        assert "agentpro" not in final

    def test_wiring_inventory_lists_the_compiler(self) -> None:
        from ultimate_agents.agent import wiring_status

        row = next(
            wiring for wiring in wiring_status.WIRINGS if wiring.wiring_id == "agentpro-compile"
        )
        assert row.ledger == "#109"
        assert row.surface == "harness"
        assert row.env == "UC_AGENTPRO_COMPILER"
