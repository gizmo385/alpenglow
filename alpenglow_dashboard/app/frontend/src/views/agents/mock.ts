/* Agents (MOCKUP): hard-coded agents and runs so the pages can be judged
 * before the dispatcher has a run API. Shapes follow the "agent factory"
 * proposal: an agent is a reviewed package in git (tools, egress, brokers,
 * triggers, outputs), and a run is one execution of it. */

export type TriggerKind = "card" | "cron" | "button" | "chain" | "cli";
export type RunStatus = "running" | "queued" | "done" | "failed";

export type Broker = { name: string; action: string; write: boolean };

export type Agent = {
  id: string;
  name: string;
  icon: string;
  description: string;
  triggers: { kind: TriggerKind; label: string }[];
  tools: string[];
  egress: string[];
  brokers: Broker[];
  outputs: string[];
  runtime: "gVisor" | "runc";
  model: string;
  limits: { timeout: string; memory: string; perDay: number };
  runsThisWeek: number;
  successRate: number;
  costWeek: number;
  lastRun: { status: RunStatus; ago: string; summary: string };
  inputs?: { name: string; label: string; placeholder: string; kind?: "text" | "select"; options?: string[] }[];
};

export const AGENTS: Agent[] = [
  {
    id: "security",
    name: "Security assessor",
    icon: "shield",
    description: "Decides whether a service's open CVE findings matter for how we run it.",
    triggers: [
      { kind: "card", label: "Security card" },
      { kind: "chain", label: "After nightly scan" },
    ],
    tools: ["WebSearch", "WebFetch", "Read", "Grep"],
    egress: ["github.com", "api.osv.dev", "nvd.nist.gov", "cisa.gov", "api.first.org", "+6"],
    brokers: [],
    outputs: ["Card comment", "Verdict label"],
    runtime: "gVisor",
    model: "Opus 5.5",
    limits: { timeout: "20 min", memory: "2 GB", perDay: 15 },
    runsThisWeek: 23,
    successRate: 0.96,
    costWeek: 14.8,
    lastRun: { status: "done", ago: "2h ago", summary: "immich · Waiting on upstream" },
  },
  {
    id: "upgrade",
    name: "Upgrade assessor",
    icon: "arrows-clockwise",
    description: "Reads every release note between two versions and rates the upgrade.",
    triggers: [
      { kind: "card", label: "Upgrades card" },
      { kind: "button", label: "Updates page" },
    ],
    tools: ["WebSearch", "WebFetch", "Read", "Grep"],
    egress: ["github.com", "hub.docker.com", "api.osv.dev", "jellyfin.org", "+4"],
    brokers: [],
    outputs: ["Card comment", "Verdict label"],
    runtime: "gVisor",
    model: "Opus 5.5",
    limits: { timeout: "20 min", memory: "2 GB", perDay: 15 },
    runsThisWeek: 9,
    successRate: 1,
    costWeek: 5.2,
    lastRun: { status: "running", ago: "now", summary: "jellyfin 10.10.7 → 10.11.2" },
  },
  {
    id: "upgrade-pr",
    name: "Upgrade PR",
    icon: "git-pull-request",
    description: "Turns an Easy or Next upgrade verdict into a draft PR that bumps the image tag.",
    triggers: [
      { kind: "chain", label: "After Easy verdict" },
      { kind: "button", label: "Run button" },
    ],
    tools: ["Read", "Edit", "Grep", "mcp__github"],
    egress: ["github.com"],
    brokers: [{ name: "github", action: "Open draft PRs on claude/* in alpenglow", write: true }],
    outputs: ["Draft PR", "Discord"],
    runtime: "gVisor",
    model: "Sonnet 5.5",
    limits: { timeout: "10 min", memory: "1 GB", perDay: 5 },
    runsThisWeek: 4,
    successRate: 0.75,
    costWeek: 1.1,
    lastRun: { status: "done", ago: "38m ago", summary: "Draft PR #212 · tandoor 2.1.4" },
    inputs: [
      { name: "service", label: "Service", placeholder: "tandoor", kind: "select", options: ["tandoor", "jellyfin", "immich", "freshrss", "vikunja"] },
      { name: "version", label: "Target version", placeholder: "2.1.4" },
      { name: "notes", label: "Anything to watch for", placeholder: "Optional, e.g. keep the OIDC settings" },
    ],
  },
  {
    id: "log-triage",
    name: "Nightly log triage",
    icon: "list-magnifying-glass",
    description: "Reads the last 24h of error logs and files a card for anything new or getting worse.",
    triggers: [
      { kind: "cron", label: "Daily 06:00" },
      { kind: "cli", label: "agents run" },
    ],
    tools: ["Read", "mcp__signoz", "mcp__vikunja"],
    egress: [],
    brokers: [
      { name: "signoz", action: "Query logs and traces, read-only", write: false },
      { name: "vikunja", action: "Create cards in the Triage project", write: true },
    ],
    outputs: ["Vikunja card", "Discord digest"],
    runtime: "gVisor",
    model: "Sonnet 5.5",
    limits: { timeout: "15 min", memory: "2 GB", perDay: 2 },
    runsThisWeek: 7,
    successRate: 0.86,
    costWeek: 2.4,
    lastRun: { status: "failed", ago: "1d ago", summary: "Stopped after 15 minutes" },
  },
];

export type Run = {
  id: number;
  agent: string;
  input: string;
  trigger: { kind: TriggerKind; label: string };
  status: RunStatus;
  started: string;
  duration: string;
  turns: number | null;
  cost: number | null;
  result?: { kind: "verdict" | "pr" | "text" | "error"; label: string; color?: string };
};

export const RUNS: Run[] = [
  { id: 1048, agent: "upgrade", input: "jellyfin 10.10.7 → 10.11.2", trigger: { kind: "card", label: "Card #311" }, status: "running", started: "1m ago", duration: "1m 04s", turns: 6, cost: null },
  { id: 1047, agent: "security", input: "nextcloud · 4 findings", trigger: { kind: "chain", label: "Nightly scan" }, status: "queued", started: "—", duration: "—", turns: null, cost: null },
  { id: 1046, agent: "upgrade-pr", input: "tandoor 2.1.3 → 2.1.4", trigger: { kind: "chain", label: "Run #1043" }, status: "done", started: "38m ago", duration: "2m 51s", turns: 14, cost: 0.31, result: { kind: "pr", label: "Draft PR #212" } },
  { id: 1045, agent: "security", input: "immich · 12 findings", trigger: { kind: "chain", label: "Nightly scan" }, status: "done", started: "2h ago", duration: "4m 12s", turns: 19, cost: 0.74, result: { kind: "verdict", label: "Waiting on upstream", color: "#5c8fc2" } },
  { id: 1044, agent: "security", input: "caddy · 1 finding", trigger: { kind: "chain", label: "Nightly scan" }, status: "done", started: "2h ago", duration: "2m 03s", turns: 9, cost: 0.38, result: { kind: "verdict", label: "Not affected", color: "#2e7d32" } },
  { id: 1043, agent: "upgrade", input: "tandoor 2.1.3 → 2.1.4", trigger: { kind: "button", label: "Chris" }, status: "done", started: "41m ago", duration: "3m 20s", turns: 11, cost: 0.52, result: { kind: "verdict", label: "Easy", color: "#2e7d32" } },
  { id: 1042, agent: "log-triage", input: "Last 24h", trigger: { kind: "cron", label: "Daily 06:00" }, status: "failed", started: "1d ago", duration: "15m 00s", turns: 30, cost: 1.02, result: { kind: "error", label: "Stopped after 15 minutes" } },
  { id: 1041, agent: "security", input: "freshrss · 3 findings", trigger: { kind: "card", label: "@claude comment" }, status: "done", started: "1d ago", duration: "1m 48s", turns: 8, cost: 0.29, result: { kind: "verdict", label: "Next upgrade", color: "#f9a825" } },
];

/* Run #1046's detail: what the agent did, step by step. */
export type Step =
  | { kind: "think"; text: string; t: string }
  | { kind: "tool"; tool: string; arg: string; t: string; note?: string }
  | { kind: "egress"; host: string; verdict: "allow" | "deny"; t: string; why?: string }
  | { kind: "broker"; broker: string; action: string; verdict: "allow" | "deny"; t: string; detail: string };

export const RUN_1046_STEPS: Step[] = [
  { kind: "think", t: "0:00", text: "The card from run #1043 rated tandoor 2.1.3 → 2.1.4 Easy, with no config changes. I need to bump the tag in tandoor/compose.yaml and open a draft PR." },
  { kind: "tool", t: "0:04", tool: "Read", arg: "/work/repo/tandoor/compose.yaml" },
  { kind: "tool", t: "0:07", tool: "Grep", arg: "vabene1111/recipes in /work/repo", note: "1 match" },
  { kind: "egress", t: "0:15", host: "github.com", verdict: "allow" },
  { kind: "tool", t: "0:15", tool: "WebFetch", arg: "github.com/TandoorRecipes/recipes/releases/tag/2.1.4" },
  { kind: "egress", t: "0:41", host: "pypi.org", verdict: "deny", why: "not on the allowlist" },
  { kind: "think", t: "0:44", text: "pypi.org is blocked, which is fine: the release notes already confirm there are no migrations beyond the automatic ones." },
  { kind: "tool", t: "1:02", tool: "Edit", arg: "tandoor/compose.yaml", note: "image: vabene1111/recipes:2.1.3 → 2.1.4" },
  { kind: "broker", t: "2:30", broker: "github", action: "open_draft_pr", verdict: "allow", detail: "alpenglow · claude/tandoor-2.1.4 · 1 file, +1 −1" },
];

export const RUN_1046_RESULT = `Opened draft PR #212, which bumps tandoor from 2.1.3 to 2.1.4.

- Only the image tag changes. 2.1.4 is a bug-fix release with no new settings (release notes).
- Database migrations run automatically on start, as in 2.1.3.
- Nothing else in the repo pins this version.`;
