import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import RegisterPage from "./page";

const { pushMock, registerMock } = vi.hoisted(() => ({
  pushMock: vi.fn(),
  registerMock: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, back: vi.fn() }),
  usePathname: () => "/register",
  useSearchParams: () => ({ get: () => null }),
}));

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    register: registerMock,
    login: vi.fn(),
    token: null,
    isLoading: false,
    isAuthenticated: false,
    logout: vi.fn(),
  }),
}));

vi.mock("@/components/shell/AppShell", () => ({
  BrandMark: () => <span data-testid="brand">brand</span>,
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

describe("RegisterPage", () => {
  beforeEach(() => {
    pushMock.mockReset();
    registerMock.mockReset();
    window.localStorage.removeItem("aegisforge_token");
    window.localStorage.removeItem("aegisforge_email");
  });

  it("renders the registration form with all required fields", () => {
    render(<RegisterPage />);

    expect(screen.getByRole("heading", { name: /Create your account/i })).toBeInTheDocument();
    expect(screen.getByLabelText("Full Name")).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create Account/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /sign in/i })).toHaveAttribute("href", "/login");
  });

  it("shows field-level validation for missing full name", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/Full name is required/i)).toBeInTheDocument();
    });
    expect(registerMock).not.toHaveBeenCalled();
  });

  it("shows field-level validation for missing email", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/Email is required/i)).toBeInTheDocument();
    });
    expect(registerMock).not.toHaveBeenCalled();
  });

  it("shows field-level validation for missing password", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/Password is required/i)).toBeInTheDocument();
    });
    expect(registerMock).not.toHaveBeenCalled();
  });

  it("shows field-level validation for password shorter than 8 characters", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "short");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/at least 8 characters/i)).toBeInTheDocument();
    });
    expect(registerMock).not.toHaveBeenCalled();
  });

  it("rejects invalid email before calling the backend", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "not-an-email");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/valid email address/i)).toBeInTheDocument();
    });
    expect(registerMock).not.toHaveBeenCalled();
  });

  it("shows a backend validation error when registration fails", async () => {
    registerMock.mockRejectedValue(new Error("Email already registered"));
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/Email already registered/i)).toBeInTheDocument();
    });

    expect(pushMock).not.toHaveBeenCalled();
  });

  it("shows a network/server failure message when the backend is unreachable", async () => {
    registerMock.mockRejectedValue(new Error("Failed to fetch"));
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(screen.getByText(/Failed to fetch/i)).toBeInTheDocument();
    });

    expect(pushMock).not.toHaveBeenCalled();
  });

  it("shows the loading state and disables the button during submission", async () => {
    registerMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 50);
        })
    );
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    expect(button).toBeEnabled();

    await user.click(button);

    await waitFor(
      () => {
        expect(screen.getByRole("button", { name: /Please wait/i })).toBeDisabled();
      },
      { timeout: 2000 }
    );

    expect(registerMock).toHaveBeenCalledWith(
      "jane@corp.com",
      "password123",
      "Jane Doe"
    );
  });

  it("clears prior errors when the user starts editing again", async () => {
    registerMock.mockRejectedValue(new Error("Email already registered"));
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");
    await user.click(screen.getByRole("button", { name: /Create Account/i }));

    await waitFor(() => {
      expect(screen.getByText(/Email already registered/i)).toBeInTheDocument();
    });

    await user.clear(screen.getByLabelText("Email"));
    await user.type(screen.getByLabelText("Email"), "fresh@corp.com");

    await waitFor(
      () => {
        expect(screen.queryByText(/Email already registered/i)).not.toBeInTheDocument();
      },
      { timeout: 1500 }
    );
  });

  it("prevents duplicate submissions while a registration is in flight", async () => {
    registerMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 60);
        })
    );
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);
    await user.click(button);

    await waitFor(() => {
      expect(registerMock).toHaveBeenCalledTimes(1);
    });
  });

  it("creates the account, stores the token, and navigates to the workspace", async () => {
    registerMock.mockImplementation(async () => {
      window.localStorage.setItem("aegisforge_token", "new-token");
      return { access_token: "new-token" };
    });
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    const button = screen.getByRole("button", { name: /Create Account/i });
    await user.click(button);

    await waitFor(() => {
      expect(registerMock).toHaveBeenCalledWith(
        "jane@corp.com",
        "password123",
        "Jane Doe"
      );
      expect(pushMock).toHaveBeenCalledWith("/dashboard");
    });

    expect(window.localStorage.getItem("aegisforge_token")).toBe("new-token");
  });

  it("keeps the user on the registration page when the request fails", async () => {
    registerMock.mockRejectedValue(new Error("Something went wrong"));
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");

    await user.click(screen.getByRole("button", { name: /Create Account/i }));

    await waitFor(() => {
      expect(screen.getByText(/Something went wrong/i)).toBeInTheDocument();
    });

    expect(pushMock).not.toHaveBeenCalled();

    await waitFor(
      () => {
        expect(screen.getByRole("button", { name: /Create Account/i })).toBeEnabled();
      },
      { timeout: 2000 }
    );
  });

  it("shows the server's registration-closed message and does not navigate", async () => {
    registerMock.mockRejectedValueOnce(
      new Error("Public registration is disabled. Contact your organization administrator.")
    );
    const user = userEvent.setup();
    render(<RegisterPage />);
    await user.type(screen.getByLabelText("Full Name"), "Jane Doe");
    await user.type(screen.getByLabelText("Email"), "jane@corp.com");
    await user.type(screen.getByLabelText("Password"), "password123");
    await user.click(screen.getByRole("button", { name: /Create Account/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Public registration is disabled/i);
    expect(pushMock).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: /accept your invitation/i })).toHaveAttribute(
      "href",
      "/accept-invitation"
    );
  });
});
