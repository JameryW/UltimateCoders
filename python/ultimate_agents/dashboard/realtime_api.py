"""Realtime decision studio bridge for the operations dashboard.

The browser talks only to the same-origin Dashboard API. This module reads the
Gateway's realtime health/session list and the local Valen decision service,
and proxies one screenshot decision from the UI. It keeps no second copy of
runtime state: offline services are reported as offline, never simulated.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import os
from collections.abc import Mapping
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/dashboard/api/realtime", tags=["realtime"])

DEFAULT_GATEWAY_URL = "http://127.0.0.1:50052"
DEFAULT_DECISION_URL = "http://127.0.0.1:8088"
HEALTH_TIMEOUT_SECONDS = 3.0
DEFAULT_DECIDE_TIMEOUT_SECONDS = 40.0
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INSTRUCTION_CHARS = 2048
MAX_SESSION_ROWS = 50


def mount_realtime_router(app: Any) -> None:
    """Include the studio router while keeping ``app.routes`` flat.

    The pinned FastAPI/Starlette version wraps an included router in an opaque
    ``_IncludedRouter``. Several dashboard guards iterate ``app.routes`` and
    read ``route.path`` (the no-TUI websocket check, for one), so replace that
    wrapper with the concrete routes the same way governance_routes does.
    """
    before = list(app.router.routes)
    app.include_router(router)
    added = list(app.router.routes)[len(before) :]
    if len(added) == 1 and getattr(added[0], "path", None) is None:
        app.router.routes = before + list(router.routes)


def _display_url(url: str) -> str:
    """Strip credentials and query strings before showing a configured URL."""
    parts = httpx.URL(url)
    host = parts.host or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    path = "" if parts.path in ("", "/") else parts.path
    return f"{parts.scheme}://{host}{port}{path}"


def gateway_base_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    configured = str(env.get("UC_MEDIA_GATEWAY_URL", "")).strip()
    return (configured or DEFAULT_GATEWAY_URL).rstrip("/")


def decision_base_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    explicit = str(env.get("UC_MEDIA_DECISION_SERVICE_URL", "")).strip()
    if explicit:
        return explicit.rstrip("/")
    full_url = str(env.get("UC_MEDIA_DECISION_URL", "")).strip().rstrip("/")
    if full_url:
        suffix = "/v1/decide"
        return full_url[: -len(suffix)] if full_url.endswith(suffix) else full_url
    return DEFAULT_DECISION_URL


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _integer(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value)


def _short_error(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "connection refused"
    name = type(exc).__name__
    return name[:80]


async def _gateway_health(client: httpx.AsyncClient, base_url: str) -> dict[str, Any]:
    shown = _display_url(base_url)
    try:
        response = await client.get(f"{base_url}/realtime/health")
        if response.status_code != 200:
            return {
                "configured_url": shown,
                "reachable": False,
                "error": f"HTTP {response.status_code}",
            }
        data = response.json()
        if not isinstance(data, dict):
            return {"configured_url": shown, "reachable": False, "error": "invalid response"}
        return {
            "configured_url": shown,
            "reachable": True,
            "status": str(data.get("status") or "ok"),
            "transport": str(data.get("transport") or "webrtc"),
            "sessions": _integer(data.get("sessions")),
            "max_sessions": _integer(data.get("max_sessions")),
        }
    except Exception as exc:  # noqa: BLE001 - health degrades to a report, never a 500
        return {"configured_url": shown, "reachable": False, "error": _short_error(exc)}


async def _decision_health(client: httpx.AsyncClient, base_url: str) -> dict[str, Any]:
    shown = _display_url(base_url)
    try:
        response = await client.get(f"{base_url}/health")
        if response.status_code != 200:
            return {
                "configured_url": shown,
                "reachable": False,
                "error": f"HTTP {response.status_code}",
            }
        data = response.json()
        if not isinstance(data, dict):
            return {"configured_url": shown, "reachable": False, "error": "invalid response"}
        payload: dict[str, Any] = {
            "configured_url": shown,
            "reachable": True,
            "status": str(data.get("status") or "ok"),
            "loaded": bool(data.get("loaded", False)),
            "model": str(data.get("model") or ""),
        }
        for key in ("device", "gpu", "quantization", "source", "load_error"):
            if data.get(key) is not None:
                payload[key] = str(data[key])
        for key in (
            "vram_allocated_gib",
            "vram_reserved_gib",
            "vram_total_gib",
            "max_image_edge",
            "min_click_confidence",
            "min_intent_confidence",
            "load_seconds",
            "warmup_seconds",
        ):
            value = _number(data.get(key))
            if value is not None:
                payload[key] = value
        return payload
    except Exception as exc:  # noqa: BLE001 - same honest degradation as the gateway probe
        return {"configured_url": shown, "reachable": False, "error": _short_error(exc)}


async def build_overview(
    client: httpx.AsyncClient,
    gateway_url: str,
    decision_url: str,
) -> dict[str, Any]:
    """Probe both services concurrently and return their live projections."""
    gateway, decision = await asyncio.gather(
        _gateway_health(client, gateway_url),
        _decision_health(client, decision_url),
    )
    return {
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "gateway": gateway,
        "decision": decision,
    }


def _normalize_session(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        return None
    stats = value.get("stats") if isinstance(value.get("stats"), dict) else {}
    media = value.get("media") if isinstance(value.get("media"), dict) else {}
    return {
        "id": value["id"],
        "state": str(value.get("state") or "unknown"),
        "connection_state": str(value.get("connection_state") or "unknown"),
        "close_reason": (
            value.get("close_reason") if isinstance(value.get("close_reason"), str) else None
        ),
        "instruction_version": _integer(value.get("instruction_version")),
        "pending_results": _integer(value.get("pending_results")),
        "safety_active": bool(value.get("safety_active", False)),
        "age_ms": _integer(value.get("age_ms")),
        "stats": {
            "instructions_received": _integer(stats.get("instructions_received")),
            "results_succeeded": _integer(stats.get("results_succeeded")),
            "commands_issued": _integer(stats.get("commands_issued")),
            "frames_received": _integer(stats.get("frames_received")),
        },
        "media": {
            "audio_packets_in": _integer(media.get("audio_packets_in")),
            "audio_packets_out": _integer(media.get("audio_packets_out")),
            "video_packets_in": _integer(media.get("video_packets_in")),
            "video_packets_out": _integer(media.get("video_packets_out")),
            "data_messages_in": _integer(media.get("data_messages_in")),
            "data_messages_out": _integer(media.get("data_messages_out")),
        },
    }


async def fetch_sessions(
    client: httpx.AsyncClient,
    gateway_url: str,
    authorization: str | None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read active sessions from the gateway; ``None`` carries an error code."""
    headers = {"Authorization": authorization} if authorization else {}
    try:
        response = await client.get(f"{gateway_url}/realtime/sessions", headers=headers)
    except httpx.TimeoutException:
        return None, "gateway_timeout"
    except Exception:  # noqa: BLE001 - transport error is an availability result
        return None, "gateway_unavailable"
    if response.status_code == 401:
        return None, "gateway_unauthorized"
    if response.status_code != 200:
        return None, f"gateway_http_{response.status_code}"
    try:
        data = response.json()
    except ValueError:
        return None, "gateway_invalid_response"
    raw_sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(raw_sessions, list):
        return None, "gateway_invalid_response"
    normalized = [
        row
        for row in (_normalize_session(item) for item in raw_sessions[:MAX_SESSION_ROWS])
        if row is not None
    ]
    return normalized, None


def _sniff_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_decide_payload(body: Any) -> tuple[dict[str, str] | None, tuple[int, str, str] | None]:
    """Validate a studio decision request.

    Returns ``(payload, None)`` or ``(None, (status, code, message))``. Only
    the instruction, normalized base64 image and sniffed MIME cross the proxy.
    """
    if not isinstance(body, dict):
        return None, (400, "invalid_request", "request body must be a JSON object")
    instruction = body.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        return None, (400, "invalid_instruction", "instruction must be a nonempty string")
    instruction = instruction.strip()
    if len(instruction) > MAX_INSTRUCTION_CHARS:
        return None, (
            400,
            "instruction_too_long",
            f"instruction exceeds {MAX_INSTRUCTION_CHARS} characters",
        )
    image_value = body.get("image_base64")
    if not isinstance(image_value, str) or not image_value.strip():
        return None, (400, "missing_image", "image_base64 is required")
    compact = "".join(image_value.split())
    if compact.startswith("data:"):
        header, separator, compact = compact.partition(",")
        if not separator or not header.lower().endswith(";base64"):
            return None, (400, "invalid_image", "image data URL must be base64 encoded")
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None, (400, "invalid_image", "image_base64 is not valid base64")
    if not raw:
        return None, (400, "invalid_image", "image is empty")
    if len(raw) > MAX_IMAGE_BYTES:
        return None, (
            413,
            "image_too_large",
            f"image exceeds {MAX_IMAGE_BYTES // (1024 * 1024)} MiB",
        )
    mime = _sniff_image_mime(raw)
    if mime is None:
        return None, (400, "unsupported_image", "image must be PNG, JPEG or WebP")
    return {"instruction": instruction, "image_base64": compact, "mime_type": mime}, None


async def proxy_decision(
    client: httpx.AsyncClient,
    decision_url: str,
    payload: Mapping[str, str],
    timeout_seconds: float,
) -> tuple[int, dict[str, Any]]:
    """Forward one validated studio decision to the local Valen service."""
    request_body = {
        "session_id": "dashboard-studio",
        "instruction": payload["instruction"],
        "frame": {"image_base64": payload["image_base64"]},
    }
    try:
        response = await asyncio.wait_for(
            client.post(f"{decision_url}/v1/decide", json=request_body),
            timeout=timeout_seconds,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return 504, {
            "error": {
                "code": "decision_timeout",
                "message": "decision service did not answer before the dashboard timeout",
            }
        }
    except Exception:  # noqa: BLE001 - network failure is a 503, not a fabricated answer
        return 503, {
            "error": {
                "code": "decision_unavailable",
                "message": (
                    "decision service is unreachable; "
                    "start scripts/run-decision-service.ps1"
                ),
            }
        }
    try:
        upstream = response.json()
    except ValueError:
        upstream = None
    if response.status_code != 200 or not isinstance(upstream, dict):
        detail = ""
        if isinstance(upstream, dict) and isinstance(upstream.get("error"), dict):
            detail = str(upstream["error"].get("message", ""))[:180]
        return 502, {
            "error": {
                "code": "decision_failed",
                "message": detail or f"decision service returned HTTP {response.status_code}",
            }
        }
    return 200, upstream


def _denied(request: Request) -> JSONResponse | None:
    check = getattr(request.app.state, "dashboard_auth_check", None)
    if check is None:
        return None
    return check(request)


def _configured_urls(request: Request) -> tuple[str, str]:
    gateway = getattr(request.app.state, "realtime_gateway_url", None) or gateway_base_url()
    decision = getattr(request.app.state, "realtime_decision_url", None) or decision_base_url()
    return gateway, decision


def _injected_client(request: Request) -> httpx.AsyncClient | None:
    client = getattr(request.app.state, "realtime_http_client", None)
    return client if isinstance(client, httpx.AsyncClient) else None


@router.get("/overview")
async def realtime_overview(request: Request) -> JSONResponse:
    if denied := _denied(request):
        return denied
    gateway_url, decision_url = _configured_urls(request)
    injected = _injected_client(request)
    if injected is not None:
        return JSONResponse(await build_overview(injected, gateway_url, decision_url))
    timeout = httpx.Timeout(HEALTH_TIMEOUT_SECONDS)
    async with httpx.AsyncClient(timeout=timeout) as client:
        return JSONResponse(await build_overview(client, gateway_url, decision_url))


@router.get("/sessions")
async def realtime_sessions(request: Request) -> JSONResponse:
    if denied := _denied(request):
        return denied
    gateway_url, _ = _configured_urls(request)
    # The browser presented a Dashboard session token, which the separately
    # deployed Gateway does not accept. Authenticate this service-to-service
    # read with the shared Gateway credential from the environment instead of
    # forwarding the browser's Authorization header.
    gateway_bearer = (
        os.environ.get("UC_DASHBOARD_TOKEN") or os.environ.get("UC_WORKER_TOKEN") or ""
    ).strip()
    authorization = f"Bearer {gateway_bearer}" if gateway_bearer else None
    injected = _injected_client(request)
    if injected is not None:
        sessions, error = await fetch_sessions(injected, gateway_url, authorization)
    else:
        timeout = httpx.Timeout(HEALTH_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=timeout) as client:
            sessions, error = await fetch_sessions(client, gateway_url, authorization)
    if error is not None:
        return JSONResponse(
            {"error": {"code": error, "message": "active sessions are unavailable"}},
            status_code=401 if error == "gateway_unauthorized" else 503,
        )
    return JSONResponse({"sessions": sessions})


@router.post("/decide")
async def realtime_decide(request: Request) -> JSONResponse:
    if denied := _denied(request):
        return denied
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON is a client error
        return JSONResponse(
            {"error": {"code": "invalid_json", "message": "request body must be valid JSON"}},
            status_code=400,
        )
    payload, error = validate_decide_payload(body)
    if error is not None or payload is None:
        status, code, message = error or (400, "invalid_request", "invalid request")
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)
    try:
        timeout_seconds = float(
            os.environ.get("UC_MEDIA_DECISION_PROXY_TIMEOUT_SECS", DEFAULT_DECIDE_TIMEOUT_SECONDS)
        )
    except ValueError:
        timeout_seconds = DEFAULT_DECIDE_TIMEOUT_SECONDS
    timeout_seconds = min(120.0, max(5.0, timeout_seconds))
    _, decision_url = _configured_urls(request)
    injected = _injected_client(request)
    if injected is not None:
        status, result = await proxy_decision(injected, decision_url, payload, timeout_seconds)
    else:
        timeout = httpx.Timeout(timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            status, result = await proxy_decision(client, decision_url, payload, timeout_seconds)
    return JSONResponse(result, status_code=status)
