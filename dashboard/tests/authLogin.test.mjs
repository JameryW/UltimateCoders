import assert from "node:assert/strict";
import { test } from "node:test";
import {
  fetchAuthStatus,
  loginWithCredentials,
  parseAuthStatus,
  parseLoginResponse,
} from "../src/lib/authLogin.ts";

const SESSION_PAYLOAD = {
  authenticated: true,
  username: "operator",
  access_token: "ucs1.header.signature",
  token_type: "bearer",
  expires_in: 43200,
  expires_at: 1_800_000_000,
  gateway_access_token: "gateway-bearer",
};

function mockFetch(handler) {
  const calls = [];
  const impl = async (url, init = {}) => {
    calls.push({ url, init });
    return handler(url, init);
  };
  return { impl, calls };
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body;
    },
  };
}

test("auth status parser requires both boolean flags", () => {
  assert.deepEqual(parseAuthStatus({ auth_required: true, authenticated: false }), {
    authRequired: true,
    authenticated: false,
  });
  assert.deepEqual(parseAuthStatus({ auth_required: false, authenticated: true }), {
    authRequired: false,
    authenticated: true,
  });
  assert.equal(parseAuthStatus(null), null);
  assert.equal(parseAuthStatus({ auth_required: "yes", authenticated: true }), null);
  assert.equal(parseAuthStatus({ auth_required: true }), null);
});

test("login response parser maps the signed session and gateway capability", () => {
  const outcome = parseLoginResponse(SESSION_PAYLOAD, 200);
  assert.equal(outcome.ok, true);
  assert.equal(outcome.session.accessToken, "ucs1.header.signature");
  assert.equal(outcome.session.gatewayAccessToken, "gateway-bearer");
  assert.equal(outcome.session.expiresIn, 43200);
  assert.equal(outcome.session.expiresAt, 1_800_000_000);
  assert.equal(outcome.session.username, "operator");

  const openGateway = parseLoginResponse({ ...SESSION_PAYLOAD, gateway_access_token: null }, 200);
  assert.equal(openGateway.ok, true);
  assert.equal(openGateway.session.gatewayAccessToken, "");

  for (const broken of [
    { ...SESSION_PAYLOAD, access_token: "" },
    { ...SESSION_PAYLOAD, username: 5 },
    { ...SESSION_PAYLOAD, expires_in: 0 },
    { ...SESSION_PAYLOAD, gateway_access_token: 12 },
    { error: "nope" },
    null,
  ]) {
    const parsed = parseLoginResponse(broken, 200);
    assert.equal(parsed.ok, false);
    assert.equal(parsed.code, "malformed_response");
  }
});

test("login failures map to stable, non-enumerating operator messages", () => {
  const wrong = parseLoginResponse(
    { error: { code: "invalid_credentials", message: "Invalid username or password" } },
    401,
  );
  assert.equal(wrong.ok, false);
  assert.equal(wrong.code, "invalid_credentials");
  assert.match(wrong.message, /用户名或密码错误/);
  assert.doesNotMatch(wrong.message, /password$|username$/i);

  const notConfigured = parseLoginResponse(
    { error: { code: "auth_not_configured", message: "Dashboard login is not configured" } },
    503,
  );
  assert.equal(notConfigured.code, "auth_not_configured");
  assert.match(notConfigured.message, /尚未配置/);

  assert.equal(parseLoginResponse({ error: "busy" }, 503).code, "login_unavailable");
  assert.equal(parseLoginResponse({ error: { code: "slow_down" } }, 429).code, "too_many_attempts");
  assert.equal(parseLoginResponse({ error: { code: "invalid_request" } }, 400).code, "invalid_request");
  assert.equal(parseLoginResponse(undefined, 502).code, "login_unavailable");
});

test("loginWithCredentials posts trimmed username and untouched password", async () => {
  const { impl, calls } = mockFetch(async () => jsonResponse(SESSION_PAYLOAD));
  const outcome = await loginWithCredentials(impl, "  operator  ", " pass word ");
  assert.equal(outcome.ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/dashboard/api/auth/login");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["Content-Type"], "application/json");
  assert.equal(calls[0].init.headers.Accept, "application/json");
  assert.equal(calls[0].init.cache, "no-store");
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    username: "operator",
    password: " pass word ",
  });
});

test("loginWithCredentials never calls fetch for empty fields", async () => {
  const { impl, calls } = mockFetch(async () => jsonResponse(SESSION_PAYLOAD));
  for (const [username, password] of [["", "pw"], ["   ", "pw"], ["admin", ""]]) {
    const outcome = await loginWithCredentials(impl, username, password);
    assert.equal(outcome.ok, false);
    assert.equal(outcome.code, "missing_fields");
  }
  assert.equal(calls.length, 0);
});

test("loginWithCredentials classifies rejected and unreachable requests", async () => {
  const rejected = await loginWithCredentials(
    mockFetch(async () => jsonResponse({ error: { code: "invalid_credentials" } }, 401)).impl,
    "operator",
    "wrong",
  );
  assert.equal(rejected.ok, false);
  assert.equal(rejected.code, "invalid_credentials");

  const offline = await loginWithCredentials(
    mockFetch(async () => {
      throw new TypeError("connection refused");
    }).impl,
    "operator",
    "pw",
  );
  assert.equal(offline.ok, false);
  assert.equal(offline.code, "network_error");
  assert.equal(offline.network, true);
  assert.match(offline.message, /无法连接/);

  const htmlError = await loginWithCredentials(
    mockFetch(async () => ({
      ok: false,
      status: 502,
      async json() {
        throw new SyntaxError("Unexpected token <");
      },
    })).impl,
    "operator",
    "pw",
  );
  assert.equal(htmlError.ok, false);
  assert.equal(htmlError.code, "login_unavailable");
});

test("fetchAuthStatus attaches the stored bearer only when present", async () => {
  const { impl, calls } = mockFetch(async () =>
    jsonResponse({ auth_required: true, authenticated: true }),
  );
  const withToken = await fetchAuthStatus(impl, "stored-session");
  assert.deepEqual(withToken, { authRequired: true, authenticated: true });
  assert.equal(calls[0].url, "/dashboard/api/auth/status");
  assert.equal(calls[0].init.headers.Authorization, "Bearer stored-session");
  assert.equal(calls[0].init.cache, "no-store");

  await fetchAuthStatus(impl, null);
  assert.equal("Authorization" in calls[1].init.headers, false);

  await assert.rejects(
    fetchAuthStatus(mockFetch(async () => jsonResponse({ detail: "bad" }, 500)).impl),
    /auth status HTTP 500/,
  );
  await assert.rejects(
    fetchAuthStatus(mockFetch(async () => jsonResponse({ auth_required: true })).impl),
    /invalid auth status/,
  );
});

test("split credential storage keeps REST and gateway capabilities apart", async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const map = new Map();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    writable: true,
    value: {
      getItem(key) {
        return map.has(key) ? map.get(key) : null;
      },
      setItem(key, value) {
        map.set(key, String(value));
      },
      removeItem(key) {
        map.delete(key);
      },
      clear() {
        map.clear();
      },
    },
  });
  try {
    const storage = await import("../src/lib/authStorage.ts");
    storage.clearStoredSession();
    assert.equal(storage.getStoredToken(), null);
    assert.equal(storage.getGatewayToken(), null);

    storage.storeSession("ucs1.session.sig", "gateway-bearer");
    assert.equal(storage.getStoredToken(), "ucs1.session.sig");
    assert.equal(storage.getGatewayToken(), "gateway-bearer");
    assert.equal(map.get("uc_dashboard_token"), "ucs1.session.sig");
    assert.equal(map.get("uc_gateway_token"), "gateway-bearer");

    storage.clearStoredSession();
    assert.equal(storage.getStoredToken(), null);
    assert.equal(storage.getGatewayToken(), null);

    // Legacy browser sessions have only the single token key.
    map.set("uc_dashboard_token", "legacy-static-secret");
    assert.equal(storage.getGatewayToken(), "legacy-static-secret");
    assert.equal(storage.resolveGatewayToken("s", null), "s");
    // A present-but-empty gateway key marks an open gateway and must not
    // fall back to sending the REST session token to gRPC-Web.
    assert.equal(storage.resolveGatewayToken("s", ""), "");
    assert.equal(storage.resolveGatewayToken("s", "g"), "g");

    storage.storeSession("session-only", null);
    assert.equal(storage.getGatewayToken(), "");
    assert.equal(storage.getStoredToken(), "session-only");
  } finally {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous);
    else delete globalThis.localStorage;
  }
});
