"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useRouter } from "next/navigation";
import {
  apiClient,
  PUBLIC_AUTH_PATHS,
  isPublicAuthPath,
  AEGIS_TOKEN_KEY,
} from "./api";

interface AuthContextType {
  token: string | null;
  isLoading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (
    email: string,
    password: string,
    fullName: string
  ) => Promise<void>;
  logout: () => void;
  logoutAndReturnToSignIn: () => void;
  isAuthenticated: boolean;
  /** True once the session has been invalidated locally by a 401 response. */
  sessionInvalidated: boolean;
}

const AuthContext = createContext<AuthContextType | null>(null);


/**
 * Navigation on session invalidation is intentionally owned by the existing
 * protected-page guards (see each page's `useEffect` redirect on
 * `!isAuthenticated` / `sessionInvalidated`). The AuthProvider clears the
 * session on `aegisforge:unauthorized`; pages then perform the single redirect.
 * This avoids duplicate navigation handlers and redirect loops.
 */

/**
 * A page-level auth guard for protected routes.
 *
 * This is the intended integration point for the centralized 401 handler.
 * Protected pages should call this once so that a 401-driven logout always
 * forces a return to /login, even if the page itself is currently handling an
 * error locally.
 */
export function useProtectedRoute() {
  const { isAuthenticated, isLoading, sessionInvalidated } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (isLoading) return;

    if (sessionInvalidated || !isAuthenticated) {
      router.replace("/login");
    }
  }, [isAuthenticated, isLoading, sessionInvalidated, router]);
}

export { isPublicAuthPath } from "./api";

export function AuthProvider({ children }: { children: ReactNode }) {
  const [token, setToken] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [sessionInvalidated, setSessionInvalidated] = useState(false);
  const handlingUnauthorizedRef = useRef(false);

  useEffect(() => {
    const stored = localStorage.getItem(AEGIS_TOKEN_KEY);
    if (stored) {
      setToken(stored);
    }
    setIsLoading(false);
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    const result = await apiClient.login(email, password);
    const token = result.access_token;
    if (!token) {
      throw new Error("Login succeeded but no token was returned");
    }
    localStorage.setItem(AEGIS_TOKEN_KEY, token);
    setToken(token);
    setSessionInvalidated(false);
  }, []);

  const register = useCallback(
    async (email: string, password: string, fullName: string) => {
      const result = await apiClient.register(email, password, fullName);
      if (!result.access_token) {
        throw new Error(
          "Registration succeeded but no token was returned"
        );
      }
      localStorage.setItem(AEGIS_TOKEN_KEY, result.access_token);
      setToken(result.access_token);
      setSessionInvalidated(false);
    },
    []
  );

  const logout = useCallback(() => {
    localStorage.removeItem(AEGIS_TOKEN_KEY);
    localStorage.removeItem("aegisforge_email");
    setToken(null);
    setSessionInvalidated(true);
  }, []);

  // Centralized, idempotent session invalidation driven by 401 responses on
  // authenticated requests. The API client dispatches `aegisforge:unauthorized`
  // only for non-public endpoints that carried a bearer token, so public auth
  // flows and unauthenticated calls never trigger it. The ref guard makes
  // concurrent 401s collapse into a single logout.
  useEffect(() => {
    const handler = () => {
      if (handlingUnauthorizedRef.current) return;
      handlingUnauthorizedRef.current = true;
      logout();
      window.setTimeout(() => {
        handlingUnauthorizedRef.current = false;
      }, 0);
    };
    window.addEventListener("aegisforge:unauthorized", handler);
    return () => window.removeEventListener("aegisforge:unauthorized", handler);
  }, [logout]);

  const logoutAndReturnToSignIn = useCallback(() => {
    logout();
    // Keep the navigation in one deliberate action. This is intended for UI
    // controls such as a "Sign out" button, not for hidden error recovery.
    if (typeof window !== "undefined") {
      window.location.href = "/login";
    }
  }, [logout]);

  return (
    <AuthContext.Provider
      value={{
        token,
        isLoading,
        login,
        register,
        logout,
        logoutAndReturnToSignIn,
        isAuthenticated: !!token,
        sessionInvalidated,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextType {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return context;
}
