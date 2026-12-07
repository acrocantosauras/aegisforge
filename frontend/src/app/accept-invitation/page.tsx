"use client";

import { Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import { apiUrl } from "@/lib/api";

export const dynamic = "force-dynamic";

function AcceptInvitationForm() {
  const params = useSearchParams();
  const router = useRouter();
  const [token, setToken] = useState(params.get("token") ?? "");

  // Preferred link format carries the token in the URL fragment (never sent to
  // any server). Legacy ?token= links still work. Either way the secret is
  // scrubbed from the address bar/history entry once it has been read.
  const read = useRef(false);
  useEffect(() => {
    if (read.current) return; // read the link exactly once; never overwrite what the user typed
    read.current = true;
    const fromHash = new URLSearchParams(window.location.hash.replace(/^#/, "")).get("token");
    const found = fromHash || params.get("token");
    if (found) {
      setToken(found);
      window.history.replaceState(null, "", window.location.pathname);
    }
  }, [params]);
  const [fullName, setFullName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [done, setDone] = useState(false);
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    if (!token.trim()) return setError("Invitation code is required.");
    if (!fullName.trim()) return setError("Full name is required.");
    if (password.length < 8) return setError("Password must be at least 8 characters.");

    setLoading(true);
    try {
      const response = await fetch(apiUrl("/auth/accept-invitation"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token.trim(), password, full_name: fullName.trim() }),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(
          response.status === 400
            ? "This invitation is invalid, expired, or has already been used. Ask your administrator for a new one."
            : typeof data.detail === "string"
              ? data.detail
              : "Could not accept the invitation. Try again."
        );
      }
      setDone(true);
      setTimeout(() => router.push("/login"), 1500);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Could not accept the invitation. Try again.");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login-panel">
        <div className="login-form-side">
          <div className="login-form-box">
            <h1 style={{ fontSize: "var(--text-h2)", fontWeight: 640, letterSpacing: "-0.02em" }}>
              Accept your invitation
            </h1>
            <p className="t-small" style={{ marginBottom: 24 }}>
              Join your organization on AegisForge. Your invitation is single-use.
            </p>

            {error && (
              <div className="error" role="alert" style={{ marginBottom: 16 }}>
                {error}
              </div>
            )}
            {done && (
              <div role="status" style={{ marginBottom: 16 }}>
                Account created. Redirecting to sign in…
              </div>
            )}

            <form onSubmit={handleSubmit} noValidate>
              <div className="form-group">
                <label htmlFor="token">Invitation code</label>
                <input id="token" type="text" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
              </div>
              <div className="form-group">
                <label htmlFor="fullName">Full Name</label>
                <input id="fullName" type="text" value={fullName} onChange={(e) => setFullName(e.target.value)} autoComplete="name" />
              </div>
              <div className="form-group">
                <label htmlFor="password">Password</label>
                <input id="password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} minLength={8} autoComplete="new-password" />
              </div>
              <button type="submit" className="primary" style={{ width: "100%", padding: 11, marginTop: 8 }} disabled={loading || done}>
                {loading ? "Please wait…" : "Accept invitation"}
              </button>
            </form>

            <p style={{ textAlign: "center", marginTop: 18, fontSize: 13, color: "var(--fg-muted)" }}>
              Already have an account?{" "}
              <Link href="/login" style={{ color: "var(--accent)", fontWeight: 600, textDecoration: "none" }}>
                Sign in
              </Link>
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

export default function AcceptInvitationPage() {
  return (
    <Suspense fallback={null}>
      <AcceptInvitationForm />
    </Suspense>
  );
}
