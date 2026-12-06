import { describe, expect, it, vi, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import AppShell from "./AppShell";
import type { Me } from "@/lib/onboarding";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/dashboard",
}));
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ token: "tok", isAuthenticated: true, isLoading: false, logout: vi.fn() }),
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    apiUrl: (p: string) => `http://api.test/api/v1${p}`,
    apiClient: { systemStatus: vi.fn().mockResolvedValue(null), listApprovals: vi.fn().mockResolvedValue({ total: 0 }) },
  };
});

const BASE: Me = {
  id: "u", email: "u@acme.com", full_name: "U", role: "member", organization_id: "org-1", organization_name: "Acme",
  can_execute: true, can_manage_members: false, grantable_roles: [],
};

function withMe(me: Me | null, status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({ ok: me !== null && status === 200, status, json: async () => me ?? { detail: "x" } }))
  );
}

const renderShell = () =>
  render(
    <AppShell title="T">
      <div>content</div>
    </AppShell>
  );

describe("AppShell role-aware navigation (display only; the backend enforces access)", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("member: sees Execute, no Organization link", async () => {
    withMe(BASE);
    renderShell();
    await waitFor(() => expect(screen.getByRole("link", { name: /execute/i })).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: /organization/i })).not.toBeInTheDocument();
  });

  it("viewer: Execute is hidden because the server says the role is read-only", async () => {
    withMe({ ...BASE, role: "viewer", can_execute: false });
    renderShell();
    await waitFor(() => expect(screen.queryByRole("link", { name: /^execute$/i })).not.toBeInTheDocument());
    expect(screen.getByRole("link", { name: /history/i })).toBeInTheDocument();
  });

  it("org admin / owner: Organization link appears", async () => {
    withMe({ ...BASE, role: "org_admin", can_manage_members: true, grantable_roles: ["member", "viewer"] });
    renderShell();
    expect(await screen.findByRole("link", { name: /organization/i })).toHaveAttribute("href", "/organization");
  });

  it("platform admin: Organization link appears (provisioning)", async () => {
    withMe({ ...BASE, role: "platform_admin", can_manage_members: false, can_execute: true });
    renderShell();
    expect(await screen.findByRole("link", { name: /organization/i })).toBeInTheDocument();
  });

  it("capabilities failing to load must not hide anything or grant anything", async () => {
    withMe(null, 500);
    renderShell();
    await waitFor(() => expect(screen.getByRole("link", { name: /execute/i })).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: /organization/i })).not.toBeInTheDocument();
  });

  it("sign out revokes the session on the server, then clears it locally", async () => {
    const calls: { url: string; method: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, method: init?.method ?? "GET" });
        if (url.endsWith("/auth/me")) return { ok: true, status: 200, json: async () => BASE };
        return { ok: true, status: 204, json: async () => ({}) };
      })
    );
    renderShell();
    const button = await screen.findByRole("button", { name: /sign out/i });
    button.click();
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/auth/logout"))).toBe(true));
  });

  it("shows the server-reported role and organization instead of a hardcoded label", async () => {
    withMe({ ...BASE, role: "org_admin", organization_name: "Acme" });
    renderShell();
    expect(await screen.findByText(/org admin · Acme/)).toBeInTheDocument();
  });
});

