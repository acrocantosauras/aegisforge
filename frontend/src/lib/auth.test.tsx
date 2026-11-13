import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import { AuthProvider, useAuth } from "@/lib/auth";

vi.mock("@/lib/api", () => {
  return {
    AEGIS_TOKEN_KEY: "aegisforge_token",
    apiClient: {
      login: vi.fn().mockResolvedValue({
        access_token: "jwt-123",
        token_type: "bearer",
      }),
      register: vi.fn().mockResolvedValue({
        access_token: "reg-token",
        token_type: "bearer",
      }),
    },
  };
});

import { apiClient } from "@/lib/api";

function renderAuth() {
  return renderHook(() => useAuth(), {
    wrapper: ({ children }) => (
      <AuthProvider>{children}</AuthProvider>
    ),
  });
}

describe("AuthProvider", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.mocked(apiClient.login).mockReset();
    vi.mocked(apiClient.register).mockReset();
    vi.mocked(apiClient.login).mockResolvedValue({
      access_token: "jwt-123",
      token_type: "bearer",
    });
    vi.mocked(apiClient.register).mockResolvedValue({
      access_token: "reg-token",
      token_type: "bearer",
    });
  });

  it("starts unauthenticated with no stored token", async () => {
    const { result } = renderAuth();
    expect(result.current.isAuthenticated).toBe(false);
    expect(result.current.token).toBeNull();
  });

  it("restores an existing token from localStorage", async () => {
    window.localStorage.setItem("aegisforge_token", "stored-token");
    const { result } = renderAuth();
    expect(result.current.token).toBe("stored-token");
    expect(result.current.isAuthenticated).toBe(true);
  });

  it("login persists the token and flips auth state when the backend returns one", async () => {
    const { result } = renderAuth();

    await act(async () => {
      await result.current.login("user@corp.com", "password123");
    });

    expect(vi.mocked(apiClient.login)).toHaveBeenCalledWith(
      "user@corp.com",
      "password123"
    );
    expect(window.localStorage.getItem("aegisforge_token")).toBe(
      "jwt-123"
    );
    expect(result.current.token).toBe("jwt-123");
    expect(result.current.isAuthenticated).toBe(true);
  });

  it("register persists the token and updates auth state", async () => {
    const { result } = renderAuth();

    await act(async () => {
      await result.current.register("user@corp.com", "password123", "Jane Doe");
    });

    expect(vi.mocked(apiClient.register)).toHaveBeenCalledWith(
      "user@corp.com",
      "password123",
      "Jane Doe"
    );
    expect(window.localStorage.getItem("aegisforge_token")).toBe(
      "reg-token"
    );
    expect(result.current.token).toBe("reg-token");
    expect(result.current.isAuthenticated).toBe(true);
  });

  it("logout clears the token and updates auth state", async () => {
    window.localStorage.setItem("aegisforge_token", "stored-token");
    const { result } = renderAuth();

    expect(result.current.isAuthenticated).toBe(true);

    act(() => {
      result.current.logout();
    });

    expect(window.localStorage.getItem("aegisforge_token")).toBeNull();
    expect(result.current.token).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
    expect(result.current.sessionInvalidated).toBe(true);
  });

  it("login propagates auth failures (bad credentials)", async () => {
    vi.mocked(apiClient.login).mockRejectedValue(
      new Error("Invalid credentials")
    );
    const { result } = renderAuth();

    await expect(
      result.current.login("user@corp.com", "wrong-password")
    ).rejects.toThrow("Invalid credentials");

    expect(window.localStorage.getItem("aegisforge_token")).toBeNull();
  });

  it("invalidates the session once on repeated unauthorized events", async () => {
    window.localStorage.setItem("aegisforge_token", "stored-token");
    const { result } = renderAuth();

    expect(result.current.token).toBe("stored-token");

    act(() => {
      window.dispatchEvent(new CustomEvent("aegisforge:unauthorized"));
      window.dispatchEvent(new CustomEvent("aegisforge:unauthorized"));
    });

    await waitFor(() => {
      expect(result.current.token).toBeNull();
      expect(result.current.sessionInvalidated).toBe(true);
    });
  });
});
