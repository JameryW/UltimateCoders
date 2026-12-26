import { useState, useEffect, useCallback } from "react";
import {
  clearStoredSession,
  getStoredToken,
  storeSession,
} from "@/lib/authStorage";
import { fetchAuthStatus, loginWithCredentials } from "@/lib/authLogin";

export { getStoredToken } from "@/lib/authStorage";

export interface AuthState {
  isAuthenticated: boolean;
  isChecking: boolean;
  connectionError: boolean;
  loginError: string | null;
  token: string | null;
  login: (username: string, password: string) => Promise<boolean>;
  logout: () => void;
}

/**
 * Auth hook — gates the UI on the Dashboard API's own auth status.
 *
 * Flow:
 * 1. On mount, ask `GET /dashboard/api/auth/status` with the stored REST
 *    session (if any). Auth-disabled deployments and valid sessions enter
 *    directly; a required-but-invalid/missing session shows the login screen.
 *    Using the Dashboard status endpoint (rather than poking the Gateway)
 *    also makes a dashboard-only password deployment show the login form when
 *    the Gateway itself is open.
 * 2. `login(username, password)` exchanges credentials at
 *    `POST /dashboard/api/auth/login`. The response carries a signed,
 *    short-lived session for REST/SSE and the Gateway bearer capability.
 * 3. Tokens persist in localStorage (`uc_dashboard_token` /
 *    `uc_gateway_token`) so a reload keeps the operator signed in until the
 *    session expires or they log out.
 */
export function useAuth(): AuthState {
  const [token, setToken] = useState<string | null>(getStoredToken);
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [isChecking, setIsChecking] = useState(true);
  const [connectionError, setConnectionError] = useState(false);
  const [loginError, setLoginError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const checkAuth = async () => {
      try {
        const stored = getStoredToken();
        const status = await fetchAuthStatus(fetch, stored);
        if (cancelled) return;
        if (!status.authRequired || status.authenticated) {
          setConnectionError(false);
          setIsAuthenticated(true);
          return;
        }
        if (stored !== null) {
          clearStoredSession();
          setToken(null);
        }
        setConnectionError(false);
        setIsAuthenticated(false);
      } catch {
        if (!cancelled) {
          setConnectionError(true);
          setIsAuthenticated(false);
        }
      }
    };
    void checkAuth().finally(() => {
      if (!cancelled) setIsChecking(false);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const login = useCallback(async (username: string, password: string): Promise<boolean> => {
    setLoginError(null);
    setConnectionError(false);
    const outcome = await loginWithCredentials(fetch, username, password);
    if (!outcome.ok) {
      // Keep the login screen mounted on every failure (wrong credentials,
      // missing config, or an unreachable backend) and report the reason.
      setLoginError(outcome.message);
      return false;
    }
    storeSession(outcome.session.accessToken, outcome.session.gatewayAccessToken);
    setToken(outcome.session.accessToken);
    setLoginError(null);
    setIsAuthenticated(true);
    return true;
  }, []);

  const logout = useCallback(() => {
    clearStoredSession();
    setToken(null);
    setIsAuthenticated(false);
    setConnectionError(false);
    setLoginError(null);
  }, []);

  return { isAuthenticated, isChecking, connectionError, loginError, token, login, logout };
}
