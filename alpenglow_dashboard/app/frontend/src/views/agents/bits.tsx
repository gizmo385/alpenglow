/* Agents (MOCKUP): small shared pieces for the Agents pages. */

import type { Icon as PhosphorIcon } from "@phosphor-icons/react";
import {
  ArrowsClockwiseIcon,
  CalendarBlankIcon,
  CheckCircleIcon,
  CursorClickIcon,
  GitPullRequestIcon,
  HourglassMediumIcon,
  KanbanIcon,
  LightningIcon,
  ListMagnifyingGlassIcon,
  RobotIcon,
  ShieldIcon,
  SpinnerIcon,
  TerminalWindowIcon,
  XCircleIcon,
} from "@phosphor-icons/react";

import type { RunStatus, TriggerKind } from "./mock";
import styles from "./agents.module.css";

const AGENT_ICONS: Record<string, PhosphorIcon> = {
  shield: ShieldIcon,
  "arrows-clockwise": ArrowsClockwiseIcon,
  "git-pull-request": GitPullRequestIcon,
  "list-magnifying-glass": ListMagnifyingGlassIcon,
};

export function AgentIcon({ name, size = 18 }: { name: string; size?: number }) {
  const I = AGENT_ICONS[name] ?? RobotIcon;
  return (
    <span className={styles.agentIcon}>
      <I size={size} weight="duotone" />
    </span>
  );
}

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
      <s.I size={13} weight={status === "running" ? "bold" : "fill"} className={status === "running" ? styles.spin : ""} />
      {s.label}
    </span>
  );
}
