"""DashboardApp — FastAPI application for the monitoring dashboard.

Provides REST API endpoints and SSE stream for real-time cluster
monitoring. Embedded in the Orchestrator process for zero-latency
access to in-memory state.

The frontend is a separate React SPA (dashboard/ directory) that
connects to these API endpoints. Jinja2 templates and static file
serving have been removed — the SPA is built and deployed independently.

NATS integration (optional):
    When a NATS client is provided, the Dashboard:
    - Publishes task submit/pause/resume to NATS subjects so the
      gRPC TaskStore stays in sync with Dashboard consumers.
    - Subscribes to ``uc.task.event`` and merges those events into
      the SSE stream, giving visibility into tasks submitted via
      gRPC clients that are processed by the independent NATS consumer.
    When NATS is unavailable, the Dashboard falls back to direct
    Orchestrator calls (legacy mode).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import pathlib
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from ultimate_agents.dashboard.event_history import (
    EventHistoryUnavailableError,
    list_event_history,
)
from ultimate_agents.dashboard.login_auth import (
    MAX_PASSWORD_LENGTH,
    MAX_USERNAME_LENGTH,
    DashboardLogin,
)
from ultimate_agents.dashboard.metrics import MetricsAggregator
from ultimate_agents.dashboard.workflows import (
    MAX_REPLAY_RUNS,
    build_workflow_replays,
)

logger = logging.getLogger(__name__)
_EVENT_FRACTIONAL_RE = re.compile(r"(\.\d+)(?=[+-]\d\d:?\d\d$|$)")


def _status_str(obj: Any) -> str:
    """Extract status string from an object with .status attribute."""
    s = obj.status
    return s.value if hasattr(s, "value") else str(s)


def _unavailable(message: str, exc: Exception) -> JSONResponse:
    """Map an unexpected backend failure to 503, with the cause on the record.

    These endpoints back onto the shared runtime store and the inference
    operations behind it, which can be legitimately absent -- a fresh host, a
    storage outage, an unreadable database. That is a 503, not a 500. But the
    reason is an operator's to diagnose, so it is logged here rather than
    dropped on the floor: a swallowed `except Exception` above made "Experiment
    state unavailable" indistinguishable between a missing store and a bug.
    """
    logger.warning("%s: %s", message, exc, exc_info=True)
    return JSONResponse({"error": message}, status_code=503)


def _env_flag(name: str) -> bool:
    """True when an env var is set to an affirmative value.

    Used for the two dashboard-auth escape hatches. They are deliberately
    opt-in: a missing ``DASHBOARD_PASSWORD`` must not silently leave task
    mutations open to anyone who can reach the API.
    """
    raw = os.environ.get(name, "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _manifest_sort_key(record: dict) -> tuple[str, int]:
    """Order manifest keys by (task:subtask, numeric attempt).

    Plain string order puts ``s1:10`` before ``s1:2``; auditors asking
    "what did attempt 2 look like" should not have to know that.
    """
    prefix, _, attempt = str(record.get("key", "")).rpartition(":")
    return prefix, int(attempt) if attempt.isdigit() else 0


def _event_sort_key(event: dict[str, Any]) -> tuple[int, float]:
    """Newest-first ordering key for a dashboard event dict.

    Timestamps are ISO-8601 strings recorded by either the dashboard or the
    gateway; parse them so mixed fractional precision still sorts correctly.
    An event without a usable timestamp is ordered last -- it cannot claim to
    be recent -- while a stable sort keeps its relative position.
    """
    raw = event.get("timestamp")
    if isinstance(raw, str) and raw:
        text = raw.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        match = _EVENT_FRACTIONAL_RE.search(text)
        if match:
            frac = match.group(1)[1:]
            norm = (frac + "000000")[:6]
            text = text[: match.start(1)] + "." + norm + text[match.end(1) :]
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return 1, 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return 0, -parsed.timestamp()
    return 1, 0.0


def _dedupe_event_key(event: dict[str, Any]) -> str:
    """Content identity of one dashboard event.

    ``_handle_nats_event`` records the same event dict in both the local
    event log and the emitter's ring buffer, so the union of the two sources
    contains each NATS event twice. Identity is the recorded content (not
    object identity: the log may hold a copy), canonicalised through JSON.
    """
    return json.dumps(
        [
            event.get("timestamp", ""),
            event.get("type", ""),
            event.get("task_id", ""),
            event.get("subtask_id", ""),
            event.get("data") or {},
        ],
        sort_keys=True,
        default=str,
    )


def _merge_event_sources(*sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Union of event sources, deduped by content and newest first.

    Concatenating the two sources double-counts every NATS event and mixes
    their orders (the local log is newest-first, the emitter buffer is
    oldest-first), which makes the endpoint's ``offset`` -- documented as
    "skip from the most recent" -- incoherent. One deduped, sorted list.
    """
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for source in sources:
        for event in source:
            key = _dedupe_event_key(event)
            if key in seen:
                continue
            seen.add(key)
            merged.append(event)
    merged.sort(key=_event_sort_key)
    return merged


# ── NATS subject constants (must match nats_worker.py + Rust server.rs) ──

NATS_SUBJECT_TASK_SUBMIT: str = "uc.task.submit"
NATS_SUBJECT_TASK_UPDATE: str = "uc.task.update"
NATS_SUBJECT_TASK_EVENT: str = "uc.task.event"
NATS_SUBJECT_DASHBOARD_SNAPSHOT: str = "uc.dashboard.snapshot"
NATS_SUBJECT_HEARTBEAT: str = "uc.heartbeat"
NATS_SUBJECT_SUBTASK_EXECUTE: str = "uc.subtask.execute"


class DashboardApp:
    """FastAPI-based monitoring dashboard embedded in the Orchestrator.

    Reads Orchestrator state directly from memory (workers, tasks,
    scheduler) and engine health via PyO3/Rust. Pushes updates to
    the browser via SSE every 5 seconds.

    Auth gate:
        Task mutations (submit / pause / resume / flush / reconcile /
        scheduler trigger) fail closed: without a configured secret they
        return 503 instead of accepting anonymous work. The secret is
        ``DASHBOARD_PASSWORD`` or ``UC_DASHBOARD_TOKEN`` (whichever is set;
        the former wins when both are). Reads stay open unless a secret is
        configured, in which case every non-exempt request needs a
        ``Bearer`` token or ``?token=``. Localhost is not trusted by
        default; set ``UC_DASHBOARD_TRUST_LOCALHOST=1`` to restore the
        legacy bypass, and note that it is ignored when a proxy header is
        present (a reverse proxy would otherwise launder remote clients
        into localhost). ``UC_DASHBOARD_ALLOW_OPEN_MUTATIONS=1`` is the
        explicit, unsafe development escape hatch for running without a
        secret.

    Usage:
        app = DashboardApp(orchestrator)
        app.start(host="0.0.0.0", port=8080)
        # ...
        app.stop()
    """

    def __init__(
        self,
        orchestrator: Any,
        nats_publisher: Any = None,
        nats_client: Any = None,
        nats_url: str | None = None,
    ) -> None:
        """Create the dashboard app.

        Args:
            orchestrator: The Orchestrator instance to monitor.
            nats_publisher: Optional NatsPublisher instance. When set,
                task submit/pause/resume are routed through NATS so that
                the gRPC TaskStore stays in sync with Dashboard consumers.
                When None, falls back to direct Orchestrator calls (legacy mode).
            nats_client: Optional ALREADY-CONNECTED nats-py Client (must be
                bound to the loop it will run on — tests/embedded callers).
                The Dashboard subscribes to ``uc.task.event`` and merges
                those events into the SSE stream.
            nats_url: NATS server URL to connect to FROM THE SERVER'S EVENT
                LOOP at startup (F58). Preferred over pre-connecting: a
                client connected on another loop and carried over never
                delivers messages (its reader/ping tasks belong to the
                original loop).
        """
        self.orchestrator = orchestrator
        self._nats_publisher = nats_publisher
        self._nats_client = nats_client
        self._nats_url = nats_url
        # True when this app connected the client itself (startup hook) and
        # therefore owns its shutdown drain.
        self._owns_nats_client = False
        # ponytail: F63 — fan-out: each SSE client gets its own bounded queue
        # (set construction is loop-free; the per-client Queues are created in
        # _subscribe_sse inside the running loop — Py3.9 binds at construction).
        self._sse_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        # Process-wide (per DashboardApp) SSE cursor. Reusing per-connection
        # counters made distinct events share ids across reconnects.
        self._sse_event_seq = 0
        self._nats_subscriptions: list[Any] = []
        # Background task retrying the initial NATS connect (None when not
        # retrying). Cancelled on shutdown alongside the owned client.
        self._nats_retry_task: asyncio.Task[None] | None = None
        # Standalone dashboard processes do not own the Orchestrator object.
        # Keep the latest snapshot published by nats-worker so the REST/SSE
        # fallback remains connected and useful in that deployment topology.
        self._dashboard_snapshot: dict[str, Any] | None = None
        self._app = FastAPI(title="UltimateAgents Dashboard")
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._event_log: deque[dict[str, Any]] = deque(maxlen=500)
        self._task_version = 0
        self._task_version_lock = threading.Lock()
        self._metrics = MetricsAggregator()
        # Auth configuration. DASHBOARD_PASSWORD is the historical name;
        # UC_DASHBOARD_TOKEN lets a deployment share one secret with the
        # gateway without also enabling dashboard-only behaviour.
        self._dashboard_password: str | None = (
            os.environ.get("DASHBOARD_PASSWORD") or os.environ.get("UC_DASHBOARD_TOKEN") or None
        )
        if self._dashboard_password is not None:
            self._dashboard_password = self._dashboard_password.strip() or None
        # Username/password sign-in issues a short-lived signed session token
        # for this API. The static DASHBOARD_PASSWORD / UC_DASHBOARD_TOKEN
        # credentials remain valid for automation clients.
        self._login = DashboardLogin.from_env()
        # Localhost is no longer trusted implicitly: any reachable host would
        # otherwise be a bypass once this app is bound to 0.0.0.0.
        self._trust_localhost = _env_flag("UC_DASHBOARD_TRUST_LOCALHOST")
        # Explicit, unsafe escape hatch for local development without a
        # secret. Mutations still fail closed when this is unset (the default).
        self._allow_open_mutations = _env_flag("UC_DASHBOARD_ALLOW_OPEN_MUTATIONS")
        # Connect to Orchestrator's event emitter if available
        self.event_emitter = getattr(orchestrator, "event_emitter", None) if orchestrator else None
        self._setup_routes()

    # ── Auth ─────────────────────────────────────────────────────────

    def _check_auth(self, request: Request, *, mutating: bool = False) -> JSONResponse | None:
        """Return a 401/503 JSON response if auth is required and fails.

        Auth logic:
        - Mutations fail closed when no secret is configured, unless
          ``UC_DASHBOARD_ALLOW_OPEN_MUTATIONS`` explicitly opts out. Read
          endpoints stay usable without a secret for monitoring.
        - With a secret set, checks run before the localhost bypass: a
          request carrying proxy headers is never treated as local, since
          the immediate peer is the proxy, not the caller.
        - ``UC_DASHBOARD_TRUST_LOCALHOST=1`` restores the legacy localhost
          bypass for non-proxied requests.
        - Accepted credentials are either a static ``DASHBOARD_PASSWORD`` /
          ``UC_DASHBOARD_TOKEN`` (constant-time compare) or a signed,
          unexpired browser session issued by ``POST /dashboard/api/auth/login``.
          Both arrive as ``Authorization: Bearer <token>`` or ``?token=<token>``.

        Returns None on success, or a JSONResponse on failure.
        """
        if not self._dashboard_password:
            if mutating and not self._allow_open_mutations:
                return JSONResponse(
                    {
                        "error": "Dashboard auth is not configured",
                        "detail": (
                            "Set DASHBOARD_PASSWORD or UC_DASHBOARD_TOKEN before "
                            "accepting task mutations"
                        ),
                    },
                    status_code=503,
                )
            return None

        if self._localhost_bypass(request):
            return None

        if self._credential_valid(self._presented_token(request)):
            return None

        return JSONResponse(
            {
                "error": "Unauthorized",
                "detail": "Valid Bearer token or token query parameter required",
            },
            status_code=401,
        )

    @staticmethod
    def _presented_token(request: Request) -> str | None:
        """Return exactly one credential: Bearer header wins over ?token=."""
        auth_header = request.headers.get("authorization", "")
        if auth_header[:7].lower() == "bearer ":
            return auth_header[7:].strip()
        return request.query_params.get("token")

    def _credential_valid(self, token: str | None) -> bool:
        if not token or not self._dashboard_password:
            return False
        try:
            if hmac.compare_digest(token.encode("utf-8"), self._dashboard_password.encode("utf-8")):
                return True
        except UnicodeEncodeError:
            return False
        return bool(self._login is not None and self._login.verify_session(token) is not None)

    def _localhost_bypass(self, request: Request) -> bool:
        if not (self._trust_localhost and not self._has_proxy_headers(request)):
            return False
        client_host = request.client.host if request.client else ""
        return client_host in ("127.0.0.1", "::1", "localhost")

    def _auth_status_payload(self, request: Request) -> dict[str, object]:
        if not self._dashboard_password:
            return {"auth_required": False, "authenticated": True}
        if self._localhost_bypass(request):
            return {"auth_required": True, "authenticated": True}
        return {
            "auth_required": True,
            "authenticated": self._credential_valid(self._presented_token(request)),
        }

    @staticmethod
    def _has_proxy_headers(request: Request) -> bool:
        """True when a reverse proxy set forwarding headers.

        The peer address is then the proxy's, so treating it as localhost
        would hand every remote client a bypass when nginx runs on the same
        host (the normal container deployment). Look at the common headers
        rather than trusting one vendor's spelling.
        """
        return any(
            request.headers.get(name)
            for name in ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")
        )

    def _setup_routes(self) -> None:
        """Configure FastAPI routes and middleware."""
        app = self._app

        # CORS middleware — when auth is configured, restrict origins to
        # UC_CORS_ORIGINS env var (defaulting to same-origin only when unset);
        # otherwise allow all for local development.
        if self._dashboard_password:
            env_origins = os.environ.get("UC_CORS_ORIGINS", "")
            cors_origins = [o.strip() for o in env_origins.split(",") if o.strip()]
        else:
            cors_origins = ["*"]
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )

        # ── Governance plane projections (PR04 / PR05 / PR06) ──────────────
        # The Rust gateway owns submissions, work cases, mandates, trigger
        # dedup, attention items and proactive proposals. These routers only
        # *project* that state through `ultimate_agents.governance_client`
        # (NATS request/reply); on transport failure they answer 503 rather
        # than inventing a second source of truth locally.
        from ultimate_agents.dashboard.governance_routes import mount_governance_routers
        from ultimate_agents.governance_client import GovernanceClient

        self._governance_client = GovernanceClient(self._nats_client)
        app.state.governance_client = self._governance_client
        # The governance routers are part of the authenticated dashboard surface:
        # give them the same password check the /dashboard/api handlers use.
        app.state.dashboard_auth_check = self._check_auth
        mount_governance_routers(app)

        # Realtime decision studio: same-origin read/proxy bridge to the
        # Gateway's media listener (:50052) and Valen decision service (:8088).
        from ultimate_agents.dashboard.realtime_api import mount_realtime_router

        mount_realtime_router(app)

        # Add X-Task-Version header to task mutation responses for conflict detection.
        # Dashboard clients should compare this with the version they last saw.
        # If different, another client has mutated the task — refresh before acting.
        @app.middleware("http")
        async def task_version_middleware(request: Request, call_next):
            response = await call_next(request)
            # Only tag task mutation endpoints
            path = request.url.path
            if "/tasks/" in path and request.method == "POST":
                with self._task_version_lock:
                    if 200 <= response.status_code < 300:
                        self._task_version += 1
                    version = self._task_version
                response.headers["X-Task-Version"] = str(version)
            return response

        # Mount static files — REMOVED: frontend is now a separate React SPA
        # Static files and Jinja2 templates are no longer served by the backend

        # API endpoints

        _no_store_headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}

        @app.post("/dashboard/api/auth/login")
        async def dashboard_login(request: Request):
            """Exchange the operator username/password for browser tokens."""
            login = self._login
            if login is None:
                return JSONResponse(
                    {
                        "error": {
                            "code": "auth_not_configured",
                            "message": "Dashboard login is not configured",
                        }
                    },
                    status_code=503,
                    headers=_no_store_headers,
                )
            try:
                body = await request.json()
            except Exception:
                return JSONResponse(
                    {
                        "error": {
                            "code": "invalid_request",
                            "message": "Request body must be valid JSON",
                        }
                    },
                    status_code=400,
                    headers=_no_store_headers,
                )
            if not isinstance(body, dict):
                return JSONResponse(
                    {
                        "error": {
                            "code": "invalid_request",
                            "message": "Request body must be a JSON object",
                        }
                    },
                    status_code=400,
                    headers=_no_store_headers,
                )
            username = body.get("username")
            password = body.get("password")
            if not isinstance(username, str) or not isinstance(password, str):
                return JSONResponse(
                    {
                        "error": {
                            "code": "invalid_request",
                            "message": "username and password are required",
                        }
                    },
                    status_code=400,
                    headers=_no_store_headers,
                )
            if len(username) > MAX_USERNAME_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
                return JSONResponse(
                    {
                        "error": {
                            "code": "invalid_request",
                            "message": "username or password is too long",
                        }
                    },
                    status_code=400,
                    headers=_no_store_headers,
                )
            session = login.login(username, password)
            if session is None:
                return JSONResponse(
                    {
                        "error": {
                            "code": "invalid_credentials",
                            "message": "Invalid username or password",
                        }
                    },
                    status_code=401,
                    headers=_no_store_headers,
                )
            return JSONResponse(session, headers=_no_store_headers)

        @app.get("/dashboard/api/auth/status")
        async def dashboard_auth_status(request: Request):
            """Tell the browser whether login is required and if its token is valid."""
            return JSONResponse(self._auth_status_payload(request), headers=_no_store_headers)

        async def experiment_state():
            from ultimate_agents.runtime_state import RuntimeState

            return await asyncio.to_thread(RuntimeState)

        @app.get("/dashboard/api/experiments")
        async def experiments_api(request: Request):
            if (resp := self._check_auth(request)) is not None:
                return resp
            try:
                state = await experiment_state()
                limit = int(request.query_params.get("limit", "100"))
                if not 1 <= limit <= 1000:
                    raise ValueError("limit must be between 1 and 1000")
                records = await asyncio.to_thread(
                    state.query,
                    "experiments",
                    task_id=request.query_params.get("task_id"),
                    after=request.query_params.get("after", ""),
                    limit=limit,
                )
            except ValueError:
                return JSONResponse({"error": "Invalid pagination"}, status_code=400)
            except Exception as e:
                return _unavailable("Experiment state unavailable", e)
            task_id = request.query_params.get("task_id")
            return JSONResponse(
                {
                    "experiments": [
                        {
                            key: value
                            for key, value in record.items()
                            if key
                            in (
                                "key",
                                "identity",
                                "state",
                                "artifacts",
                                "artifact_state",
                                "code_sha",
                                "delivery",
                                "gpu_reservations",
                                "verdict",
                                "remote_id",
                            )
                        }
                        for record in records
                        if not task_id or record.get("identity", {}).get("graph_id") == task_id
                    ],
                    "next_cursor": (
                        records[-1]["key"] if records and len(records) == limit else None
                    ),
                }
            )

        @app.get("/dashboard/api/context/manifests")
        async def context_manifests_api(request: Request):
            """Audit read surface for compiled context manifests.

            P1b increment 2 wrote one snapshot per compile (budget, tier
            counts, drop reasons, risk, stable_tokens -- never prompt
            content); this makes the trail readable. With ``subtask_id``
            the answer is one subtask's history; without it, each
            subtask of the task (attempt shown in each key, sorted
            numerically within a subtask). ``order=recent`` switches from
            key order to ``recorded_at`` newest-first -- a real time
            window (``ContextManifestOutbox.recent`` scans the whole
            prefix before truncating), not "newest of the first ``limit``
            keys". ``count`` is the window size (what came back);
            ``total`` is the scan count (what exists in scope), so a
            truncated window says so instead of passing itself off as
            the whole trail.

            ``order=recent`` pages with ``before`` (the ``next_cursor``
            of the previous page, i.e. that page's last row key): the
            response resumes strictly after that anchor in the same total
            order, so a long trail is reachable without duplicating rows.
            ``next_cursor`` is ``null`` only when the page was short (the
            end). Pagination is deliberately not available for ``order=key``
            -- that order is a single oldest-key window (a LIMIT in key
            order), so a cursor there would be a different mechanism
            pretending to be the same one; asking for it is a 400.
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            task_id = request.query_params.get("task_id", "")
            subtask_id = request.query_params.get("subtask_id", "")
            order = request.query_params.get("order", "key")
            before = request.query_params.get("before", "")
            if not task_id:
                return JSONResponse({"error": "task_id is required"}, status_code=400)
            if order not in ("key", "recent"):
                return JSONResponse({"error": "Invalid order"}, status_code=400)
            if before and order != "recent":
                return JSONResponse(
                    {"error": "Pagination requires order=recent"}, status_code=400
                )
            try:
                limit = int(request.query_params.get("limit", "100"))
                if not 1 <= limit <= 1000:
                    raise ValueError("limit must be between 1 and 1000")
                from ultimate_agents.context_outbox import (
                    ContextManifestOutbox,
                    CursorNotFoundError,
                )

                outbox = ContextManifestOutbox(await experiment_state())
                try:
                    if order == "recent":
                        manifests = await asyncio.to_thread(
                            outbox.recent,
                            task_id,
                            subtask_id=subtask_id or None,
                            limit=limit,
                            before_key=before or None,
                        )
                    elif subtask_id:
                        manifests = await asyncio.to_thread(
                            outbox.history, task_id, subtask_id, limit=limit
                        )
                    else:
                        manifests = await asyncio.to_thread(
                            outbox.task_history, task_id, limit=limit
                        )
                        manifests.sort(key=_manifest_sort_key)
                except CursorNotFoundError:
                    return JSONResponse(
                        {"error": "Unknown cursor in this scope"}, status_code=400
                    )
                total = await asyncio.to_thread(
                    outbox.total, task_id, subtask_id=subtask_id or None
                )
            except ValueError:
                return JSONResponse({"error": "Invalid pagination"}, status_code=400)
            except Exception as e:
                return _unavailable("Context manifest state unavailable", e)
            next_cursor = (
                manifests[-1]["key"]
                if order == "recent" and len(manifests) == limit
                else None
            )
            return JSONResponse(
                {
                    "manifests": manifests,
                    "count": len(manifests),
                    "total": total,
                    "next_cursor": next_cursor,
                }
            )

        @app.get("/dashboard/api/decisions")
        async def decisions_api(request: Request):
            """Audit read surface for Decision Records (V8 P0).

            One record per ``task:subtask:attempt`` joining route, context
            digest/key, and terminal verdict — never prompt content. Auth and
            limit guards match context manifests. ``count`` is the window size;
            ``total`` is the scan count in scope. Task-wide scans re-sort
            attempts numerically via ``_manifest_sort_key``.

            ``order=recent`` switches from key order to ``recorded_at``
            newest-first (``DecisionRecordOutbox.recent`` scans the whole prefix
            before truncating), and pages with ``before`` — the previous page's
            ``next_cursor`` — resuming strictly after it without duplicating
            rows (D20). ``next_cursor`` is non-null only when the page was full;
            it is ``null`` for ``order=key``, whose cursor would be a different
            mechanism pretending to be the same one, so asking for one is a 400.
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            task_id = request.query_params.get("task_id", "")
            subtask_id = request.query_params.get("subtask_id", "")
            order = request.query_params.get("order", "key")
            before = request.query_params.get("before", "")
            if not task_id:
                return JSONResponse({"error": "task_id is required"}, status_code=400)
            if order not in ("key", "recent"):
                return JSONResponse({"error": "Invalid order"}, status_code=400)
            if before and order != "recent":
                return JSONResponse(
                    {"error": "Pagination requires order=recent"}, status_code=400
                )
            try:
                limit = int(request.query_params.get("limit", "100"))
                if not 1 <= limit <= 1000:
                    raise ValueError("limit must be between 1 and 1000")
                from ultimate_agents.decision_record import (
                    CursorNotFoundError,
                    DecisionRecordOutbox,
                )

                outbox = DecisionRecordOutbox(await experiment_state())
                try:
                    if order == "recent":
                        decisions = await asyncio.to_thread(
                            outbox.recent,
                            task_id,
                            subtask_id=subtask_id or None,
                            limit=limit,
                            before_key=before or None,
                        )
                    elif subtask_id:
                        decisions = await asyncio.to_thread(
                            outbox.history, task_id, subtask_id, limit=limit
                        )
                    else:
                        decisions = await asyncio.to_thread(
                            outbox.task_history, task_id, limit=limit
                        )
                        decisions.sort(key=_manifest_sort_key)
                except CursorNotFoundError:
                    return JSONResponse(
                        {"error": "Unknown cursor in this scope"}, status_code=400
                    )
                total = await asyncio.to_thread(
                    outbox.total, task_id, subtask_id=subtask_id or None
                )
            except ValueError:
                return JSONResponse({"error": "Invalid pagination"}, status_code=400)
            except Exception as e:
                return _unavailable("Decision record state unavailable", e)
            next_cursor = (
                decisions[-1]["key"] if order == "recent" and len(decisions) == limit else None
            )
            return JSONResponse(
                {
                    "decisions": decisions,
                    "count": len(decisions),
                    "total": total,
                    "next_cursor": next_cursor,
                }
            )

        @app.get("/dashboard/api/knowledge")
        async def knowledge_api(request: Request):
            """Read-only knowledge-layer overview (T16 read face).

            Counts only -- attempts / evidence / claims / pages plus the
            Epistemic Gate's allowed/denied split and a denial-reason
            histogram. Claim statements, patch diffs and prompt text never
            appear here. ``limit`` bounds the scan window (``truncated`` says
            older rows were skipped); ``task_id`` narrows attempts, evidence,
            claims and by-graph pages to one task.
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            try:
                limit = int(request.query_params.get("limit", "200"))
                if not 1 <= limit <= 5000:
                    raise ValueError("limit must be between 1 and 5000")
                from ultimate_agents.knowledge.dashboard import aggregate_knowledge

                overview = await asyncio.to_thread(
                    aggregate_knowledge,
                    await experiment_state(),
                    task_id=request.query_params.get("task_id", ""),
                    limit=limit,
                )
            except ValueError:
                return JSONResponse({"error": "Invalid limit"}, status_code=400)
            except Exception as e:
                return _unavailable("Knowledge state unavailable", e)
            return JSONResponse(overview)

        @app.get("/dashboard/api/effects")
        async def effects_api(request: Request):
            """Read-only audit surface for EffectLedger receipts (D23 / P13).

            The actionable queue is ``status=UNKNOWN`` (default): an outcome nobody
            knows must be reconciled. ``stale=1`` narrows ``RECONCILING`` to receipts
            whose soft lease has expired -- a crashed reconciler someone may take over.
            Nothing here writes; reconciliation stays with ``inference.reconcile`` and
            the merge arbiter, which carry an operator identity and CAS version.
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            status = request.query_params.get("status", "UNKNOWN")
            stale = request.query_params.get("stale", "") not in ("", "0", "false", "False")
            after = request.query_params.get("after", "")
            allowed = {"PREPARED", "IN_FLIGHT", "UNKNOWN", "RECONCILING", "CONFIRMED", "FAILED"}
            if status not in allowed:
                return JSONResponse({"error": "Invalid status"}, status_code=400)
            if stale and status != "RECONCILING":
                return JSONResponse(
                    {"error": "stale=1 requires status=RECONCILING"}, status_code=400
                )
            try:
                limit = int(request.query_params.get("limit", "100"))
                if not 1 <= limit <= 1000:
                    raise ValueError("limit must be between 1 and 1000")
                from ultimate_agents.effect_ledger import EffectLedger

                ledger = EffectLedger(await experiment_state())
                if after:
                    # A key cursor that names nothing would otherwise page a typo
                    # into an empty page; the decisions route 400s on this and the
                    # contract should not depend on which read surface it is.
                    cursor = await asyncio.to_thread(ledger.state.get, ledger.namespace, after)
                    if not cursor:
                        return JSONResponse(
                            {"error": "Unknown cursor in this scope"}, status_code=400
                        )
                effects = await asyncio.to_thread(
                    ledger.state.query,
                    ledger.namespace,
                    status=status,
                    after=after,
                    limit=limit,
                )
                stats = await asyncio.to_thread(ledger.state.statistics, ledger.namespace)
                total = int((stats.get(status) or {}).get("count", 0))
            except ValueError:
                return JSONResponse({"error": "Invalid pagination"}, status_code=400)
            except Exception as e:
                return _unavailable("Effect ledger state unavailable", e)
            now = time.time()
            rows = [
                {
                    "effect_id": record.get("effect_id", ""),
                    "kind": record.get("kind", ""),
                    "status": record.get("status", ""),
                    "owner": record.get("owner", ""),
                    "lease_until": record.get("lease_until", 0),
                    "lease_expired": bool(record.get("lease_until"))
                    and float(record.get("lease_until", 0)) <= now,
                    "updated_at": record.get("updated_at", 0),
                    "reason": record.get("reason", ""),
                    "request": record.get("request", {}),
                }
                for record in effects
            ]
            if stale:
                rows = [row for row in rows if row["lease_expired"]]
            next_after = (
                effects[-1].get("effect_id")
                if effects and len(effects) == limit
                else None
            )
            return JSONResponse(
                {
                    "effects": rows,
                    "count": len(rows),
                    "total": total,
                    "next_after": next_after,
                }
            )

        @app.get("/dashboard/api/experiments/{experiment_id}/artifacts/{name}")
        async def experiment_artifact_api(experiment_id: str, name: str, request: Request):
            if (resp := self._check_auth(request)) is not None:
                return resp
            allowed = {"report.json", "benchmarks.json", "graph.json", "accepted.patch"}
            if name not in allowed:
                return JSONResponse({"error": "Unknown artifact"}, status_code=404)
            try:
                state = await experiment_state()
                record = await asyncio.to_thread(state.get, "experiments", experiment_id)
            except Exception as e:
                return _unavailable("Experiment state unavailable", e)
            metadata = (record or {}).get("artifacts", {}).get(name)
            if not isinstance(metadata, dict) or not metadata:
                return JSONResponse({"error": "Unknown artifact"}, status_code=404)
            expected_sha = metadata.get("sha256")
            if not isinstance(expected_sha, str) or not expected_sha:
                return JSONResponse({"error": "Artifact integrity mismatch"}, status_code=409)
            if metadata.get("artifact_id"):
                from ultimate_agents.inference.artifact_store import ArtifactStore

                try:
                    data = await asyncio.to_thread(ArtifactStore(state).read, metadata)
                except FileNotFoundError:
                    return JSONResponse(
                        {"error": "Artifact publication unavailable"}, status_code=404
                    )
                except (ValueError, KeyError):
                    return JSONResponse({"error": "Artifact integrity mismatch"}, status_code=409)
                except Exception as e:
                    return _unavailable("Artifact store unavailable", e)
                return Response(
                    data,
                    media_type="application/json" if name.endswith(".json") else "text/plain",
                    headers={"ETag": expected_sha},
                )
            artifact_dir = (record or {}).get("artifact_dir")
            if not isinstance(artifact_dir, str) or not artifact_dir:
                return JSONResponse({"error": "Artifact unavailable on this host"}, status_code=404)
            from ultimate_agents.inference.artifacts import artifact_root

            root = artifact_root().resolve()
            path = (pathlib.Path(artifact_dir) / name).resolve()
            try:
                path.relative_to(root)
                if path.stat().st_size > 16 * 1024 * 1024:
                    return JSONResponse(
                        {"error": "Artifact exceeds download limit"}, status_code=413
                    )
                import hashlib

                data = await asyncio.to_thread(path.read_bytes)
                if hashlib.sha256(data).hexdigest() != expected_sha:
                    return JSONResponse({"error": "Artifact integrity mismatch"}, status_code=409)
            except (ValueError, OSError):
                return JSONResponse({"error": "Artifact unavailable on this host"}, status_code=404)
            return Response(
                data,
                media_type="application/json" if name.endswith(".json") else "text/plain",
                headers={"ETag": expected_sha},
            )

        @app.get("/dashboard/api/inference/operations")
        async def inference_operations_api(request: Request):
            if (resp := self._check_auth(request)) is not None:
                return resp
            try:
                state = await experiment_state()
                limit = int(request.query_params.get("limit", "100"))
                if not 1 <= limit <= 1000:
                    raise ValueError("limit must be between 1 and 1000")
                rows = await asyncio.to_thread(
                    state.query,
                    "remote_jobs",
                    after=request.query_params.get("after", ""),
                    limit=limit,
                )
                jobs = []
                for row in rows:
                    versioned = await asyncio.to_thread(
                        state.versioned_get, "remote_jobs", row["key"]
                    )
                    if versioned is None:
                        continue
                    jobs.append(
                        {
                            "key": row["key"],
                            "version": versioned.version,
                            **{
                                key: value
                                for key, value in versioned.data.items()
                                if key
                                in ("state", "remote_id", "backend_id", "deadline", "quiescence")
                            },
                        }
                    )
                return JSONResponse(
                    {
                        "jobs": jobs,
                        "resources": await asyncio.to_thread(
                            state.query, "resource_budgets", limit=limit
                        ),
                        "outbox": await asyncio.to_thread(state.statistics, "result_outbox"),
                        "remote_states": await asyncio.to_thread(state.statistics, "remote_jobs"),
                        "leases": await asyncio.to_thread(state.statistics, "workspace_leases"),
                        "next_cursor": rows[-1]["key"] if rows and len(rows) == limit else None,
                    }
                )
            except ValueError:
                return JSONResponse({"error": "Invalid pagination"}, status_code=400)
            except Exception as e:
                return _unavailable("Inference operations unavailable", e)

        @app.post("/dashboard/api/inference/operations/{operation_id}/reconcile")
        async def inference_reconcile_api(operation_id: str, request: Request):
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            from ultimate_agents.inference.reconcile import RemoteJobs
            from ultimate_agents.runtime_state import RecordConflictError

            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("request body must be an object")
                if type(body.get("expected_version")) is not int:
                    raise ValueError("expected_version is required")
                result = await RemoteJobs(
                    await experiment_state(), os.environ.get("UC_METAINFER_URL", "")
                ).reconcile(
                    operation_id,
                    body["expected_version"],
                    body.get("action", ""),
                    actor=body.get("actor", "dashboard-operator"),
                    remote_id=body.get("remote_id"),
                )
                return JSONResponse(
                    {"state": result["state"], "remote_id": result.get("remote_id")}
                )
            except RecordConflictError:
                return JSONResponse(
                    {"error": "Record changed; reload before retry"}, status_code=409
                )
            except (ValueError, TypeError):
                return JSONResponse(
                    {"error": "Invalid reconciliation or mismatched evidence"}, status_code=400
                )
            except Exception as e:
                return _unavailable(
                    "Remote evidence unavailable; isolation retained", e
                )

        @app.get("/dashboard/api/wiring")
        async def wiring_api(request: Request):
            """Return every opt-in execution wiring and its current state."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            from ultimate_agents.agent.wiring_status import partials, status

            rows = [row.to_dict() for row in status()]
            partial_rows = partials()
            counts = {
                "on": sum(1 for row in rows if row.get("state") == "on"),
                "blocked": sum(1 for row in rows if row.get("state") == "blocked"),
                "off": sum(1 for row in rows if row.get("state") == "off"),
            }
            return JSONResponse(
                {
                    "count": len(rows),
                    **counts,
                    "partial_count": len(partial_rows),
                    "partials": partial_rows,
                    "wirings": rows,
                }
            )

        @app.get("/dashboard/api/health")
        async def health_api(request: Request):
            """Return engine health JSON."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            return JSONResponse(self._get_health_data())

        @app.get("/dashboard/api/workers")
        async def workers_api(request: Request):
            """Return worker list JSON."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            return JSONResponse(self._get_workers_data())

        @app.get("/dashboard/api/tasks")
        async def tasks_api(request: Request):
            """Return task status JSON."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            return JSONResponse(self._get_tasks_data())

        @app.get("/dashboard/api/scheduler")
        async def scheduler_api(request: Request):
            """Return scheduler status JSON."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            return JSONResponse(self._get_scheduler_data())

        @app.get("/dashboard/api/stream")
        async def stream(request: Request):
            """SSE endpoint: push real-time events + periodic full snapshots.

            Events are sourced exclusively from NATS ``uc.task.event``
            (the unified event pipeline). The local TaskEventEmitter ring
            buffer is only used for REST API queries, not for SSE.

            When NATS is available, events from the independent NATS consumer
            (e.g., tasks submitted via gRPC) are streamed to the browser.

            Auth: respects the same DASHBOARD_PASSWORD gate as other endpoints.
            Token can be passed as ``?token=<pwd>`` query parameter.
            """
            # Auth check for SSE — token must come via query param (no headers in EventSource)
            if (resp := self._check_auth(request)) is not None:
                return resp

            from sse_starlette.sse import EventSourceResponse

            loop = asyncio.get_running_loop()
            last_heartbeat = loop.time()
            request_headers = getattr(request, "headers", {}) or {}
            # EventSource reconnects carry Last-Event-ID. We do not replay a
            # durable log here, so a reconnect always reconciles immediately
            # with a fresh full snapshot instead of waiting for the idle timer.
            reconnecting = bool(request_headers.get("last-event-id"))
            last_snapshot = 0.0 if reconnecting else loop.time()

            async def cancellable_sleep(seconds: float) -> None:
                """Sleep that checks client disconnect every 0.5s."""
                elapsed = 0.0
                step = 0.5
                while elapsed < seconds:
                    if await request.is_disconnected():
                        return
                    await asyncio.sleep(min(step, seconds - elapsed))
                    elapsed += step

            async def event_generator():
                nonlocal last_heartbeat, last_snapshot

                snapshot_interval = 5.0
                # ponytail: F63 — this client's own queue (fan-out). Created
                # inside the running loop (Py3.9 binds Queues at construction);
                # unregistered in finally even when sse-starlette cancels the
                # generator on client disconnect — no subscriber leaks.
                sse_queue = self._subscribe_sse() if self._nats_client is not None else None
                try:
                    while True:
                        if await request.is_disconnected():
                            break

                        # Heartbeat comment every 15s to prevent browser timeout
                        now = loop.time()
                        if now - last_heartbeat >= 15:
                            last_heartbeat = now
                            yield {"comment": "heartbeat"}

                        # Drain own queue — push mode: await directly instead
                        # of polling (SSE latency ~50ms, not ~500ms).
                        # ponytail: F63 — event-log/metrics recording moved into
                        # _handle_nats_event (once per event); here we only emit
                        # to THIS client.
                        had_event = False
                        if sse_queue is not None:
                            try:
                                # Wait for an event, but never beyond the next
                                # reconciliation snapshot. Otherwise a fixed
                                # 2s idle wait can make the 5s snapshot late.
                                snapshot_wait = min(
                                    2.0,
                                    max(
                                        0.0,
                                        snapshot_interval - (loop.time() - last_snapshot),
                                    ),
                                )
                                if snapshot_wait > 0:
                                    nats_event = await asyncio.wait_for(
                                        sse_queue.get(),
                                        timeout=snapshot_wait,
                                    )
                                else:
                                    nats_event = sse_queue.get_nowait()
                                if nats_event is not None:
                                    yield {
                                        "id": self._next_sse_event_id(),
                                        "event": "task_event",
                                        "data": json.dumps(nats_event),
                                    }
                                    had_event = True
                                # Drain any remaining events non-blocking
                                while True:
                                    nats_event = sse_queue.get_nowait()
                                    if nats_event is not None:
                                        yield {
                                            "id": self._next_sse_event_id(),
                                            "event": "task_event",
                                            "data": json.dumps(nats_event),
                                        }
                                        had_event = True
                                    else:
                                        break
                            except asyncio.TimeoutError:
                                pass  # No events — proceed to snapshot
                            except asyncio.QueueEmpty:
                                pass

                        # No NATS — still need periodic iteration for snapshots
                        if not had_event and self._nats_client is None:
                            await cancellable_sleep(0.2)

                        # Periodic full snapshot — incremental-first:
                        # Skip snapshot when events are flowing (client already
                        # has state from incremental task_event messages). Only
                        # send full snapshot during idle periods for
                        # reconciliation.
                        if not had_event:
                            now = loop.time()
                            if now - last_snapshot >= snapshot_interval:
                                snapshot = self._get_full_snapshot()
                                last_snapshot = now
                                yield {
                                    "id": self._next_sse_event_id(),
                                    "event": "update",
                                    "data": json.dumps(snapshot),
                                }
                finally:
                    if sse_queue is not None:
                        self._unsubscribe_sse(sse_queue)

            return EventSourceResponse(event_generator())

        # ── Task Submit Endpoint ─────────────────────────────────

        @app.get("/dashboard/api/agent-kinds")
        async def list_agent_kinds_api(request: Request):
            """Catalogue of product-level agent families for clients and docs."""

            if (resp := self._check_auth(request)) is not None:
                return resp
            from ultimate_agents.agent.agent_kinds import list_agent_profiles

            return JSONResponse({"profiles": list_agent_profiles()})

        @app.post("/dashboard/api/tasks/submit")
        async def submit_task_api(request: Request):
            """Submit a task for any supported agent family.

            When NATS is configured, publishes the task to ``uc.task.submit``
            so it goes through the gRPC TaskStore → NATS → Python Orchestrator
            pipeline (same path as TaskService). Otherwise falls back to direct
            Orchestrator call (legacy mode, no TaskStore sync).

            Accepts a JSON body with:
            - description (required): Task description.
            - project_id (optional): Project/repository context.
            - agent_kind (optional): coding (default), personal, research or automation.
            """
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            try:
                body = await request.json()
            except Exception:
                return JSONResponse(
                    {"success": False, "error": "Invalid JSON body"},
                    status_code=400,
                )

            if not isinstance(body, dict):
                return JSONResponse(
                    {"success": False, "error": "body must be an object"},
                    status_code=400,
                )
            description = body.get("description", "")
            if not isinstance(description, str):
                return JSONResponse(
                    {"success": False, "error": "description must be a string"},
                    status_code=400,
                )
            description = description.strip()
            if not description:
                return JSONResponse(
                    {"success": False, "error": "description is required"},
                    status_code=400,
                )

            project_id = body.get("project_id", "")
            if not isinstance(project_id, str):
                return JSONResponse(
                    {"success": False, "error": "project_id must be a string"},
                    status_code=400,
                )
            agent_config = body.get("agent_config")
            if agent_config is not None and not isinstance(agent_config, dict):
                return JSONResponse(
                    {"success": False, "error": "agent_config must be an object"},
                    status_code=400,
                )
            from ultimate_agents.agent.agent_kinds import (
                AgentKind,
                apply_agent_profile,
                get_agent_profile,
            )

            raw_kind = body.get("agent_kind")
            if raw_kind is None and isinstance(agent_config, dict):
                raw_kind = agent_config.get("agent_kind")
            if raw_kind is not None and not isinstance(raw_kind, str):
                return JSONResponse(
                    {"success": False, "error": "agent_kind must be a string"},
                    status_code=400,
                )
            try:
                profile = get_agent_profile(raw_kind or AgentKind.CODING.value)
            except ValueError as exc:
                return JSONResponse(
                    {"success": False, "error": str(exc)},
                    status_code=400,
                )
            normalized_config = (
                apply_agent_profile(agent_config, profile.kind.value)
                if agent_config is not None or profile.kind is not AgentKind.CODING
                else None
            )

            # ── NATS path ───────────────────────────────────────────
            if self._nats_publisher is not None:
                task_id = str(uuid4())
                try:
                    await self._nats_publisher.publish_submit(
                        task_id=task_id,
                        description=description,
                        project_id=project_id,
                        **(
                            {"agent_config": normalized_config}
                            if normalized_config is not None
                            else {}
                        ),
                    )
                    # Poll orchestrator for the task to appear (up to 3s).
                    # Replaces the previous sleep(0.5) — avoids both
                    # missing slow workers and over-waiting for fast ones.
                    orch = self.orchestrator
                    task = None
                    if orch is not None:
                        for _ in range(30):  # 30 × 100ms = 3s max
                            if task_id in orch.tasks:
                                task = orch.tasks[task_id]
                                break
                            await asyncio.sleep(0.1)
                    if task is not None:
                        return JSONResponse(
                            {
                                "success": True,
                                "task_id": task.id,
                                "status": _status_str(task),
                                "subtask_count": len(task.subtasks),
                                "subtasks": [
                                    {
                                        "id": st.id,
                                        "description": st.description,
                                        "status": _status_str(st),
                                        "depends_on": st.depends_on,
                                    }
                                    for st in task.subtasks
                                ],
                            }
                        )
                    # Task not yet in Orchestrator state — return with pending flag.
                    # Status "submitted" matches the SSE task_submitted event type.
                    return JSONResponse(
                        {
                            "success": True,
                            "task_id": task_id,
                            "status": "submitted",
                            "subtask_count": 0,
                            "subtasks": [],
                            "pending": True,
                        }
                    )
                except Exception as e:
                    logger.warning("NATS publish failed: %s, falling back", e)

            # ── Legacy direct-Orchestrator path ──────────────────────
            orch = self.orchestrator
            if orch is None:
                return JSONResponse(
                    {"success": False, "error": "Orchestrator not available"},
                    status_code=503,
                )

            try:
                task = await orch.submit_task(
                    description,
                    project_id=project_id,
                    agent_config=normalized_config,
                    agent_kind=profile.kind.value,
                )
            except Exception as e:
                logger.error("Failed to submit task: %s", e, exc_info=True)
                return JSONResponse(
                    {"success": False, "error": str(e)},
                    status_code=500,
                )

            self._record_event("task_submitted", task_id=task.id, description=description)

            return JSONResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": task.status.value,
                    "agent_kind": task.agent_kind,
                    "subtask_count": len(task.subtasks),
                    "subtasks": [
                        {
                            "id": st.id,
                            "description": st.description,
                            "status": st.status.value,
                            "depends_on": st.depends_on,
                        }
                        for st in task.subtasks
                    ],
                }
            )

        # ── POST Endpoints (Interactive Operations) ────────────

        @app.post("/dashboard/api/tasks/{task_id}/pause")
        async def pause_task_api(task_id: str, request: Request):
            """Pause a running task."""
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            # NATS path: publish control event for gRPC server / nats_worker
            if self._nats_publisher is not None:
                try:
                    await self._nats_publisher.publish_event(
                        event_type="task_paused",
                        task_id=task_id,
                    )
                    # Poll for pause to take effect (up to 2s)
                    orch = self.orchestrator
                    actual_status = None
                    if orch is not None:
                        for _ in range(20):  # 20 × 100ms = 2s
                            if task_id in orch.tasks:
                                task = orch.tasks[task_id]
                                actual_status = _status_str(task)
                                if actual_status == "paused":
                                    break
                            await asyncio.sleep(0.1)
                    if actual_status == "paused":
                        return JSONResponse(
                            {"success": True, "task_id": task_id, "status": "paused"}
                        )
                    if actual_status is not None:
                        return JSONResponse(
                            {
                                "success": False,
                                "task_id": task_id,
                                "error": f"Task not paused (status: {actual_status})",
                            },
                            status_code=409,
                        )
                    # Task not in local Orchestrator — assume NATS path will handle it
                    return JSONResponse(
                        {"success": True, "task_id": task_id, "status": "paused", "pending": True}
                    )
                except Exception as e:
                    logger.warning("NATS pause publish failed: %s, falling back", e)

            orch = self.orchestrator
            if orch is None:
                return JSONResponse(
                    {"success": False, "error": "Orchestrator not available"},
                    status_code=503,
                )
            # ponytail: pause_task may be sync (old Orchestrator) or async (thin bridge)
            result = orch.pause_task(task_id)
            success = result if not asyncio.iscoroutine(result) else await result
            if success:
                self._record_event("task_pause", task_id=task_id)
                return JSONResponse({"success": True, "task_id": task_id, "status": "paused"})
            return JSONResponse(
                {"success": False, "task_id": task_id, "error": "Task not found or not pausable"},
                status_code=400,
            )

        @app.post("/dashboard/api/tasks/{task_id}/resume")
        async def resume_task_api(task_id: str, request: Request):
            """Resume a paused task."""
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            # NATS path: publish control event for gRPC server / nats_worker
            if self._nats_publisher is not None:
                try:
                    await self._nats_publisher.publish_event(
                        event_type="task_resumed",
                        task_id=task_id,
                    )
                    # Poll for resume to take effect (up to 2s)
                    orch = self.orchestrator
                    actual_status = None
                    if orch is not None:
                        for _ in range(20):  # 20 × 100ms = 2s
                            if task_id in orch.tasks:
                                task = orch.tasks[task_id]
                                actual_status = _status_str(task)
                                if actual_status == "in_progress":
                                    break
                            await asyncio.sleep(0.1)
                    if actual_status == "in_progress":
                        return JSONResponse(
                            {"success": True, "task_id": task_id, "status": "in_progress"}
                        )
                    if actual_status is not None:
                        return JSONResponse(
                            {
                                "success": False,
                                "task_id": task_id,
                                "error": f"Task not resumed (status: {actual_status})",
                            },
                            status_code=409,
                        )
                    # Task not in local Orchestrator — assume NATS path will handle it
                    return JSONResponse(
                        {
                            "success": True,
                            "task_id": task_id,
                            "status": "in_progress",
                            "pending": True,
                        }
                    )
                except Exception as e:
                    logger.warning("NATS resume publish failed: %s, falling back", e)

            orch = self.orchestrator
            if orch is None:
                return JSONResponse(
                    {"success": False, "error": "Orchestrator not available"},
                    status_code=503,
                )
            result = orch.resume_task(task_id)
            success = result if not asyncio.iscoroutine(result) else await result
            if success:
                self._record_event("task_resume", task_id=task_id)
                return JSONResponse({"success": True, "task_id": task_id, "status": "in_progress"})
            return JSONResponse(
                {"success": False, "task_id": task_id, "error": "Task not found or not resumable"},
                status_code=400,
            )

        @app.post("/dashboard/api/scheduler/jobs/{job_id}/trigger")
        async def trigger_job_api(job_id: str, request: Request):
            """Manually trigger a scheduled job."""
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            orch = self.orchestrator
            if orch is None or orch.scheduler is None:
                return JSONResponse(
                    {"success": False, "error": "Scheduler not available"},
                    status_code=503,
                )
            success = orch.scheduler.trigger_job(job_id)
            if success:
                self._record_event("scheduler_trigger", job_id=job_id)
                return JSONResponse({"success": True, "job_id": job_id})
            return JSONResponse(
                {"success": False, "job_id": job_id, "error": "Job not found"},
                status_code=404,
            )

        @app.post("/dashboard/api/tasks/flush-pending")
        async def flush_pending_api(request: Request):
            """Flush all tasks queued during the night window."""
            if (resp := self._check_auth(request, mutating=True)) is not None:
                return resp
            orch = self.orchestrator
            if orch is None:
                return JSONResponse(
                    {"success": False, "error": "Orchestrator not available"},
                    status_code=503,
                )
            count = orch.pending_task_count
            try:
                executed = await orch.flush_pending_tasks()
                self._record_event("flush_pending", count=count, executed=len(executed))
                return JSONResponse(
                    {"success": True, "pending_count": count, "executed": len(executed)}
                )
            except Exception as e:
                logger.error("flush_pending_tasks failed: %s", e, exc_info=True)
                return JSONResponse(
                    {"success": False, "error": f"Flush failed: {e}"},
                    status_code=500,
                )

        # ── Event Log Endpoint ─────────────────────────────────

        @app.get("/dashboard/api/events")
        async def events_api(
            request: Request,
            task_id: Optional[str] = None,  # noqa: UP045
            limit: int = 100,
            offset: int = 0,
        ):
            """Return recent event log entries with pagination.

            When the durable NATS history is available it is authoritative
            (newest first). The fallback merges the local event log with the
            in-process emitter's ring buffer: the union is **deduped** -- the
            NATS handler records the same event in both sources -- and
            ordered newest first by recorded timestamp, so ``offset`` keeps
            its meaning ("skip from the most recent") in both modes.

            Args:
                task_id: Optional filter by task ID.
                limit: Maximum events to return (default: 100, max: 500).
                offset: Number of events to skip from the most recent (default: 0).
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            limit = max(0, min(int(limit), 500))
            offset = max(0, int(offset))
            if self._nats_client is not None:
                try:
                    return JSONResponse(
                        await list_event_history(
                            self._nats_client,
                            task_id=task_id or "",
                            limit=limit,
                            offset=offset,
                        )
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                except EventHistoryUnavailableError:
                    pass
                except Exception as exc:
                    logger.warning(
                        "Durable event history failed (%s); falling back to local log",
                        exc,
                    )
            # Combine the local event log with the emitter's recent events.
            # Both sources carry the same NATS events, so dedupe the union;
            # their orders differ, so merge them into one newest-first list.
            all_events = list(self._event_log)
            if self.event_emitter is not None:
                all_events = _merge_event_sources(
                    self.event_emitter.get_recent_events(
                        task_id=task_id,
                        limit=500,
                    ),
                    all_events,
                )
            else:
                all_events = _merge_event_sources(all_events)
            if task_id:
                all_events = [e for e in all_events if e.get("task_id") == task_id]
            # Apply pagination
            paginated = all_events[offset : offset + limit]
            return JSONResponse(
                {
                    "available": True,
                    "events": paginated,
                    "total": len(all_events),
                    "offset": offset,
                    "limit": limit,
                }
            )

        # ── Workflow Replay Endpoint ─────────────────────────────

        @app.get("/dashboard/api/workflows/replays")
        async def workflow_replays_api(request: Request, limit: int = MAX_REPLAY_RUNS):
            """Return recent workflow runs reconstructed from step events.

            The product home page replays a run by stepping through this list;
            the grouping lives in ``dashboard/workflows.py`` so the same shape
            is testable without a browser. Durable NATS history wins; the
            in-memory log is the fallback for hosts without an event stream.
            """
            if (resp := self._check_auth(request)) is not None:
                return resp
            limit = max(1, min(int(limit), MAX_REPLAY_RUNS))
            events: list[dict[str, Any]] = []
            source = "local"
            if self._nats_client is not None:
                try:
                    history = await list_event_history(
                        self._nats_client, limit=500, offset=0
                    )
                except EventHistoryUnavailableError:
                    history = None
                except Exception as exc:
                    logger.warning(
                        "Durable workflow history failed (%s); falling back to local log",
                        exc,
                    )
                    history = None
                history_events = history.get("events") if isinstance(history, dict) else None
                if history_events:
                    events = list(history_events)
                    source = "nats"
            if not events:
                events = list(self._event_log)
                if self.event_emitter is not None:
                    events = _merge_event_sources(
                        self.event_emitter.get_recent_events(limit=500),
                        events,
                    )
                else:
                    events = _merge_event_sources(events)
            return JSONResponse(
                {
                    "available": True,
                    "source": source,
                    "events_scanned": len(events),
                    "runs": build_workflow_replays(events, max_runs=limit),
                }
            )

        # ── File Browser Endpoints ────────────────────────────────

        @app.get("/dashboard/api/repos")
        async def list_repos_api(request: Request):
            """List repositories available for file browsing."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            return JSONResponse(self._get_repos_data())

        @app.get("/dashboard/api/alerts")
        async def alerts_api(request: Request, limit: int = 100):
            """Return alert history from SQLite store."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            clamped = max(1, min(int(limit), 1000))
            return JSONResponse(
                {
                    "alerts": self._metrics.alert_store.get_recent(limit=clamped),
                    "active": self._metrics.alert_store.get_active(),
                }
            )

        @app.get("/metrics")
        async def prometheus_metrics(request: Request):
            """Prometheus exposition endpoint."""
            # ponytail: F62 — every other route gates on _check_auth; /metrics
            # didn't, leaking task/worker/error metrics (incl. worker ids) to
            # unauthenticated clients when the dashboard is network-exposed.
            if (resp := self._check_auth(request)) is not None:
                return resp
            return Response(
                content=self._metrics.generate_prometheus(),
                media_type="text/plain; version=0.0.4; charset=utf-8",
            )

        @app.get("/dashboard/api/trend")
        async def trend_api(request: Request, minutes: int = 60):
            """Return trend samples for the last N minutes from SQLite."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            minutes = max(1, min(minutes, 1440))  # clamp 1-1440min (24h)
            samples = self._metrics.get_trend(minutes)
            return JSONResponse(
                {
                    "trend": [
                        {
                            "timestamp": s.timestamp,
                            "events_per_minute": s.events_per_minute,
                            "avg_duration_ms": s.avg_duration_ms,
                            "error_rate": s.error_rate,
                            "cluster_utilization": s.cluster_utilization,
                        }
                        for s in samples
                    ],
                    "minutes": minutes,
                }
            )

        @app.get("/dashboard/api/repos/{repo_id}/tree")
        async def repo_tree_api(repo_id: str, request: Request, path: str = ""):
            """List directory contents within a repository."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            result = self._list_directory(repo_id, path)
            if result is None:
                return JSONResponse(
                    {"error": "Repository not found", "repo_id": repo_id},
                    status_code=404,
                )
            if "error" in result:
                return JSONResponse(result, status_code=400)
            return JSONResponse(result)

        @app.get("/dashboard/api/repos/{repo_id}/file")
        async def repo_file_api(repo_id: str, request: Request, path: str = ""):
            """Read file content from a repository."""
            if (resp := self._check_auth(request)) is not None:
                return resp
            if not path:
                return JSONResponse(
                    {"error": "path query parameter is required"},
                    status_code=400,
                )
            result = self._read_file(repo_id, path)
            if result is None:
                return JSONResponse(
                    {"error": "Repository not found", "repo_id": repo_id},
                    status_code=404,
                )
            if "error" in result:
                status_code = 404 if "not found" in result["error"].lower() else 400
                return JSONResponse(result, status_code=status_code)
            return JSONResponse(result)

    # ── Data Collection Methods ──────────────────────────────────

    # ── File Browser Helpers ─────────────────────────────────────

    _repos_cache: dict[str, str] | None = None

    def _get_repos_data(self) -> dict:
        """Return list of repositories available for file browsing."""
        repos = self._resolve_repos()
        result = []
        for repo_id, local_path in repos.items():
            p = pathlib.Path(local_path)
            result.append(
                {
                    "repo_id": repo_id,
                    "local_path": local_path,
                    "exists": p.is_dir(),
                }
            )
        return {"available": True, "repos": result, "total": len(result)}

    def _resolve_repos(self) -> dict[str, str]:
        """Resolve repo_id -> local_path mapping.

        Sources (in priority order):
        1. UC_REPOS env var — comma-separated repo_id=path pairs.
        2. Orchestrator config project_path as "default" repo.
        """
        if self._repos_cache is not None:
            return self._repos_cache

        repos: dict[str, str] = {}

        # UC_REPOS env var (repo_id=path,repo_id=path)
        env_repos = os.environ.get("UC_REPOS", "")
        if env_repos:
            for pair in env_repos.split(","):
                pair = pair.strip()
                if "=" in pair:
                    rid, rpath = pair.split("=", 1)
                    repos[rid.strip()] = rpath.strip()

        # Fallback: use project_path from orchestrator config
        if not repos:
            orch = self.orchestrator
            if orch is not None:
                project_path = getattr(getattr(orch, "config", None), "project_path", None)
                if project_path:
                    repos["default"] = project_path

        self._repos_cache = repos
        return repos

    @staticmethod
    def _safe_path(base_dir: str, sub_path: str) -> pathlib.Path | None:
        """Resolve sub_path under base_dir with path traversal protection.

        Returns None if the resolved path escapes base_dir or traverses hidden
        / sensitive directories such as ``.git`` or ``.env``.
        """
        base = pathlib.Path(base_dir).resolve()
        if not sub_path:
            return base
        candidate = pathlib.Path(sub_path)
        if candidate.is_absolute():
            return None
        target = (base / candidate).resolve()
        if not target.is_relative_to(base):
            return None
        rel = target.relative_to(base)
        for part in rel.parts:
            if part.startswith(".") or part in ("__pycache__", "node_modules", "target"):
                return None
        return target

    def _list_directory(self, repo_id: str, sub_path: str) -> dict | None:
        """List directory contents for a repository.

        Returns None if repo not found, dict with 'error' on failure.
        """
        repos = self._resolve_repos()
        if repo_id not in repos:
            return None

        local_path = repos[repo_id]
        base_resolved = pathlib.Path(local_path).resolve()
        safe = self._safe_path(local_path, sub_path)
        if safe is None:
            return {"error": "Path traversal denied"}
        if not safe.is_dir():
            return {"error": f"Not a directory: {sub_path!r}"}

        entries = []
        try:
            for item in sorted(safe.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                name = item.name
                skip = ("__pycache__", "node_modules", "target", ".git")
                if name.startswith(".") or name in skip:
                    continue
                try:
                    resolved_item = item.resolve()
                    if not resolved_item.is_relative_to(base_resolved):
                        continue
                    stat = resolved_item.stat()
                except OSError:
                    continue
                rel = str(item.relative_to(base_resolved))
                entries.append(
                    {
                        "name": name,
                        "path": rel,
                        "type": "directory" if resolved_item.is_dir() else "file",
                        "size": stat.st_size if resolved_item.is_file() else 0,
                    }
                )
        except PermissionError:
            return {"error": "Permission denied"}

        return {
            "repo_id": repo_id,
            "path": sub_path,
            "entries": entries,
            "total": len(entries),
        }

    def _read_file(self, repo_id: str, file_path: str) -> dict | None:
        """Read file content from a repository.

        Returns None if repo not found, dict with 'error' on failure.
        """
        repos = self._resolve_repos()
        if repo_id not in repos:
            return None

        local_path = repos[repo_id]
        safe = self._safe_path(local_path, file_path)
        if safe is None:
            return {"error": "Path traversal denied"}
        if not safe.is_file():
            return {"error": f"File not found: {file_path!r}"}

        max_content = 102400  # 100KB
        try:
            file_size = safe.stat().st_size
            with safe.open("rb") as handle:
                raw = handle.read(max_content + 1)
        except PermissionError:
            return {"error": "Permission denied"}
        except OSError as e:
            return {"error": f"Read error: {e}"}

        # Binary check: null bytes in first 8KB
        if b"\x00" in raw[:8192]:
            return {
                "repo_id": repo_id,
                "path": file_path,
                "binary": True,
                "size": file_size,
            }

        truncated = len(raw) > max_content
        sample = raw[:max_content]

        # Decode text
        try:
            text = sample.decode("utf-8", errors="replace" if truncated else "strict")
        except UnicodeDecodeError:
            try:
                text = sample.decode("latin-1")
            except UnicodeDecodeError:
                return {
                    "repo_id": repo_id,
                    "path": file_path,
                    "binary": True,
                    "size": file_size,
                }

        # Guess language from extension
        suffix = safe.suffix.lstrip(".")
        lang_map = {
            "py": "python",
            "rs": "rust",
            "ts": "typescript",
            "tsx": "typescript",
            "js": "javascript",
            "jsx": "javascript",
            "go": "go",
            "java": "java",
            "rb": "ruby",
            "cpp": "cpp",
            "c": "c",
            "h": "c",
            "hpp": "cpp",
            "cs": "csharp",
            "swift": "swift",
            "kt": "kotlin",
            "scala": "scala",
            "sh": "bash",
            "bash": "bash",
            "zsh": "bash",
            "sql": "sql",
            "html": "html",
            "css": "css",
            "scss": "scss",
            "json": "json",
            "yaml": "yaml",
            "yml": "yaml",
            "toml": "toml",
            "xml": "xml",
            "md": "markdown",
            "proto": "protobuf",
            "dockerfile": "dockerfile",
            "tf": "hcl",
            "hcl": "hcl",
        }
        language = lang_map.get(suffix, "")
        basename = safe.name.lower()
        if basename in ("makefile", "gnumakefile"):
            language = "makefile"
        elif basename == "dockerfile":
            language = "dockerfile"

        return {
            "repo_id": repo_id,
            "path": file_path,
            "binary": False,
            "size": file_size,
            "content": text,
            "language": language,
            "truncated": truncated,
            "lines": text.count("\n") + 1,
        }

    def _record_event(
        self,
        event_type: str,
        **details: Any,
    ) -> None:
        """Append an event to the in-memory event log.

        Produces TaskEvent-compatible format for consistency with
        TaskEventEmitter events: {timestamp, type, task_id, data}.

        Args:
            event_type: Type of event (e.g., task_pause, task_submit).
            **details: Additional event details. If task_id is present in
                details, it is promoted to the top-level task_id field.
        """
        task_id = details.pop("task_id", "")
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "type": event_type,
            "task_id": task_id,
            "data": details,
        }
        self._event_log.appendleft(event)
        self._metrics.record_event(event_type, details)

    def _get_health_data(self) -> dict:
        """Collect engine health data.

        Returns a dict with overall status and per-component details.
        Falls back gracefully if the engine is unavailable.
        """
        orch = self.orchestrator
        if orch is None:
            snapshot = self._dashboard_snapshot or {}
            health = snapshot.get("health")
            if isinstance(health, dict):
                return {
                    **health,
                    "components": health.get("components", []),
                }
            return {
                "available": False,
                "status": "unavailable",
                "components": [],
            }
        if orch.engine is None:
            return {
                "available": False,
                "status": "unavailable",
                "components": [],
            }

        try:
            health = orch.engine.health()
            components = []
            for comp in health.components:
                components.append(
                    {
                        "name": comp.name,
                        "status": comp.status,
                        "details": comp.details,
                    }
                )
            return {
                "available": True,
                "status": health.status,
                "version": health.version,
                "uptime_seconds": health.uptime_seconds,
                "components": components,
            }
        except Exception as e:
            logger.warning("Failed to get engine health: %s", e)
            return {
                "available": False,
                "status": "error",
                "error": str(e),
                "components": [],
            }

    def _get_workers_data(self) -> dict:
        """Collect worker list data.

        Returns a dict with worker info and heartbeat status.
        """
        orch = self.orchestrator
        if orch is None:
            snapshot = self._dashboard_snapshot or {}
            workers = snapshot.get("workers")
            if isinstance(workers, dict):
                return dict(workers)
            return {"available": False, "workers": []}

        heartbeat_timeout = orch.config.heartbeat_timeout_seconds if orch.config else 60
        workers = []
        for wid, w in orch.workers.items():
            now = datetime.now(timezone.utc)
            heartbeat_age = (now - w.last_heartbeat).total_seconds()
            workers.append(
                {
                    "id": w.id,
                    "capabilities": w.capabilities,
                    "current_load": w.current_load,
                    "max_capacity": w.max_capacity,
                    "load_percent": (
                        round(w.current_load / w.max_capacity * 100) if w.max_capacity > 0 else 0
                    ),
                    "last_heartbeat": w.last_heartbeat.isoformat(),
                    "heartbeat_age_seconds": round(heartbeat_age, 1),
                    "heartbeat_stale": heartbeat_age > heartbeat_timeout,
                    "is_available": w.is_available,
                }
            )

        return {
            "available": True,
            "workers": workers,
            "total": len(workers),
            "available_count": sum(1 for w in workers if w["is_available"]),
        }

    def _get_tasks_data(self) -> dict:
        """Collect task status data.

        Returns a dict with active tasks and status counts.
        """
        orch = self.orchestrator
        if orch is None:
            snapshot = self._dashboard_snapshot or {}
            tasks = snapshot.get("tasks")
            if isinstance(tasks, dict):
                return dict(tasks)
            return {"available": False, "tasks": [], "status_counts": {}}

        tasks = []
        status_counts: dict[str, int] = {}
        for tid, t in orch.tasks.items():
            status_val = _status_str(t)
            status_counts[status_val] = status_counts.get(status_val, 0) + 1
            tasks.append(
                {
                    "id": t.id,
                    "description": t.description,
                    "status": status_val,
                    "project_id": t.project_id,
                    "subtask_count": len(t.subtasks),
                    "subtasks": [
                        {
                            "id": st.id,
                            "description": st.description,
                            "status": _status_str(st),
                            "depends_on": st.depends_on,
                        }
                        for st in t.subtasks
                    ],
                    "created_at": t.created_at.isoformat(),
                    "updated_at": t.updated_at.isoformat(),
                }
            )

        pending_count = orch.pending_task_count if hasattr(orch, "pending_task_count") else 0

        return {
            "available": True,
            "tasks": tasks,
            "total": len(tasks),
            "status_counts": status_counts,
            "pending_task_count": pending_count,
        }

    def _get_scheduler_data(self) -> dict:
        """Collect scheduler status data.

        Returns a dict with scheduler running state, night window,
        registered jobs, and recent execution history.
        Falls back gracefully if no scheduler is configured.
        """
        orch = self.orchestrator
        if orch is None:
            snapshot = self._dashboard_snapshot or {}
            scheduler = snapshot.get("scheduler")
            if isinstance(scheduler, dict):
                return dict(scheduler)
            return {"available": False}
        if orch.scheduler is None:
            return {"available": False}

        scheduler = orch.scheduler
        try:
            is_running = scheduler.is_running()
        except Exception:
            is_running = False

        # Night window status
        night_window = {
            "active": getattr(orch, "_night_window_active", False),
        }

        # Registered jobs
        jobs = []
        try:
            for job in scheduler.list_jobs():
                job_data = {
                    "id": str(getattr(job, "id", "")),
                    "description": getattr(job, "description", ""),
                    "project_id": getattr(job, "project_id", None),
                    "enabled": getattr(job, "enabled", True),
                }
                cron = getattr(job, "cron_expression", None)
                execute_after = getattr(job, "execute_after", None)
                if cron:
                    job_data["cron_expression"] = cron
                if execute_after:
                    job_data["execute_after"] = str(execute_after)
                jobs.append(job_data)
        except Exception as e:
            logger.warning("Failed to list scheduler jobs: %s", e)

        # Execution history (most recent across all jobs, limited)
        execution_history = []
        try:
            for job in jobs[:10]:
                job_id = job["id"]
                for hist in scheduler.get_execution_history(job_id, limit=5):
                    execution_history.append(
                        {
                            "task_id": job_id,
                            # PyExecutionHistory getters return str / Optional[str];
                            # serialize None as JSON null (str(None) == "None"
                            # previously leaked into completed_at when unset).
                            "started_at": getattr(hist, "started_at", None),
                            "completed_at": getattr(hist, "completed_at", None),
                            "status": getattr(hist, "status", None),
                            "result_summary": getattr(hist, "result_summary", None),
                        }
                    )
        except Exception as e:
            logger.warning("Failed to get execution history: %s", e)

        # Sort by started_at descending, keep top 20
        execution_history.sort(key=lambda x: x.get("started_at") or "", reverse=True)
        execution_history = execution_history[:20]

        return {
            "available": True,
            "is_running": is_running,
            "night_window": night_window,
            "jobs": jobs,
            "job_count": len(jobs),
            "execution_history": execution_history,
        }

    def _get_full_snapshot(self) -> dict:
        """Collect a full state snapshot for SSE push.

        Aggregates all panel data into a single dict for efficient
        transmission to the browser.
        """
        health = self._get_health_data()
        workers = self._get_workers_data()
        # Update metrics with current system state before snapshotting
        self._update_system_metrics(health, workers)
        metrics_snap = self._metrics.snapshot()
        # Check alert conditions — returns (new_alerts, resolved_types)
        new_alerts, resolved_types = self._metrics.check_alerts(metrics_snap)
        result = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "health": health,
            "workers": workers,
            "tasks": self._get_tasks_data(),
            "scheduler": self._get_scheduler_data(),
            "events": list(self._event_log),
            "metrics": self._metrics_to_dict(metrics_snap),
        }
        # Attach alert events for SSE push
        if new_alerts:
            result["alert_events"] = [
                {
                    "type": "alert_triggered",
                    "alert_type": a.alert_type,
                    "message": a.message,
                    "severity": a.severity,
                    "timestamp": a.timestamp,
                }
                for a in new_alerts
            ]
        # Attach resolved alert types for SSE push
        if resolved_types:
            result["alert_resolved"] = resolved_types
        return result

    def _update_system_metrics(self, health: dict, workers: dict) -> None:
        """Push current system state into MetricsAggregator before snapshot."""
        # Cluster utilization from workers
        cluster_pct = 0.0
        avg_hb = 0.0
        if workers.get("available"):
            ws = workers.get("workers", [])
            total_load = sum(w.get("current_load", 0) for w in ws)
            total_cap = sum(w.get("max_capacity", 0) for w in ws)
            cluster_pct = (total_load / total_cap * 100) if total_cap > 0 else 0.0
            hb_ages = [w.get("heartbeat_age_seconds", 0) for w in ws]
            avg_hb = sum(hb_ages) / len(hb_ages) if hb_ages else 0.0

        self._metrics.update_system_state(
            rate_limiter_remaining=1.0,
            cluster_utilization_pct=cluster_pct,
            avg_heartbeat_age=avg_hb,
        )

    @staticmethod
    def _metrics_to_dict(snap: MetricsSnapshot) -> dict:  # noqa: F821
        """Convert a MetricsSnapshot dataclass to a JSON-serializable dict."""
        import dataclasses

        return dataclasses.asdict(snap)

    # ── Server Lifecycle ─────────────────────────────────────────

    def start(self, host: str = "0.0.0.0", port: int = 8080) -> None:
        """Start the dashboard server in a background thread.

        If a NATS client is configured, subscribes to ``uc.task.event``
        for real-time event streaming from the independent NATS consumer.

        Args:
            host: Bind address (default: "0.0.0.0").
            port: Bind port (default: 8080).
        """
        if self._thread is not None and self._thread.is_alive():
            logger.warning("Dashboard is already running")
            return

        # Register NATS startup/shutdown hooks BEFORE launching uvicorn so
        # startup cannot race past hook registration.
        self._subscribe_nats_events()

        config = uvicorn.Config(
            app=self._app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(config)

        def _run():
            try:
                self._server.run()
            except Exception as e:
                logger.error("Dashboard server error: %s", e)

        self._thread = threading.Thread(target=_run, daemon=True, name="dashboard")
        self._thread.start()
        logger.info("Dashboard started on http://%s:%d/dashboard/", host, port)

    def _next_sse_event_id(self) -> str:
        """Allocate a DashboardApp-wide monotonic SSE event id."""

        self._sse_event_seq += 1
        return str(self._sse_event_seq)

    def _subscribe_sse(self) -> asyncio.Queue[dict[str, Any]]:
        """F63: register an SSE client; returns its own event queue.

        Bounded (1000) so a stalled client can't grow memory without limit;
        _handle_nats_event drops into-full queues per client.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self._sse_subscribers.add(queue)
        return queue

    def _unsubscribe_sse(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._sse_subscribers.discard(queue)

    async def _connect_and_subscribe_nats(self) -> None:
        """Connect (if given a URL) and subscribe to dashboard NATS data.

        ponytail: F58 — runs as the FastAPI startup hook, i.e. ON uvicorn's
        event loop. The old code connected on a throwaway loop and closed
        it, killing nats-py's reader/ping tasks — the carried-over client
        then never delivered a single message while startup logged
        "Connected to NATS". Connecting here keeps the transport bound to
        the loop that actually runs the subscription.

        Startup races (nats container not yet accepting when the dashboard
        boots, e.g. after a docker-daemon restart where depends_on ordering
        does not apply) previously degraded the dashboard to snapshot-only
        FOREVER. On failure a bounded retry task keeps trying on this same
        server loop; once connected, nats-py's own reconnect handles
        subsequent broker outages.
        """
        created_publisher = False
        if self._nats_client is None:
            if not self._nats_url:
                logger.debug("No NATS client/URL configured, skipping event subscription")
                return
            try:
                self._nats_client = await self._connect_nats_once()
                self._owns_nats_client = True
                logger.info(
                    "Dashboard connected to NATS at %s (on server loop)",
                    self._nats_url,
                )
                # ponytail: F58 — a publisher was requested implicitly
                # (from_env passes the URL with no publisher): create it from
                # the loop-bound client so REST publishes aren't bound to a
                # dead loop either. Handlers seeing None until now used the
                # documented direct-call fallback.
                if self._nats_publisher is None:
                    from ultimate_agents.nats_worker import NatsPublisher

                    self._nats_publisher = NatsPublisher(self._nats_client)
                    created_publisher = True
            except Exception:
                logger.warning(
                    "Dashboard failed to connect to NATS at %s; "
                    "retrying in background (snapshot-only until it succeeds)",
                    self._nats_url,
                    exc_info=True,
                )
                self._nats_client = None
                self._spawn_nats_connect_retry()
                return
        try:
            await self._subscribe_nats_subjects()
        except Exception:
            logger.warning(
                "Failed to subscribe to dashboard NATS subjects",
                exc_info=True,
            )
            if self._owns_nats_client and self._nats_client is not None:
                client = self._nats_client
                self._nats_client = None
                self._owns_nats_client = False
                if created_publisher:
                    self._nats_publisher = None
                close = getattr(client, "close", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:
                        logger.debug("NATS client close after failed subscribe", exc_info=True)
                self._spawn_nats_connect_retry()

    async def _connect_nats_once(self):
        """Single NATS connect attempt with unbounded runtime reconnects."""
        import nats as nats_lib

        client = await asyncio.wait_for(
            nats_lib.connect(
                self._nats_url,
                connect_timeout=5.0,
                max_reconnect_attempts=-1,
                reconnect_time_wait=2,
            ),
            timeout=6.0,
        )
        # Force a real round-trip so lazy-connect failures surface now.
        await asyncio.wait_for(client.flush(), timeout=5.0)
        return client

    async def _retry_connect_once(self) -> bool:
        """One retry attempt: connect **and** subscribe before claiming success.

        A connect that succeeds but cannot subscribe must not leave the dashboard
        half-attached: with ``_nats_client`` set nothing would retry again, and the
        exception would only surface as a "task exception was never retrieved"
        warning at GC -- while the dashboard silently stops receiving events. So a
        failed subscription drops the client (and closes it) and reports failure, so
        the loop keeps trying.
        """
        client = await self._connect_nats_once()
        self._nats_client = client
        self._owns_nats_client = True
        created_publisher = False
        try:
            if self._nats_publisher is None:
                from ultimate_agents.nats_worker import NatsPublisher

                self._nats_publisher = NatsPublisher(self._nats_client)
                created_publisher = True
            await self._subscribe_nats_subjects()
        except Exception:
            logger.warning(
                "Dashboard connected to NATS but could not subscribe; retrying",
                exc_info=True,
            )
            self._nats_client = None
            self._owns_nats_client = False
            if created_publisher:
                # A publisher bound to the client we just dropped would keep
                # publishing into a closed connection on the next attempt.
                self._nats_publisher = None
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    logger.debug("NATS client close after failed subscribe", exc_info=True)
            return False
        return True

    def _spawn_nats_connect_retry(self) -> None:
        """Retry the initial NATS connection until it succeeds.

        Runs on the server's event loop (started from a startup-hook
        context). Stops after a successful connect **and** subscribe; the
        client's own reconnect callbacks take over from there. If the loop
        dies for any other reason the exception is logged instead of being
        dropped with the task.
        """
        if self._nats_retry_task is not None and not self._nats_retry_task.done():
            return

        async def _retry_loop() -> None:
            attempt = 0
            while self._nats_client is None:
                attempt += 1
                await asyncio.sleep(10.0)
                try:
                    connected = await self._retry_connect_once()
                except Exception:
                    logger.debug(
                        "NATS connect retry %d failed (will keep retrying)",
                        attempt,
                        exc_info=True,
                    )
                    continue
                if not connected:
                    continue
                logger.info(
                    "Dashboard connected to NATS at %s after %d retr%s",
                    self._nats_url,
                    attempt,
                    "y" if attempt == 1 else "ies",
                )
                return

        task = asyncio.create_task(_retry_loop())

        def _log_death(completed: asyncio.Task[None]) -> None:
            if completed.cancelled():
                return
            error = completed.exception()
            if error is not None:
                logger.warning("Dashboard NATS retry loop stopped: %s", error, exc_info=error)

        task.add_done_callback(_log_death)
        self._nats_retry_task = task

    async def _subscribe_nats_subjects(self) -> None:
        """Subscribe to the dashboard NATS subjects on the current client."""
        if self._nats_client is None:
            return
        # The governance bridge shares this connection: attach it here so both
        # the first-connect path and the background retry path arm it.
        if getattr(self, "_governance_client", None) is not None:
            self._governance_client.attach(self._nats_client)

        sub = await self._nats_client.subscribe(
            NATS_SUBJECT_TASK_EVENT,
            cb=self._handle_nats_event,
        )
        self._nats_subscriptions.append(sub)
        logger.info("Dashboard subscribed to %s", NATS_SUBJECT_TASK_EVENT)
        snapshot_sub = await self._nats_client.subscribe(
            NATS_SUBJECT_DASHBOARD_SNAPSHOT,
            cb=self._handle_dashboard_snapshot,
        )
        self._nats_subscriptions.append(snapshot_sub)
        logger.info(
            "Dashboard subscribed to %s",
            NATS_SUBJECT_DASHBOARD_SNAPSHOT,
        )

    async def _close_owned_nats(self) -> None:
        """Drain + close a client this app connected itself (shutdown hook)."""
        if self._nats_retry_task is not None:
            self._nats_retry_task.cancel()
            try:
                await self._nats_retry_task
            except (asyncio.CancelledError, Exception):
                pass
            self._nats_retry_task = None
        if self._owns_nats_client and self._nats_client is not None:
            try:
                await self._nats_client.drain()
            except Exception:
                logger.debug("NATS drain failed (ignoring)", exc_info=True)
            # A publisher wrapping the client we just drained would keep publishing
            # into a closed connection -- and the retry path only creates a publisher
            # when there is none, so it would never be replaced either.
            dropped = self._nats_client
            publisher = self._nats_publisher
            if publisher is not None and getattr(publisher, "_nc", None) is dropped:
                self._nats_publisher = None
            self._nats_client = None
            self._owns_nats_client = False

    def _subscribe_nats_events(self) -> None:
        """Register FastAPI startup/shutdown hooks for NATS connect+subscribe.

        Uses FastAPI's ``@app.on_event`` so both run on uvicorn's event loop
        (F58 — the client must be bound to the loop that subscribes).
        """
        if self._nats_client is None and not self._nats_url:
            logger.debug("No NATS client/URL configured, skipping event subscription")
            return
        self._app.on_event("startup")(self._connect_and_subscribe_nats)
        self._app.on_event("shutdown")(self._close_owned_nats)

    async def _handle_nats_event(self, msg: Any) -> None:
        """Handle a NATS ``uc.task.event`` message.

        Parses the JSON payload and pushes it into the NATS event queue
        for the SSE stream to pick up.
        """
        try:
            payload = json.loads(msg.data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError) as e:
            logger.warning("Invalid NATS event payload: %s", e)
            return
        if not isinstance(payload, dict):
            logger.warning(
                "Ignoring non-object NATS event payload of type %s",
                type(payload).__name__,
            )
            return

        # Normalize to TaskEvent format
        event_dict: dict[str, Any] = {
            "timestamp": payload.get("timestamp", datetime.now(timezone.utc).isoformat()),
            "type": payload.get("type", "unknown"),
            "task_id": payload.get("task_id", ""),
        }
        if payload.get("subtask_id"):
            event_dict["subtask_id"] = payload.get("subtask_id")
        if payload.get("data"):
            event_dict["data"] = payload.get("data")

        # ponytail: F63 — record + fan out exactly ONCE per event. Previously
        # the event went into one shared queue that every SSE client raced to
        # drain (multi-tab dashboards each saw a random subset), and the
        # event-log/metrics recording lived in the client loop — so with zero
        # clients attached, REST /events and metrics lost events entirely.
        self._event_log.appendleft(event_dict)
        if self.event_emitter is not None:
            self.event_emitter._recent.append(event_dict)
        self._metrics.record_event(
            event_dict.get("type", ""),
            event_dict.get("data", {}),
        )
        for q in list(self._sse_subscribers):
            try:
                q.put_nowait(event_dict)
            except asyncio.QueueFull:
                # Per-client backpressure: a stalled client drops events but
                # no longer starves the others (old shared-queue behavior).
                logger.warning(
                    "SSE client queue full, dropping event: %s",
                    event_dict.get("type"),
                )

    async def _handle_dashboard_snapshot(self, msg: Any) -> None:
        """Cache the latest snapshot from the independent nats-worker.

        The dashboard container intentionally runs without a full
        Orchestrator instance.  nats-worker already publishes the canonical
        health/worker/task/scheduler view, so consuming that stream keeps the
        REST and SSE fallback paths consistent with DashboardService gRPC.
        """
        try:
            payload = json.loads(msg.data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError) as e:
            logger.warning("Invalid NATS dashboard snapshot payload: %s", e)
            return
        if isinstance(payload, dict):
            self._dashboard_snapshot = payload

    def stop(self) -> None:
        """Stop the dashboard server gracefully.

        Unsubscribes from NATS event streams and shuts down the FastAPI server.
        """
        if self._stopped:
            return
        self._stopped = True

        # Clear NATS subscriptions. The actual unsubscribe calls are async
        # and the event loop may be shutting down; since the NATS client
        # will be drained/closed separately, clearing the references is
        # sufficient for cleanup.
        self._nats_subscriptions.clear()

        if self._server is not None:
            self._server.should_exit = True
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._metrics.close()
        logger.info("Dashboard stopped")

    # ── Factory Methods ─────────────────────────────────────────────

    @classmethod
    def from_env(
        cls,
        orchestrator: Any,
        nats_publisher: Any = None,
    ) -> DashboardApp:
        """Create a DashboardApp with NATS client from environment variables.

        If ``UC_NATS_URL`` is set, connects to NATS and creates both
        a NatsPublisher and a raw NATS client for event subscription.
        If not set, creates the Dashboard without NATS (legacy mode).

        Args:
            orchestrator: The Orchestrator instance to monitor.
            nats_publisher: Optional pre-created NatsPublisher. If None
                and UC_NATS_URL is set, one will be created.

        Returns:
            A DashboardApp instance, optionally with NATS integration.

        Note:
            The NATS connection is established synchronously in this
            factory method. For async initialization, connect to NATS
            separately and pass the client to the constructor directly.
        """
        nats_url = os.environ.get("UC_NATS_URL", "")

        if not nats_url:
            logger.info("UC_NATS_URL not set, Dashboard running without NATS")
            return cls(orchestrator, nats_publisher=nats_publisher)

        # ponytail: F58 — DO NOT connect here. The old code connected on a
        # throwaway event loop and closed it, killing nats-py's reader/ping
        # tasks — the carried-over client then never delivered a message
        # (subscription) or published reliably, while startup logged
        # "Connected to NATS". Pass the URL instead; the app connects on its
        # own (uvicorn) event loop in the startup hook, and creates the
        # NatsPublisher from that loop-bound client there too.
        return cls(
            orchestrator,
            nats_publisher=nats_publisher,
            nats_url=nats_url,
        )
