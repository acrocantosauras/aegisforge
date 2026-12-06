// Organization onboarding client. The backend is authoritative for every
// permission; `Me` capabilities are display hints computed by the server.
import { useEffect, useState } from "react";
import { apiUrl } from "@/lib/api";

export interface Me {
  id: string;
  email: string;
  full_name: string;
  role: string;
  organization_id: string;
  organization_name: string | null;
  can_execute: boolean;
  can_manage_members: boolean;
  grantable_roles: string[];
}

export interface Member {
  id: string;
  email: string;
  full_name: string;
  role: string;
  is_active: boolean;
}

export interface Invitation {
  id: string;
  organization_id: string;
  email: string;
  role: string;
  expires_at: string;
  accepted_at: string | null;
  revoked_at: string | null;
}

export interface Delivery {
  method: string;
  status: "sent" | "not_delivered" | "failed";
  detail: string;
}

export interface InvitationCreated extends Invitation {
  token: string | null;
  delivery: Delivery | null;
}

export type InvitationStatus = "accepted" | "revoked" | "expired" | "pending";

export function invitationStatus(inv: Invitation, now: number = Date.now()): InvitationStatus {
  if (inv.accepted_at) return "accepted";
  if (inv.revoked_at) return "revoked";
  if (new Date(inv.expires_at).getTime() <= now) return "expired";
  return "pending";
}

/** Human-readable message from a FastAPI error body (string detail or validation list). */
export function errorMessage(detail: unknown, status: number): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length) {
    const first = detail[0] as { loc?: unknown[]; msg?: string };
    const field = Array.isArray(first.loc) ? String(first.loc[first.loc.length - 1] ?? "") : "";
    if (first.msg) return field ? `${field.replace(/_/g, " ")}: ${first.msg}` : first.msg;
  }
  return `Request failed (${status})`;
}

async function call<T>(method: string, path: string, token: string, body?: unknown): Promise<T> {
  const response = await fetch(apiUrl(path), {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(errorMessage(data.detail, response.status));
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export const onboarding = {
  me: (token: string) => call<Me>("GET", "/auth/me", token),
  members: (token: string, org: string) => call<Member[]>("GET", `/organizations/${org}/members`, token),
  invitations: (token: string, org: string) => call<Invitation[]>("GET", `/organizations/${org}/invitations`, token),
  invite: (token: string, org: string, email: string, role: string) =>
    call<InvitationCreated>("POST", `/organizations/${org}/invitations`, token, { email, role }),
  revoke: (token: string, org: string, id: string) => call<void>("DELETE", `/organizations/${org}/invitations/${id}`, token),
  changeRole: (token: string, org: string, userId: string, role: string) =>
    call<Member>("PATCH", `/organizations/${org}/members/${userId}`, token, { role }),
  removeMember: (token: string, org: string, userId: string) =>
    call<void>("DELETE", `/organizations/${org}/members/${userId}`, token),
  createOrganization: (token: string, name: string, ownerEmail: string) =>
    call<{ organization_id: string; name: string; owner_invitation: InvitationCreated }>("POST", "/organizations", token, {
      name,
      owner_email: ownerEmail,
    }),
};

export function inviteLink(token: string): string {
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  // Fragment (not query) so the secret is never sent to servers, proxies or Referer headers.
  return `${origin}/accept-invitation#token=${token}`;
}

/** Loads the caller's server-computed capabilities; null while loading or if the call fails. */
export function useMe(token: string | null | undefined): Me | null {
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => {
    if (!token) {
      setMe(null);
      return;
    }
    let cancelled = false;
    onboarding
      .me(token)
      .then((m) => {
        if (!cancelled) setMe(m);
      })
      .catch(() => {
        if (!cancelled) setMe(null);
      });
    return () => {
      cancelled = true;
    };
  }, [token]);
  return me;
}

/** Best-effort server-side sign-out: revokes every token of the current user. */
export async function revokeSession(token: string | null | undefined): Promise<void> {
  if (!token) return;
  try {
    await fetch(apiUrl("/auth/logout"), { method: "POST", headers: { Authorization: `Bearer ${token}` } });
  } catch {
    // Network failure: the local session is still cleared by the caller.
  }
}
