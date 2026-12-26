"""Invalid HTTP task input must be rejected before any task is published."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from ultimate_coders.dashboard.app import DashboardApp


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        1,
        True,
        {"description": 12},
        {"description": []},
        {"description": "work", "project_id": []},
    ],
)
def test_invalid_submit_fields_return_bad_request_without_publishing(body, monkeypatch):
    # This test exercises body validation, not auth. The default is fail-closed
    # for mutations, so opt into the explicit development hatch here.
    monkeypatch.setenv("UC_DASHBOARD_ALLOW_OPEN_MUTATIONS", "1")
    with patch("ultimate_coders.dashboard.app.MetricsAggregator"):
        dashboard = DashboardApp(None)
    publisher = AsyncMock()
    dashboard._nats_publisher = publisher
    with TestClient(dashboard._app, raise_server_exceptions=False) as client:
        response = client.post(
            "/dashboard/api/tasks/submit",
            content=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 400
    assert response.json()["success"] is False
    publisher.publish_submit.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"description": "work", "agent_kind": "kernel-hacker"},
        {"description": "work", "agent_kind": 42},
        {"description": "work", "agent_config": {"agent_kind": "unknown"}},
    ],
)
def test_invalid_agent_kind_returns_bad_request_without_publishing(body, monkeypatch):
    monkeypatch.setenv("UC_DASHBOARD_ALLOW_OPEN_MUTATIONS", "1")
    with patch("ultimate_coders.dashboard.app.MetricsAggregator"):
        dashboard = DashboardApp(None)
    publisher = AsyncMock()
    dashboard._nats_publisher = publisher
    with TestClient(dashboard._app, raise_server_exceptions=False) as client:
        response = client.post("/dashboard/api/tasks/submit", json=body)
    assert response.status_code == 400
    assert "agent_kind" in response.json()["error"]
    publisher.publish_submit.assert_not_called()


def test_personal_submit_goes_through_nats_without_repository(monkeypatch):
    monkeypatch.setenv("UC_DASHBOARD_ALLOW_OPEN_MUTATIONS", "1")
    with patch("ultimate_coders.dashboard.app.MetricsAggregator"):
        dashboard = DashboardApp(None)
    publisher = AsyncMock()
    dashboard._nats_publisher = publisher
    with TestClient(dashboard._app, raise_server_exceptions=False) as client:
        response = client.post(
            "/dashboard/api/tasks/submit",
            json={
                "description": "Plan my week",
                "agent_kind": "personal",
                "project_id": "",
            },
        )
    assert response.status_code == 200
    assert response.json()["success"] is True
    await_args = publisher.publish_submit.await_args
    assert await_args.kwargs["project_id"] == ""
    config = await_args.kwargs["agent_config"]
    assert config["agent_kind"] == "personal"
    assert "You are a personal assistant." in config["append_system_prompt"]


def test_agent_kinds_catalogue_endpoint(monkeypatch):
    with patch("ultimate_coders.dashboard.app.MetricsAggregator"):
        dashboard = DashboardApp(None)
    with TestClient(dashboard._app, raise_server_exceptions=False) as client:
        response = client.get("/dashboard/api/agent-kinds")
    assert response.status_code == 200
    kinds = {profile["kind"] for profile in response.json()["profiles"]}
    assert {"coding", "personal", "research", "automation"}.issubset(kinds)


def test_dashboard_control_events_use_worker_canonical_names(monkeypatch):
    monkeypatch.setenv("UC_DASHBOARD_ALLOW_OPEN_MUTATIONS", "1")
    with patch("ultimate_coders.dashboard.app.MetricsAggregator"):
        dashboard = DashboardApp(None)
    publisher = AsyncMock()
    dashboard._nats_publisher = publisher
    with TestClient(dashboard._app, raise_server_exceptions=False) as client:
        assert client.post("/dashboard/api/tasks/t1/pause").status_code == 200
        assert client.post("/dashboard/api/tasks/t1/resume").status_code == 200
    event_types = [call.kwargs["event_type"] for call in publisher.publish_event.await_args_list]
    assert event_types == ["task_paused", "task_resumed"]
