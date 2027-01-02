/* Hand-written TypeScript mirror of backend models.py — the API contract.
   Keep in lockstep with alpenglow_dashboard/models.py; do not drift. */

export type Status = "up" | "down" | "restarting" | "updating";
export type Tier = "public" | "tailnet" | "internal" | "management";
export type ActionName = "restart" | "stop" | "start" | "pull";

// GET /api/health
export interface Health {
  status: string;
  version: string;
}

// GET /api/me
export interface Me {
  user: string;
  groups: string[];
  isAdmin: boolean;
}

// GET /api/csrf
export interface Csrf {
  token: string;
}

// GET /api/overview
export interface OverviewServices {
  up: number;
  down: number;
  total: number;
}

/** Services with open security findings, by Claude's verdict. */
export interface SecurityCounts {
  actNow: number;
  nextUpgrade: number;
  waitingUpstream: number;
  notAffected: number;
  waiting: number;
}

export interface OverviewUpdates {
  /** null when the update tracker can't be read. */
  count: number | null;
  /** null until the cve-scanner has written its first scan. */
  security?: SecurityCounts | null;
}

export interface MonitorRef {
  name: string;
  status: string; // up | down | pending | maintenance | unknown
}

export interface OverviewMonitors {
  up: number | null;
  total: number | null;
  note: string | null;
  monitors: MonitorRef[];
  url: string | null;
}

export interface OverviewBackups {
  pgAgo: string | null;
  kopiaAgo: string | null;
  pgAt: string | null;
  kopiaAt: string | null;
  ok: boolean | null;
}

export interface OverviewHost {
  load1: number | null;
  load5: number | null;
  load15: number | null;
  cpuPct: number | null;
  memUsed: number | null;
  memTotal: number | null;
  swapUsed: number | null;
  swapTotal: number | null;
  cpuTemp: number | null; // °C, from Beszel
  uptime: number | null; // seconds, from Beszel
}

export interface StoragePool {
  name: string;
  state: string;
  used: number | null; // usable used (parity excluded)
  size: number | null; // usable total (parity excluded)
  rawUsed: number | null; // raw zpool alloc (incl. parity)
  rawSize: number | null; // raw zpool size (incl. parity)
  scrubAgo: string | null;
  errors: number | null;
}

export interface StorageFs {
  label: string;
  used: number | null;
  size: number | null;
  pct: number | null;
}

export interface OverviewStorage {
  pools: StoragePool[];
  fs: StorageFs[];
}

export interface OverviewMeta {
  host: string;
  branch: string;
}

export interface Overview {
  services: OverviewServices;
  updates: OverviewUpdates;
  monitors: OverviewMonitors;
  backups: OverviewBackups;
  host: OverviewHost;
  storage: OverviewStorage;
  polledAt: string;
  meta: OverviewMeta;
}

// GET /api/services , /api/services/{id}
export interface ContainerRef {
  name: string;
  status: string;
}

export interface ServiceSummary {
  id: string;
  name: string;
  category: string;
  icon: string;
  description: string;
  image: string;
  currentVersion: string;
  latestVersion: string | null;
  releasedAt: string | null;
  changelogUrl: string | null;
  status: Status;
  uptimeSeconds: number | null;
  url: string | null; // the one Open goes to
  urls: string[]; // every host it's served on, url first
  redirectUrls: string[]; // hosts that only redirect to one of urls
  tier: Tier;
  containers: ContainerRef[];
  tags: string[];
  restartPolicy: string;
  ports: string;
  memLimit: string | null;
}

export interface ServiceDetail extends ServiceSummary {
  composePath: string;
  projectName: string;
  primaryContainer: string | null;
}

// GET /api/services/{id}/stats
export interface StatPoint {
  t: number;
  v: number;
}

export interface StatsHistory {
  cpu: StatPoint[];
  mem: StatPoint[];
}

export interface StatsCurrent {
  cpuPct: number | null;
  memUsed: number | null;
  memLimit: number | null;
  netIO: string | null;
  blockIO: string | null;
  pids: number | null;
  restarts: number | null;
}

export interface Stats {
  history: StatsHistory;
  current: StatsCurrent;
}

// GET /api/host/charts — recent host time-series from Beszel.
// cpu/mem in %, temp in °C, bandwidth in bytes/s.
export interface HostCharts {
  cpu: StatPoint[];
  mem: StatPoint[];
  temp: StatPoint[];
  bandwidth: StatPoint[];
}

// GET /api/services/{id}/beszel — live per-container stats from Beszel.
// cpu in %, memory in MiB.
export interface BeszelContainer {
  name: string;
  cpu: number | null;
  memory: number | null;
  net: number | null;
  status: string | null;
  image: string | null;
  cpuHistory: StatPoint[];
  memHistory: StatPoint[];
}

// PUT /api/services/{id}/settings
// Partial update: omit a field to leave it unchanged. `category: null` clears
// the per-service override (falling back to the metadata default).
export interface SettingsRequest {
  tags?: string[];
  category?: string | null;
}

export interface SettingsPayload {
  tags: string[];
  category: string | null;
}

// GET /api/categories , category management (G1)
export interface CategoryInfo {
  name: string;
  icon: string;
  order: number;
  count: number;
}

export interface CategoryRenameRequest {
  name: string;
  to: string;
}

export interface CategoryIconRequest {
  name: string;
  icon: string;
}

export interface CategoryOrderRequest {
  order: string[];
}

// GET /api/tags , cross-service tag management (G1)
export interface TagInfo {
  name: string;
  count: number;
  services: string[];
  sso: boolean;
}

export interface TagRenameRequest {
  name: string;
  to: string;
}

export interface TagDeleteRequest {
  name: string;
}

export interface TagMutationResult {
  changed: string[];
}

// POST /api/services/{id}/actions
export interface ActionRequest {
  action: ActionName;
  confirm?: boolean;
}

export interface ActionResponse {
  accepted: boolean;
  jobId: string;
}

// POST /api/updates/apply — repin every selected pinned image, then pull & recreate.
export interface UpdateBatchRequest {
  services: string[];
  confirm?: boolean;
}

export interface UpdateBatchResponse {
  jobs: { service: string; jobId: string }[];
  rejected: { service: string; reason: string }[];
}

// GET /api/builds — services built from a Dockerfile on the server (builds.py)
export interface CustomBuild {
  id: string;
  name: string;
  icon: string;
  /** The build context as written in compose.yaml ("./app", "/home/…"). */
  context: string;
  /** Compose services built from it. */
  services: string[];
  /** FROM images across its Dockerfiles; empty when unreadable. */
  bases: string[];
  /** When its newest built image was created. */
  builtAt?: string | null;
  /** Set while a rebuild runs. */
  rebuilding?: "cache" | "nocache" | null;
  /** Why its last rebuild failed, until the next one. */
  rebuildError?: string | null;
}

export interface CustomBuilds {
  builds: CustomBuild[];
}

// POST /api/builds/{id}/rebuild
export interface RebuildRequest {
  noCache?: boolean;
  confirm?: boolean;
}

// GET /api/updates
export interface UpdateEntry {
  id: string;
  name: string;
  icon: string;
  image: string;
  currentVersion: string;
  latestVersion: string;
  releasedAt: string | null;
  changelogUrl: string | null;
  /** Claude's assessment from upgrades-board, when the update has a card. */
  verdict?: string | null;
  verdictNote?: string | null;
  verdictColor?: string | null;
  cardUrl?: string | null;
  /** The service's Update has finished and the tracker hasn't rescanned yet. */
  updated?: boolean;
  /** Why the service's last Update failed, until its next one. */
  updateError?: string | null;
  /** A base image in the service's Dockerfile: Update repins it there and rebuilds. */
  baseImage?: boolean;
  /** Why Update can't apply this row: an image built here whose base isn't pinned. */
  updateBlocked?: string | null;
  /** "follow": a new per-build image on a followed tag, not a release.
   *  "rebuild": the same tag now points at a different image. */
  source?: string | null;
  followTag?: string | null;
  /** Claude's verdict on the service's open Security card, if it has findings. */
  securityVerdict?: string | null;
  securityNote?: string | null;
  securityColor?: string | null;
  securityCardUrl?: string | null;
  securityOpen?: number;
}

export interface Updates {
  services: UpdateEntry[];
  lastUpdated: string | null;
  refreshing: boolean;
  trackerUnavailable: boolean;
}

// GET /api/autoupdate — automatic updates (backend autoupdate/__init__.py)
export interface AutoUpdatePause {
  version: string;
  reason: string;
  at: string;
}

export interface AutoUpdateResult {
  at: string;
  ok: boolean;
  text: string;
}

export interface AutoUpdateHold {
  /** bump | soak | assessment | verdict | unknown | paused | config */
  kind: string;
  text: string;
  until: string | null;
}

export interface AutoUpdateUnit {
  /** Its pending release(s) right now, from the tracker. */
  pending: { image: string; current: string; latest: string }[];
  /** Why that release won't go out automatically yet; null when it will. */
  hold: AutoUpdateHold | null;
  /** When it's expected to go out: the next check, or the first after its soak. */
  eta: string | null;
  /** While soaking, what will still stand after it (e.g. "assessment"). */
  then: string | null;
  id: string;
  label: string;
  images: string[];
  services: string[];
  follow: boolean;
  /** A pinned image that follows this moving tag (latest) by repinning. */
  followTag: string | null;
  every: string;
  maxBump: string | null;
  soak: string | null;
  verdict: string | null;
  monitors: string[];
  lastRun: string | null;
  nextRun: string | null;
  waiting: string | null;
  paused: AutoUpdatePause | null;
  lastResult: AutoUpdateResult | null;
}

export interface AutoUpdates {
  mode: "off" | "dry-run" | "on";
  commit: boolean;
  running: boolean;
  units: AutoUpdateUnit[];
  errors: string[];
}

// GET /api/security, /api/services/{id}/security
export interface SecurityServiceRow {
  id: string;
  name: string;
  open: number;
  worst: string | null;
  kev: boolean;
  verdict: string | null;
  verdictNote: string | null;
  verdictColor: string | null;
  /** When Claude gave the verdict. */
  verdictAt: string | null;
  /** Waiting, but the last assessment failed (or never came back): why. Retry with Reassess. */
  verdictFailed?: string | null;
  cardUrl: string | null;
  /** public | tailnet | management | internal */
  tier: string | null;
  /** The version running, from the update tracker. */
  version: string | null;
  /** A newer release that is out, if any. */
  latestVersion: string | null;
  /** The update tracker follows it, so "no newer release" is known. */
  tracked: boolean;
  /** An image is built on the server, so a rebuild picks up fixes. */
  localBuild: boolean;
  /** Reassess is waiting for the scanner. */
  rescanning: boolean;
}

export interface SecuritySummary {
  /** null: the scanner hasn't written a scan yet. */
  scannedAt: string | null;
  dbBuilt: string | null;
  errors: string[];
  counts: SecurityCounts;
  services: SecurityServiceRow[];
  images: number;
  unscanned: string[];
}

export interface SecurityFinding {
  id: string;
  aliases: string[];
  severity: string;
  package: string;
  version: string;
  type: string;
  fixedIn: string[];
  kev: boolean;
  epss: number | null;
  epssPercentile: number | null;
  url: string | null;
  summary: string;
  image: string;
  /** Why it cleared the bar: "known exploited", "high, fix available", … */
  why: string;
  ignoredReason: string | null;
}

export interface SecurityImage {
  ref: string;
  digest: string | null;
  localBuild: boolean;
  packages: number | null;
  error: string | null;
  containers: string[];
}

export interface ServiceSecurity {
  id: string;
  scannedAt: string | null;
  tier: string;
  images: SecurityImage[];
  open: SecurityFinding[];
  ignored: SecurityFinding[];
  belowBar: number;
  verdict: string | null;
  verdictNote: string | null;
  verdictColor: string | null;
  /** When Claude gave the verdict. */
  verdictAt: string | null;
  /** Waiting, but the last assessment failed (or never came back): why. Retry with Reassess. */
  verdictFailed?: string | null;
  /** Reassess was pressed and the scanner is looking at the image again first. */
  rescanning: boolean;
  /** Claude's latest reply on the card. */
  reply: string | null;
  cardUrl: string | null;
  /** An open card exists to ask a follow-up on. */
  canAsk: boolean;
  closed: { title: string; url: string | null }[];
}

// ── Agents (claude-dispatcher) ──────────────────────────────────────────────

export type RunStatus = "queued" | "running" | "done" | "failed";

/** One run in the dispatcher's run table. `result` only on the detail call. */
export interface AgentRun {
  id: string;
  /** The agent's name. */
  profile: string;
  /** What started it, e.g. "vikunja.task.created". */
  trigger: string;
  taskId: number | null;
  title: string;
  requestedBy: string | null;
  status: RunStatus;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  turns: number | null;
  costUsd: number | null;
  costBasis?: "api" | "estimate" | "subscription" | "local" | "mixed" | "unknown" | null;
  totalTokens?: number | null;
  verdict: string | null;
  /** The repo snapshot it read, "owner/name@commit". */
  repo?: string | null;
  result?: string | null;
  /** The session it belongs to, for agents with `sessions`. */
  sessionId?: string | null;
  /** The full request (title is its first line). Detail call only. */
  request?: string | null;
  /** Sessions: the repo copy's change so far, as a diff. Detail call only. */
  changes?: string | null;
  /** Sessions: what this turn alone changed in the repo copy, as a diff
   *  ("" for nothing; null when it isn't known, as for some older turns). */
  turnChanges?: string | null;
  /** Sites its egress proxy refused during the run, with how often. */
  blocked?: Record<string, number> | null;
  /** Links to real services it asked for (agents with a proving grant). */
  links?: ProvingLink[];
  /** What it asked a person for during the run (agents with approvals):
   *  so far, sites its egress proxy held. */
  holds?: SiteHold[] | null;
}

/** Something an agent may only have once a person says yes, in the shape
 *  every kind shares. `waiting` until `until` (or for as long as it takes,
 *  when that's null), then `allowed`, `blocked` (kept blocked) or `refused`
 *  (no answer). */
export interface PermissionRequest {
  /** What sort of thing: "site" so far. */
  kind: string;
  /** The thing itself: for a site, its host. */
  subject: string;
  state: "waiting" | "allowed" | "blocked" | "refused";
  since: string | null;
  until: string | null;
  by: string | null;
}

/** A link from a proving stack to one port of a real service
 *  (proving/README.md, Links): asked for by an agent or made by a person,
 *  and waiting, allowed or kept blocked. `subject` is "stack -> container:port". */
export interface ProvingLink extends PermissionRequest {
  kind: "link";
  id: number;
  detail: {
    stack: string;
    /** The real service's container. */
    target: string;
    port: number;
    /** What the stack connects to once it's allowed. */
    address: string;
    /** The asker's own words. */
    reason: string;
    requestedBy: string;
    runId: string | null;
    answeredAt: string | null;
    image: string;
    project: string;
    /** Caddy puts a login in front of this service, which a link doesn't pass. */
    guarded: boolean;
  };
}

/** A broker call that waits for a person's yes (claude-dispatcher
 *  brokers/actions.py): restart a container, change a monitor, create a
 *  Keycloak client, or any broker tool a grant's `approve` lists. `subject` is "#<id> <broker>.<tool>". Waiting while its call holds
 *  (`until` set), then for up to a day after; allowing it then runs it. */
export interface BrokerAction extends PermissionRequest {
  kind: "action";
  id: number;
  detail: {
    broker: string;
    tool: string;
    /** What the call would do, in words. */
    summary: string;
    /** Its arguments as JSON, credentials redacted. */
    args: string;
    agent: string;
    runId: string | null;
    answeredAt: string | null;
    /** "ran", "failed: …", or empty while it hasn't run. */
    outcome: string;
    /** It returns something private to an agent that may be able to send things out. */
    sensitive: boolean;
  };
}

/** A site the egress proxy held while it asked a person. Ones saved before
 *  requests had kinds have only `host`. */
export interface SiteHold extends Omit<PermissionRequest, "kind" | "subject"> {
  kind?: string;
  subject?: string;
  host: string;
}

/** Something that happened to a session's changes between turns: a pull
 *  request opened, updated, merged or closed, a commit to the server, or its
 *  repo copy swapped for a newer one (`commit` is the new copy's). */
export interface SessionEvent {
  kind: "pr-opened" | "pr-updated" | "pr-merged" | "pr-closed" | "applied" | "repo-updated";
  /** The turn it came after. */
  afterRun: string;
  number?: number;
  url?: string;
  commit?: string;
  by?: string | null;
  at: string;
  /** Worked out afterwards, for a conversation from before these were kept. */
  backfilled?: boolean;
  /** Seen on GitHub, but the conversation's next turn hasn't picked it up yet. */
  pending?: boolean;
}

/** The change since the session's changes last went somewhere: the open
 *  pull request, the merge of the last one, or the last commit to the server. */
export interface SessionSince {
  kind: "pr" | "merged" | "applied";
  number?: number;
  url?: string;
  commit?: string;
  diff: string;
}

export interface AgentSession {
  session: {
    provider?: "anthropic" | "litellm";
    id: string;
    profile: string;
    requestedBy: string | null;
    createdAt: string;
    updatedAt: string;
    prNumber?: number | null;
    prUrl?: string | null;
    /** The last Apply to server: the local commit it made, who, when. */
    appliedCommit?: string | null;
    appliedBy?: string | null;
    appliedAt?: string | null;
  };
  /** Oldest first, each with its request and result. */
  runs: AgentRun[];
  /** Sites approved for this conversation. */
  sites?: { host: string; approvedBy: string | null; approvedAt: string }[];
  /** Sites kept blocked for this conversation. */
  blockedSites?: { host: string; blockedBy: string | null; blockedAt: string }[];
  /** Every answer for this conversation, of any kind (`since` is when). */
  permissions?: PermissionRequest[];
  /** Links its runs asked for, the ones still waiting included. */
  links?: ProvingLink[];
  /** Broker calls its runs asked a person for, the waiting ones included. */
  actions?: BrokerAction[];
  /** Whether its agent can have sites approved. */
  approvals?: boolean;
  /** Whether a pull request can be opened from its changes. */
  pullRequests?: boolean;
  /** Whether its agent allows Apply to server (direct_apply). */
  directApply?: boolean;
  /** What became of its changes, oldest first. */
  events?: SessionEvent[];
  since?: SessionSince | null;
  /** Its repo copy ("owner/repo@commit"), how many commits its branch has
   *  gained since (null: unknown), and whether a newer copy is waiting for
   *  the next message. Absent for an agent without a repo. */
  repo?: {
    copy: string | null;
    behind: number | null;
    /** Whether a new copy would differ (commits, or the server's uncommitted edits). */
    changed?: boolean | null;
    /** "server": a copy of the server's checkout, else GitHub's. */
    source?: "github" | "server";
    /** Uncommitted edits to tracked files in the copy (server copies). */
    edits?: number;
    ref: string | null;
    updateRequested: boolean;
  } | null;
}

/** What Apply to server would put on the server's checkout. */
export interface ApplyPreview {
  /** Exactly the diff that was shown; its hash goes back with the click. */
  patch: string;
  sha256: string;
  agent: string | null;
  base: string | null;
  title: string;
  /** Only what changed since the last apply. */
  sinceApplied: boolean;
  files: { path: string; status: "added" | "deleted" | "modified" | "renamed"; added: number; removed: number; from?: string }[];
  /** Services whose files change: they need a restart to pick it up. */
  services: string[];
  /** Why it can't be applied; empty when it can. */
  problems: string[];
  canApply: boolean;
  /** Agents whose definitions the diff changes: reviewed in the agent editor instead. */
  agentDefinitions?: string[];
}

export interface ApplyResult {
  commit: string;
  files: ApplyPreview["files"];
  services: string[];
}

/** A commit in Pull from GitHub's plan. */
export interface RepoCommit {
  sha: string;
  subject: string;
  author: string;
  date: string;
  /** A server commit GitHub already has (same change): the rebase drops it. */
  upstreamed: boolean;
}

/** POST /api/repo/check: what Pull from GitHub would do to the server's checkout. */
export interface RepoPullPlan {
  remote: string;
  branch: string;
  /** The checkout's HEAD and GitHub's branch as read: both go back with Pull. */
  head: string;
  upstream: string;
  base?: string;
  /** fast-forward: nothing local to replay. rebase: the server's own commits
   *  are replayed on top. local-only: the server is ahead, nothing to pull. */
  mode: "up-to-date" | "local-only" | "fast-forward" | "rebase";
  incoming: RepoCommit[];
  incomingTotal: number;
  /** The server's own commits, oldest first. */
  local: RepoCommit[];
  files: { path: string; status: "added" | "deleted" | "modified"; added: number; removed: number }[];
  services: string[];
  /** The dashboard's own files change: it needs a Rebuild to run them. */
  selfUpdate: boolean;
  /** Uncommitted edits on the server, left as they are. */
  uncommitted: string[];
  patch: string;
  patchTruncated: boolean;
  problems: string[];
  canPull: boolean;
}

export interface RepoPullResult {
  mode: RepoPullPlan["mode"];
  from: string;
  now: string;
  incoming: number;
  /** Server commits replayed on top; new is null when GitHub already had it. */
  rebased: { old: string; new: string | null; subject: string }[];
  files: RepoPullPlan["files"];
  services: string[];
  selfUpdate: boolean;
}

export interface AgentInfo {
  provider?: "anthropic" | "litellm";
  backgroundModel?: string | null;
  name: string;
  description: string;
  tools: string[];
  /** Hosts its egress proxy allows, including the direct Anthropic API when used. */
  egress: string[];
  model: string | null;
  runtime: string | null;
  customImage: boolean;
  /** Credential brokers it may call, and what each grant covers. `approve`:
   *  tools whose every call waits for a person (a BrokerAction). */
  brokers?: {
    signoz: { allow: string[]; services: string[]; metrics?: string[]; maxHours: number } | null;
    docker: { allow: string[]; containers: string[]; logLines: number; approve?: string[] } | null;
    uptime?: { allow: string[]; approve: string[] } | null;
    keycloak?: { allow: string[]; approve: string[] } | null;
    updates?: { allow: string[]; approve: string[] } | null;
    crowdsec?: { allow: string[]; approve: string[] } | null;
    /** `agents`: the agents it may start with start_agent. */
    agents?: { allow: string[]; agents: string[]; approve: string[] } | null;
  };
  /** Every broker tool that waits for a person on each call, as "broker.tool". */
  approve?: string[];
  /** A repo copied into /work/repo for each run. */
  inputs?: { repo: { name: string; ref: string | null; paths: string[]; autoUpdate?: boolean } | null };
  limits: {
    maxTurns: number;
    timeoutMinutes: number;
    memory: string;
    cpus: number;
    runsPerDay: number | null;
    maxConcurrent: number;
  };
  /** `manual`: it can be started from the Run button. */
  triggers: { vikunja: { projects: number[]; users: string[] }; manual: boolean };
  /** Runs from the dashboard open a session that can be replied to. */
  sessions?: boolean;
  approvals?: boolean;
  output: {
    vikunja: {
      buckets: { working: string; replied: string };
      verdicts: { name: string; color: string }[];
    };
  };
  /** The last seven days, today included. */
  week: { runs: number; failed: number; costUsd: number | null; estimateUsd?: number | null };
  runsToday: number;
  lastRun: AgentRun | null;
}

export type Agents =
  | { enabled: false }
  | {
      enabled: true;
      agents: AgentInfo[];
      limits: { jobsPerDay: number; maxConcurrent: number; runsToday: number; queued: number; running: number };
      runs: AgentRun[];
      signozUrl: string;
    };

/** One step of a run, from Claude Code's stream-json output. */
export interface AgentStep {
  seq: number;
  /** Milliseconds since the job started. */
  atMs: number;
  kind: "start" | "think" | "text" | "tool" | "tool_error" | "end";
  tool: string | null;
  text: string;
}

export type AgentRunDetail =
  | { enabled: false }
  | {
      enabled: true;
      run: AgentRun;
      steps: AgentStep[];
      agent: AgentInfo | null;
      session?: AgentSession | null;
      cardUrl: string | null;
      logsUrl: string;
    };

// GET /api/discord — your Discord links for the agents bot.
export interface DiscordLink {
  discordId: string;
  discordName: string | null;
  linkedAt: string;
  refreshedAt: string;
}
export interface DiscordLinks {
  configured: boolean;
  links: DiscordLink[];
  linkDays: number;
  isAdmin: boolean;
}

// GET /api/proving — proving stacks (claude-dispatcher's brokers, proving/README.md).
export interface ProvingService {
  name: string;
  image: string;
  state: string; // Docker's: running, restarting, exited, created, ...
  exitCode: number | null;
  oomKilled: boolean;
  startedAt: string | null;
  finishedAt: string | null;
  restarts: number;
  url: string | null;
  memory: number | null; // bytes
  cpus: number | null;
}
export interface ProvingStack {
  name: string;
  owner: string; // "cli", "agent:<name>", ...
  expires: number; // unix seconds
  urls: string[];
  services: ProvingService[];
  working: string | null; // a change in progress
  lastUp: string | null; // how the last up went, unless it simply worked
  runId?: string | null; // the run that started it
}
export interface ProvingDaemon {
  reachable: boolean;
  error?: string;
  rootless?: boolean;
  limits?: boolean;
  ingress?: boolean;
  version?: string | null;
  containers?: number | null;
  images?: number | null;
}
export interface ProvingPast {
  stack: string;
  owner: string;
  runId: string | null;
  lastUp: string;
  files: number;
  goneAt: string | null;
  how: string | null; // "down" | "expired"
  who: string | null;
  keptUntil: string;
}
export type ProvingOverview =
  | { enabled: false }
  | {
      /** Links waiting for a person's answer, on any stack. */
      linkRequests?: ProvingLink[];
      enabled: true;
      daemon: ProvingDaemon;
      reapedAt: number | null;
      reapError?: string | null; // why the reaper's last pass failed
      stacks: ProvingStack[];
      past: ProvingPast[];
      limits: Record<string, number>;
    };
export interface ProvingUp {
  id: number;
  owner: string;
  runId: string | null;
  at: string;
  bytes: number;
  files: number;
}
export interface ProvingEvent {
  at: string;
  who: string;
  action: string; // up, restart, extend, down, expired, failed
  detail: string;
  runId: string | null;
}
export interface ProvingStackDetail {
  /** Links asked for, allowed or kept blocked, oldest first. */
  links?: ProvingLink[];
  stack: ProvingStack | null; // null: taken down, files kept
  ups: ProvingUp[];
  events: ProvingEvent[];
  failed: string | null; // a Run again that failed
}
export interface ProvingFile {
  path: string;
  size: number;
  text?: string;
  b64?: string;
  omitted?: boolean;
}
export interface ProvingFiles extends Omit<ProvingUp, "files"> {
  files: ProvingFile[];
}

// ── Proving rules (/api/proving/rules) and a stack's Settings tab ──

/** proving/rules.yaml as the form has it: section -> key -> value, with the
 *  file's own keys (sizes like "512m", numbers, and links.never a list). */
export type ProvingRuleValues = Record<string, Record<string, string | number | string[]>>;
export interface ProvingRulesDef {
  values: ProvingRuleValues;
  defaults: ProvingRuleValues;
  version: string;
  exists: boolean;
  error: string | null; // why the brokers aren't using the file, if they aren't
  grants: Record<string, { maxStacks: number; ttlDays: number }>;
  projects: string[]; // compose projects in the repo, for suggestions
}
export interface ProvingRuleChange {
  label: string;
  before: string | null;
  after: string | null;
  kind: "changed" | "added" | "removed";
}
export interface ProvingRulesPreview {
  text: string;
  diff: string;
  sha256: string;
  changes: ProvingRuleChange[];
  ok: boolean;
  problems: string[];
  empty: boolean;
}
export interface ProvingRulesSaveResult {
  mode: "server" | "pr";
  commit?: string;
  pullRequest?: { number: number; url: string; branch: string };
}
/** A real service a stack could be linked to. */
export interface ProvingLinkable {
  container: string;
  project: string;
  service: string;
  host: string | null; // where Caddy serves it
  port: number | null; // the port Caddy sends its traffic to (or its only port)
  ports: number[];
  running: boolean;
  guarded: boolean; // Caddy puts a login in front of it, which a link goes around
}

// ── agent editor (/api/agents/{name}/definition, preview, save, history) ──

export interface BrokerGrant {
  allow: string[];
  approve: string[];
  containers?: string[];
  log_lines?: number;
  services?: string[];
  metrics?: string[];
  max_hours?: number;
  max_stacks?: number;
  ttl_days?: number;
  /** The agents broker's: which agents it may start. */
  agents?: string[];
  /** The vikunja broker's: which Vikunja project ids it may use. */
  projects?: number[];
}

/** The form's values; the backend writes them into agent.yaml. */
export interface AgentSpec {
  provider: "anthropic" | "litellm";
  backgroundModel: string | null;
  description: string;
  model: string | null;
  models: string[];
  tools: string[];
  egress: string[];
  limits: Record<string, number | string | null>;
  manual: boolean;
  sessions: boolean;
  directApply: boolean;
  repo: { name: string; ref: string; paths: string[] } | null;
  brokers: Record<string, BrokerGrant>;
  routing: { when: string; examples: string[] } | null;
  /** Kept as it is; set in agent.yaml only. */
  vikunja: boolean;
  prompt: string;
}

export interface CatalogueBroker {
  name: string;
  title: string;
  description: string;
  tools: string[];
  writeTools: string[];
  sensitiveTools: string[];
  // Make a service send requests where the agent says: kept from agents
  // that read private things without asking.
  outboundTools: string[];
  scope: "containers" | "services" | "agents" | "projects" | null;
}

export interface AgentCatalogue {
  litellmModels?: string[];
  litellmError?: string;
  builtinTools: string[];
  sendingTools: string[];
  models: string[];
  brokers: CatalogueBroker[];
}

export interface AgentDefinition {
  name: string;
  exists: boolean;
  version: string;
  spec: AgentSpec;
  files: Record<string, string>;
  defaults: Record<string, number | string>;
  customImage: boolean;
  catalogue: AgentCatalogue;
}

export interface PermissionChange {
  key: string;
  before: string | null;
  after: string | null;
  change: "added" | "removed" | "changed";
}

export interface AgentPreview {
  files: Record<string, string>;
  diffs: { path: string; file: string; added: number; removed: number; patch: string }[];
  sha256: string;
  ok: boolean;
  error: string | null;
  permissions: PermissionChange[];
  empty: boolean;
}

export interface AgentSaveResult {
  mode: "server" | "pr";
  commit?: string;
  reload?: { changed?: string[]; brokers?: { ok: boolean; detail: string | null }; error?: string };
  pullRequest?: { number: number; url: string; branch: string };
}

export interface AgentCommit {
  commit: string;
  author: string;
  date: string;
  subject: string;
  added: number;
  removed: number;
}
