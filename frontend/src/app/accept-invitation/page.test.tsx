import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import AcceptInvitationPage from "./page";

const { pushMock } = vi.hoisted(() => ({ pushMock: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, back: vi.fn() }),
  usePathname: () => "/accept-invitation",
  useSearchParams: () => ({ get: (k: string) => (k === "token" ? "tok-from-link-0123456789" : null) }),
}));

describe("AcceptInvitationPage", () => {
  beforeEach(() => {
    pushMock.mockReset();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("prefills the code from the link and validates the form", async () => {
    const user = userEvent.setup();
    render(<AcceptInvitationPage />);
    expect((screen.getByLabelText("Invitation code") as HTMLInputElement).value).toBe("tok-from-link-0123456789");
    await user.click(screen.getByRole("button", { name: /accept invitation/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/full name is required/i);
    await user.type(screen.getByLabelText("Full Name"), "Ada");
    await user.type(screen.getByLabelText("Password"), "short");
    await user.click(screen.getByRole("button", { name: /accept invitation/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/at least 8/i);
  });

  it("posts the invitation and redirects to sign in on success", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 201, json: async () => ({}) });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<AcceptInvitationPage />);
    await user.type(screen.getByLabelText("Full Name"), "Ada Lovelace");
    await user.type(screen.getByLabelText("Password"), "SecurePass123!");
    await user.click(screen.getByRole("button", { name: /accept invitation/i }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain("/api/v1/auth/accept-invitation");
    expect(JSON.parse(init.body)).toEqual({
      token: "tok-from-link-0123456789",
      password: "SecurePass123!",
      full_name: "Ada Lovelace",
    });
    expect(await screen.findByRole("status")).toHaveTextContent(/account created/i);
  });

  it("shows an actionable message for an invalid, used or expired invitation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: false, status: 400, json: async () => ({ detail: "Invalid or expired invitation" }) })
    );
    const user = userEvent.setup();
    render(<AcceptInvitationPage />);
    await user.type(screen.getByLabelText("Full Name"), "Ada");
    await user.type(screen.getByLabelText("Password"), "SecurePass123!");
    await user.click(screen.getByRole("button", { name: /accept invitation/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/invalid, expired, or has already been used/i);
    expect(pushMock).not.toHaveBeenCalled();
  });

  it("reads the token from the URL fragment and scrubs it from the address bar", async () => {
    window.history.replaceState(null, "", "/accept-invitation#token=FRAGMENT-TOKEN-0123456789");
    const replaceSpy = vi.spyOn(window.history, "replaceState");
    render(<AcceptInvitationPage />);
    await waitFor(() =>
      expect((screen.getByLabelText("Invitation code") as HTMLInputElement).value).toBe("FRAGMENT-TOKEN-0123456789")
    );
    expect(replaceSpy).toHaveBeenCalledWith(null, "", "/accept-invitation");
    expect(window.location.hash).toBe("");
    replaceSpy.mockRestore();
  });
});

