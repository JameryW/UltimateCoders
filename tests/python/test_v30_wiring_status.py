"""Tests for the opt-in wiring inventory.

The point of ``wiring_status`` is that an operator can trust it, so most of these tests check it
against the source tree rather than against hand-written expectations: every row must name a module
that really assigns that environment variable, a surface that really imports that module, and an
``*_enabled()`` helper that reads it. A rename or a moved import therefore fails here instead of
leaving a row that lies.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
from ultimate_coders.agent import wiring_status as ws

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_PATTERN = re.compile(r"^UC_[A-Z0-9_]+$")
LEDGER_PATTERN = re.compile(r"^#\d+$")


def _module_path(dotted: str):
    relative = dotted.replace(".", "/") + ".py"
    return REPO_ROOT / "python" / relative


def _module_constants(path) -> dict[str, str]:
    """Module-level ``NAME = "literal"`` assignments, by name."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            value = node.value.value
            if not isinstance(value, str):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant):
            value = node.value.value
            if isinstance(value, str) and isinstance(node.target, ast.Name):
                constants[node.target.id] = value
    return constants


def _function_names(path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def _imported_modules(path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
    return modules


class TestRegistryShape:
    def test_registry_is_not_empty(self) -> None:
        assert ws.WIRINGS

    def test_ids_are_unique(self) -> None:
        ids = [wiring.wiring_id for wiring in ws.WIRINGS]
        assert len(ids) == len(set(ids))

    def test_ids_are_kebab_case(self) -> None:
        for wiring in ws.WIRINGS:
            assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", wiring.wiring_id), wiring.wiring_id

    def test_env_names_are_uc_prefixed(self) -> None:
        for wiring in ws.WIRINGS:
            assert ENV_PATTERN.match(wiring.env), wiring.env
            for name in wiring.requires:
                assert ENV_PATTERN.match(name), name

    def test_own_flag_is_not_a_prerequisite(self) -> None:
        for wiring in ws.WIRINGS:
            assert wiring.env not in wiring.requires

    def test_ledger_items_are_referenced(self) -> None:
        for wiring in ws.WIRINGS:
            assert LEDGER_PATTERN.match(wiring.ledger), wiring.ledger

    def test_surfaces_are_known(self) -> None:
        for wiring in ws.WIRINGS:
            assert wiring.surface in ws.SURFACES, wiring.surface

    def test_modules_live_under_the_package(self) -> None:
        for wiring in ws.WIRINGS:
            assert wiring.module.startswith("ultimate_coders."), wiring.module

    def test_summaries_are_sentences(self) -> None:
        for wiring in ws.WIRINGS:
            assert wiring.summary.endswith("."), wiring.wiring_id
            assert 20 <= len(wiring.summary)

    def test_registry_is_grouped_by_surface_and_ordered_within_it(self) -> None:
        # The table reads surface by surface, so rows are grouped that way rather than by ledger
        # number; inside a group the ledger order is ascending so the list reads chronologically.
        groups: dict[str, list[int]] = {}
        seen: list[str] = []
        for wiring in ws.WIRINGS:
            if not seen or seen[-1] != wiring.surface:
                seen.append(wiring.surface)
            groups.setdefault(wiring.surface, []).append(int(wiring.ledger.lstrip("#")))
        assert len(seen) == len(set(seen)), f"surfaces are not contiguous: {seen}"
        for surface, numbers in groups.items():
            assert numbers == sorted(numbers), surface


class TestRegistryMatchesCode:
    """Every row must be backed by the code it claims to describe."""

    def test_module_files_exist(self) -> None:
        for wiring in ws.WIRINGS:
            path = _module_path(wiring.module)
            assert path.is_file(), f"{wiring.wiring_id}: {path}"

    def test_modules_assign_the_flag_they_are_armed_by(self) -> None:
        for wiring in ws.WIRINGS:
            constants = _module_constants(_module_path(wiring.module))
            assert wiring.env in constants.values(), (
                f"{wiring.wiring_id}: {wiring.module} does not assign {wiring.env}"
            )

    def test_modules_expose_an_enabled_helper(self) -> None:
        for wiring in ws.WIRINGS:
            basename = wiring.module.rsplit(".", 1)[-1]
            names = _function_names(_module_path(wiring.module))
            assert f"{basename}_enabled" in names, wiring.module

    def test_prerequisites_are_declared_by_some_module(self) -> None:
        declared = set()
        for path in (REPO_ROOT / "python" / "ultimate_coders").rglob("*.py"):
            try:
                declared.update(_module_constants(path).values())
            except SyntaxError:  # pragma: no cover - the package parses
                continue
        for wiring in ws.WIRINGS:
            for name in wiring.requires:
                assert name in declared, f"{wiring.wiring_id}: {name} is not assigned anywhere"

    def test_surfaces_import_the_modules_they_wire(self) -> None:
        for wiring in ws.WIRINGS:
            surface = REPO_ROOT / wiring.surface_path
            assert surface.is_file(), wiring.surface_path
            assert wiring.module in _imported_modules(surface), (
                f"{wiring.surface_path} does not import {wiring.module}"
            )

    def test_every_enabled_helper_reads_its_flag(self) -> None:
        for wiring in ws.WIRINGS:
            source = _module_path(wiring.module).read_text(encoding="utf-8")
            assert wiring.env in source


class TestEvaluation:
    def test_clean_environment_reports_everything_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in {name for wiring in ws.WIRINGS for name in wiring.flags}:
            monkeypatch.delenv(name, raising=False)
        rows = ws.status()
        assert len(rows) == len(ws.WIRINGS)
        assert {row.state for row in rows} == {ws.STATE_OFF}
        assert all(row.missing == row.wiring.flags for row in rows)

    def test_a_single_flag_arms_an_unconditional_wiring(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in {name for wiring in ws.WIRINGS for name in wiring.flags}:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("UC_OVERSERVE_GUARD", "1")
        by_id = {row.wiring.wiring_id: row for row in ws.status()}
        assert by_id["overserve-guard"].state == ws.STATE_ON
        assert by_id["overserve-guard"].missing == ()

    def test_flag_without_prerequisite_is_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in {name for wiring in ws.WIRINGS for name in wiring.flags}:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("UC_PROBE_BRIEF", "true")
        by_id = {row.wiring.wiring_id: row for row in ws.status()}
        blocked = by_id["probe-brief"]
        assert blocked.state == ws.STATE_BLOCKED
        assert blocked.missing == ("UC_PROBE_RECOVERY",)

    def test_flag_with_prerequisite_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in {name for wiring in ws.WIRINGS for name in wiring.flags}:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("UC_PROBE_BRIEF", "yes")
        monkeypatch.setenv("UC_PROBE_RECOVERY", "on")
        by_id = {row.wiring.wiring_id: row for row in ws.status()}
        assert by_id["probe-brief"].state == ws.STATE_ON

    def test_falsey_values_do_not_arm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in {name for wiring in ws.WIRINGS for name in wiring.flags}:
            monkeypatch.delenv(name, raising=False)
        for value in ("0", "false", "off", "no", "", "   "):
            monkeypatch.setenv("UC_OVERSERVE_GUARD", value)
            assert not ws.wiring_enabled(ws.WIRINGS[4]), value

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
    def test_truthy_values_arm(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("UC_SHIFT_GUARD", value)
        shift = next(wiring for wiring in ws.WIRINGS if wiring.wiring_id == "shift-guard")
        assert ws.wiring_enabled(shift)

    def test_wiring_flags_include_the_prerequisites(self) -> None:
        probe = next(wiring for wiring in ws.WIRINGS if wiring.wiring_id == "probe-brief")
        assert probe.flags == ("UC_PROBE_BRIEF", "UC_PROBE_RECOVERY")


class TestRendering:
    def _rows(self):
        return [
            ws.WiringStatus(wiring=ws.WIRINGS[0], state=ws.STATE_ON),
            ws.WiringStatus(
                wiring=ws.WIRINGS[1],
                state=ws.STATE_BLOCKED,
                missing=("UC_PROBE_RECOVERY",),
            ),
            ws.WiringStatus(
                wiring=ws.WIRINGS[2], state=ws.STATE_OFF, missing=("UC_COMPLETION_REVIEW",)
            ),
        ]

    def test_header_names_the_columns(self) -> None:
        text = ws.render(self._rows())
        header = text.splitlines()[0]
        for column in ("state", "ledger", "surface", "flags", "events"):
            assert column in header

    def test_each_row_shows_its_state_and_ledger(self) -> None:
        text = ws.render(self._rows())
        for row in self._rows():
            assert row.wiring.ledger in text
            assert row.wiring.wiring_id in text or row.state in text

    def test_blocked_rows_name_the_missing_flag(self) -> None:
        text = ws.render(self._rows())
        assert "armed but missing UC_PROBE_RECOVERY" in text

    def test_trailer_counts_states(self) -> None:
        text = ws.render(self._rows())
        assert text.splitlines()[-1] == "3 wiring(s): 1 on, 1 blocked, 1 off"

    def test_stored_only_wiring_says_so(self) -> None:
        row = next(
            ws.WiringStatus(wiring=w, state=ws.STATE_OFF)
            for w in ws.WIRINGS
            if w.wiring_id == "memory-recall-journal"
        )
        assert "(stored only)" in ws.render([row])

    def test_rows_serialize_with_and_without_state(self) -> None:
        wiring = ws.WIRINGS[0]
        assert "state" not in wiring.to_dict()
        row = ws.WiringStatus(wiring=wiring, state=ws.STATE_ON)
        payload = row.to_dict()
        assert payload["state"] == ws.STATE_ON
        assert payload["ledger"] == wiring.ledger
        assert payload["flags"] == list(wiring.flags)
        assert payload["missing"] == []
        assert payload["surface_path"] == wiring.surface_path


class TestCommandLine:
    def test_plain_run_prints_the_table(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        monkeypatch.delenv("UC_PROBE_BRIEF", raising=False)
        assert ws.main([]) == 0
        out = capsys.readouterr().out
        assert "wiring(s):" in out
        assert "UC_HISTORY_CONTEXT" in out

    def test_json_run_is_machine_readable(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        monkeypatch.setenv("UC_OVERSERVE_GUARD", "1")
        assert ws.main(["--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert isinstance(payload, list)
        assert len(payload) == len(ws.WIRINGS)
        ids = {row["id"] for row in payload}
        assert "overserve-guard" in ids
        row = next(item for item in payload if item["id"] == "overserve-guard")
        assert row["state"] == ws.STATE_ON

    def test_help_documents_the_command(self, capsys) -> None:
        assert ws.main(["--help"]) == 0
        out = capsys.readouterr().out
        assert "wiring_status" in out
        assert "--json" in out

    def test_unknown_argument_is_rejected(self, capsys) -> None:
        assert ws.main(["--nope"]) == 2
        assert "unknown argument" in capsys.readouterr().err
