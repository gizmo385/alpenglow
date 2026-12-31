/* One agent run: Claude's answer and verdict on the left; on the right, what
 * started it, what the agent was allowed to do, and links out to its Vikunja
 * card and its logs in SigNoz (filtered to job.id = this run). Polled every
 * 5s, so a queued or running run fills in when it finishes.
 *
 * Below the answer, the timeline: what the agent thought and did, step by
 * step, as the dispatcher read it from Claude Code's stream-json output. It
 * fills in while the run is going. Tool inputs are cut to the argument that
 * matters; SigNoz has the full prompts, inputs, results and egress decisions. */

import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeftIcon,
  ArrowSquareOutIcon,
  BrainIcon,
  CaretDownIcon,
  CaretRightIcon,
  ChatTextIcon,
  CheckCircleIcon,
  CheckIcon,
  CubeIcon,
  FileCodeIcon,
  HardDrivesIcon,
  ArrowClockwiseIcon,
  WarningIcon,
  GlobeIcon,
  KanbanIcon,
  PlayIcon,
  PlugsConnectedIcon,
  ProhibitIcon,
  GitBranchIcon,
  GitPullRequestIcon,
  GitMergeIcon,
  KeyIcon,
  WrenchIcon,
  PaperPlaneRightIcon,
  XIcon,
  InfoIcon,
  ListNumbersIcon,
  CaretUpIcon,
  CaretDoubleLeftIcon,
  CaretDoubleRightIcon,
} from "@phosphor-icons/react";

import { ApiError, api } from "../api/client";
import { useAgentRun, useAgents } from "../api/hooks";
import type {
  AgentInfo,
  AgentRun as AgentRunT,
  AgentSession,
  SessionEvent,
  SessionSince,
  AgentStep,
  ApplyPreview,
  ApplyResult,
  BrokerAction,
  PermissionRequest,
  ProvingLink,
  SiteHold,
} from "../api/types";
import { Card } from "../components";
import { relativeAgo } from "../lib/format";
import { Markdown } from "../lib/markdown";
import { Diff, parseDiff } from "./agents/Diff";
import {
  AgentIcon,
  AgentLink,
  RunStatusPill,
  Trigger,
  Verdict,
  agentTitle,
  groupRuns,
  runCost,
  took,
  triggerOf,
} from "./agents/bits";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

function clock(ms: number): string {
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function StepRow({ step }: { step: AgentStep }) {
  const t = <span className={styles.stepT}>{clock(step.atMs)}</span>;
  switch (step.kind) {
    case "think":
      return (
        <li className={`${styles.step} ${styles.stepThink}`}>
          {t}
          <BrainIcon size={14} className={styles.stepIcon} />
          <span>{step.text}</span>
        </li>
      );
    case "text":
      return (
        <li className={styles.step}>
          {t}
          <ChatTextIcon size={14} className={styles.stepIcon} />
          <span className={styles.stepText}>{step.text}</span>
        </li>
      );
    case "tool":
      return (
        <li className={styles.step}>
          {t}
          <WrenchIcon size={14} className={styles.stepIcon} />
          <span>
            <span className={styles.toolName}>{step.tool}</span> <code className={styles.toolArg}>{step.text}</code>
          </span>
        </li>
      );
    case "tool_error":
      return (
        <li className={`${styles.step} ${styles.stepDeny}`}>
          {t}
          <ProhibitIcon size={14} className={styles.stepIcon} />
          <span>{step.text || "The tool call failed."}</span>
        </li>
      );
    case "start":
      return (
        <li className={`${styles.step} ${styles.stepQuiet}`}>
          {t}
          <PlayIcon size={14} className={styles.stepIcon} />
          <span>{step.text}</span>
        </li>
      );
    case "end":
      return (
        <li className={`${styles.step} ${styles.stepThink}`}>
          {t}
          <CheckCircleIcon size={14} weight="fill" className={styles.stepIconOk} />
          <span>{step.text}</span>
        </li>
      );
  }
}

function Timeline({ steps, busy, logsUrl }: { steps: AgentStep[]; busy: boolean; logsUrl: string }) {
  const tools = steps.filter((s) => s.kind === "tool").length;
  const errors = steps.filter((s) => s.kind === "tool_error").length;
  return (
    <Card className={styles.timelineCard}>
      <div className={styles.timelineHead}>
        <div className="card-kicker">What it did</div>
        <span className={styles.stepNote}>
          {steps.length === 0
            ? busy
              ? "Waiting for the first step…"
              : "No steps recorded"
            : `${tools} tool call${tools === 1 ? "" : "s"}${errors ? ` · ${errors} failed` : ""}`}
        </span>
      </div>
      {steps.length > 0 && (
        <ol className={styles.timeline}>
          {steps.map((s) => (
            <StepRow key={s.seq} step={s} />
          ))}
        </ol>
      )}
      {!busy && steps.length === 0 && (
        <p className={styles.sideNote}>
          Runs from before the timeline have no steps; their full record is in{" "}
          <a href={logsUrl} target="_blank" rel="noopener noreferrer">
            SigNoz
          </a>
          .
        </p>
      )}
    </Card>
  );
}

/** The repo the run read: its commit when it has started, else what the agent
 *  is set to copy. In a conversation, how far behind GitHub its copy is, and
 *  a button to give the next message a newer one. */
function RepoRow({
  run,
  agent,
  session,
  onChange,
}: {
  run: AgentRunT;
  agent: AgentInfo | null | undefined;
  session?: AgentSession | null;
  onChange?: () => void;
}) {
  const spec = agent?.inputs?.repo;
  const [name, commit] = run.repo ? run.repo.split("@") : [spec?.name, null];
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!name) return null;
  const paths = spec?.paths.length ? ` (${spec.paths.join(", ")})` : "";
  const status = session?.repo;
  // Only the conversation's newest turn says where the copy stands now.
  const latest = session ? session.runs[session.runs.length - 1]?.id === run.id : false;
  const update = async () => {
    if (!session) return;
    setSending(true);
    setError(null);
    try {
      await api.updateRepo(session.session.id);
      onChange?.();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't ask for a newer copy.");
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <dt>Repo</dt>
      <dd title="A copy in /work/repo" style={status && latest ? { flexWrap: "wrap" } : undefined}>
        <GitBranchIcon size={12} />{" "}
        <span>
          {commit && status?.source === "server" ? (
            <>
              <span title={status.edits ? `Plus uncommitted edits to ${status.edits} tracked file${status.edits === 1 ? "" : "s"}` : undefined}>
                server @ {commit.slice(0, 7)}
                {status.edits ? ` +${status.edits} edit${status.edits === 1 ? "" : "s"}` : ""}
              </span>
            </>
          ) : commit ? (
            <a href={`https://github.com/${name}/tree/${commit}`} target="_blank" rel="noopener noreferrer">
              {name}@{commit.slice(0, 7)}
            </a>
          ) : (
            `${name}${spec?.ref ? ` on ${spec.ref}` : ""}`
          )}
          {paths}
        </span>
        {status && latest && (
          <div className={styles.repoStatus}>
            {status.updateRequested ? (
              <span>
                <ArrowClockwiseIcon size={12} /> The next message gets a newer copy, with the changes so far merged
                onto it.
              </span>
            ) : (
              <>
                <span className={status.changed ? styles.repoBehind : undefined}>{repoStatusText(status, session!)}</span>
                {status.changed !== false && (
                  <button
                    className="btn btn-secondary"
                    onClick={() => void update()}
                    disabled={sending}
                    title="Give the next message a fresh copy from GitHub, with this conversation's changes merged onto it"
                  >
                    <ArrowClockwiseIcon size={12} /> {sending ? "Asking…" : "Update copy"}
                  </button>
                )}
              </>
            )}
            {error && <span className={styles.repoBehind}>{error}</span>}
          </div>
        )}
      </dd>
    </>
  );
}

/** Where a conversation's repo copy stands against where it came from. */
function repoStatusText(status: NonNullable<AgentSession["repo"]>, session: AgentSession): string {
  const where = status.source === "server" ? "the server's checkout" : (status.ref ?? "main");
  if (status.changed == null)
    return `Copied ${relativeAgo(session.runs.find((r) => r.repo === status.copy)?.startedAt ?? session.session.createdAt)}.`;
  if (!status.changed) return `Up to date with ${where}.`;
  if (status.behind) return `${status.behind} commit${status.behind === 1 ? "" : "s"} behind ${where}.`;
  return status.source === "server" ? "The server's checkout has new uncommitted edits." : `Behind ${where}.`;
}

function stepSummary(steps: AgentStep[], busy: boolean): string {
  const tools = steps.filter((s) => s.kind === "tool").length;
  const errors = steps.filter((s) => s.kind === "tool_error").length;
  if (steps.length === 0) return busy ? "Waiting for the first step…" : "No steps recorded";
  return `${tools} tool call${tools === 1 ? "" : "s"}${errors ? ` · ${errors} failed` : ""}`;
}

function StepList({ steps }: { steps: AgentStep[] }) {
  return (
    <ol className={styles.timeline}>
      {steps.map((s) => (
        <StepRow key={s.seq} step={s} />
      ))}
    </ol>
  );
}

/** An earlier turn's steps, fetched (and polled, if it's still going) only
 *  once someone opens them. */
function LazySteps({ runId }: { runId: string }) {
  const { data } = useAgentRun(runId);
  if (!data || !data.enabled) return <p className={styles.stepNote}>Loading…</p>;
  return data.steps.length ? <StepList steps={data.steps} /> : <p className={styles.stepNote}>No steps recorded.</p>;
}

/** Files and lines a diff touches, for a turn's chip and the picker. */
function diffCounts(diff: string) {
  const files = parseDiff(diff);
  const lines = files.flatMap((f) => f.hunks.flatMap((h) => h.lines));
  return {
    files: files.length,
    added: lines.filter((l) => l.kind === "add").length,
    removed: lines.filter((l) => l.kind === "del").length,
  };
}

/** Where a turn's changes went: into a pull request, merged, or committed
 *  to the server's checkout. */
type Badge = { text: string; tone: "pr" | "merged" | "server" };

/** A session turn that changed the repo copy: its number in the
 *  conversation, what was asked, its own diff, and where that went. */
type TurnDiff = { id: string; no: number; ask: string; diff: string; badges: Badge[] };

/** Walk the turns and what happened between them, to tag each turn with
 *  where its changes went, and each event with the turns it took. */
function sessionHistory(runs: AgentRunT[], events: SessionEvent[]) {
  const badges = new Map<string, Badge[]>();
  const eventTurns = new Map<SessionEvent, number[]>();
  const no = (r: AgentRunT) => runs.indexOf(r) + 1;
  const add = (id: string, b: Badge) => badges.set(id, [...(badges.get(id) ?? []), b]);
  let notInPr: AgentRunT[] = [];
  let notOnServer: AgentRunT[] = [];
  const inPr = new Map<number, AgentRunT[]>();
  for (const r of runs) {
    if (r.turnChanges) {
      notInPr.push(r);
      notOnServer.push(r);
    }
    for (const e of events.filter((e) => e.afterRun === r.id)) {
      const n = e.number ?? 0;
      if (e.kind === "pr-opened" || e.kind === "pr-updated") {
        eventTurns.set(e, notInPr.map(no));
        notInPr.forEach((t) => add(t.id, { text: `in #${n}`, tone: "pr" }));
        inPr.set(n, [...(inPr.get(n) ?? []), ...notInPr]);
        notInPr = [];
      } else if (e.kind === "pr-merged") {
        const ts = inPr.get(n) ?? [];
        eventTurns.set(e, ts.map(no));
        ts.forEach((t) =>
          badges.set(t.id, (badges.get(t.id) ?? []).map((b) => (b.text === `in #${n}` ? { text: `merged in #${n}`, tone: "merged" } : b))),
        );
        notOnServer = notOnServer.filter((t) => !ts.includes(t));
      } else if (e.kind === "pr-closed") {
        const ts = inPr.get(n) ?? [];
        eventTurns.set(e, ts.map(no));
        ts.forEach((t) => badges.set(t.id, (badges.get(t.id) ?? []).filter((b) => b.text !== `in #${n}`)));
        notInPr = [...ts, ...notInPr];
        inPr.delete(n);
      } else if (e.kind === "applied") {
        eventTurns.set(e, notOnServer.map(no));
        notOnServer.forEach((t) => add(t.id, { text: "on server", tone: "server" }));
        notOnServer = [];
      }
    }
  }
  return { badges, eventTurns };
}

/** "turn 2", "turns 2–3", "turns 2, 4". */
function turnList(nos: number[]): string {
  if (!nos.length) return "";
  if (nos.length === 1) return `turn ${nos[0]}`;
  const run = nos.every((n, i) => i === 0 || n === nos[i - 1] + 1);
  return run ? `turns ${nos[0]}–${nos[nos.length - 1]}` : `turns ${nos.slice(0, -1).join(", ")} and ${nos[nos.length - 1]}`;
}

function Badges({ badges }: { badges: Badge[] }) {
  return (
    <>
      {badges.map((b) => (
        <span key={b.text} className={`${styles.turnBadge} ${styles[`turnBadge_${b.tone}`]}`}>
          {b.text}
        </span>
      ))}
    </>
  );
}

/** Between two turns: what became of the changes so far. */
function SessionEventRow({ e, turns }: { e: SessionEvent; turns: number[] }) {
  const t = turnList(turns);
  const link = (label: string) =>
    e.url ? (
      <a href={e.url} target="_blank" rel="noopener noreferrer">
        {label} #{e.number}
      </a>
    ) : (
      <>
        {label} #{e.number}
      </>
    );
  const pr = link("pull request");
  const Pr = link("Pull request");
  const [icon, text] = {
    "pr-opened": [<GitPullRequestIcon size={14} />, <>Opened {pr}{t ? ` with ${t}` : ""}.</>],
    "pr-updated": [<GitPullRequestIcon size={14} />, <>Added {t || "the latest changes"} to {pr}.</>],
    "pr-merged": [
      <GitMergeIcon size={14} />,
      <>
        {Pr} was merged{t ? ` (${t})` : ""}. The repo copy started over from main; what changes next goes in a new pull
        request.
      </>,
    ],
    "pr-closed": [<XIcon size={14} />, <>{Pr} was closed without merging. Its changes are still here for the next one.</>],
    "repo-updated": [
      <ArrowClockwiseIcon size={14} />,
      <>
        Updated the repo copy to <code>{(e.commit ?? "").slice(0, 12)}</code>, with the changes so far merged onto it.
      </>,
    ],
    applied: [
      <HardDrivesIcon size={14} />,
      <>
        Committed {t || "the changes"} to the server's checkout as <code>{(e.commit ?? "").slice(0, 12)}</code>. Not on
        GitHub until someone pushes it.
      </>,
    ],
  }[e.kind] as [ReactNode, ReactNode];
  return (
    <li className={`${styles.turnEvent} ${e.kind === "pr-merged" ? styles.turnEventMerged : ""}`}>
      {icon}
      <span>{text}</span>
      <span className={styles.turnEventMeta} title={e.backfilled ? "Worked out from GitHub afterwards" : undefined}>
        {e.pending ? "on GitHub · the next turn picks it up" : [e.by, relativeAgo(e.at)].filter(Boolean).join(" · ")}
      </span>
    </li>
  );
}

/** One message in a session and what came back: the request, a fold with
 *  the steps it took, and the answer. */
function Turn({
  r,
  steps,
  open: startOpen,
  hasBrokers,
  focused,
  no,
  shown,
  onShowChanges,
  badges,
  showNoChange,
}: {
  no: number;
  shown: boolean;
  onShowChanges: () => void;
  badges: Badge[];
  showNoChange: boolean;
  r: AgentRunT;
  steps: AgentStep[] | null; // known for the page's own run; others load on demand
  open: boolean;
  hasBrokers: boolean;
  focused: boolean;
}) {
  const [open, setOpen] = useState(startOpen);
  const busy = r.status === "queued" || r.status === "running";
  const meta = [
    relativeAgo(r.startedAt ?? r.createdAt),
    r.finishedAt && r.startedAt ? took(r) : null,
    r.totalTokens != null ? `${r.totalTokens.toLocaleString()} tokens` : null,
    r.costBasis || r.costUsd != null ? runCost(r) : null,
  ].filter(Boolean);
  const stepsLabel = steps ? stepSummary(steps, busy) : busy ? "working…" : "What it did";
  const failed = steps?.filter((s) => s.kind === "tool_error").length ?? 0;
  return (
    <li className={styles.turn} id={`run-${r.id}`}>
      <div className={styles.you}>
        <YouBubble text={r.request ?? r.title} />
        <span className={styles.youMeta}>
          {r.requestedBy ?? "Someone"} · {relativeAgo(r.createdAt)}
        </span>
      </div>
      <div className={`${styles.bot} ${focused ? styles.turnFocused : ""}`}>
        <AgentIcon name={r.profile} size={15} />
        <div className={styles.botBody}>
          <div className={styles.botHead}>
            <span className={styles.botName}>{agentTitle(r.profile)}</span>
            <button
              className={`${styles.stepsPill} ${failed ? styles.stepsPillBad : ""}`}
              onClick={() => setOpen(!open)}
              aria-expanded={open}
              title="What it did"
            >
              {open ? <CaretDownIcon size={11} /> : <CaretRightIcon size={11} />}
              {stepsLabel}
            </button>
            {meta.length > 1 && <span className={styles.botMeta}>{meta.slice(1).join(" · ")}</span>}
          </div>
          {open && (steps ? steps.length > 0 && <StepList steps={steps} /> : <LazySteps runId={r.id} />)}
          <div className={`${styles.resultText} ${styles.turnReply} ${r.status === "failed" ? styles.resultFailed : ""}`}>
            {r.status === "queued" ? (
              <p className={views.placeholder}>Waiting for a free slot…</p>
            ) : r.status === "running" ? (
              <p className={views.placeholder}>Working on it…</p>
            ) : r.result ? (
              <Markdown text={r.result} plainLinks={hasBrokers} />
            ) : (
              <p className={views.placeholder}>{r.status === "failed" ? "This run failed." : "No answer was recorded."}</p>
            )}
          </div>
          {r.turnChanges ? (
            <TurnChip diff={r.turnChanges} shown={shown} badges={badges} onClick={onShowChanges} />
          ) : (
            showNoChange && r.turnChanges === "" && <span className={styles.turnNoChange}>Didn't change any files.</span>
          )}
          <span className={styles.turnLink}>
            turn {no} · run {r.id}
          </span>
        </div>
      </div>
    </li>
  );
}

/** A message you sent, as a bubble on the right. It's Markdown like a reply,
 *  so pasted code reads as code; one with code or a lot of text gets more
 *  width, and a long one folds to its first screenful until you open it. */
function YouBubble({ text }: { text: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [long, setLong] = useState(false);
  const [unfolded, setUnfolded] = useState(false);
  const wide = /(^|\n)\s*(```|~~~)/.test(text) || text.length > 400;
  useLayoutEffect(() => {
    const el = ref.current;
    if (el) setLong(el.scrollHeight > 360);
  }, [text]);
  const lines = text.split("\n").length;
  return (
    <div className={`${styles.youBubble} ${wide ? styles.youWide : ""}`}>
      <div ref={ref} className={long && !unfolded ? styles.youFolded : undefined}>
        <Markdown text={text} className={styles.youText} />
      </div>
      {long && (
        <button className={styles.youMore} onClick={() => setUnfolded(!unfolded)} aria-expanded={unfolded}>
          {unfolded ? "Show less" : `Show all${lines > 1 ? ` ${lines} lines` : ""}`}
        </button>
      )}
    </div>
  );
}

/** Under a turn's answer: what that turn changed, and a way to see just that. */
function TurnChip({ diff, shown, badges, onClick }: { diff: string; shown: boolean; badges: Badge[]; onClick: () => void }) {
  const c = useMemo(() => diffCounts(diff), [diff]);
  const paths = useMemo(() => parseDiff(diff).map((f) => f.path.split("/").slice(-2).join("/")), [diff]);
  return (
    <button className={`${styles.turnChip} ${shown ? styles.turnChipOn : ""}`} onClick={onClick}>
      <FileCodeIcon size={13} />
      <span>
        Changed {c.files} file{c.files === 1 ? "" : "s"}
      </span>
      <span className={styles.turnChipCounts}>
        <span className={styles.plusText}>+{c.added}</span> <span className={styles.minusText}>−{c.removed}</span>
      </span>
      <span className={styles.turnChipPaths}>{paths.join(", ")}</span>
      <Badges badges={badges} />
      <span className={styles.turnChipGo}>{shown ? "Showing" : "Show these changes"}</span>
    </button>
  );
}

/** Wide enough for the changes to sit beside the conversation (agents.module.css). */
const WIDE = "(min-width: 1500px)";

/** Whether a media query matches, kept up to date. */
function useMedia(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const on = () => setMatches(mq.matches);
    on();
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, [query]);
  return matches;
}

/** On a wide screen, the agent's recent conversations beside this one, newest
 *  first, named as in the runs list, so another is one click away. */
function RecentConversations({ agent, run }: { agent: string; run: AgentRunT }) {
  const { data } = useAgents(agent, null);
  if (!data || !data.enabled) return <nav className={styles.recent} aria-label="Recent conversations" />;
  const groups = groupRuns(data.runs.filter((r) => r.profile === agent)).slice(0, 30);
  return (
    <nav className={styles.recent} aria-label="Recent conversations">
      <div className={styles.recentHead}>
        <span className="card-kicker">Conversations</span>
        <Link to="/agents">All runs</Link>
      </div>
      <ul>
        {groups.map((g) => {
          const latest = g.runs[0];
          const first = g.runs[g.runs.length - 1];
          const here = g.runs.some((r) => r.id === run.id) || (run.sessionId != null && latest.sessionId === run.sessionId);
          const busy = g.runs.some((r) => r.status === "running" || r.status === "queued");
          const failed = latest.status === "failed";
          const replies = g.runs.length - 1;
          return (
            <li key={g.key}>
              <Link
                to={`/agents/runs/${latest.id}`}
                className={`${styles.recentItem} ${here ? styles.recentHere : ""}`}
                aria-current={here ? "page" : undefined}
                title={first.title}
              >
                <span className={styles.recentTitle}>{first.title || agentTitle(agent)}</span>
                <span className={styles.recentMeta}>
                  {busy && <span className={styles.recentBusy}>{latest.status === "queued" ? "Queued" : "Running"} · </span>}
                  {failed && !busy && <span className={styles.recentFailed}>Failed · </span>}
                  {relativeAgo(latest.createdAt)}
                  {replies > 0 && ` · ${replies} ${replies === 1 ? "reply" : "replies"}`}
                </span>
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}


const FOLD_KEY = "ag.changes.folded";

/** A whole session as one conversation: every message, its steps and its
 *  answer, then the change so far and a reply box. Replying adds the message
 *  here straight away and follows the new run without leaving the page. */
function SessionThread({
  session,
  run,
  steps,
  agent,
  hasBrokers,
  refresh,
}: {
  session: AgentSession;
  run: AgentRunT;
  steps: AgentStep[];
  agent: AgentInfo | null;
  hasBrokers: boolean;
  refresh: () => void;
}) {
  const [pending, setPending] = useState<{ id: string; text: string } | null>(null);
  const runs = session.runs;
  const latest = runs[runs.length - 1];
  const shown = pending && !runs.some((r) => r.id === pending.id) ? pending : null;
  const busy = Boolean(shown) || latest?.status === "queued" || latest?.status === "running";
  // The diff is cumulative. While a reply is being answered (it has none
  // yet), keep showing the last one.
  const [lastChanges, setLastChanges] = useState<string | null>(run.changes ?? null);
  useEffect(() => {
    if (run.changes) setLastChanges(run.changes);
  }, [run.changes]);
  const changes = run.changes ?? lastChanges;
  const events = session.events ?? [];
  const since = session.since ?? null;
  const { badges, eventTurns } = sessionHistory(runs, events);
  const turnDiffs: TurnDiff[] = runs.flatMap((r, i) =>
    r.turnChanges
      ? [{ id: r.id, no: i + 1, ask: r.request ?? r.title, diff: r.turnChanges, badges: badges.get(r.id) ?? [] }]
      : [],
  );
  // Which changes the diff card shows: what's new since the changes last
  // went somewhere (a pull request, a merge, the server) if they have, else
  // the newest turn's, since that's the one to read next.
  const [pick, setPick] = useState<string>("default");
  const lastTurn = turnDiffs[turnDiffs.length - 1];
  const picked =
    pick === "default" ? (since ? "since" : turnDiffs.length > 1 ? lastTurn?.id ?? "all" : "all") : pick;
  const changesRef = useRef<HTMLDivElement>(null);
  const hasChanges = Boolean(changes || turnDiffs.length > 0 || since);
  // On a wide screen the changes column can fold away to a tab, giving the
  // conversation the width. Remembered in this browser.
  const [folded, setFolded] = useState(() => {
    try {
      return localStorage.getItem(FOLD_KEY) === "1";
    } catch {
      return false;
    }
  });
  const fold = (f: boolean) => {
    setFolded(f);
    try {
      localStorage.setItem(FOLD_KEY, f ? "1" : "0");
    } catch {
      /* not remembered */
    }
  };
  const total = useMemo(() => diffCounts(changes ?? ""), [changes]);
  const showTurn = (id: string) => {
    if (folded) fold(false);
    setPick(id);
    // On a wide screen the changes sit beside the conversation already.
    if (window.matchMedia(WIDE).matches) changesRef.current?.scrollTo({ top: 0, behavior: "smooth" });
    else requestAnimationFrame(() => changesRef.current?.scrollIntoView({ block: "start", behavior: "smooth" }));
  };
  const navigate = useNavigate();
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    // An older run's link lands on that turn; otherwise the newest is what matters.
    if (run.id !== latest?.id) document.getElementById(`run-${run.id}`)?.scrollIntoView({ block: "start" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run.id]);

  // A session agent's proxy may be holding a request while it asks here, so
  // poll faster than the page does while a run is going.
  const holding = Boolean(session.approvals && busy);
  useEffect(() => {
    if (!holding) return;
    const timer = setInterval(refresh, 2000);
    return () => clearInterval(timer);
  }, [holding, refresh]);

  const sent = (id: string, text: string) => {
    setPending({ id, text });
    // The page follows the new run (its steps are then polled), without a reload.
    navigate(`/agents/runs/${id}`, { replace: true });
    refresh();
    requestAnimationFrame(() => endRef.current?.scrollIntoView({ block: "end", behavior: "smooth" }));
  };

  return (
    <div className={hasChanges ? `${styles.sessionGrid} ${folded ? styles.sessionFolded : ""}` : styles.sessionSolo}>
      <Card className={styles.resultCard}>
        {runs.length > 1 && <TurnOutline session={session} current={run.id} />}
        <div className="card-kicker">Conversation</div>
        <ol className={styles.turns}>
          {runs.map((r, i) => (
            <Fragment key={r.id}>
              <Turn
                no={i + 1}
                shown={picked === r.id}
                onShowChanges={() => showTurn(r.id)}
                badges={badges.get(r.id) ?? []}
                showNoChange={turnDiffs.length > 0}
                r={r}
                steps={r.id === run.id ? steps : null}
                open={r.id === run.id && (r.status === "running" || r.status === "queued")}
                hasBrokers={hasBrokers}
                focused={r.id === run.id && r.id !== latest?.id}
              />
              {events
                .filter((e) => e.afterRun === r.id)
                .map((e, k) => (
                  <SessionEventRow key={k} e={e} turns={eventTurns.get(e) ?? []} />
                ))}
            </Fragment>
          ))}
          {shown && (
            <li className={styles.turn}>
              <div className={styles.you}>
                <YouBubble text={shown.text} />
                <span className={styles.youMeta}>You · just now</span>
              </div>
              <p className={`${views.placeholder} ${styles.botWaiting}`}>Sent. Waiting for it to start…</p>
            </li>
          )}
        </ol>
        {latest && <HeldRequests run={latest} session={session} steps={latest.id === run.id ? steps : null} onChange={refresh} />}
        <Sites session={session} busy={busy} onChange={refresh} onContinue={(id, host) => sent(id, `${host} is allowed now. Carry on from where you stopped.`)} />
        {agent?.sessions && ((session.session.provider ?? "anthropic") !== (agent.provider ?? "anthropic") ? (
          <p className={views.placeholder}>
            The agent changed providers. <Link to={`/agents?run=${agent.name}`}>Start a new conversation</Link>
            {" "}to keep this history with the original provider.
          </p>
        ) : <ReplyBox agent={agent} sessionId={session.session.id} busy={busy} onSent={sent} />)}
        <div ref={endRef} />
      </Card>
      {hasChanges && (
        <div ref={changesRef} id="changes" className={styles.sessionChanges}>
          <button className={styles.foldTab} onClick={() => fold(false)} title="Show the changes">
            <CaretDoubleLeftIcon size={13} />
            <span>
              Changes · {total.files} file{total.files === 1 ? "" : "s"}{" "}
              <span className={styles.plusText}>+{total.added}</span> <span className={styles.minusText}>−{total.removed}</span>
            </span>
          </button>
          <div className={styles.foldBar}>
            <button className="btn btn-ghost" onClick={() => fold(true)}>
              Hide changes <CaretDoubleRightIcon size={12} />
            </button>
          </div>
          <Changes
            diff={changes ?? ""}
            turns={turnDiffs}
            since={since}
            latestId={latest?.id ?? null}
            picked={picked}
            onPick={setPick}
            session={session}
            busy={busy}
            onChange={refresh}
          />
        </div>
      )}
    </div>
  );
}

/** A host with the part that decides who runs it picked out, so
 *  "github.com.evil.example" reads as evil.example. Naive (the last two
 *  labels), which is enough to catch a lookalike prefix. */
function HostName({ host }: { host: string }) {
  const labels = host.split(".");
  const tail = labels.slice(-2).join(".");
  const head = labels.length > 2 ? labels.slice(0, -2).join(".") + "." : "";
  return (
    <code className={styles.siteHost}>
      {head && <span className={styles.heldHead}>{head}</span>}
      <strong>{tail}</strong>
    </code>
  );
}

function secondsLeft(until: string | null, now: number): number | null {
  if (!until) return null;
  const t = Date.parse(until);
  return Number.isNaN(t) ? null : Math.max(0, Math.ceil((t - now) / 1000));
}

/** How one kind of permission request reads on the card. A new kind adds
 *  an entry here; the card, its buttons and its countdown are shared. */
interface PermissionKind {
  /** What the agent did, after "Waiting for you: the agent". */
  asked: string;
  icon: ReactNode;
  subject: (request: PermissionRequest) => ReactNode;
  /** The Allow button. */
  allow: string;
  /** What allowing does and what no answer means, under the list. */
  note: string;
  /** Allowing when nothing is running carries the conversation on. */
  continues?: boolean;
}

const BROKER_NAMES: Record<string, string> = {
  docker: "Docker",
  uptime: "Uptime Kuma",
  keycloak: "Keycloak",
  signoz: "SigNoz",
  updates: "Updates",
  crowdsec: "CrowdSec",
  agents: "Other agents",
};

/** An action: which service, what the call would do in words, and its exact
 *  arguments one tap away. */
function ActionSubject({ request }: { request: PermissionRequest }) {
  const d = (request as Partial<BrokerAction>).detail;
  if (!d) return <code className={styles.siteHost}>{request.subject}</code>;
  return (
    <span className={styles.linkAsk}>
      <span>
        <strong>{BROKER_NAMES[d.broker] ?? d.broker}</strong>: {d.summary || d.tool}
      </span>
      <details>
        <summary className={styles.stepNote}>
          <code>
            {d.broker}.{d.tool}
          </code>{" "}
          arguments
        </summary>
        <pre className={styles.actionArgs}>{d.args}</pre>
      </details>
      {d.sensitive && (
        <span className={styles.linkWarn}>
          <WarningIcon size={12} /> What this returns goes to the agent, which can reach the internet.
        </span>
      )}
    </span>
  );
}

/** A link: which stack, which real service and port, and the asker's reason
 *  in their own words. */
function LinkSubject({ request }: { request: PermissionRequest }) {
  const d = (request as Partial<ProvingLink>).detail;
  if (!d) return <code className={styles.siteHost}>{request.subject}</code>;
  return (
    <span className={styles.linkAsk}>
      <span>
        <Link to={`/proving/${d.stack}?tab=controls`}>{d.stack}</Link> wants to reach{" "}
        <code className={styles.siteHost}>
          <strong>{d.target}</strong>:{d.port}
        </code>
      </span>
      {d.reason && <span className={styles.stepNote}>It says: “{d.reason}”</span>}
      {d.guarded && (
        <span className={styles.linkWarn}>
          <WarningIcon size={12} /> Caddy puts a login in front of this service. A link goes around it.
        </span>
      )}
    </span>
  );
}

const PERMISSION_KINDS: Record<string, PermissionKind> = {
  site: {
    asked: "asked for a site outside its allowlist",
    icon: <GlobeIcon size={13} />,
    subject: (r) => <HostName host={r.subject} />,
    allow: "Allow for this conversation",
    note:
      "Its request is on hold until you answer. Allowing lets this exact host through for the rest of this " +
      "conversation; with no answer it's refused.",
  },
  link: {
    asked: "asked to connect a proving stack to a real service",
    icon: <PlugsConnectedIcon size={13} />,
    subject: (r) => <LinkSubject request={r} />,
    allow: "Allow for this stack",
    note:
      "It waits until you answer. Allowing lets that stack, and whatever runs under its name, open connections " +
      "straight to that one port (not through Caddy) until the stack is taken down or you revoke it on its " +
      "Controls tab. Nothing else on the home network opens up.",
  },
  action: {
    asked: "wants to make a change or read something private",
    icon: <KeyIcon size={13} />,
    subject: (r) => <ActionSubject request={r} />,
    allow: "Allow this once",
    note:
      "Each call asks on its own: allowing runs this one call, exactly as shown, and nothing else. While the " +
      "agent is waiting it just goes on; if it has stopped, allowing runs it and the conversation continues with " +
      "the result. Unanswered, it waits here for a day.",
    continues: true,
  },
};

/** A kind this page has no entry for yet: shown plainly, never hidden, so a
 *  request can't wait unseen. */
function unknownKind(kind: string): PermissionKind {
  return {
    asked: `asked for permission (${kind})`,
    icon: <ProhibitIcon size={13} />,
    subject: (r) => <code className={styles.siteHost}>{r.subject}</code>,
    allow: "Allow for this conversation",
    note: "Allowing applies for the rest of this conversation.",
  };
}

/** A run's holds as permission requests. Ones saved before requests had
 *  kinds are sites, named by `host`. */
function asRequests(holds: SiteHold[] | null | undefined): PermissionRequest[] {
  return (holds ?? []).map((h) => ({ ...h, kind: h.kind ?? "site", subject: h.subject ?? h.host }));
}

/** What the agent is waiting on a person for right now, of any kind, one
 *  block per kind: allow in time and it just goes through. */
function HeldRequests({
  run,
  session,
  steps,
  onChange,
}: {
  run: AgentRunT;
  session: AgentSession;
  steps: AgentStep[] | null;
  onChange: () => void;
}) {
  const [now, setNow] = useState(Date.now());
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A held site is refused when its run ends, and only some agents can have one
  // allowed. A link waits for as long as its stack lives, whichever run asked.
  const sites =
    run.status === "running" && session.approvals ? asRequests(run.holds).filter((h) => h.state === "waiting") : [];
  const links: PermissionRequest[] = (session.links ?? []).filter((l) => l.state === "waiting");
  const actions: PermissionRequest[] = (session.actions ?? []).filter((a) => a.state === "waiting");
  const waiting = [...sites, ...links, ...actions];
  useEffect(() => {
    if (!waiting.length) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waiting.length]);
  if (!waiting.length) return null;
  // What it was doing when it asked: its latest tool call.
  const lastTool = steps ? [...steps].reverse().find((s) => s.kind === "tool") : undefined;
  const keyOf = (r: PermissionRequest) => `${r.kind}\n${r.subject}`;
  const answer = async (r: PermissionRequest, allow: boolean) => {
    setBusyKey(keyOf(r));
    setError(null);
    try {
      const look = PERMISSION_KINDS[r.kind];
      // An action whose run has stopped waiting: allowing it runs it, and the
      // conversation carries on with what it returned.
      const carryOn = Boolean(look?.continues) && allow && run.status !== "running" && run.status !== "queued";
      await api.answerPermission(session.session.id, r.kind, r.subject, allow, carryOn);
      onChange();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : `Couldn't answer for ${r.subject}.`);
    } finally {
      setBusyKey(null);
    }
  };
  const kinds = [...new Set(waiting.map((r) => r.kind))];
  return (
    <div className={`${styles.sites} ${styles.held}`} role="alert">
      {kinds.map((kind) => {
        const look = PERMISSION_KINDS[kind] ?? unknownKind(kind);
        return (
          <Fragment key={kind}>
            <div className={styles.sitesHead}>
              {look.icon} Waiting for you: the agent {look.asked}
            </div>
            <ul className={styles.siteList}>
              {waiting
                .filter((r) => r.kind === kind)
                .map((r) => {
                  const left = secondsLeft(r.until, now);
                  return (
                    <li key={r.subject} className={styles.site}>
                      {look.subject(r)}
                      <span className={styles.stepNote}>
                        {left == null ? "" : left > 0 ? `${left}s left` : "giving up…"}
                      </span>
                      <span className={styles.heldButtons}>
                        <button
                          className={`btn btn-secondary ${styles.siteBtn}`}
                          disabled={busyKey !== null}
                          onClick={() => void answer(r, false)}
                        >
                          <ProhibitIcon size={13} /> Keep blocked
                        </button>
                        <button
                          className={`btn btn-primary ${styles.siteBtn}`}
                          disabled={busyKey !== null}
                          onClick={() => void answer(r, true)}
                          title={r.kind === "action" ? r.subject : undefined}
                        >
                          <CheckIcon size={13} /> {busyKey === keyOf(r) ? "Allowing…" : look.allow}
                        </button>
                      </span>
                    </li>
                  );
                })}
            </ul>
            <p className={styles.sideNote}>{look.note}</p>
          </Fragment>
        );
      })}
      {lastTool && sites.length > 0 && (
        <p className={styles.sideNote}>
          While running {lastTool.tool ?? "a tool"}: <code>{lastTool.text}</code>
        </p>
      )}
      {error && <p className={styles.sideNote}>{error}</p>}
    </div>
  );
}

/** Sites the agent was refused in this conversation, each with an Allow
 *  button, and the ones already allowed. Allowing one lets it through for
 *  the rest of the conversation, a run that's going included. */
function Sites({
  session,
  busy,
  onChange,
  onContinue,
}: {
  session: AgentSession;
  busy: boolean;
  onChange: () => void;
  onContinue: (runId: string, host: string) => void;
}) {
  const approved = new Set((session.sites ?? []).map((s) => s.host));
  const kept = new Set((session.blockedSites ?? []).map((s) => s.host));
  // Ones still waiting are asked about above, with a countdown.
  const latest = session.runs[session.runs.length - 1];
  const waiting = new Set((latest?.holds ?? []).filter((h) => h.state === "waiting").map((h) => h.host));
  const refused = new Map<string, { count: number; run: string }>();
  for (const r of session.runs) {
    for (const [host, n] of Object.entries(r.blocked ?? {})) {
      if (approved.has(host) || waiting.has(host)) continue;
      const seen = refused.get(host);
      refused.set(host, { count: (seen?.count ?? 0) + n, run: r.id });
    }
  }
  // Refused while this run is still going: its blocked counts come at the end.
  for (const h of latest?.holds ?? []) {
    if ((h.state === "refused" || h.state === "blocked") && !approved.has(h.host) && !refused.has(h.host)) {
      refused.set(h.host, { count: 1, run: latest.id });
    }
  }
  const [busyHost, setBusyHost] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!refused.size && !approved.size) return null;
  // Once the run has ended, allowing a site also continues the conversation.
  const allow = async (host: string) => {
    setBusyHost(host);
    setError(null);
    try {
      const res = await api.answerPermission(session.session.id, "site", host, true, !busy);
      if (res.run) onContinue(res.run, host);
      else onChange();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : `Couldn't allow ${host}.`);
    } finally {
      setBusyHost(null);
    }
  };
  return (
    <div className={`${styles.sites} ${refused.size ? "" : styles.sitesQuiet}`}>
      {refused.size > 0 && (
        <>
          <div className={styles.sitesHead}>
            <ProhibitIcon size={13} /> Refused in this conversation
          </div>
          <ul className={styles.siteList}>
            {[...refused].map(([host, { count, run }]) => (
              <li key={host} className={styles.site}>
                <code className={styles.siteHost}>{host}</code>
                <span className={styles.stepNote}>
                  {count}× · last in run {run}
                  {kept.has(host) ? " · kept blocked" : ""}
                </span>
                {session.approvals && (
                  <button
                    className={`btn btn-secondary ${styles.siteBtn}`}
                    disabled={busyHost !== null}
                    onClick={() => void allow(host)}
                  >
                    <CheckIcon size={13} />{" "}
                    {busyHost === host ? "Allowing…" : busy ? "Allow for this conversation" : "Allow and continue"}
                  </button>
                )}
              </li>
            ))}
          </ul>
          {!session.approvals && (
            <p className={styles.sideNote}>
              This agent can't have sites approved here. Add them to its agent.yaml instead.
            </p>
          )}
        </>
      )}
      {approved.size > 0 && (
        <p className={styles.sitesAllowed}>
          <CheckCircleIcon size={13} weight="fill" className={styles.stepIconOk} /> Allowed for this conversation:{" "}
          {(session.sites ?? []).map((s, i) => (
            <span key={s.host} title={`by ${s.approvedBy ?? "someone"}, ${new Date(s.approvedAt).toLocaleString()}`}>
              {i > 0 && ", "}
              <code>{s.host}</code>
            </span>
          ))}
        </p>
      )}
      {error && <span className={styles.dialogError}>{error}</span>}
      {refused.size > 0 && session.approvals && (
        <p className={styles.sideNote}>
          Only that exact host, only for this conversation. {busy
            ? "It can use it from its next request."
            : "Allowing it sends a reply saying so, and the conversation carries on."}{" "}
          A site every conversation needs belongs in the agent's egress list.
        </p>
      )}
    </div>
  );
}

/** A session's change to its repo copy so far. */
function Changes({
  diff: total,
  turns,
  since,
  latestId,
  picked,
  onPick,
  session,
  busy,
  onChange,
}: {
  diff: string;
  turns: TurnDiff[];
  since: SessionSince | null;
  latestId: string | null;
  picked: string;
  onPick: (id: string) => void;
  session: AgentSession;
  busy: boolean;
  onChange: () => void;
}) {
  type Entry = { key: string; name: string; title: string; diff: string; note?: ReactNode; empty?: string; badges?: Badge[]; files?: boolean };
  const entries: Entry[] = [];
  const n = since?.number;
  if (since?.kind === "pr")
    entries.push({
      key: "since", name: `New since #${n}`, title: `Changes since pull request #${n}`, diff: since.diff, files: true,
      note: `What Update pull request would add to #${n}.`,
      empty: `Nothing new since pull request #${n}: the turns after it didn't change any files.`,
    });
  else if (since?.kind === "applied")
    entries.push({
      key: "since", name: "New since server commit", title: "Changes since the last server commit",
      diff: since.diff, files: true,
      note: "What the next Commit to server would add. A pull request still gets all changes so far.",
      empty: "Nothing new since the last commit to the server.",
    });
  else if (since?.kind === "merged")
    entries.push({
      key: "since", name: `New since #${n} merged`, title: `Changes since #${n} was merged`, diff: since.diff, files: true,
      note: `Everything before is on main now. This is what a new pull request would get.`,
      empty: `Nothing has changed since #${n} was merged.`,
    });
  if (since?.kind !== "merged")
    entries.push({
      key: "all", name: "All so far", title: "Changes to its repo copy so far", diff: total, files: true,
      note: since?.kind === "pr" ? `Everything in #${n}, plus anything new.` : undefined,
    });
  if (turns.length > 1 || since)
    turns.forEach((t, i) => {
      const last = i === turns.length - 1;
      entries.push({
        key: t.id,
        name: `Turn ${t.no}${last ? (t.id === latestId ? " · latest" : " · newest") : ""}`,
        title: `Changes in turn ${t.no}`, diff: t.diff, badges: t.badges,
        note: <>Only what turn {t.no} changed, after “{t.ask}”.</>,
      });
    });
  const entry = entries.find((e) => e.key === picked) ?? entries.find((e) => e.key === "all") ?? entries[0];
  const diff = entry.diff;
  const sinceCounts = useMemo(() => diffCounts(since?.diff ?? ""), [since?.diff]);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const pr = session.session.prNumber ? { number: session.session.prNumber, url: session.session.prUrl ?? "" } : null;
  const [writing, setWriting] = useState(false);
  const [applying, setApplying] = useState(false);
  const applied = session.session.appliedCommit
    ? { commit: session.session.appliedCommit, by: session.session.appliedBy, at: session.session.appliedAt }
    : null;
  const open = async (text: { title?: string; description?: string } = {}) => {
    setSending(true);
    setError(null);
    setNote(null);
    try {
      const got = await api.pullRequest(session.session.id, { ...text, link: window.location.href });
      setNote(
        got.created ? `Opened draft pull request #${got.number}.` : `Added the latest changes to #${got.number}.`,
      );
      setWriting(false);
      onChange();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't open the pull request.");
      setWriting(false);
    } finally {
      setSending(false);
    }
  };
  return (
    <Card className={styles.resultCard}>
      {/* The pull request controls sit above the diff, so a long one doesn't hide them. */}
      <Diff diff={diff} title={entry.title}>
        {entries.length > 1 && (
          <div className={styles.turnPicker} role="group" aria-label="Which changes to show">
            {entries.map((e) => {
              const c = diffCounts(e.diff);
              return (
                <button
                  key={e.key}
                  className={`${entry.key === e.key ? styles.turnPickOn : ""} ${e.key === "since" ? styles.turnPickSince : ""}`}
                  onClick={() => onPick(e.key)}
                  aria-pressed={entry.key === e.key}
                >
                  <span className={styles.turnPickName}>{e.name}</span>
                  <span className={styles.turnPickMeta}>
                    {c.files === 0 ? (
                      "nothing"
                    ) : (
                      <>
                        {e.files ? `${c.files} file${c.files === 1 ? "" : "s"} · ` : ""}
                        <span className={styles.plusText}>+{c.added}</span>{" "}
                        <span className={styles.minusText}>−{c.removed}</span>
                      </>
                    )}
                    {e.badges && e.badges.length > 0 && <Badges badges={e.badges} />}
                  </span>
                </button>
              );
            })}
          </div>
        )}
        {diff.trim() ? (
          entry.note && <p className={styles.turnPickNote}>{entry.note}</p>
        ) : (
          <p className={styles.turnPickEmpty}>{entry.empty ?? "No changes."}</p>
        )}
        <div className={styles.prRow}>
          {pr && (
            <a href={pr.url} target="_blank" rel="noopener noreferrer" className={styles.prLink}>
              <GitPullRequestIcon size={14} /> Pull request #{pr.number} <ArrowSquareOutIcon size={12} />
            </a>
          )}
          {session.pullRequests ? (
            <>
              <span className={styles.stepNote}>
                {error ??
                  note ??
                  (busy
                    ? "Wait for it to finish answering."
                    : pr && since?.kind === "pr"
                      ? sinceCounts.files
                        ? `Adds a commit to #${pr.number} with ${sinceCounts.files} changed file${sinceCounts.files === 1 ? "" : "s"}.`
                        : `Nothing new to add to #${pr.number}.`
                      : pr
                      ? "Adds a commit with the changes since."
                      : "Opens a draft on a claude/ branch for you to review.")}
              </span>
              <button
                className="btn btn-primary"
                onClick={() => (pr ? void open() : setWriting(true))}
                disabled={sending || busy || (since?.kind === "pr" && !sinceCounts.files)}
              >
                <GitPullRequestIcon size={14} />{" "}
                {sending ? "Working…" : pr ? "Update pull request" : "Open pull request"}
              </button>
            </>
          ) : (
            <span className={styles.stepNote}>Not pushed anywhere. Pull requests aren't set up for this agent.</span>
          )}
          {session.directApply && (
            <button className="btn" onClick={() => setApplying(true)} disabled={busy || (since?.kind === "applied" && !sinceCounts.files)} title="Commit a quick fix to the server's checkout, without a pull request">
              <HardDrivesIcon size={14} /> Commit to server
            </button>
          )}
        </div>
        {applied && (
          <p className={styles.sideNote}>
            <CheckCircleIcon size={13} weight="fill" className={styles.stepIconOk} /> Applied to the server's checkout as{" "}
            <code>{applied.commit.slice(0, 12)}</code> by {applied.by ?? "someone"}
            {applied.at ? `, ${relativeAgo(applied.at)}` : ""}. Not on GitHub until someone pushes it.
          </p>
        )}
      </Diff>
      {writing && (
        <PullRequestDialog session={session} sending={sending} onClose={() => setWriting(false)} onOpen={open} />
      )}
      {applying && (
        <ApplyDialog
          session={session}
          onClose={() => setApplying(false)}
          onApplied={() => onChange()}
        />
      )}
    </Card>
  );
}

/** The title and description for a new pull request. They start from the
 *  first request and the agent's last answer, which is usually its suggested
 *  description; the dispatcher adds the footer (written by Claude, link back
 *  here). */
function PullRequestDialog({
  session,
  sending,
  onClose,
  onOpen,
}: {
  session: AgentSession;
  sending: boolean;
  onClose: () => void;
  onOpen: (text: { title: string; description: string }) => Promise<void>;
}) {
  const first = session.runs[0];
  const last = session.runs[session.runs.length - 1];
  const [title, setTitle] = useState(((first?.request ?? first?.title ?? "").trim().split("\n")[0] ?? "").slice(0, 120));
  const [description, setDescription] = useState((last?.result ?? "").trim());
  const [preview, setPreview] = useState(false);
  const box = useRef<HTMLInputElement>(null);

  useEffect(() => {
    box.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className={styles.backdrop} onClick={onClose}>
      <div
        className={styles.dialog}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-label="Open pull request"
      >
        <div className={styles.dialogHead}>
          <div>
            <div className={styles.agentName}>Open pull request</div>
            <div className={styles.agentMeta}>
              A draft for you to review. It ends with a note that Claude wrote it, with a link to this conversation.
            </div>
          </div>
          <button className="btn btn-ghost" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </button>
        </div>
        <div className={styles.dialogBody}>
          <label className={styles.field}>
            <span className={styles.fieldLabel}>Title</span>
            <input
              ref={box}
              className="input"
              value={title}
              maxLength={120}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>
          <div className={styles.field}>
            <div className={styles.fieldTabs}>
              <span className={styles.fieldLabel}>Description (Markdown). Starts as the agent's last answer.</span>
              <button
                className={`btn btn-ghost ${preview ? "" : styles.tabOn}`}
                onClick={() => setPreview(false)}
              >
                Write
              </button>
              <button className={`btn btn-ghost ${preview ? styles.tabOn : ""}`} onClick={() => setPreview(true)}>
                Preview
              </button>
            </div>
            {preview ? (
              <div className={`input ${styles.prPreview}`}>
                {description.trim() ? <Markdown text={description} /> : <span className={styles.stepNote}>Nothing to preview.</span>}
              </div>
            ) : (
              <textarea
                className={`input ${styles.replyBox}`}
                rows={12}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            )}
          </div>
        </div>
        <div className={styles.dialogFoot}>
          <span className={styles.quota} />
          <button className="btn btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn btn-primary"
            onClick={() => void onOpen({ title, description })}
            disabled={sending || !title.trim()}
          >
            <GitPullRequestIcon size={14} /> {sending ? "Opening…" : "Open draft"}
          </button>
        </div>
      </div>
    </div>
  );
}

/** Apply to server: the diff as it stands, the files and services it
 *  touches, and anything that stops it; then the local commit it made and
 *  Restart for each service. The hash of the diff shown here goes back with
 *  the click, so a newer turn can't slip something else in. */
function ApplyDialog({
  session,
  onClose,
  onApplied,
}: {
  session: AgentSession;
  onClose: () => void;
  onApplied: () => void;
}) {
  const [preview, setPreview] = useState<ApplyPreview | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [done, setDone] = useState<ApplyResult | null>(null);
  const [restarts, setRestarts] = useState<Record<string, string>>({});
  const close = useRef(onClose);
  close.current = onClose;

  // Loaded once per opening: the page refreshing underneath mustn't swap the
  // diff (and its hash) while it's being read.
  useEffect(() => {
    let live = true;
    api
      .applyPreview(session.session.id)
      .then((p) => {
        if (!live) return;
        setPreview(p);
      })
      .catch((e) => live && setError(e instanceof ApiError ? e.detail : "Couldn't load the diff."));
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close.current();
    window.addEventListener("keydown", onKey);
    return () => {
      live = false;
      window.removeEventListener("keydown", onKey);
    };
  }, [session.session.id]);

  const apply = async () => {
    if (!preview) return;
    setSending(true);
    setError(null);
    try {
      const got = await api.applyToServer(session.session.id, {
        sha256: preview.sha256,
        message,
        link: window.location.href,
      });
      setDone(got);
      onApplied();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't apply it.");
    } finally {
      setSending(false);
    }
  };

  const restart = async (svc: string) => {
    setRestarts((r) => ({ ...r, [svc]: "Restarting…" }));
    try {
      await api.action(svc, { action: "restart" });
      setRestarts((r) => ({ ...r, [svc]: "Restart started" }));
    } catch (e) {
      setRestarts((r) => ({ ...r, [svc]: e instanceof ApiError ? e.detail : "Couldn't restart" }));
    }
  };

  const added = preview?.files.reduce((n, f) => n + f.added, 0) ?? 0;
  const removed = preview?.files.reduce((n, f) => n + f.removed, 0) ?? 0;

  return (
    <div className={styles.backdrop} onClick={onClose}>
      <div
        className={`${styles.dialog} ${styles.applyDialog}`}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-label="Commit to server"
      >
        <div className={styles.dialogHead}>
          <div>
            <div className={styles.agentName}>Commit to server</div>
            <div className={styles.agentMeta}>
              Applies this diff to the server's local checkout and commits it there.
            </div>
          </div>
          <button className="btn btn-ghost" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </button>
        </div>
        <div className={styles.dialogBody}>
          {!preview && !error && <span className={styles.stepNote}>Loading the diff…</span>}
          {done ? (
            <>
              <p>
                <CheckCircleIcon size={14} weight="fill" className={styles.stepIconOk} /> Committed as{" "}
                <code>{done.commit.slice(0, 12)}</code> in the server's checkout.
              </p>
              {done.services.length > 0 ? (
                <>
                  <span className={styles.fieldLabel}>Restart to pick it up</span>
                  {done.services.map((svc) => (
                    <div key={svc} className={styles.prRow}>
                      <Link to={`/services/${svc}`}>{svc}</Link>
                      <span className={styles.stepNote}>{restarts[svc] ?? ""}</span>
                      <button className="btn" onClick={() => void restart(svc)} disabled={!!restarts[svc]}>
                        <ArrowClockwiseIcon size={14} /> Restart
                      </button>
                    </div>
                  ))}
                </>
              ) : (
                <span className={styles.stepNote}>None of the files belong to a service, so there's nothing to restart.</span>
              )}
            </>
          ) : (
            preview && (
              <>
                <span className={styles.stepNote}>
                  {preview.files.length} file{preview.files.length === 1 ? "" : "s"}, +{added} −{removed}
                  {preview.sinceApplied ? ", only what changed since the last apply" : ""}
                  {preview.services.length > 0 ? `. Services: ${preview.services.join(", ")}` : ""}.
                </span>
                {preview.problems.length > 0 && (
                  <div className={`${styles.dialogError} ${styles.applyProblems}`}>
                    <WarningIcon size={14} /> It can't be applied directly:
                    <ul>
                      {preview.problems.map((p) => (
                        <li key={p}>{p}</li>
                      ))}
                    </ul>
                    {session.pullRequests ? "Open a pull request instead." : ""}
                    {(preview.agentDefinitions ?? []).map((n) => (
                      <div key={n}>
                        <Link to={`/agents/${n}/edit?session=${session.session.id}`}>
                          Review {agentTitle(n)}'s change in the agent editor
                        </Link>
                      </div>
                    ))}
                  </div>
                )}
                <label className={styles.field}>
                  <span className={styles.fieldLabel}>Commit message</span>
                  <input className="input" value={message} maxLength={100} onChange={(e) => setMessage(e.target.value)} />
                </label>
                <Diff diff={preview.patch} title="What will be applied" />
              </>
            )
          )}
        </div>
        <div className={styles.dialogFoot}>
          <span className={styles.dialogError}>{error ?? ""}</span>
          <button className="btn btn-ghost" onClick={onClose}>
            {done ? "Close" : "Cancel"}
          </button>
          {!done && (
            <button
              className="btn btn-primary"
              onClick={() => void apply()}
              disabled={sending || !preview?.canApply || !message.trim()}
            >
              <HardDrivesIcon size={14} /> {sending ? "Committing…" : "Commit"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

/** Reply in the session: a new run that carries on from the last one. */
function ReplyBox({
  agent,
  sessionId,
  busy,
  onSent,
}: {
  agent: AgentInfo;
  sessionId: string;
  busy: boolean;
  onSent: (runId: string, text: string) => void;
}) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const send = async () => {
    if (!text.trim() || sending || busy) return;
    setSending(true);
    setError(null);
    try {
      const { id } = await api.startAgentRun(agent.name, text, sessionId);
      onSent(id, text);
      setText("");
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't send the reply.");
    } finally {
      setSending(false);
    }
  };
  return (
    <div className={styles.replyInline}>
      <textarea
        className={`input ${styles.replyBox}`}
        rows={3}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => (e.metaKey || e.ctrlKey) && e.key === "Enter" && void send()}
        placeholder={
          busy
            ? "You can write your next message while it answers; send it when it's done."
            : "Reply: answer its question, or ask for the next change. It carries on with the same files."
        }
      />
      <div className={styles.replyFoot}>
        {error && <span className={styles.dialogError}>{error}</span>}
        <span className={styles.stepNote}>
          {busy ? "It's still answering the last message." : "⌘/Ctrl + Enter to send"}
        </span>
        <button className="btn btn-primary" onClick={() => void send()} disabled={sending || busy || !text.trim()}>
          <PaperPlaneRightIcon size={14} /> {sending ? "Sending…" : "Send"}
        </button>
      </div>
    </div>
  );
}

/** What the agent's brokers let it read, and what it can only do with a
 *  person's yes. */
function BrokerRows({ agent }: { agent: AgentInfo }) {
  const b = agent.brokers;
  if (!b?.signoz && !b?.docker && !b?.uptime && !b?.keycloak && !b?.updates && !b?.crowdsec && !b?.agents)
    return null;
  const asks = (approve: string[] | undefined) =>
    approve?.length ? ` (asks you first: ${approve.join(", ")})` : "";
  const list = (xs: string[]) => xs.map((x) => (x === "*" ? "all but the sensitive ones" : x)).join(", ");
  return (
    <>
      {b.signoz && (
        <>
          <dt>SigNoz</dt>
          <dd>
            <KeyIcon size={12} /> {b.signoz.allow.join(", ")} for {list(b.signoz.services)}
            {b.signoz.metrics?.length
              ? `; metrics: ${b.signoz.metrics.map((m) => (m === "*" ? "all" : m)).join(", ")}`
              : ""}
            {`, last ${b.signoz.maxHours}h`}
          </dd>
        </>
      )}
      {b.docker && (
        <>
          <dt>Docker</dt>
          <dd>
            <KeyIcon size={12} /> {b.docker.allow.join(", ")} for {list(b.docker.containers)}, up to {b.docker.logLines}{" "}
            log lines{asks(b.docker.approve)}
          </dd>
        </>
      )}
      {b.uptime && (
        <>
          <dt>Uptime Kuma</dt>
          <dd>
            <KeyIcon size={12} /> {b.uptime.allow.join(", ")}
            {asks(b.uptime.approve)}
          </dd>
        </>
      )}
      {b.keycloak && (
        <>
          <dt>Keycloak</dt>
          <dd>
            <KeyIcon size={12} /> {b.keycloak.allow.join(", ")}; creating a client asks you first
          </dd>
        </>
      )}
      {b.updates && (
        <>
          <dt>Updates</dt>
          <dd>
            <KeyIcon size={12} /> {b.updates.allow.join(", ")}
            {asks(b.updates.approve)}
          </dd>
        </>
      )}
      {b.crowdsec && (
        <>
          <dt>CrowdSec</dt>
          <dd>
            <KeyIcon size={12} /> {b.crowdsec.allow.join(", ")}
            {asks(b.crowdsec.approve)}
          </dd>
        </>
      )}
      {b.agents && (
        <>
          <dt>Other agents</dt>
          <dd>
            <KeyIcon size={12} /> can start {b.agents.agents.join(", ")}; you read each request first
          </dd>
        </>
      )}
    </>
  );
}

/** The run's details, out of the way until asked for: who started it, its
 *  sandbox, what it can reach and where it's defined. */
function DetailsDrawer({ onClose, children }: { onClose: () => void; children: ReactNode }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className={styles.drawerBackdrop} onClick={onClose}>
      <aside className={styles.drawer} onClick={(e) => e.stopPropagation()} role="dialog" aria-label="Run details">
        <div className={styles.drawerHead}>
          <span className={styles.drawerTitle}>Details</span>
          <button className="btn btn-ghost" onClick={onClose} aria-label="Close">
            <XIcon size={14} />
          </button>
        </div>
        {children}
      </aside>
    </div>
  );
}

const EVENT_LABEL: Record<SessionEvent["kind"], (e: SessionEvent) => string> = {
  "pr-opened": (e) => `Opened PR #${e.number}`,
  "pr-updated": (e) => `Updated PR #${e.number}`,
  "pr-merged": (e) => `PR #${e.number} merged`,
  "pr-closed": (e) => `PR #${e.number} closed`,
  applied: () => "Committed to the server",
  "repo-updated": () => "Repo copy updated",
};

/** Over a conversation, out of the way until opened: a button that says which
 *  turn you're reading, opening a list of every message to jump to and what
 *  happened between them (pull requests, commits). */
function TurnOutline({ session, current }: { session: AgentSession; current: string }) {
  const runs = session.runs;
  const events = session.events ?? [];
  const [active, setActive] = useState(current);
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  useEffect(() => {
    // The turn being read is the last one whose top has scrolled past a
    // little below the top of the screen.
    const onScroll = () => {
      let at = runs[0]?.id;
      for (const r of runs) {
        const el = document.getElementById(`run-${r.id}`);
        if (el && el.getBoundingClientRect().top < 160) at = r.id;
      }
      if (at) setActive(at);
    };
    onScroll();
    document.addEventListener("scroll", onScroll, true);
    return () => document.removeEventListener("scroll", onScroll, true);
  }, [runs]);
  const jump = (id: string) => {
    setOpen(false);
    document.getElementById(id)?.scrollIntoView({ block: "start", behavior: "smooth" });
  };
  const activeNo = runs.findIndex((r) => r.id === active) + 1 || 1;
  return (
    <div className={styles.outlineDock}>
      <div className={styles.outlineAnchor} ref={ref}>
        <button className={styles.outlineToggle} onClick={() => setOpen(!open)} aria-expanded={open}>
          <ListNumbersIcon size={13} /> Turn {activeNo} of {runs.length}
          {open ? <CaretUpIcon size={11} /> : <CaretDownIcon size={11} />}
        </button>
        {open && (
          <nav className={styles.outline} aria-label="Turns">
            <ol>
              {runs.map((r, i) => (
                <Fragment key={r.id}>
                  <li>
                    <button
                      className={`${styles.outlineTurn} ${active === r.id ? styles.outlineOn : ""}`}
                      onClick={() => jump(`run-${r.id}`)}
                      aria-current={active === r.id ? "true" : undefined}
                    >
                      <span className={styles.outlineNo}>{i + 1}</span>
                      <span className={styles.outlineText}>{r.request ?? r.title}</span>
                      {(r.status === "running" || r.status === "queued") && (
                        <span className={styles.outlineBusy} title="Working" />
                      )}
                      {r.status === "failed" && <WarningIcon size={12} className={styles.outlineFailed} />}
                    </button>
                  </li>
                  {events
                    .filter((e) => e.afterRun === r.id)
                    .map((e, k) => (
                      <li key={k} className={`${styles.outlineEvent} ${e.kind === "pr-merged" ? styles.outlineMerged : ""}`}>
                        {EVENT_LABEL[e.kind](e)}
                      </li>
                    ))}
                </Fragment>
              ))}
            </ol>
            {document.getElementById("changes") && (
              <button className={styles.outlineLink} onClick={() => jump("changes")}>
                <FileCodeIcon size={12} /> Changes so far
              </button>
            )}
          </nav>
        )}
      </div>
    </div>
  );
}

function Back() {
  return (
    <Link to="/agents" className={`btn btn-ghost ${views.backBtn}`}>
      <ArrowLeftIcon size={14} /> Agents
    </Link>
  );
}

export function AgentRun() {
  const { id = "" } = useParams();
  const { data, error, refresh } = useAgentRun(id);
  const [details, setDetails] = useState(false);
  const wide = useMedia(WIDE);

  if (data == null || !data.enabled) {
    return (
      <div className={`${views.page} ${views.detail}`}>
        <Back />
        <p className={views.placeholder}>
          {data && !data.enabled
            ? "Not connected to the claude-dispatcher."
            : error
              ? error.message.includes("404")
                ? `There's no run ${id}.`
                : "Couldn't load this run."
              : "Loading…"}
        </p>
      </div>
    );
  }

  const { run, steps, agent, cardUrl, logsUrl, session } = data;
  const sites = agent?.egress.filter((h) => h !== "api.anthropic.com") ?? [];
  const busy = run.status === "queued" || run.status === "running";
  const hasBrokers = Boolean(
    agent?.brokers?.signoz ||
      agent?.brokers?.docker ||
      agent?.brokers?.uptime ||
      agent?.brokers?.keycloak ||
      agent?.brokers?.updates ||
      agent?.brokers?.crowdsec ||
      agent?.brokers?.agents,
  );
  // A conversation is named by its first message, whichever of its runs the
  // page was opened at, so it reads the same as its row in the runs list.
  // The first message whole (titles are cut at a fixed length), clamped by CSS.
  const first = session?.runs[0];
  const heading = first ? (first.request ?? first.title).split("\n")[0] || run.title : run.title;
  const meta = [
    session && session.runs.length > 1 ? `message ${session.runs.findIndex((r) => r.id === run.id) + 1} of ${session.runs.length}` : null,
    `started ${relativeAgo(run.startedAt ?? run.createdAt)}`,
    run.startedAt ? `${run.finishedAt ? "took" : "running for"} ${took(run)}` : null,
    run.turns != null ? `${run.turns} turns` : null,
    run.totalTokens != null ? `${run.totalTokens.toLocaleString()} tokens` : null,
    run.costBasis || run.costUsd != null ? runCost(run) : null,
  ].filter(Boolean);

  return (
    <div className={`${views.page} ${views.detail}`}>
      <Back />
      <div className={views.pageHead}>
        <div className={styles.runHead}>
          <AgentIcon name={run.profile} size={22} />
          <div>
            <h1 className={styles.runTitle} title={heading || undefined}>
              {heading || agentTitle(run.profile)}
              {!session && <span className={styles.runIdBig}> {run.id}</span>}
            </h1>
            <p className={views.pageSub}>
              <AgentLink name={run.profile}>{agentTitle(run.profile)} agent</AgentLink> · {meta.join(" · ")}
            </p>
          </div>
        </div>
        <div className={styles.headActions}>
          <RunStatusPill status={run.status} />
          {cardUrl && (
            <a className="btn btn-secondary" href={cardUrl} target="_blank" rel="noopener noreferrer">
              <KanbanIcon size={14} /> Card
            </a>
          )}
          <a className="btn btn-secondary" href={logsUrl} target="_blank" rel="noopener noreferrer">
            <ArrowSquareOutIcon size={14} /> Logs in SigNoz
          </a>
          <button className="btn btn-secondary" onClick={() => setDetails(true)}>
            <InfoIcon size={14} /> Details
          </button>
        </div>
      </div>

      <div className={`${styles.runSolo} ${wide && session ? styles.runWithRecent : ""}`}>
        {wide && session && <RecentConversations agent={run.profile} run={run} />}
        <div className={styles.runMain}>
          {session ? (
            <SessionThread
              session={session}
              run={run}
              steps={steps ?? []}
              agent={agent}
              hasBrokers={hasBrokers}
              refresh={refresh}
            />
          ) : (
            <>
              <Card className={styles.resultCard}>
                <div className={styles.timelineHead}>
                  <div className="card-kicker">{run.status === "failed" ? "What went wrong" : "Answer"}</div>
                  <Verdict run={run} agent={agent} />
                </div>
                {busy ? (
                  <p className={views.placeholder}>
                    {run.status === "queued"
                      ? "Waiting for a free slot. Its agent or the dispatcher is already running as many jobs as it allows."
                      : cardUrl
                        ? "Working on it. The answer shows here, and on the card, when it's done. Its steps fill in below."
                        : "Working on it. The answer shows here when it's done. Its steps fill in below."}
                  </p>
                ) : run.result ? (
                  <div className={`${styles.resultText} ${run.status === "failed" ? styles.resultFailed : ""}`}>
                    <Markdown text={run.result} plainLinks={hasBrokers} />
                  </div>
                ) : (
                  <p className={views.placeholder}>No answer was recorded.</p>
                )}
              </Card>
              <Timeline steps={steps ?? []} busy={busy} logsUrl={logsUrl} />
            </>
          )}
        </div>

      </div>
      {details && (
        <DetailsDrawer onClose={() => setDetails(false)}>
          <Card className={styles.sideCard}>
            <div className="card-kicker">Started by</div>
            <div className={styles.chain}>
              <div className={styles.chainItem}>
                <Trigger {...triggerOf(run)} />
              </div>
              <div className={`${styles.chainItem} ${styles.chainHere}`}>
                <AgentLink name={run.profile} /> run {run.id}
              </div>
            </div>
            <dl className={styles.kv}>
              <dt>Asked by</dt>
              <dd>{run.requestedBy ?? "—"}</dd>
              <dt>Queued</dt>
              <dd title={new Date(run.createdAt).toLocaleString()}>{new Date(run.createdAt).toLocaleString()}</dd>
              {run.finishedAt && (
                <>
                  <dt>Finished</dt>
                  <dd>{new Date(run.finishedAt).toLocaleString()}</dd>
                </>
              )}
            </dl>
          </Card>

          {agent && (
            <Card className={styles.sideCard}>
              <div className="card-kicker">Sandbox</div>
              <dl className={styles.kv}>
                <dt>Runtime</dt>
                <dd>
                  <CubeIcon size={12} /> {agent.runtime === "runsc" ? "gVisor" : "runc"}, rootless claude-jobs daemon
                </dd>
                <dt>Limits</dt>
                <dd>
                  {agent.limits.memory} · {agent.limits.cpus} CPU · {agent.limits.timeoutMinutes} min ·{" "}
                  {agent.limits.maxTurns} turns
                </dd>
                <dt>Model</dt>
                <dd>{agent.provider === "litellm" ? "LiteLLM" : "Anthropic"} · {agent.model ?? "Default"}</dd>
                <dt>Tools</dt>
                <dd>{agent.tools.join(", ")}</dd>
                <dt>Image</dt>
                <dd>{agent.customImage ? `claude-agent-${agent.name}` : "claude-job"}</dd>
                <RepoRow run={run} agent={agent} session={session} onChange={refresh} />
                <BrokerRows agent={agent} />
              </dl>
            </Card>
          )}

          {agent && (
            <Card className={styles.sideCard}>
              <div className="card-kicker">Can reach</div>
              <div className={styles.netRow}>
                <GlobeIcon size={13} /> {agent.provider === "litellm" ? "LiteLLM" : "api.anthropic.com"}
              </div>
              {sites.map((h) => (
                <div key={h} className={styles.netRow}>
                  <GlobeIcon size={13} /> {h}
                </div>
              ))}
              {(session?.sites ?? []).map((s) => (
                <div key={s.host} className={styles.netRow} title={`Allowed by ${s.approvedBy ?? "someone"}`}>
                  <GlobeIcon size={13} /> {s.host} <span className={styles.stepNote}>this conversation</span>
                </div>
              ))}
              <p className={styles.sideNote}>
                Its egress proxy refuses everything else, and any name that resolves to a LAN or tailnet address. Each
                allow and deny is in the SigNoz logs.
              </p>
            </Card>
          )}

          <Card className={styles.sideCard}>
            <div className="card-kicker">Defined in</div>
            <AgentLink name={run.profile}>
              <code className={styles.toolArg}>claude-dispatcher/agents/{run.profile}/</code>
            </AgentLink>
            <p className={styles.sideNote}>agent.yaml and prompt.md. Changing them is a reviewed change in git.</p>
          </Card>
        </DetailsDrawer>
      )}
    </div>
  );
}
