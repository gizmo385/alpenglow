/* Small shared pieces for the Agents pages. */

import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import type { Icon as PhosphorIcon } from "@phosphor-icons/react";
import {
  ArrowsClockwiseIcon,
  CalendarBlankIcon,
  CheckCircleIcon,
  CursorClickIcon,
  HourglassMediumIcon,
  KanbanIcon,
  LightningIcon,
  RobotIcon,
  ShieldIcon,
  SpinnerIcon,
  TerminalWindowIcon,
  XCircleIcon,
} from "@phosphor-icons/react";

import type { AgentInfo, AgentRun, RunStatus } from "../../api/types";
import styles from "./agents.module.css";

const AGENT_ICONS: Record<string, PhosphorIcon> = {
  security: ShieldIcon,
  upgrade: ArrowsClockwiseIcon,
};

export function AgentIcon({ name, size = 18 }: { name: string; size?: number }) {
  const I = AGENT_ICONS[name] ?? RobotIcon;
  return (
    <span className={styles.agentIcon}>
      <I size={size} weight="duotone" />
    </span>
  );
}

/** "security" → "Security". Agent names are folder names under agents/. */
export function agentTitle(name: string): string {
  return name ? name[0].toUpperCase() + name.slice(1).replace(/[-_]/g, " ") : name;
}

/** An agent's name as a link to its page in the agent editor. Quiet keeps the
 * surrounding text's color until hovered, for names in lists and tables. A
 * click doesn't reach a clickable row it sits in. */
export function AgentLink({
  name,
  quiet,
  children,
}: {
  name: string;
  quiet?: boolean;
  children?: ReactNode;
}) {
  return (
    <Link
      to={`/agents/${name}/edit`}
      className={quiet ? styles.agentLinkQuiet : undefined}
      title={`Open ${agentTitle(name)} in the agent editor`}
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
    >
      {children ?? agentTitle(name)}
    </Link>
  );
}

/** "vikunja.task.created" → how it started, for a run row. */
export function triggerOf(run: AgentRun): { kind: TriggerKind; label: string } {
  if (run.trigger.startsWith("vikunja.")) {
    const who = run.requestedBy ? run.requestedBy.split("@")[0] : null;
    const what = run.trigger === "vikunja.task.comment.created" ? "Follow-up" : "New card";
    return { kind: "card", label: who ? `${what} · ${who}` : what };
  }
  if (run.trigger === "dashboard") {
    const who = run.requestedBy ? run.requestedBy.split("@")[0] : null;
    return {
      kind: "button",
      label: who ? `Run button · ${who}` : "Run button",
    };
  }
  if (run.trigger.startsWith("cron")) return { kind: "cron", label: "Schedule" };
  return { kind: "button", label: run.trigger };
}

export type TriggerKind = "card" | "cron" | "button" | "chain" | "cli";

const TRIGGER_ICONS: Record<TriggerKind, PhosphorIcon> = {
  card: KanbanIcon,
  cron: CalendarBlankIcon,
  button: CursorClickIcon,
  chain: LightningIcon,
  cli: TerminalWindowIcon,
};

export function Trigger({ kind, label }: { kind: TriggerKind; label: string }) {
  const I = TRIGGER_ICONS[kind];
  return (
    <span className={styles.trigger}>
      <I size={12} /> {label}
    </span>
  );
}

const STATUS: Record<RunStatus, { label: string; cls: string; I: PhosphorIcon }> = {
  running: { label: "Running", cls: styles.stRunning, I: SpinnerIcon },
  queued: { label: "Queued", cls: styles.stQueued, I: HourglassMediumIcon },
  done: { label: "Done", cls: styles.stDone, I: CheckCircleIcon },
  failed: { label: "Failed", cls: styles.stFailed, I: XCircleIcon },
};

export function RunStatusPill({ status }: { status: RunStatus }) {
  const s = STATUS[status];
  return (
    <span className={`${styles.status} ${s.cls}`}>
      <s.I
        size={13}
        weight={status === "running" ? "bold" : "fill"}
        className={status === "running" ? styles.spin : ""}
      />
      {s.label}
    </span>
  );
}

/** The run's verdict as a coloured dot and its name, coloured like its
 *  Vikunja label. */
export function Verdict({ run, agent }: { run: AgentRun; agent: AgentInfo | null | undefined }) {
  if (!run.verdict) return null;
  const color = agent?.output.vikunja.verdicts.find((v) => v.name === run.verdict)?.color;
  return (
    <span className={styles.verdict}>
      <span className={styles.verdictDot} style={{ background: color ? `#${color}` : "var(--color-neutral-500)" }} />{" "}
      {run.verdict}
    </span>
  );
}

/** How long a run took, or has been going: "3m 32s". */
/** How long a run took (or has been running), in seconds; null if not started. */
export function tookSecs(run: AgentRun, now = Date.now()): number | null {
  if (!run.startedAt) return null;
  const end = run.finishedAt ? Date.parse(run.finishedAt) : now;
  return Math.max(0, Math.round((end - Date.parse(run.startedAt)) / 1000));
}

export function took(run: AgentRun, now = Date.now()): string {
  const secs = tookSecs(run, now);
  return secs == null ? "—" : duration(secs);
}

export function duration(secs: number): string {
  if (secs < 60) return `${secs}s`;
  const m = Math.floor(secs / 60);
  if (m < 60) return `${m}m ${secs % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function cost(usd: number | null | undefined): string {
  return usd == null ? "—" : `$${usd.toFixed(2)}`;
}

export function runCost(run: AgentRun): string {
  if (run.costUsd == null) {
    return run.costBasis === "unknown" ? "Cost unknown" : run.costBasis ?? "—";
  }
  const label = run.costBasis === "mixed" ? "API portion" : run.costBasis === "api" ? "API" : "estimate";
  return `${cost(run.costUsd)} ${label}`;
}

export function costSummary(entries: { costUsd: number | null; estimateUsd?: number | null }[]): string {
  const parts = [];
  for (const key of ["costUsd", "estimateUsd"] as const) {
    if (entries.some((e) => e[key] != null)) {
      const total = entries.reduce((sum, e) => sum + (e[key] ?? 0), 0);
      parts.push(`${cost(total)} ${key === "costUsd" ? "API" : "estimate"}`);
    }
  }
  return parts.join(" · ") || "—";
}

/** Runs listed together: one conversation's runs (newest first), or a lone run. */
export type RunGroup = { key: string; runs: AgentRun[] };

/** The runs list, newest first, with each conversation's runs folded into one
 * group placed where its newest run is. */
export function groupRuns(runs: AgentRun[]): RunGroup[] {
  const out: RunGroup[] = [];
  const bySession = new Map<string, RunGroup>();
  for (const r of runs) {
    if (!r.sessionId) {
      out.push({ key: r.id, runs: [r] });
      continue;
    }
    let g = bySession.get(r.sessionId);
    if (!g) {
      g = { key: `s-${r.sessionId}`, runs: [] };
      bySession.set(r.sessionId, g);
      out.push(g);
    }
    g.runs.push(r);
  }
  return out;
}
