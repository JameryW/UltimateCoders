/**
 * Pure request/response helpers for the username/password login surface.
 * Network calls receive a fetch implementation so node tests can pin the
 * request shape and every error class without a browser.
 */

export interface AuthStatus {
  authRequired: boolean;
  authenticated: boolean;
}

export interface LoginSession {
  accessToken: string;
  gatewayAccessToken: string;
  expiresIn: number;
  expiresAt: number | null;
  username: string;
}

export type LoginOutcome =
  | { ok: true; session: LoginSession }
  | { ok: false; code: string; message: string; network?: boolean };

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

export function parseAuthStatus(value: unknown): AuthStatus | null {
  const root = record(value);
  if (!root || typeof root.auth_required !== "boolean" || typeof root.authenticated !== "boolean") {
    return null;
  }
  return { authRequired: root.auth_required, authenticated: root.authenticated };
}

/** Map the login response (or failure envelope) to a stable UI outcome. */
export function parseLoginResponse(value: unknown, status: number): LoginOutcome {
  const root = record(value);
  if (status === 200) {
    const accessToken = root && typeof root.access_token === "string" ? root.access_token : "";
    const username = root && typeof root.username === "string" ? root.username : "";
    const expiresIn =
      root && typeof root.expires_in === "number" && Number.isFinite(root.expires_in)
        ? root.expires_in
        : 0;
    const gatewayValue = root?.gateway_access_token;
    const gatewayAccessToken =
      typeof gatewayValue === "string" ? gatewayValue : gatewayValue == null ? "" : null;
    const expiresValue = root?.expires_at;
    const expiresAt =
      typeof expiresValue === "number" && Number.isFinite(expiresValue) ? expiresValue : null;
    if (!accessToken || !username || expiresIn <= 0 || gatewayAccessToken === null) {
      return { ok: false, code: "malformed_response", message: "登录服务返回了无效的会话，请重试" };
    }
    return {
      ok: true,
      session: { accessToken, gatewayAccessToken, expiresIn, expiresAt, username },
    };
  }
  const error = record(root?.error);
  const backendCode =
    typeof error?.code === "string"
      ? error.code
      : typeof root?.error === "string"
        ? root.error
        : "";
  if (status === 401 || backendCode === "invalid_credentials") {
    return { ok: false, code: "invalid_credentials", message: "用户名或密码错误，请检查后重试" };
  }
  if (status === 429) {
    return { ok: false, code: "too_many_attempts", message: "尝试次数过多，请稍后再试" };
  }
  if (status === 503 && backendCode === "auth_not_configured") {
    return {
      ok: false,
      code: "auth_not_configured",
      message: "Dashboard 尚未配置登录用户名和密码，请联系管理员",
    };
  }
  if (status === 400) {
    return { ok: false, code: "invalid_request", message: "请输入有效的用户名和密码" };
  }
  return { ok: false, code: "login_unavailable", message: "登录服务暂时不可用，请稍后重试" };
}

/** Read whether login is required and whether the stored bearer is accepted. */
export async function fetchAuthStatus(
  fetchImpl: typeof fetch,
  token?: string | null,
  signal?: AbortSignal,
): Promise<AuthStatus> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetchImpl("/dashboard/api/auth/status", {
    headers,
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw new Error(`auth status HTTP ${response.status}`);
  const parsed = parseAuthStatus(await response.json());
  if (!parsed) throw new Error("invalid auth status response");
  return parsed;
}

/** Submit one username/password login to the Dashboard API. */
export async function loginWithCredentials(
  fetchImpl: typeof fetch,
  username: string,
  password: string,
  signal?: AbortSignal,
): Promise<LoginOutcome> {
  const name = username.trim();
  if (!name || !password) {
    return { ok: false, code: "missing_fields", message: "请输入用户名和密码" };
  }
  let response: Response;
  try {
    response = await fetchImpl("/dashboard/api/auth/login", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ username: name, password }),
      cache: "no-store",
      signal,
    });
  } catch {
    return {
      ok: false,
      code: "network_error",
      network: true,
      message: "无法连接 Dashboard 登录服务，请确认后端已启动",
    };
  }
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  return parseLoginResponse(payload, response.status);
}
