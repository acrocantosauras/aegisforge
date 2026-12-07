/**
 * API client for AegisForge backend.
 *
 * All communication goes through documented backend APIs only.
 * Authentication via JWT Bearer tokens.
 */

const API_PREFIX = "/api/v1";

/**
 * localStorage key used for the bearer token. Shared by the API client and the
 * auth provider so stale-request detection can compare against the live session.
 */
export const AEGIS_TOKEN_KEY = "aegisforge_token";

interface ApiOptions {
  method?: string;
  body?: unknown;
  token?: string;
  formData?: FormData;
}

interface ApiError {
  detail: string | { violations: string[] };
}

/**
 * Resolve the active API base URL at runtime.
 *
 * Local development may fall back to localhost so the local loop still works.
 * Any production build must have NEXT_PUBLIC_API_URL configured and valid; a
 * missing or malformed value fails explicitly rather than silently routing API
 * traffic to localhost.
 */
export function getApiBaseUrl(): string {
  const raw = process.env.NEXT_PUBLIC_API_URL;

  // Default for local development / tests only.
  const devFallback = "http://localhost:8000";
  const isProduction = process.env.NODE_ENV === "production";

  if (!raw || raw.trim() === "") {
    if (isProduction) {
      throw new Error(
        "NEXT_PUBLIC_API_URL is not configured. The frontend cannot default to " +
          "localhost in production. Set NEXT_PUBLIC_API_URL to the real API host."
      );
    }
    // eslint-disable-next-line no-console
    console.warn(
      "NEXT_PUBLIC_API_URL is not configured; falling back to the local development API (http://localhost:8000)."
    );
    return devFallback;
  }

  const url = raw.trim();

  try {
    const parsed = new URL(url);

    if (!["http:", "https:"].includes(parsed.protocol)) {
      throw new Error(
        `NEXT_PUBLIC_API_URL must use http or https (got ${parsed.protocol}).`
      );
    }

    if (parsed.username || parsed.password) {
      throw new Error(
        "NEXT_PUBLIC_API_URL must not include embedded credentials."
      );
    }

    if (!parsed.hostname) {
      throw new Error("NEXT_PUBLIC_API_URL must include a hostname.");
    }

    const isLoopback =
      parsed.hostname.toLowerCase() === "localhost" ||
      parsed.hostname.toLowerCase().endsWith(".localhost") ||
      parsed.hostname === "127.0.0.1" ||
      parsed.hostname.toLowerCase() === "::1" ||
      parsed.hostname.toLowerCase() === "[::1]";

    if (isLoopback) {
      if (isProduction) {
        throw new Error(
          "NEXT_PUBLIC_API_URL resolves to a local/loopback host, which is not " +
            "acceptable in production. Set it to the real API host."
        );
      }
    }

    return url;
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "Invalid NEXT_PUBLIC_API_URL value.";
    if (isProduction) {
      throw new Error(
        `NEXT_PUBLIC_API_URL is malformed: ${message}. Set it to a valid http(s) URL.`
      );
    }
    // eslint-disable-next-line no-console
    console.warn(
      `NEXT_PUBLIC_API_URL is malformed (${message}); falling back to the local development API (http://localhost:8000).`
    );
    return devFallback;
  }
}

/**
 * Resolve the configured base URL lazily at request/render time instead of at
 * module load. Evaluating it eagerly at import time broke Next.js static
 * page-data collection (and any test that imported the module) whenever
 * production configuration was absent, even on force-dynamic routes.
 *
 * Callers that need the value should invoke getApiBaseUrl() directly.
 */

/**
 * Paths that are part of the public authentication flow and must never be
 * intercepted by session-invalidation logic.
 */
export const PUBLIC_AUTH_PATHS = new Set([
  "/auth/login",
  "/auth/register",
]);

/**
 * Decide whether a given path is part of the public authentication flow.
 *
 * Only the backend auth endpoints are public. Everything else in this
 * application expects an active session.
 */
export function isPublicAuthPath(path: string): boolean {
  const normalized = path.split("?")[0];
  return PUBLIC_AUTH_PATHS.has(normalized);
}

/**
 * Determine whether a thrown API error should be treated as an authentication
 * failure that warrants clearing the local session.
 *
 * This helper only trusts explicit HTTP 401 markers: an AuthenticationError,
 * or an Error carrying a 401 `code`/`status`/`statusCode`. It deliberately does
 * not infer auth state from human-readable message text, because messages are
 * not a stable contract and can over-match unrelated failures.
 */
export function isAuthenticationError(error: unknown): boolean {
  if (error instanceof AuthenticationError) return true;

  if (error instanceof Error) {
    const record = error as unknown as Record<string, unknown>;
    if (
      record.code === 401 ||
      record.status === 401 ||
      record.statusCode === 401
    ) {
      return true;
    }
  }

  return false;
}

/**
 * Thrown by the client when the backend responds with 401.
 *
 * This is the canonical marker used by the auth layer to trigger session
 * invalidation without parsing generic error strings everywhere.
 */
export class AuthenticationError extends Error {
  constructor(
    message: string,
    public readonly statusCode: number = 401
  ) {
    super(message);
    this.name = "AuthenticationError";
  }
}

/**
 * Build an absolute API URL for a given path.
 *
 * This is the safe point at which the configured base URL is combined with the
 * API prefix and the request path. If the configuration is invalid in a
 * production build, this throws rather than forming a localhost URL.
 */
export function apiUrl(path: string): string {
  return `${getApiBaseUrl()}${API_PREFIX}${path}`;
}

export class ApiClient {
  private baseUrl: string | undefined;

  constructor(baseUrl?: string) {
    this.baseUrl = baseUrl;
  }

  private async request<T>(
    path: string,
    options: ApiOptions = {}
  ): Promise<T> {
    const { method = "GET", body, token, formData } = options;

    const headers: Record<string, string> = {};
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }

    let requestBody: string | FormData | undefined;
    if (formData) {
      requestBody = formData;
    } else if (body) {
      headers["Content-Type"] = "application/json";
      requestBody = JSON.stringify(body);
    }

    const baseUrl = this.baseUrl ?? getApiBaseUrl();

    const response = await fetch(
      `${baseUrl}${API_PREFIX}${path}`,
      {
        method,
        headers,
        body: requestBody,
      }
    );

    if (!response.ok) {
      const errorData: ApiError = await response.json().catch(() => ({
        detail: `HTTP ${response.status}: ${response.statusText}`,
      }));

      const detail = typeof errorData.detail === "string" ? errorData.detail : JSON.stringify(errorData.detail);

      if (response.status === 401) {
        // Only invalidate the local session for authenticated requests to
        // non-public endpoints. Public auth endpoints (login/register) are
        // how a session is created, and a 401 there is a credential failure,
        // not a session expiry. Unauthenticated requests (no token) have no
        // session to clear.
        if (token && !isPublicAuthPath(path) && typeof window !== "undefined") {
          // Only invalidate when the failing request still belongs to the
          // current session. A delayed 401 from a previous token (after the
          // user has re-authenticated) must not tear down the new session.
          let currentToken: string | null = null;
          try {
            currentToken = window.localStorage.getItem(AEGIS_TOKEN_KEY);
          } catch {
            currentToken = null;
          }
          if (currentToken === token) {
            window.dispatchEvent(new CustomEvent("aegisforge:unauthorized"));
          }
        }
        throw new AuthenticationError(detail, response.status);
      }

      throw new Error(detail);
    }

    if (response.status === 204) {
      return undefined as T;
    }

    return response.json();
  }

  // Auth
  /** Create the account, then log in to obtain the session token.
   *
   * The backend register endpoint returns the created user (201), not a
   * token — authentication requires a separate /auth/login call.
   */
  async register(email: string, password: string, fullName: string) {
    const user = await this.request<{
      id: string;
      email: string;
      full_name: string;
    }>("/auth/register", {
      method: "POST",
      body: { email, password, full_name: fullName },
    });
    return this.login(email, password);
  }

  async login(email: string, password: string) {
    return this.request<{
      access_token: string;
      token_type: string;
    }>("/auth/login", {
      method: "POST",
      body: { email, password },
    });
  }

  // Requests
  async createRequest(
    intent: string,
    context: Record<string, unknown> = {},
    token: string
  ) {
    return this.request<{
      id: string;
      organization_id: string;
      status: string;
    }>("/requests", { method: "POST", body: { intent, context }, token });
  }

  async listRequests(token: string) {
    return this.request<
      { id: string; intent: string; status: string; created_at: string }[]
    >("/requests", { token });
  }

  /** Execution history: this user's requests, newest first. */
  async getRequestHistory(token: string) {
    return this.request<RequestHistoryItem[]>("/requests", { token });
  }

  async getRequest(id: string, token: string) {
    return this.request<{
      id: string;
      intent: string;
      status: string;
      context: Record<string, unknown>;
      created_at: string;
    }>(`/requests/${id}`, { token });
  }

  // Execution
  async executeRequest(requestId: string, token: string) {
    return this.request<{
      request_id: string;
      workflow_id: string;
      status: string;
      final_result: Record<string, unknown>;
      errors: string[];
    }>(`/execution/requests/${requestId}/execute`, { method: "POST", token });
  }

  /** Submit a job to the distributed worker queue (202 + job_id). */
  async executeRequestAsync(requestId: string, token: string) {
    return this.request<{
      request_id: string;
      workflow_id: string;
      job_id: string;
      status: string;
      message: string;
    }>(`/execution/requests/${requestId}/execute-async`, {
      method: "POST",
      token,
    });
  }

  // Workflows
  /** Resolve the latest workflow for a request (tenant + owner scoped). */
  async getWorkflowByRequest(requestId: string, token: string) {
    return this.request<{
      request_id: string;
      workflow_id: string;
      status: string;
    }>(`/workflows/by-request/${requestId}`, { token });
  }

  async getWorkflowTasks(workflowId: string, token: string) {
    return this.request<{
      workflow_id: string;
      request_id: string;
      status: string;
      tasks: WorkflowTask[];
    }>(`/workflows/${workflowId}/tasks`, { token });
  }

  async getWorkflowGraph(workflowId: string, token: string) {
    return this.request<WorkflowGraph>(`/workflows/${workflowId}`, { token });
  }

  async getWorkflowEvaluation(workflowId: string, token: string) {
    return this.request<{
      workflow_id: string;
      request_id: string;
      evaluation: WorkflowEvaluation;
    }>(`/workflows/${workflowId}/evaluations`, { token });
  }

  /** Final synthesized result: answer, citations, evidence, tools. */
  async getWorkflowResult(workflowId: string, token: string) {
    return this.request<WorkflowResult>(`/workflows/${workflowId}/result`, {
      token,
    });
  }

  // Documents
  async uploadDocument(file: File, title: string, token: string) {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("title", title);

    return this.request<{
      document_id: string;
      title: string;
      chunk_count: number;
      status: string;
      message: string;
    }>("/documents", { method: "POST", formData, token });
  }

  async listDocuments(token: string) {
    return this.request<{
      documents: {
        id: string;
        title: string;
        content_type: string;
        chunk_count: number;
        status: string;
        created_at: string;
      }[];
      total: number;
      page: number;
      page_size: number;
    }>("/documents", { token });
  }

  async deleteDocument(id: string, token: string) {
    await this.request(`/documents/${id}`, { method: "DELETE", token });
  }

  // Approvals
  async listApprovals(token: string) {
    return this.request<{
      approvals: {
        approval_id: string;
        job_id: string;
        request_id: string;
        action_description: string;
        risk_level: string;
        status: string;
        reason: string;
        created_at: string;
      }[];
      total: number;
    }>("/approvals", { token });
  }

  async approveRequest(
    approvalId: string,
    decisionReason: string,
    token: string
  ) {
    return this.request<{
      approval_id: string;
      status: string;
    }>(`/approvals/${approvalId}/approve`, {
      method: "POST",
      body: { decision_reason: decisionReason },
      token,
    });
  }

  async rejectRequest(
    approvalId: string,
    decisionReason: string,
    token: string
  ) {
    return this.request<{
      approval_id: string;
      status: string;
    }>(`/approvals/${approvalId}/reject`, {
      method: "POST",
      body: { decision_reason: decisionReason },
      token,
    });
  }

  // Evaluation
  async getMetrics(token: string) {
    return this.request<{
      count: number;
      avg_workflow_duration_ms: number;
      total_tool_calls: number;
      total_retries: number;
      total_failures: number;
      success_rate: number;
    }>("/evaluation/metrics", { token });
  }

  // Audit
  async listAuditEvents(token: string, limit: number = 50) {
    return this.request<{
      events: {
        id: string;
        action: string;
        resource_type: string;
        resource_id: string;
        outcome: string;
        created_at: string;
      }[];
    }>(`/audit?limit=${limit}`, { token });
  }

  // Agents
  async listAgents(token: string) {
    return this.request<{
      agents: {
        agent_type: string;
        name: string;
        description: string;
        capabilities: string[];
      }[];
      total: number;
    }>("/agents", { token });
  }

  // Tools & MCP
  async listTools(token: string) {
    return this.request<{
      tools: {
        name: string;
        description: string;
        version: string;
        permission_requirements: string[];
        timeout_seconds: number;
        requires_approval: boolean;
        risk_level: string;
        read_only: boolean;
        external_side_effect: boolean;
        data_sensitivity: string;
      }[];
      total: number;
    }>("/tools", { token });
  }

  async listMCPServers(token: string) {
    return this.request<{
      servers: {
        server_id: string;
        name: string;
        description: string;
        version: string;
        transport: string;
        enabled: boolean;
        allowed_tools: string[];
        risk_level: string;
        read_only_default: boolean;
        timeout_seconds: number;
        health: Record<string, unknown>;
        tool_count: number;
      }[];
      total: number;
    }>("/mcp/servers", { token });
  }

  async listMCPTools(token: string) {
    return this.request<{
      tools: {
        name: string;
        server_id: string;
        tool_name: string;
        description: string;
        risk_level: string;
        read_only: boolean;
      }[];
      total: number;
    }>("/mcp/tools", { token });
  }

  // Health
  async healthCheck() {
    return this.request<{ status: string }>("/health");
  }

  /** Real component status: database, Redis, workers, queue depth.
   *
   * `/system` is an authenticated operational endpoint — the bearer token is
   * required, otherwise every call 401s and no status can be shown.
   */
  async systemStatus(token?: string | null) {
    return this.request<SystemStatus>("/system", { token: token ?? undefined });
  }
}

export interface RequestHistoryItem {
  id: string;
  intent: string;
  status: string;
  created_at: string;
}
export interface Citation {
  id?: string;
  title?: string;
  source?: string;
  document_id?: string;
  chunk_id?: string;
  quality_score?: number;
  score?: number;
}
export interface WorkflowTask {
  task_id: string;
  status: string;
  dependencies?: string[];
  approval_required?: boolean;
  agent_type?: string;
  description?: string;
  summary?: string;
  duration_ms?: number | null;
  retries?: number;
  tools_used?: string[];
  evidence_count?: number;
  errors?: string[];
}

export interface WorkflowGraph {
  workflow_id?: string;
  request_id?: string;
  status?: string;
  nodes: { task_id: string; agent_type: string; status: string }[];
  edges: { from: string; to: string }[];
}

export interface WorkflowEvaluation {
  overall_score?: number;
  planning?: {
    task_count?: number;
    parallel_waves?: number;
    overall_score?: number;
    score?: number;
    plan_valid?: boolean;
    has_dependencies?: boolean;
    has_tool_permissions?: boolean;
    agent_type_diversity?: number;
    validation_errors?: string[];
  };
  collaboration?: {
    score?: number;
    information_passed_ratio?: number;
    total_tasks?: number;
    tasks_with_references?: number;
    references_resolved?: number;
    references_failed?: number;
    conflicting_outputs?: number;
    missing_evidence_tasks?: number;
    redundant_tasks?: number;
  };
  final_response?: {
    score?: number;
    produced?: boolean;
    grounded?: boolean;
    citation_count?: number;
    complete?: boolean;
    failed_upstream_count?: number;
  };
}

export interface WorkflowResult {
  workflow_id?: string;
  request_id?: string;
  status?: string;
  answer: string;
  citations: Citation[];
  evidence: Record<string, unknown>[];
  tools_used: string[];
  agent_type?: string;
  confidence?: number | null;
  failed_upstream: string[];
  errors: string[];
  summary?: string;
}

export interface SystemStatus {
  status: "healthy" | "degraded";
  components: {
    api: string;
    database: string;
    redis: string;
    workers: {
      status: "ok" | "none_active";
      active: number;
      healthy: number;
      list: {
        worker_id: string;
        last_heartbeat_age_seconds: number;
        healthy: boolean;
      }[];
    };
    queue: {
      status?: string;
      depth: number;
    };
  };
}

export const apiClient = new ApiClient();
