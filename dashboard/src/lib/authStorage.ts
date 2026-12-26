/**
 * Browser credential storage for the dashboard.
 *
 * Two capabilities are stored separately after username/password sign-in:
 *
 * - `uc_dashboard_token` — the signed, short-lived session returned by the
 *   Dashboard API, attached to REST/SSE calls.
 * - `uc_gateway_token` — the bearer accepted by the Rust gRPC-Web Gateway,
 *   attached only to Gateway RPCs.
 *
 * Legacy single-token sessions stored only `uc_dashboard_token`; when the
 * gateway key is absent, the legacy value is reused for gRPC so existing
 * browser sessions keep working until they are replaced by a fresh login.
 */

export const DASHBOARD_TOKEN_STORAGE_KEY = "uc_dashboard_token";
export const GATEWAY_TOKEN_STORAGE_KEY = "uc_gateway_token";

function storage(): Storage | null {
  try {
    return typeof globalThis.localStorage === "undefined" ? null : globalThis.localStorage;
  } catch {
    return null;
  }
}

/** REST/SSE session token, or the legacy static bearer secret. */
export function getStoredToken(): string | null {
  try {
    return storage()?.getItem(DASHBOARD_TOKEN_STORAGE_KEY) ?? null;
  } catch {
    return null;
  }
}

/**
 * Pure resolution of the Gateway credential. A stored gateway key wins even
 * when empty (an open Gateway); only a missing key falls back to the legacy
 * shared single-token value.
 */
export function resolveGatewayToken(
  sessionToken: string | null | undefined,
  gatewayToken: string | null | undefined,
): string | null {
  if (gatewayToken !== null && gatewayToken !== undefined) return gatewayToken;
  return sessionToken ?? null;
}

/** Gateway-only bearer for gRPC-Web Authorization headers. */
export function getGatewayToken(): string | null {
  try {
    const store = storage();
    if (!store) return null;
    return resolveGatewayToken(
      store.getItem(DASHBOARD_TOKEN_STORAGE_KEY),
      store.getItem(GATEWAY_TOKEN_STORAGE_KEY),
    );
  } catch {
    return null;
  }
}

/** Persist both capabilities after a successful username/password login. */
export function storeSession(accessToken: string, gatewayAccessToken?: string | null): void {
  try {
    const store = storage();
    if (!store) return;
    store.setItem(DASHBOARD_TOKEN_STORAGE_KEY, accessToken);
    store.setItem(GATEWAY_TOKEN_STORAGE_KEY, gatewayAccessToken ?? "");
  } catch {
    /* localStorage may be unavailable (private mode, SSR) */
  }
}

/** Remove both browser capabilities on logout or an invalid stored session. */
export function clearStoredSession(): void {
  try {
    const store = storage();
    if (!store) return;
    store.removeItem(DASHBOARD_TOKEN_STORAGE_KEY);
    store.removeItem(GATEWAY_TOKEN_STORAGE_KEY);
  } catch {
    /* ignore */
  }
}
