/* Typed API client. Every call maps 1:1 to a backend route.
   Mutating calls fetch + attach the CSRF double-submit token automatically. */

import type {
  AgentCommit,
  AgentDefinition,
  AgentPreview,
  AgentSaveResult,
  AgentSpec,
  ActionRequest,
  AgentRunDetail,
  ApplyPreview,
  ApplyResult,
  Agents,
  AutoUpdates,
  CustomBuilds,
  RebuildRequest,
  RepoPullPlan,
  RepoPullResult,
  ActionResponse,
  BeszelContainer,
  CategoryIconRequest,
  CategoryInfo,
  CategoryOrderRequest,
  CategoryRenameRequest,
  Csrf,
  DiscordLinks,
  Health,
  HostCharts,
  Me,
  Overview,
  ProvingFiles,
  ProvingLinkable,
  ProvingOverview,
  ProvingRulesDef,
  ProvingRulesPreview,
  ProvingRulesSaveResult,
  ProvingRuleValues,
  ProvingStackDetail,
  SecuritySummary,
  ServiceSecurity,
  ServiceDetail,
  ServiceSummary,
  SettingsPayload,
  SettingsRequest,
  Stats,
  TagDeleteRequest,
  TagInfo,
  TagMutationResult,
  TagRenameRequest,
  UpdateBatchRequest,
  UpdateBatchResponse,
  Updates,
} from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(`API ${status}: ${detail}`);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    credentials: "same-origin",
    ...init,
  });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(resp.status, detail);
  }
  const contentType = resp.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    return (await resp.json()) as T;
  }
  return (await resp.text()) as T;
}

let csrfToken: string | null = null;

async function csrf(): Promise<string> {
  if (csrfToken === null) {
    csrfToken = (await request<Csrf>("/api/csrf")).token;
  }
  return csrfToken;
}

async function mutate<T>(path: string, method: "POST" | "PUT", body?: unknown): Promise<T> {
  return request<T>(path, {
    method,
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": await csrf(),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export type WebMode = "watch" | "listed" | "none";
export type EgressMember = {
  name: string;
  membershipReason: string | null;
  policy: null | {
    mode: WebMode;
    subnet: string;
    sites: string[];
    observed: { total: number; recent: Record<string, { count: number; last: string }> };
  };
};
export type EgressEdit =
  | { op: "set_mode"; mode: WebMode }
  | { op: "add_site" | "remove_site"; site: string }
  | { op: "enroll" | "detach"; confirm: true };

export const api = {
  egress: (id: string) => request<{ services: EgressMember[] }>(`/api/services/${encodeURIComponent(id)}/egress`),
  changeEgress: (id: string, service: string, change: EgressEdit) =>
    mutate<{ warning?: string }>(`/api/services/${encodeURIComponent(id)}/egress`, "POST", { service, ...change }),
  health: () => request<Health>("/api/health"),
  me: () => request<Me>("/api/me"),
  discord: () => request<DiscordLinks>("/api/discord"),
  unlinkDiscord: (discordId: string) =>
    mutate<Pick<DiscordLinks, "links">>("/api/discord/unlink", "POST", { discordId }),
  overview: () => request<Overview>("/api/overview"),
  hostCharts: () => request<HostCharts>("/api/host/charts"),
  services: () => request<ServiceSummary[]>("/api/services"),
  service: (id: string) => request<ServiceDetail>(`/api/services/${id}`),
  stats: (id: string) => request<Stats>(`/api/services/${id}/stats`),
  beszelContainers: (id: string) =>
    request<BeszelContainer[]>(`/api/services/${id}/beszel`),
  compose: (id: string) => request<string>(`/api/services/${id}/compose`),
  putSettings: (id: string, patch: SettingsRequest) =>
    mutate<SettingsPayload>(`/api/services/${id}/settings`, "PUT", patch),
  action: (id: string, action: ActionRequest) =>
    mutate<ActionResponse>(`/api/services/${id}/actions`, "POST", action),
  updates: () => request<Updates>("/api/updates"),
  refreshUpdates: () => mutate<Updates>("/api/updates/refresh", "POST"),
  applyUpdates: (body: UpdateBatchRequest) =>
    mutate<UpdateBatchResponse>("/api/updates/apply", "POST", body),
  autoUpdates: () => request<AutoUpdates>("/api/autoupdate"),
  builds: () => request<CustomBuilds>("/api/builds"),
  rebuild: (id: string, body: RebuildRequest) =>
    mutate<ActionResponse>(`/api/builds/${id}/rebuild`, "POST", body),
  repoCheck: () => mutate<RepoPullPlan>("/api/repo/check", "POST"),
  repoPull: (body: { head: string; upstream: string }) =>
    mutate<RepoPullResult>("/api/repo/pull", "POST", body),
  runAutoUpdates: (unit?: string) =>
    mutate<{ started: boolean }>("/api/autoupdate/run", "POST", unit ? { unit } : {}),
  resumeAutoUpdate: (unit: string) =>
    mutate<{ resumed: string }>("/api/autoupdate/resume", "POST", { unit }),

  // Category management (G1)
  categories: () => request<CategoryInfo[]>("/api/categories"),
  renameCategory: (body: CategoryRenameRequest) =>
    mutate<TagMutationResult>("/api/categories/rename", "POST", body),
  setCategoryIcon: (body: CategoryIconRequest) =>
    mutate<CategoryIconRequest>("/api/categories/icon", "POST", body),
  setCategoryOrder: (body: CategoryOrderRequest) =>
    mutate<CategoryOrderRequest>("/api/categories/order", "POST", body),

  // Cross-service tag management (G1)
  tags: () => request<TagInfo[]>("/api/tags"),
  renameTag: (body: TagRenameRequest) =>
    mutate<TagMutationResult>("/api/tags/rename", "POST", body),
  deleteTag: (body: TagDeleteRequest) =>
    mutate<TagMutationResult>("/api/tags/delete", "POST", body),
  // Security (cve-scanner findings + Claude's verdicts)
  security: () => request<SecuritySummary>("/api/security"),
  serviceSecurity: (id: string) => request<ServiceSecurity>(`/api/services/${id}/security`),
  reassessSecurity: (id: string) =>
    mutate<{ asked: number; rescanning: boolean }>(`/api/services/${id}/security/reassess`, "POST"),
  reassessAllSecurity: () => mutate<{ asked: number }>("/api/security/reassess", "POST"),
  askSecurity: (id: string, question: string) =>
    mutate<{ ok: boolean; cardUrl?: string | null }>(`/api/services/${id}/security/ask`, "POST", {
      question,
    }),

  // Agents (claude-dispatcher), read-only
  agents: (filter: { agent?: string | null; status?: string | null } = {}) => {
    const q = new URLSearchParams();
    if (filter.agent) q.set("agent", filter.agent);
    if (filter.status) q.set("status", filter.status);
    const qs = q.toString();
    return request<Agents>(`/api/agents${qs ? `?${qs}` : ""}`);
  },
  startAgentRun: (name: string, request: string, session?: string) =>
    mutate<{ id: string }>(`/api/agents/${encodeURIComponent(name)}/runs`, "POST", session ? { request, session } : { request }),
  pullRequest: (session: string, text: { title?: string; description?: string; link?: string } = {}) =>
    mutate<{ number: number; url: string; created: boolean }>(
      `/api/agents/sessions/${encodeURIComponent(session)}/pull-request`,
      "POST",
      text,
    ),
  /** A newer copy of the conversation's repo at its next message. */
  updateRepo: (session: string) =>
    mutate<{ ok: boolean; detail: string }>(`/api/agents/sessions/${encodeURIComponent(session)}/update-repo`, "POST"),
  applyPreview: (session: string) =>
    request<ApplyPreview>(`/api/agents/sessions/${encodeURIComponent(session)}/apply`),
  applyToServer: (session: string, body: { sha256: string; message?: string; link?: string }) =>
    mutate<ApplyResult>(`/api/agents/sessions/${encodeURIComponent(session)}/apply`, "POST", body),
  /** Allow or keep blocked something an agent asked for, of any kind, for one
   *  conversation. With `continueRun`, allowing for a conversation that isn't
   *  running makes it go on by itself; its new run's id comes back. */
  answerPermission: (session: string, kind: string, subject: string, allow: boolean, continueRun = false) =>
    mutate<{ ok: boolean; detail: string; run?: string | null }>(
      `/api/agents/sessions/${encodeURIComponent(session)}/permissions`,
      "POST",
      { kind, subject, answer: allow ? "allow" : "block", continue: continueRun },
    ),
  // The agent editor
  agentDefinition: (name: string) =>
    request<AgentDefinition>(`/api/agents/${encodeURIComponent(name)}/definition`),
  agentPreview: (name: string, body: { spec?: AgentSpec; files?: Record<string, string>; version: string }) =>
    mutate<AgentPreview>(`/api/agents/${encodeURIComponent(name)}/preview`, "POST", body),
  agentSave: (
    name: string,
    body: { spec?: AgentSpec; files?: Record<string, string>; version: string; sha256: string; message: string; mode: "server" | "pr" },
  ) => mutate<AgentSaveResult>(`/api/agents/${encodeURIComponent(name)}/save`, "POST", body),
  agentHistory: (name: string) =>
    request<{ commits: AgentCommit[] }>(`/api/agents/${encodeURIComponent(name)}/history`),
  agentHistoryDiff: (name: string, commit: string) =>
    request<{ patch: string }>(`/api/agents/${encodeURIComponent(name)}/history/${encodeURIComponent(commit)}`),
  sessionAgentFiles: (session: string, name: string) =>
    request<{ files: Record<string, string>; spec: AgentSpec }>(
      `/api/agents/sessions/${encodeURIComponent(session)}/agent-files?name=${encodeURIComponent(name)}`,
    ),
  agentRun: (id: string) => request<AgentRunDetail>(`/api/agents/runs/${encodeURIComponent(id)}`),

  // Proving stacks (through the claude-dispatcher)
  proving: () => request<ProvingOverview>("/api/proving"),
  provingStack: (name: string) => request<ProvingStackDetail>(`/api/proving/stacks/${encodeURIComponent(name)}`),
  provingLogs: (name: string, service: string, lines = 200) =>
    request<{ text: string }>(
      `/api/proving/stacks/${encodeURIComponent(name)}/logs?service=${encodeURIComponent(service)}&lines=${lines}`,
    ),
  provingFiles: (name: string, snapshot?: number | null) =>
    request<ProvingFiles>(
      `/api/proving/stacks/${encodeURIComponent(name)}/files${snapshot != null ? `?snapshot=${snapshot}` : ""}`,
    ),
  provingAction: (name: string, action: "restart" | "extend" | "down" | "run-again" | "delete", snapshot?: number | null) =>
    mutate<{ detail?: string; expires?: number | null }>(
      `/api/proving/stacks/${encodeURIComponent(name)}/${action}`,
      "POST",
      snapshot != null ? { snapshot } : {},
    ),

  /** Allow a link from a stack to a real service, or keep it blocked (which also takes an allowed one away). */
  provingLinkAnswer: (id: number, allow: boolean) =>
    mutate<{ ok: boolean; detail?: string }>(`/api/proving/links/${id}/answer`, "POST", {
      answer: allow ? "allow" : "block",
    }),

  // A stack's Settings and Files tabs.
  provingSetExpiry: (name: string, expires: number) =>
    mutate<{ expires: number }>(`/api/proving/stacks/${encodeURIComponent(name)}/expiry`, "POST", { expires }),
  provingSetLimits: (name: string, services: Record<string, { memory: number; cpus: number }>) =>
    mutate<{ detail?: string }>(`/api/proving/stacks/${encodeURIComponent(name)}/limits`, "POST", { services }),
  provingLinkable: (name: string) =>
    request<{ services: ProvingLinkable[] }>(`/api/proving/stacks/${encodeURIComponent(name)}/linkable`),
  provingAddLink: (name: string, target: string, port: number) =>
    mutate<{ detail?: string }>(`/api/proving/stacks/${encodeURIComponent(name)}/link`, "POST", { target, port }),
  provingDeploy: (name: string, files: Record<string, string>) =>
    mutate<{ detail?: string }>(`/api/proving/stacks/${encodeURIComponent(name)}/deploy`, "POST", { files }),

  // The Proving rules page (proving/rules.yaml).
  provingRules: () => request<ProvingRulesDef>("/api/proving/rules"),
  provingRulesPreview: (body: { values: ProvingRuleValues; version: string }) =>
    mutate<ProvingRulesPreview>("/api/proving/rules/preview", "POST", body),
  provingRulesSave: (body: { values: ProvingRuleValues; version: string; sha256: string; message: string; mode: "server" | "pr" }) =>
    mutate<ProvingRulesSaveResult>("/api/proving/rules/save", "POST", body),
  provingRulesHistory: () => request<{ commits: AgentCommit[] }>("/api/proving/rules/history"),
  provingRulesHistoryDiff: (commit: string) =>
    request<{ patch: string }>(`/api/proving/rules/history/${encodeURIComponent(commit)}`),

  /** SSE log stream; caller owns the EventSource lifecycle. */
  logStream: (id: string) => new EventSource(`/api/services/${id}/logs`),
};
