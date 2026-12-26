"""Username/password login and signed browser sessions for the dashboard.

The dashboard has two distinct authenticators:

* **Operators** sign in with ``DASHBOARD_USERNAME`` / ``DASHBOARD_PASSWORD``.
  A successful login receives a short-lived HMAC-signed ``access_token`` that
  the browser presents to Dashboard REST/SSE routes, plus the static
  ``UC_DASHBOARD_TOKEN`` needed by the separately deployed Rust gRPC-Web
  Gateway (returned only after the credentials verify).
* **Service clients** keep using the static ``DASHBOARD_PASSWORD`` or
  ``UC_DASHBOARD_TOKEN`` as a Bearer token, exactly as before. The legacy
  precedence (``DASHBOARD_PASSWORD`` over ``UC_DASHBOARD_TOKEN``) is preserved.

No plaintext password is embedded in a session token. Sessions are stateless
and survive a dashboard restart as long as the configured credentials do not
change; rotating the password or username invalidates every issued session.
When ``UC_DASHBOARD_TOKEN`` is unset, the login password falls back to it so
existing token-only deployments get the username/password form immediately.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from collections.abc import Mapping

TOKEN_PREFIX = "ucs1"
DEFAULT_USERNAME = "admin"
DEFAULT_SESSION_TTL_SECONDS = 12 * 60 * 60
MIN_SESSION_TTL_SECONDS = 5 * 60
MAX_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_USERNAME_LENGTH = 256
MAX_PASSWORD_LENGTH = 4096

_SIGNING_CONTEXT = b"ultimateagents.dashboard.session.v1"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes | None:
    if not text or len(text) > 4096:
        return None
    try:
        raw = text.encode("ascii")
        padded = raw + b"=" * (-len(raw) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return None


def _constant_time_text_match(provided: str, expected: str) -> bool:
    """Compare two strings without leaking their lengths through timing."""
    try:
        provided_digest = hashlib.sha256(provided.encode("utf-8")).digest()
    except UnicodeEncodeError:
        provided_digest = b""
    try:
        expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    except UnicodeEncodeError:
        expected_digest = b""
    return hmac.compare_digest(provided_digest, expected_digest)


def _parse_ttl(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return DEFAULT_SESSION_TTL_SECONDS
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_SESSION_TTL_SECONDS
    return max(MIN_SESSION_TTL_SECONDS, min(MAX_SESSION_TTL_SECONDS, value))


class DashboardLogin:
    """Credential verifier and signed-session issuer for one dashboard account."""

    def __init__(
        self,
        *,
        username: str,
        password: str,
        gateway_token: str | None,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
        signing_secret: str | None = None,
    ) -> None:
        self.username = username
        self._password = password
        self.gateway_token = gateway_token or None
        self.session_ttl_seconds = session_ttl_seconds
        key_material = (signing_secret or password).encode("utf-8")
        self._signing_key = hmac.new(key_material, _SIGNING_CONTEXT, hashlib.sha256).digest()

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> DashboardLogin | None:
        env = os.environ if environ is None else environ
        password = str(env.get("DASHBOARD_PASSWORD") or env.get("UC_DASHBOARD_TOKEN") or "").strip()
        if not password:
            return None
        username = (
            str(env.get("DASHBOARD_USERNAME") or env.get("UC_DASHBOARD_USERNAME") or "").strip()
            or DEFAULT_USERNAME
        )
        gateway_token = str(env.get("UC_DASHBOARD_TOKEN") or "").strip() or None
        signing_secret = str(env.get("DASHBOARD_SESSION_SECRET") or "").strip() or None
        return cls(
            username=username,
            password=password,
            gateway_token=gateway_token,
            session_ttl_seconds=_parse_ttl(env.get("DASHBOARD_SESSION_TTL_SECONDS")),
            signing_secret=signing_secret,
        )

    def verify_credentials(self, username: object, password: object) -> bool:
        """Constant-time credential check; both factors are always evaluated."""
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        user_ok = _constant_time_text_match(username.strip(), self.username)
        password_ok = _constant_time_text_match(password, self._password)
        return bool(user_ok and password_ok)

    def issue_session(self, *, now: float | None = None) -> tuple[str, int]:
        issued_at = int(time.time() if now is None else now)
        expires_at = issued_at + self.session_ttl_seconds
        payload = {
            "v": 1,
            "sub": self.username,
            "iat": issued_at,
            "exp": expires_at,
        }
        encoded = _b64url_encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        signing_input = f"{TOKEN_PREFIX}.{encoded}".encode("ascii")
        signature = hmac.new(self._signing_key, signing_input, hashlib.sha256).digest()
        return f"{TOKEN_PREFIX}.{encoded}.{_b64url_encode(signature)}", int(expires_at)

    def verify_session(self, token: object, *, now: float | None = None) -> str | None:
        """Return the authenticated subject for a valid, unexpired session."""
        if not isinstance(token, str) or len(token) > 4096:
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
            return None
        signature = _b64url_decode(parts[2])
        if signature is None or len(signature) != hashlib.sha256().digest_size:
            return None
        signing_input = f"{TOKEN_PREFIX}.{parts[1]}".encode()
        expected_signature = hmac.new(self._signing_key, signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected_signature):
            return None
        payload_bytes = _b64url_decode(parts[1])
        if payload_bytes is None:
            return None
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("v") != 1:
            return None
        subject = payload.get("sub")
        issued_at = payload.get("iat")
        expires_at = payload.get("exp")
        if (
            not isinstance(subject, str)
            or isinstance(issued_at, bool)
            or not isinstance(issued_at, int)
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
        ):
            return None
        current = int(time.time() if now is None else now)
        if expires_at <= current or issued_at > current + 60:
            return None
        if expires_at - issued_at != self.session_ttl_seconds:
            return None
        if not _constant_time_text_match(subject, self.username):
            return None
        return subject

    def login(
        self, username: object, password: object, *, now: float | None = None
    ) -> dict[str, object] | None:
        """Return the browser session payload after a valid username/password login."""
        if not self.verify_credentials(username, password):
            return None
        access_token, expires_at = self.issue_session(now=now)
        return {
            "authenticated": True,
            "username": self.username,
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": self.session_ttl_seconds,
            "expires_at": expires_at,
            "gateway_access_token": self.gateway_token,
        }
