"""Tests for the dashboard's realtime decision bridge."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from ultimate_agents.dashboard import realtime_api
from ultimate_agents.dashboard.realtime_api import (
    build_overview,
    decision_base_url,
    fetch_sessions,
    gateway_base_url,
    mount_realtime_router,
    proxy_decision,
    router,
    validate_decide_payload,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"payload"
PNG_B64 = base64.b64encode(PNG).decode("ascii")
DECISION = {
    "decision_id": "dec-1",
    "model": "valen-cua-preview-v2",
    "action": "click",
    "intent": "new_instruction",
    "confidence": 0.98,
    "pixel": {"x": 111, "y": 223},
    "target": {"bbox": [0.03, 0.27, 0.14, 0.34], "point": [0.08, 0.3], "confidence": 0.59},
    "fallback_reason": None,
    "latency_ms": 712.5,
    "commands": [
        {"type": "computer.move", "x": {"absolute": 111}, "y": {"absolute": 223}},
        {"type": "computer.click", "button": "left"},
    ],
}


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={})


def test_service_base_urls_use_environment_and_trim_endpoint() -> None:
    assert gateway_base_url({}) == "http://127.0.0.1:50052"
    assert gateway_base_url({"UC_MEDIA_GATEWAY_URL": "http://gw:50052/"}) == "http://gw:50052"
    assert decision_base_url({}) == "http://127.0.0.1:8088"
    assert (
        decision_base_url({"UC_MEDIA_DECISION_URL": "http://model:9000/v1/decide"})
        == "http://model:9000"
    )
    assert (
        decision_base_url(
            {
                "UC_MEDIA_DECISION_SERVICE_URL": "http://direct:8088/",
                "UC_MEDIA_DECISION_URL": "http://ignored:8088/v1/decide",
            }
        )
        == "http://direct:8088"
    )


def test_validate_decide_payload_accepts_png_raw_and_data_url() -> None:
    payload, error = validate_decide_payload(
        {"instruction": "  Click Appearance  ", "image_base64": PNG_B64}
    )
    assert error is None
    assert payload == {
        "instruction": "Click Appearance",
        "image_base64": PNG_B64,
        "mime_type": "image/png",
    }
    data_url = f"data:image/png;base64,{PNG_B64}"
    payload, error = validate_decide_payload({"instruction": "click", "image_base64": data_url})
    assert error is None and payload is not None
    assert payload["image_base64"] == PNG_B64

    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0test").decode("ascii")
    payload, error = validate_decide_payload({"instruction": "click", "image_base64": jpeg})
    assert error is None and payload is not None and payload["mime_type"] == "image/jpeg"

    webp = base64.b64encode(b"RIFF\x10\x00\x00\x00WEBPVP8 ").decode("ascii")
    payload, error = validate_decide_payload({"instruction": "click", "image_base64": webp})
    assert error is None and payload is not None and payload["mime_type"] == "image/webp"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("not-an-object", "invalid_request"),
        ({"instruction": " ", "image_base64": PNG_B64}, "invalid_instruction"),
        ({"instruction": "x" * 2049, "image_base64": PNG_B64}, "instruction_too_long"),
        ({"instruction": "click", "image_base64": ""}, "missing_image"),
        ({"instruction": "click", "image_base64": "!!!"}, "invalid_image"),
        ({"instruction": "click", "image_base64": "data:image/png;base64"}, "invalid_image"),
        (
            {"instruction": "click", "image_base64": base64.b64encode(b"GIF89a").decode("ascii")},
            "unsupported_image",
        ),
    ],
)
def test_validate_decide_payload_rejects_invalid_requests(body: Any, code: str) -> None:
    payload, error = validate_decide_payload(body)
    assert payload is None
    assert error is not None
    status, actual_code, _message = error
    assert status in (400, 413)
    assert actual_code == code


def test_validate_decide_payload_enforces_image_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(realtime_api, "MAX_IMAGE_BYTES", 4)
    payload, error = validate_decide_payload({"instruction": "click", "image_base64": PNG_B64})
    assert payload is None
    assert error is not None
    assert error[0] == 413
    assert error[1] == "image_too_large"


@pytest.mark.asyncio
async def test_build_overview_reports_live_services_and_degrades_honestly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/realtime/health":
            return httpx.Response(
                200,
                json={"status": "ok", "transport": "webrtc", "sessions": 2, "max_sessions": 64},
            )
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "loaded": True,
                    "model": "valen-cua-preview-v2",
                    "device": "cuda:0",
                    "gpu": "RTX 4060",
                    "quantization": "4bit",
                    "vram_allocated_gib": 3.096,
                    "max_image_edge": 1024,
                    "load_seconds": 33.6,
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        overview = await build_overview(client, "http://gw:50052", "http://model:8088")
    assert overview["gateway"]["reachable"] is True
    assert overview["gateway"]["sessions"] == 2
    assert overview["decision"]["reachable"] is True
    assert overview["decision"]["model"] == "valen-cua-preview-v2"
    assert overview["decision"]["vram_allocated_gib"] == 3.096
    assert overview["decision"]["max_image_edge"] == 1024
    assert "checked_at" in overview


@pytest.mark.asyncio
async def test_build_overview_marks_unreachable_services_without_raising() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/realtime/health":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(503, json={"error": "loading"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        overview = await build_overview(client, "http://127.0.0.1:50052", "http://127.0.0.1:8088")
    assert overview["gateway"]["reachable"] is False
    assert overview["gateway"]["error"] == "connection refused"
    assert overview["decision"]["reachable"] is False
    assert overview["decision"]["error"] == "HTTP 503"


@pytest.mark.asyncio
async def test_fetch_sessions_normalizes_rows_and_reports_auth_error() -> None:
    gateway_payload = {
        "sessions": [
            {
                "id": "sess-1",
                "state": "active",
                "connection_state": "connected",
                "instruction_version": 2,
                "pending_results": 1,
                "safety_active": False,
                "age_ms": 4200,
                "stats": {"commands_issued": 3, "frames_received": 12},
                "media": {"audio_packets_in": 50, "video_packets_in": 9, "data_messages_in": 4},
                "unexpected": "ignored",
            },
            {"id": 5},
        ]
    }

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer token"
        return httpx.Response(200, json=gateway_payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        sessions, error = await fetch_sessions(client, "http://gw:50052", "Bearer token")
    assert error is None and sessions is not None
    assert len(sessions) == 1
    assert sessions[0]["id"] == "sess-1"
    assert sessions[0]["stats"]["commands_issued"] == 3
    assert sessions[0]["media"]["video_packets_in"] == 9
    assert "unexpected" not in sessions[0]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, json={"error": "Unauthorized"})
        )
    ) as client:
        sessions, error = await fetch_sessions(client, "http://gw:50052", None)
    assert sessions is None and error == "gateway_unauthorized"


@pytest.mark.asyncio
async def test_proxy_decision_forwards_only_instruction_and_frame() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/decide"
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=DECISION)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status, result = await proxy_decision(
            client,
            "http://model:8088",
            {"instruction": "Click Appearance", "image_base64": PNG_B64, "mime_type": "image/png"},
            30.0,
        )
    assert status == 200
    assert result["action"] == "click"
    assert seen == [
        {
            "session_id": "dashboard-studio",
            "instruction": "Click Appearance",
            "frame": {"image_base64": PNG_B64},
        }
    ]


@pytest.mark.asyncio
async def test_proxy_decision_maps_timeouts_and_upstream_errors() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        status, result = await proxy_decision(
            client,
            "http://model:8088",
            {"instruction": "click", "image_base64": PNG_B64, "mime_type": "image/png"},
            0.01,
        )
    assert status == 504 and result["error"]["code"] == "decision_timeout"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                500, json={"error": {"code": "inference_failed", "message": "CUDA out of memory"}}
            )
        )
    ) as client:
        status, result = await proxy_decision(
            client,
            "http://model:8088",
            {"instruction": "click", "image_base64": PNG_B64, "mime_type": "image/png"},
            2.0,
        )
    assert status == 502
    assert result["error"]["code"] == "decision_failed"
    assert "CUDA out of memory" in result["error"]["message"]


def _studio_app(auth_check: Any = None) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.dashboard_auth_check = auth_check
    app.state.realtime_gateway_url = "http://gw:50052"
    app.state.realtime_decision_url = "http://model:8088"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/realtime/health":
            return httpx.Response(
                200,
                json={"status": "ok", "transport": "webrtc", "sessions": 0, "max_sessions": 64},
            )
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "loaded": True,
                    "model": "valen-cua-preview-v2",
                    "quantization": "4bit",
                },
            )
        if request.url.path == "/realtime/sessions":
            return httpx.Response(200, json={"sessions": []})
        if request.url.path == "/v1/decide":
            return httpx.Response(200, json=DECISION)
        raise AssertionError(request.url.path)

    app.state.realtime_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return app


def test_studio_routes_return_projections_and_validate_requests() -> None:
    with TestClient(_studio_app()) as client:
        overview = client.get("/dashboard/api/realtime/overview")
        assert overview.status_code == 200
        assert overview.json()["decision"]["model"] == "valen-cua-preview-v2"
        sessions = client.get("/dashboard/api/realtime/sessions")
        assert sessions.status_code == 200
        assert sessions.json() == {"sessions": []}
        decision = client.post(
            "/dashboard/api/realtime/decide",
            json={"instruction": "Click Appearance", "image_base64": PNG_B64},
        )
        assert decision.status_code == 200
        assert decision.json()["action"] == "click"
        bad = client.post(
            "/dashboard/api/realtime/decide",
            json={"instruction": "click", "image_base64": "not-base64"},
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "invalid_image"


def test_studio_routes_use_dashboard_auth_check() -> None:
    def deny(request: Any) -> JSONResponse:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    with TestClient(_studio_app(auth_check=deny)) as client:
        for method, path in (
            ("get", "/dashboard/api/realtime/overview"),
            ("get", "/dashboard/api/realtime/sessions"),
            ("post", "/dashboard/api/realtime/decide"),
        ):
            kwargs = (
                {"json": {"instruction": "click", "image_base64": PNG_B64}}
                if method == "post"
                else {}
            )
            response = getattr(client, method)(path, **kwargs)
            assert response.status_code == 401, path


def test_mounting_keeps_flat_route_paths() -> None:
    app = FastAPI()
    mount_realtime_router(app)
    paths = {route.path for route in app.routes if hasattr(route, "path")}
    assert "/dashboard/api/realtime/overview" in paths
    assert "/dashboard/api/realtime/sessions" in paths
    assert "/dashboard/api/realtime/decide" in paths


@pytest.mark.asyncio
async def test_sessions_proxy_uses_service_gateway_bearer_not_browser_token(monkeypatch) -> None:
    seen_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"sessions": []})

    async def call(authorization: str) -> httpx.Response:
        app = FastAPI()
        app.include_router(router)
        app.state.realtime_gateway_url = "http://gw:50052"
        app.state.realtime_decision_url = "http://model:8088"
        app.state.realtime_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://dashboard.test"
        ) as client:
            return await client.get(
                "/dashboard/api/realtime/sessions",
                headers={"Authorization": authorization},
            )

    monkeypatch.setenv("UC_DASHBOARD_TOKEN", "gateway-service-secret")
    monkeypatch.delenv("UC_WORKER_TOKEN", raising=False)
    response = await call("Bearer ucs1.browser-session.signature")
    assert response.status_code == 200
    assert seen_headers[-1] == "Bearer gateway-service-secret"

    # An open gateway receives no Authorization header, and the browser's
    # Dashboard session token is never leaked to the Gateway in its place.
    monkeypatch.delenv("UC_DASHBOARD_TOKEN", raising=False)
    response = await call("Bearer ucs1.browser-session.signature")
    assert response.status_code == 200
    assert seen_headers[-1] is None
