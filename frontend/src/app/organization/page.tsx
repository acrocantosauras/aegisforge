"use client";

import { useCallback, useEffect, useState } from "react";
import AppShell from "@/components/shell/AppShell";
import { ErrorBox, LoadingLine, SuccessBox, WarnBox, EmptyState } from "@/components/ui/states";
import { ConfirmDialog } from "@/components/ui/Modal";
import { useAuth } from "@/lib/auth";
import {
  inviteLink,
  invitationStatus,
  onboarding,
  useMe,
  type Invitation,
  type InvitationCreated,
  type Member,
} from "@/lib/onboarding";

export const dynamic = "force-dynamic";

const ROLE_LABEL: Record<string, string> = {
  platform_admin: "Platform admin",
  org_owner: "Owner",
  org_admin: "Admin",
  member: "Member",
  viewer: "Viewer",
  admin: "Admin (legacy)",
  manager: "Manager (legacy)",
  user: "Member (legacy)",
  auditor: "Auditor (legacy)",
};
const roleLabel = (r: string) => ROLE_LABEL[r] ?? r;

export default function OrganizationPage() {
  const { token } = useAuth();
  const me = useMe(token);
  const org = me?.organization_id ?? "";

  const [members, setMembers] = useState<Member[]>([]);
  const [invitations, setInvitations] = useState<Invitation[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [created, setCreated] = useState<InvitationCreated | null>(null);
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("member");
  const [busy, setBusy] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<Member | null>(null);
  const [orgName, setOrgName] = useState("");
  const [ownerEmail, setOwnerEmail] = useState("");

  // Member management needs a provisioned organization. A platform admin's own
  // "platform" tenant has no organization record (the API answers 404), so only
  // provisioning is offered there.
  const canManage = !!me?.can_manage_members && !!me?.organization_name;

  const load = useCallback(async () => {
    if (!token || !org || !canManage) {
      setLoading(false);
      return;
    }
    try {
      const [m, i] = await Promise.all([onboarding.members(token, org), onboarding.invitations(token, org)]);
      setMembers(m);
      setInvitations(i);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load the organization.");
    } finally {
      setLoading(false);
    }
  }, [token, org, canManage]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (me && me.grantable_roles.length && !me.grantable_roles.includes(role)) setRole(me.grantable_roles[0]);
  }, [me, role]);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "The action failed.");
    } finally {
      setBusy(false);
    }
  };

  const invite = (e: React.FormEvent) => {
    e.preventDefault();
    if (!token || !email.trim()) return setError("Enter the invitee's email address.");
    act(async () => {
      setCreated(await onboarding.invite(token, org, email.trim(), role));
      setEmail("");
    });
  };

  const createOrg = (e: React.FormEvent) => {
    e.preventDefault();
    if (!token || !orgName.trim() || !ownerEmail.trim()) return setError("Organization name and owner email are required.");
    act(async () => {
      const r = await onboarding.createOrganization(token, orgName.trim(), ownerEmail.trim());
      setCreated(r.owner_invitation);
      setOrgName("");
      setOwnerEmail("");
    });
  };

  return (
    <AppShell title="Organization" subtitle={me?.organization_name ?? "Members and invitations"}>
      {!me ? (
        <LoadingLine />
      ) : (
        <>
          {me.role === "platform_admin" && (
            <section aria-labelledby="create-org">
              <h2 id="create-org" className="t-h3">Provision an organization</h2>
              <form onSubmit={createOrg} noValidate style={{ display: "flex", gap: 8, flexWrap: "wrap", margin: "12px 0" }}>
                <input aria-label="Organization name" placeholder="Organization name" value={orgName} onChange={(e) => setOrgName(e.target.value)} />
                <input aria-label="Owner email" type="email" placeholder="Owner email" value={ownerEmail} onChange={(e) => setOwnerEmail(e.target.value)} />
                <button type="submit" className="primary" disabled={busy}>Create organization</button>
              </form>
            </section>
          )}

          {!canManage && me.role !== "platform_admin" && (
            <WarnBox>You do not have permission to manage this organization. Ask an organization admin or owner.</WarnBox>
          )}
          {error && <ErrorBox>{error}</ErrorBox>}

          {created && (
            <SuccessBox>
              <strong>Invitation created for {created.email}</strong> as {roleLabel(created.role)}.{" "}
              {created.delivery?.status === "sent" ? (
                <span>Delivered by {created.delivery.method}.</span>
              ) : (
                <span>
                  <strong>Not emailed</strong> ({created.delivery?.detail || "no delivery method configured"}). Share this
                  single-use link yourself; it is shown only once:
                </span>
              )}
              {created.token && (
                <div className="mono" style={{ wordBreak: "break-all", marginTop: 8 }} data-testid="invite-link">
                  {inviteLink(created.token)}
                </div>
              )}
              <div style={{ marginTop: 8 }}>
                <button className="compact" onClick={() => setCreated(null)}>Dismiss</button>
              </div>
            </SuccessBox>
          )}

          {canManage && (
            <>
              <section aria-labelledby="invite-heading">
                <h2 id="invite-heading" className="t-h3">Invite a member</h2>
                <form onSubmit={invite} noValidate style={{ display: "flex", gap: 8, flexWrap: "wrap", margin: "12px 0" }}>
                  <input aria-label="Invitee email" type="email" placeholder="name@company.com" value={email} onChange={(e) => setEmail(e.target.value)} />
                  <select aria-label="Role" value={role} onChange={(e) => setRole(e.target.value)}>
                    {me.grantable_roles.map((r) => (
                      <option key={r} value={r}>{roleLabel(r)}</option>
                    ))}
                  </select>
                  <button type="submit" className="primary" disabled={busy || !me.grantable_roles.length}>Send invitation</button>
                </form>
              </section>

              <section aria-labelledby="members-heading">
                <h2 id="members-heading" className="t-h3">Members</h2>
                {loading ? (
                  <LoadingLine />
                ) : members.length === 0 ? (
                  <EmptyState title="No members yet" />
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr><th>Member</th><th>Role</th><th>Status</th><th></th></tr>
                      </thead>
                      <tbody>
                        {members.map((m) => {
                          const editable = me.grantable_roles.includes(m.role) && m.id !== me.id && m.is_active;
                          return (
                            <tr key={m.id}>
                              <td className="wrap"><strong>{m.full_name}</strong><div className="t-caption mono">{m.email}</div></td>
                              <td>
                                {editable ? (
                                  <select
                                    aria-label={`Role for ${m.email}`}
                                    value={m.role}
                                    disabled={busy}
                                    onChange={(e) => token && act(() => onboarding.changeRole(token, org, m.id, e.target.value))}
                                  >
                                    {me.grantable_roles.map((r) => (<option key={r} value={r}>{roleLabel(r)}</option>))}
                                  </select>
                                ) : (
                                  roleLabel(m.role)
                                )}
                              </td>
                              <td><span className={`badge ${m.is_active ? "success" : "warning"}`}>{m.is_active ? "active" : "removed"}</span></td>
                              <td>
                                {editable && (
                                  <button className="danger compact" onClick={() => setRemoveTarget(m)} aria-label={`Remove ${m.email}`}>Remove</button>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>

              <section aria-labelledby="invitations-heading">
                <h2 id="invitations-heading" className="t-h3">Invitations</h2>
                {invitations.length === 0 ? (
                  <EmptyState title="No invitations" />
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr><th>Email</th><th>Role</th><th>Status</th><th>Expires</th><th></th></tr>
                      </thead>
                      <tbody>
                        {invitations.map((inv) => {
                          const status = invitationStatus(inv);
                          return (
                            <tr key={inv.id}>
                              <td className="mono">{inv.email}</td>
                              <td>{roleLabel(inv.role)}</td>
                              <td><span className={`badge ${status === "accepted" ? "success" : status === "pending" ? "info" : "warning"}`}>{status}</span></td>
                              <td className="mono">{new Date(inv.expires_at).toLocaleString()}</td>
                              <td>
                                {status === "pending" && (
                                  <button className="danger compact" disabled={busy} aria-label={`Revoke invitation for ${inv.email}`}
                                    onClick={() => token && act(() => onboarding.revoke(token, org, inv.id))}>
                                    Revoke
                                  </button>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            </>
          )}

          <ConfirmDialog
            open={!!removeTarget}
            title="Remove member"
            danger
            busy={busy}
            confirmLabel="Remove member"
            onConfirm={() => {
              const target = removeTarget;
              setRemoveTarget(null);
              if (target && token) act(() => onboarding.removeMember(token, org, target.id));
            }}
            onCancel={() => setRemoveTarget(null)}
            message={<>Remove <strong>{removeTarget?.email}</strong>? They will lose access immediately.</>}
          />
        </>
      )}
    </AppShell>
  );
}
