import {
  describe,
  expect,
  it,
  vi,
  beforeEach,
  afterEach,
} from "vitest";
import {
  ApiClient,
  getApiBaseUrl,
  apiUrl,
  isAuthenticationError,
  AuthenticationError,
} from "@/lib/api";

describe("ApiClient", () => {
  let client: ApiClient;
  const fetchMock = vi.fn();

  beforeEach(() => {
    client = new ApiClient("http://test.local");
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends bearer token on authenticated requests", async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: () => Promise.resolve([{ id: "req-1" }]),
    });

    await client.listRequests("token-abc");

    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers["Authorization"]).toBe("Bearer token-abc");
  });

  it("posts JSON bodies with content-type header", async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({ id: "req-1", status: "created" }),
    });

    await client.createRequest("Do a thing", { scope: "x" }, "tok");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://test.local/api/v1/requests");
    expect(init.method).toBe("POST");
    expect(init.headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(init.body)).toEqual({
      intent: "Do a thing",
      context: { scope: "x" },
    });
  });

  it("throws the backend detail message on error responses", async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      json: () => Promise.resolve({ detail: "Invalid credentials" }),
    });

    await expect(client.login("a@b.com", "bad")).rejects.toThrow(
      "Invalid credentials"
    );
  });

  it("falls back to a status message when the error body is not JSON", async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 500,
      json: () => Promise.reject(new Error("not json")),
    });

    await expect(client.healthCheck()).rejects.toThrow(/HTTP 500/);
  });

  it("sends multipart form data for document upload", async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          document_id: "doc-1",
          chunk_count: 3,
          status: "completed",
        }),
    });

    const file = new File(["content"], "report.txt", {
      type: "text/plain",
    });
    await client.uploadDocument(file, "Report", "tok");

    const [, init] = fetchMock.mock.calls[0];
    expect(init.body).toBeInstanceOf(FormData);
    expect(init.headers["Content-Type"]).toBeUndefined(); // fetch sets it
    expect(init.method).toBe("POST");
  });

  it("handles 204 no-content responses", async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 204,
      json: () => Promise.reject(),
    });

    await client.deleteDocument("doc-1", "tok");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("throws AuthenticationError on 401 responses", async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      json: () => Promise.resolve({ detail: "Invalid credentials" }),
    });

    await expect(client.login("a@b.com", "bad")).rejects.toThrow(
      AuthenticationError
    );
  });

  it("dispatches unauthorized for a 401 on the current session", async () => {
    const handler = vi.fn();
    window.addEventListener("aegisforge:unauthorized", handler);
    window.localStorage.setItem("aegisforge_token", "tok-current");
    const c = new ApiClient("http://test.local");
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      json: () => Promise.resolve({ detail: "Expired" }),
    });

    await expect(c.listRequests("tok-current")).rejects.toThrow(
      AuthenticationError
    );
    expect(handler).toHaveBeenCalled();
    window.removeEventListener("aegisforge:unauthorized", handler);
  });

  it("does not dispatch unauthorized for a stale token", async () => {
    const handler = vi.fn();
    window.addEventListener("aegisforge:unauthorized", handler);
    window.localStorage.setItem("aegisforge_token", "tok-new");
    const c = new ApiClient("http://test.local");
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      json: () => Promise.resolve({ detail: "Expired" }),
    });

    await expect(c.listRequests("tok-old")).rejects.toThrow(
      AuthenticationError
    );
    expect(handler).not.toHaveBeenCalled();
    window.removeEventListener("aegisforge:unauthorized", handler);
  });

  it("does not dispatch unauthorized for public auth endpoints", async () => {
    const handler = vi.fn();
    window.addEventListener("aegisforge:unauthorized", handler);
    window.localStorage.setItem("aegisforge_token", "tok-current");
    const c = new ApiClient("http://test.local");
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      json: () => Promise.resolve({ detail: "Invalid credentials" }),
    });

    await expect(c.login("a@b.com", "bad")).rejects.toThrow(
      AuthenticationError
    );
    expect(handler).not.toHaveBeenCalled();
    window.removeEventListener("aegisforge:unauthorized", handler);
  });
});

describe("getApiBaseUrl", () => {
  const restoreEnv = () => {
    delete (process.env as Record<string, string | undefined>)
      .NEXT_PUBLIC_API_URL;
    delete (process.env as Record<string, string | undefined>).NODE_ENV;
  };

  beforeEach(() => {
    restoreEnv();
  });

  afterEach(() => {
    restoreEnv();
  });

  it("returns a configured URL unchanged", () => {
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "https://api.example.com";
    expect(getApiBaseUrl()).toBe("https://api.example.com");
  });

  it("rejects a missing URL in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    expect(() => getApiBaseUrl()).toThrow(
      /NEXT_PUBLIC_API_URL is not configured/
    );
  });

  it("rejects a localhost URL in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "http://localhost:8000";
    expect(() => getApiBaseUrl()).toThrow(
      /local\/loopback host/
    );
  });

  it("rejects a malformed URL in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "not a url";
    expect(() => getApiBaseUrl()).toThrow(
      /NEXT_PUBLIC_API_URL is malformed/
    );
  });

  it("rejects an unsupported protocol in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "ftp://host";
    expect(() => getApiBaseUrl()).toThrow(
      /NEXT_PUBLIC_API_URL must use http or https/
    );
  });

  it("rejects 127.0.0.1 in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "http://127.0.0.1:8000";
    expect(() => getApiBaseUrl()).toThrow(
      /local\/loopback host/
    );
  });

  it("rejects an IPv6 loopback address in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "http://[::1]:8000";
    expect(() => getApiBaseUrl()).toThrow(
      /local\/loopback host/
    );
  });

  it("rejects a localhost subdomain in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "http://api.localhost:8000";
    expect(() => getApiBaseUrl()).toThrow(
      /local\/loopback host/
    );
  });

  it("rejects embedded credentials in production", () => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      "production";
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "https://user:pass@api.example.com";
    expect(() => getApiBaseUrl()).toThrow(
      /embedded credentials/
    );
  });

  it("falls back to localhost when the URL is missing in development", () => {
    expect(getApiBaseUrl()).toBe("http://localhost:8000");
  });

  it("falls back to localhost when the URL is malformed in development", () => {
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "not a url";
    expect(getApiBaseUrl()).toBe("http://localhost:8000");
  });

  it("allows a localhost URL in development", () => {
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "http://localhost:8000";
    expect(getApiBaseUrl()).toBe("http://localhost:8000");
  });

  it("still resolves relative paths against the configured base in apiUrl", () => {
    (process.env as Record<string, string | undefined>).NEXT_PUBLIC_API_URL =
      "https://api.example.com";
    expect(apiUrl("/health")).toBe(
      "https://api.example.com/api/v1/health"
    );
  });
});

describe("isAuthenticationError", () => {
  it("recognizes AuthenticationError", () => {
    expect(
      isAuthenticationError(new AuthenticationError("unauthorized"))
    ).toBe(true);
  });

  it("recognizes error objects with a 401 code", () => {
    const err = new Error("forbidden");
    (err as unknown as Record<string, unknown>).code = 401;
    expect(isAuthenticationError(err)).toBe(true);
  });

  it("does not infer auth state from message text alone", () => {
    expect(isAuthenticationError(new Error("unauthorized"))).toBe(false);
    expect(
      isAuthenticationError(new Error("Invalid credentials"))
    ).toBe(false);
  });

  it("does not match unrelated errors", () => {
    expect(isAuthenticationError(new Error("Something else"))).toBe(
      false
    );
  });
});
