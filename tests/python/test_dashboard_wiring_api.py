"""Dashboard API for the opt-in execution-wiring registry.

The registry is source of truth for which ledger upgrades have live callers and
whether each flag is armed.  The dashboard exposes the same evaluated rows as
the CLI so operators do not have to shell into a worker to see why a wiring is
not running.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from ultimate_agents.dashboard.app import DashboardApp


def _client() -> TestClient:
    return TestClient(DashboardApp(None)._app)


def test_wiring_api_lists_evaluated_rows() -> None:
    response = _client().get("/dashboard/api/wiring")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == len(payload["wirings"])
    assert payload["count"] >= 20
    assert payload["on"] + payload["blocked"] + payload["off"] == payload["count"]
    row = next(item for item in payload["wirings"] if item["id"] == "shift-guard")
    assert row["ledger"] == "#26"
    assert row["state"] in {"on", "blocked", "off"}
    assert row["flags"] == ["UC_SHIFT_GUARD"]
    assert row["surface_path"].endswith("harness_local_loop.py")


def test_wiring_api_exposes_the_partial_rows() -> None:
    payload = _client().get("/dashboard/api/wiring").json()
    assert payload["partial_count"] == len(payload["partials"])
    if payload["partials"]:
        row = payload["partials"][0]
        assert row["state"] == "wired (partial)"
        assert row["area"]
        assert row["wired_at"]


def test_wiring_api_reflects_an_armed_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UC_SHIFT_GUARD", "1")
    payload = _client().get("/dashboard/api/wiring").json()
    row = next(item for item in payload["wirings"] if item["id"] == "shift-guard")
    assert row["state"] == "on"
    assert payload["on"] >= 1


def test_wiring_api_requires_authentication_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UC_DASHBOARD_TOKEN", "secret-token")
    response = _client().get("/dashboard/api/wiring")
    assert response.status_code == 401
    authorized = _client().get(
        "/dashboard/api/wiring",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert authorized.status_code == 200
