import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import OrganizationPage from "./page";
import { errorMessage, invitationStatus, type Invitation, type Me } from "@/lib/onboarding";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  usePathname: () => "/organization",
  useSearchParams: () => ({ get: () => null }),
}));
vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ token: "tok", isAuthenticated: true, isLoading: false, logout: vi.fn(), login: vi.fn(), register: vi.fn() }),
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    apiUrl: (p: string) => `http://api.test/api/v1${p}`,
    apiClient: { systemStatus: vi.fn().mockResolvedValue(null), listApprovals: vi.fn().mockResolvedValue({ total: 0 }) },
  };
});

const ME_OWNER: Me = {
  id: "u-owner", email: "owner@acme.com", full_name: "Owner", role: "org_owner", organization_id: "org-1",
  organization_name: "Acme", can_execute: true, can_manage_members: true,
  grantable_roles: ["org_owner", "org_admin", "member", "viewer"],
};
const FUTURE = new Date(Date.now() + 3600_000).toISOString();
const MEMBERS = [
  { id: "u-owner", email: "owner@acme.com", full_name: "Owner", role: "org_owner", is_active: true },
  { id: "u-m", email: "member@acme.com", full_name: "Mia Member", role: "member", is_active: true },
];
const INVITES: Invitation[] = [
  { id: "i-1", organization_id: "org-1", email: "pending@acme.com", role: "viewer", expires_at: FUTURE, accepted_at: null, revoked_at: null },
  { id: "i-2", organization_id: "org-1", email: "done@acme.com", role: "member", expires_at: FUTURE, accepted_at: "2026-11-01T00:00:00Z", revoked_at: null },
];

function mockApi(me: Me, extra: Record<string, unknown> = {}) {
  const calls: { method: string; url: string; body?: unknown }[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const ok = (data: unknown, status = 200) => ({ ok: true, status, json: async () => data });
    if (url.endsWith("/auth/me")) return ok(me);
    if (url.endsWith("/members") && method === "GET") return ok(MEMBERS);
    if (url.endsWith("/invitations") && method === "GET") return ok(INVITES);
    if (url.endsWith("/invitations") && method === "POST") return ok(extra.created ?? {}, 201);
    if (method === "DELETE") return ok(undefined, 204);
    if (method === "PATCH") return ok({ ...MEMBERS[1], role: "viewer" });
    return { ok: false, status: 404, json: async () => ({ detail: "not found" }) };
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

describe("OrganizationPage", () => {
  beforeEach(() => window.localStorage.setItem("aegisforge_email", "owner@acme.com"));
  afterEach(() => vi.unstubAllGlobals());

  it("lists members and invitations with status", async () => {
    mockApi(ME_OWNER);
    render(<OrganizationPage />);
    expect(await screen.findByText("Mia Member")).toBeInTheDocument();
    const invitations = screen.getByRole("heading", { name: "Invitations" }).closest("section")!;
    expect(within(invitations).getByText("pending@acme.com")).toBeInTheDocument();
    expect(within(invitations).getByText("pending")).toBeInTheDocument();
    expect(within(invitations).getByText("accepted")).toBeInTheDocument();
    // only pending invitations can be revoked
    expect(within(invitations).getAllByRole("button", { name: /revoke/i })).toHaveLength(1);
  });

  it("only offers the roles the server says the caller may grant", async () => {
    mockApi({ ...ME_OWNER, role: "org_admin", grantable_roles: ["member", "viewer"] });
    render(<OrganizationPage />);
    const select = await screen.findByLabelText("Role");
    const options = within(select).getAllByRole("option").map((o) => (o as HTMLOptionElement).value);
    expect(options).toEqual(["member", "viewer"]);
  });

  it("sends an invitation and shows the one-time link when nothing was emailed", async () => {
    const calls = mockApi(ME_OWNER, {
      created: { ...INVITES[0], email: "new@acme.com", token: "TOKEN-ABC", delivery: { method: "none", status: "not_delivered", detail: "No delivery method configured" } },
    });
    const user = userEvent.setup();
    render(<OrganizationPage />);
    await user.type(await screen.findByLabelText("Invitee email"), "new@acme.com");
    await user.click(screen.getByRole("button", { name: /send invitation/i }));
    const link = await screen.findByTestId("invite-link");
    expect(link).toHaveTextContent("/accept-invitation#token=TOKEN-ABC");
    expect(screen.getByText(/Not emailed/i)).toBeInTheDocument();
    const post = calls.find((c) => c.method === "POST");
    expect(post?.body).toEqual({ email: "new@acme.com", role: "member" }); // least privilege by default
  });

  it("does not show a link when the invitation was actually emailed", async () => {
    mockApi(ME_OWNER, { created: { ...INVITES[0], email: "mail@acme.com", token: null, delivery: { method: "smtp", status: "sent", detail: "" } } });
    const user = userEvent.setup();
    render(<OrganizationPage />);
    await user.type(await screen.findByLabelText("Invitee email"), "mail@acme.com");
    await user.click(screen.getByRole("button", { name: /send invitation/i }));
    expect(await screen.findByText(/Delivered by smtp/i)).toBeInTheDocument();
    expect(screen.queryByTestId("invite-link")).not.toBeInTheDocument();
  });

  it("revokes a pending invitation", async () => {
    const calls = mockApi(ME_OWNER);
    const user = userEvent.setup();
    render(<OrganizationPage />);
    await user.click(await screen.findByRole("button", { name: /revoke invitation for pending@acme.com/i }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.url.endsWith("/invitations/i-1"))).toBe(true));
  });

  it("changes a role and removes a member after confirmation; cannot edit self", async () => {
    const calls = mockApi(ME_OWNER);
    const user = userEvent.setup();
    render(<OrganizationPage />);
    await screen.findByText("Mia Member");
    expect(screen.queryByLabelText("Role for owner@acme.com")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Role for member@acme.com"), "viewer");
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/members/u-m"))).toBe(true));
    await user.click(screen.getByRole("button", { name: /remove member@acme.com/i }));
    await user.click(await screen.findByRole("button", { name: /^remove member$/i }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.url.endsWith("/members/u-m"))).toBe(true));
  });

  it("shows a permission message (and no admin controls) to a plain member", async () => {
    mockApi({ ...ME_OWNER, role: "member", can_manage_members: false, grantable_roles: [] });
    render(<OrganizationPage />);
    expect(await screen.findByText(/do not have permission to manage/i)).toBeInTheDocument();
    expect(screen.queryByLabelText("Invitee email")).not.toBeInTheDocument();
  });

  it("surfaces backend errors", async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/auth/me")) return { ok: true, status: 200, json: async () => ME_OWNER };
      if ((init?.method ?? "GET") === "GET") return { ok: true, status: 200, json: async () => (url.endsWith("/members") ? MEMBERS : INVITES) };
      return { ok: false, status: 403, json: async () => ({ detail: "Cannot grant this role" }) };
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<OrganizationPage />);
    await user.type(await screen.findByLabelText("Invitee email"), "x@acme.com");
    await user.click(screen.getByRole("button", { name: /send invitation/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot grant this role");
  });

  it("platform admin in the unprovisioned platform tenant: provisioning only, no member calls (found in browser run)", async () => {
    const calls = mockApi({ ...ME_OWNER, role: "platform_admin", organization_id: "platform", organization_name: null });
    render(<OrganizationPage />);
    expect(await screen.findByLabelText("Organization name")).toBeInTheDocument();
    expect(screen.queryByLabelText("Invitee email")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(calls.some((c) => c.url.includes("/members") || c.url.includes("/invitations"))).toBe(false);
  });
});

describe("invitationStatus", () => {
  const base: Invitation = { id: "i", organization_id: "o", email: "e", role: "member", expires_at: FUTURE, accepted_at: null, revoked_at: null };
  it("derives status with the right precedence", () => {
    expect(invitationStatus(base)).toBe("pending");
    expect(invitationStatus({ ...base, expires_at: "2020-01-01T00:00:00Z" })).toBe("expired");
    expect(invitationStatus({ ...base, revoked_at: "2026-01-01T00:00:00Z" })).toBe("revoked");
    expect(invitationStatus({ ...base, accepted_at: "2026-01-01T00:00:00Z", revoked_at: "2026-01-02T00:00:00Z" })).toBe("accepted");
  });
});

describe("errorMessage", () => {
  it("turns FastAPI validation lists into a readable message (found in browser run)", () => {
    expect(errorMessage([{ loc: ["body", "owner_email"], msg: "value is not a valid email address" }], 422)).toBe(
      "owner email: value is not a valid email address"
    );
    expect(errorMessage("Not found", 404)).toBe("Not found");
    expect(errorMessage(undefined, 500)).toBe("Request failed (500)");
  });
});
