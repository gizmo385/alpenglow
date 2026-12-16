/* Agents: the claude-dispatcher's agents and their recent runs.
 *
 * Each agent card shows what it may do (tools, sites), what starts it, where
 * its answer goes, and its last run and week. Below, every run, newest first,
 * filterable by agent and status; a row opens the run's page. A conversation's
 * runs share one row (opening the conversation), which unfolds to each run. Data comes from
 * the dispatcher's run table through /api/agents, polled every 10s.
 *
 * Agents are defined in git (claude-dispatcher/agents/<name>/), so nothing
 * here changes them. An agent whose agent.yaml sets triggers.manual has a Run
 * button: it opens a dialog for a one-off request (admins only, within the
 * daily limits), then the new run's page. */

import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import {
  ArrowSquareOutIcon,
  CaretDownIcon,
  CaretRightIcon,
  ChatsIcon,
  CubeIcon,
  DiscordLogoIcon,
  EyeIcon,
  GlobeIcon,
  KanbanIcon,
  KeyIcon,
  LockIcon,
  PencilSimpleIcon,
  PlayIcon,
  WrenchIcon,
  XIcon,
} from "@phosphor-icons/react";

import { ApiError, api } from "../api/client";
import { useAgents } from "../api/hooks";
import type { AgentInfo, AgentRun, RunStatus } from "../api/types";
import { Button, Card } from "../components";
import { relativeAgo } from "../lib/format";
import {
  AgentIcon,
  RunStatusPill,
  Trigger,
  Verdict,
  agentTitle,
  cost,
  duration,
  took,
  tookSecs,
  triggerOf,
} from "./agents/bits";
import { NewAgentButton } from "./agents/NewAgentButton";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

const WRITE_TOOLS = new Set(["Bash", "Edit", "Write", "NotebookEdit"]);

/** The few facts that tell agents apart, as plain-language chips. */
function Summary({ agent }: { agent: AgentInfo }) {
  const sites = agent.egress.filter((h) => h !== "api.anthropic.com");
  const readOnly = agent.tools.every((t) => !WRITE_TOOLS.has(t));
  const { projects } = agent.triggers.vikunja;
  const reads = [
    ...(agent.brokers?.signoz ? ["logs", "metrics"] : []),
    ...(agent.brokers?.docker ? ["containers"] : []),
    ...(agent.brokers?.uptime ? ["monitors"] : []),
  ];
  const asks = agent.approve?.length ?? 0;
  const brokers = reads.length > 1 ? [reads.slice(0, -1).join(", "), reads[reads.length - 1]] : reads;
  return (
    <div className={styles.summary}>
      {agent.triggers.manual && (
        <span className={styles.chip}>
          <PlayIcon size={11} weight="fill" /> Run button
        </span>
      )}
      {projects.map((p) => (
        <span key={p} className={styles.chip}>
          <KanbanIcon size={12} /> Vikunja project {p}
        </span>
      ))}
      {agent.sessions && (
        <span className={styles.chip}>
          <ChatsIcon size={12} /> Conversations
        </span>
      )}
      <span className={`${styles.chip} ${readOnly ? styles.chipSafe : styles.chipWarn}`}>
        {readOnly ? (
          <>
            <EyeIcon size={12} /> Read-only
          </>
        ) : (
          <>
            <PencilSimpleIcon size={12} /> Edits files, runs commands
          </>
        )}
      </span>
      <span className={styles.chip} title={sites.length ? sites.join("\n") : undefined}>
        <GlobeIcon size={12} />{" "}
        {sites.length === 0 ? "No internet" : `${sites.length} site${sites.length === 1 ? "" : "s"}`}
      </span>
      {brokers.length > 0 && (
        <span className={`${styles.chip} ${styles.chipSafe}`}>
          <KeyIcon size={12} /> Reads {brokers.join(" and ")}
        </span>
      )}
      {asks > 0 && (
        <span className={styles.chip} title={agent.approve?.join("\n")}>
          <KeyIcon size={12} /> Asks before {asks} action{asks === 1 ? "" : "s"}
        </span>
      )}
    </div>
  );
}

function AgentCard({ agent, onRun }: { agent: AgentInfo; onRun: () => void }) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const sites = agent.egress.filter((h) => h !== "api.anthropic.com");
  const { projects, users } = agent.triggers.vikunja;
  const out = agent.output.vikunja;
  const l = agent.limits;
  const last = agent.lastRun;
  const okPct = agent.week.runs ? Math.round(((agent.week.runs - agent.week.failed) / agent.week.runs) * 100) : null;

  return (
    <Card className={styles.agentCard}>
      <div className={styles.agentHead}>
        <AgentIcon name={agent.name} />
        <div className={styles.agentTitle}>
          <div className={styles.agentName}>{agentTitle(agent.name)}</div>
          <p className={styles.agentDesc} title={agent.description}>
            {agent.description}
          </p>
        </div>
        <Link
          className="btn btn-ghost"
          to={`/agents/${agent.name}/edit`}
          title={`Edit ${agentTitle(agent.name)}'s definition`}
        >
          <PencilSimpleIcon size={13} /> Edit
        </Link>
        {agent.triggers.manual && (
          <Button
            variant="primary"
            onClick={onRun}
            title={`Start a ${agentTitle(agent.name)} run with your own request`}
          >
            <PlayIcon size={13} weight="fill" /> {agent.sessions ? "Ask" : "Run"}
          </Button>
        )}
      </div>

      <Summary agent={agent} />

      <div className={styles.agentFoot}>
        {last ? (
          <button type="button" className={styles.lastRun} onClick={() => navigate(`/agents/runs/${last.id}`)}>
            <RunStatusPill status={last.status} />
            <span className={styles.lastSummary} title={last.title || last.id}>
              {last.title || last.id}
            </span>
            <span className={styles.lastAgo}>{relativeAgo(last.createdAt)}</span>
          </button>
        ) : (
          <span className={styles.lastAgo}>No runs yet.</span>
        )}
      </div>
      <div className={styles.cardBottom}>
        <div className={styles.cardStats}>
          <span>
            {agent.week.runs} run{agent.week.runs === 1 ? "" : "s"} this week
            {okPct != null && ` · ${okPct}% ok`} · {cost(agent.week.costUsd)}
            {l.runsPerDay != null && ` · ${agent.runsToday} of ${l.runsPerDay} today`}
          </span>
          <button type="button" className={styles.detailsToggle} onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? <CaretDownIcon size={11} /> : <CaretRightIcon size={11} />} Details
          </button>
        </div>

        {open && (
          <div className={styles.capRows}>
            <div className={styles.capRow}>
              <span className={styles.capLabel}>Sandbox</span>
              <span className={styles.capNone}>
                <LockIcon size={11} /> {agent.runtime === "runsc" ? "gVisor" : "rootless Docker"} · {l.memory} ·{" "}
                {l.cpus} CPU · {l.timeoutMinutes} min · {l.maxTurns} turns · {agent.model ?? "default model"}
              </span>
            </div>
            {projects.length > 0 && (
              <div className={styles.capRow}>
                <span className={styles.capLabel}>Starts on</span>
                <span className={styles.capVals}>
                  {projects.map((p) => (
                    <Trigger key={p} kind="card" label={`New card or @claude in Vikunja project ${p}`} />
                  ))}
                  {users.length > 0 && (
                    <span className={styles.capNone} title={users.join(", ")}>
                      by {users.map((u) => u.split("@")[0]).join(", ")}
                    </span>
                  )}
                </span>
              </div>
            )}
            <div className={styles.capRow}>
              <span className={styles.capLabel}>Can reach</span>
              <span className={styles.capVals}>
                {sites.length === 0 ? (
                  <span className={styles.capNone}>Only the Claude API.</span>
                ) : (
                  sites.map((h) => (
                    <span key={h} className={styles.host}>
                      <GlobeIcon size={11} /> {h}
                    </span>
                  ))
                )}
              </span>
            </div>
            <div className={styles.capRow}>
              <span className={styles.capLabel}>Tools</span>
              <span className={styles.capVals}>
                {agent.tools.map((t) => (
                  <span key={t} className={styles.output}>
                    <WrenchIcon size={11} /> {t}
                  </span>
                ))}
              </span>
            </div>
            <div className={styles.capRow}>
              <span className={styles.capLabel}>Results to</span>
              <span className={styles.capVals}>
                {projects.length > 0 && <span className={styles.output}>Card comment</span>}
                {out.verdicts.length > 0 && (
                  <span className={styles.output} title={out.verdicts.map((v) => v.name).join(", ")}>
                    Verdict label
                  </span>
                )}
                {out.buckets.replied && <span className={styles.output}>Moves to {out.buckets.replied}</span>}
                {agent.triggers.manual && <span className={styles.output}>Run page</span>}
              </span>
            </div>
          </div>
        )}
      </div>
    </Card>
  );
}

function RunRow({ run, agent, inner }: { run: AgentRun; agent: AgentInfo | undefined; inner?: boolean }) {
  const navigate = useNavigate();
  const open = () => navigate(`/agents/runs/${run.id}`);
  return (
    <tr
      className={`${styles.runRow} ${inner ? styles.innerRow : ""}`}
      onClick={open}
      onKeyDown={(e) => e.key === "Enter" && open()}
      tabIndex={0}
      aria-label={`Run ${run.id}: ${run.title}`}
    >
      <td className={styles.runId}>{run.id}</td>
      <td className={styles.colStatus}>
        <RunStatusPill status={run.status} />
      </td>
      <td className={styles.colAgent}>
        <span className={styles.runAgent}>
          <AgentIcon name={run.profile} size={14} /> {agentTitle(run.profile)}
        </span>
      </td>
      <td className={styles.runInput} title={run.title || undefined}>
        <div className={styles.cardText}>{run.title || "—"}</div>
      </td>
      <td className={styles.colTrigger}>
        <Trigger {...triggerOf(run)} />
      </td>
      <td className={`${styles.num} ${styles.colStarted}`} title={new Date(run.createdAt).toLocaleString()}>
        {relativeAgo(run.createdAt)}
      </td>
      <td className={`${styles.num} ${styles.colExtra}`}>{took(run)}</td>
      <td className={`${styles.num} ${styles.colExtra}`}>{run.turns ?? "—"}</td>
      <td className={`${styles.num} ${styles.colExtra}`}>{cost(run.costUsd)}</td>
      <td className={styles.colResult}>
        {run.status === "failed" ? <span className={styles.errText}>Failed</span> : <Verdict run={run} agent={agent} />}
      </td>
    </tr>
  );
}

/** Runs listed together: one conversation's runs (newest first), or a lone run. */
type RunGroup = { key: string; runs: AgentRun[] };

/** The runs list, newest first, with each conversation's runs folded into one
 * group placed where its newest run is. */
function groupRuns(runs: AgentRun[]): RunGroup[] {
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

/** A conversation of several runs: one row for the whole of it (opens the
 * conversation page), unfolding to a row per run. */
function ConversationRows({ runs, agent }: { runs: AgentRun[]; agent: AgentInfo | undefined }) {
  const navigate = useNavigate();
  const [unfolded, setUnfolded] = useState(false);
  const latest = runs[0];
  const first = runs[runs.length - 1];
  const open = () => navigate(`/agents/runs/${latest.id}`);
  const secs = runs.reduce((n, r) => n + (tookSecs(r) ?? 0), 0);
  const turns = runs.reduce((n, r) => n + (r.turns ?? 0), 0);
  const spent = runs.some((r) => r.costUsd != null) ? runs.reduce((n, r) => n + (r.costUsd ?? 0), 0) : null;
  const replies = runs.length - 1;
  return (
    <>
      <tr
        className={`${styles.runRow} ${styles.convRow}`}
        onClick={open}
        onKeyDown={(e) => e.key === "Enter" && open()}
        tabIndex={0}
        aria-label={`Conversation: ${first.title}, ${runs.length} runs`}
      >
        <td className={styles.runId}>
          <button
            type="button"
            className={styles.fold}
            aria-expanded={unfolded}
            aria-label={unfolded ? "Hide its runs" : "Show its runs"}
            onClick={(e) => {
              e.stopPropagation();
              setUnfolded(!unfolded);
            }}
            onKeyDown={(e) => e.stopPropagation()}
          >
            {unfolded ? <CaretDownIcon size={12} /> : <CaretRightIcon size={12} />}
            <ChatsIcon size={13} /> {runs.length} runs
          </button>
        </td>
        <td className={styles.colStatus}>
          <RunStatusPill status={latest.status} />
        </td>
        <td className={styles.colAgent}>
          <span className={styles.runAgent}>
            <AgentIcon name={latest.profile} size={14} /> {agentTitle(latest.profile)}
          </span>
        </td>
        <td className={styles.runInput}>
          <div className={styles.cardText} title={first.title || undefined}>
            {first.title || "—"}
          </div>
          <div className={styles.convLatest} title={latest.title || undefined}>
            {replies} {replies === 1 ? "reply" : "replies"} · latest: {latest.title || "—"}
          </div>
        </td>
        <td className={styles.colTrigger}>
          <Trigger {...triggerOf(first)} />
        </td>
        <td className={`${styles.num} ${styles.colStarted}`} title={new Date(latest.createdAt).toLocaleString()}>
          {relativeAgo(latest.createdAt)}
        </td>
        <td className={`${styles.num} ${styles.colExtra}`}>{runs.some((r) => r.startedAt) ? duration(secs) : "—"}</td>
        <td className={`${styles.num} ${styles.colExtra}`}>{turns || "—"}</td>
        <td className={`${styles.num} ${styles.colExtra}`}>{cost(spent)}</td>
        <td className={styles.colResult}>
          {latest.status === "failed" ? (
            <span className={styles.errText}>Failed</span>
          ) : (
            <Verdict run={latest} agent={agent} />
          )}
        </td>
      </tr>
      {unfolded && runs.map((r) => <RunRow key={r.id} run={r} agent={agent} inner />)}
    </>
  );
}

function RunDialog({
  agent,
  quota,
  onClose,
}: {
  agent: AgentInfo;
  quota: { used: number; limit: number };
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const sites = agent.egress.filter((h) => h !== "api.anthropic.com");

  useEffect(() => {
    box.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const start = async () => {
    if (!text.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const { id } = await api.startAgentRun(agent.name, text);
      navigate(`/agents/runs/${id}`);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't start the run.");
      setBusy(false);
    }
  };

  const full = agent.limits.runsPerDay != null ? agent.runsToday >= agent.limits.runsPerDay : quota.used >= quota.limit;
  return (
    <div className={styles.backdrop} onClick={onClose}>
      <div
        className={styles.dialog}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-label={`Run ${agent.name}`}
      >
        <div className={styles.dialogHead}>
          <AgentIcon name={agent.name} />
          <div>
            <div className={styles.agentName}>
              {agent.sessions ? "Ask" : "Run"} {agentTitle(agent.name)}
            </div>
            <div className={styles.agentMeta}>{agent.description}</div>
          </div>
          <Button variant="icon" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </Button>
        </div>
        <div className={styles.dialogBody}>
          <label className={styles.field}>
            <span className={styles.fieldLabel}>
              {agent.sessions ? "What do you want to ask or change?" : "What should it look at?"}
            </span>
            <textarea
              ref={box}
              className={`input ${styles.replyBox}`}
              rows={5}
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => (e.metaKey || e.ctrlKey) && e.key === "Enter" && void start()}
              placeholder={
                agent.name === "upgrade"
                  ? "e.g. Is tandoor 2.1.3 → 2.2.0 safe for us? We use the recipe import and the Home Assistant integration."
                  : agent.name === "security"
                    ? "e.g. Does CVE-2026-1102 in OpenSSL matter for Immich as we run it?"
                    : agent.sessions
                      ? "e.g. Why does Linkwarden's healthcheck use wget? Could it use the API's /health instead?"
                      : "What should it do?"
              }
            />
          </label>
          <div className={styles.dialogScope}>
            <div className={styles.scopeHead}>This run can</div>
            <ul>
              <li>
                <CubeIcon size={13} /> Run in its sandbox with {agent.limits.memory}, {agent.limits.timeoutMinutes} min
                and {agent.limits.maxTurns} turns, using {agent.tools.join(", ")}
              </li>
              <li>
                <GlobeIcon size={13} /> Reach {sites.length ? sites.join(", ") : "only the Claude API"}
              </li>
            </ul>
            <div className={styles.scopeFoot}>
              {agent.sessions
                ? "The answer shows on the run's page, where you can reply and it carries on with the same files. "
                : "It has no card, so the answer stays on the run's page. "}
              Changing any of this is a reviewed change to agents/{agent.name}
              /agent.yaml.
            </div>
          </div>
          {error && <p className={styles.dialogError}>{error}</p>}
        </div>
        <div className={styles.dialogFoot}>
          <span className={styles.quota}>
            {agent.limits.runsPerDay != null
              ? `${agent.runsToday} of ${agent.limits.runsPerDay} ${agent.name} runs used today`
              : `${quota.used} of ${quota.limit} runs used today`}
          </span>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" onClick={() => void start()} disabled={!text.trim() || busy || full}>
            <PlayIcon size={13} weight="fill" /> {busy ? "Starting…" : "Start run"}
          </Button>
        </div>
      </div>
    </div>
  );
}

const STATUSES: RunStatus[] = ["running", "queued", "done", "failed"];

export function Agents() {
  const [agentFilter, setAgentFilter] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<RunStatus | null>(null);
  const { data, error } = useAgents(agentFilter, statusFilter);
  const [params, setParams] = useSearchParams();

  if (data && !data.enabled) {
    return (
      <div className={views.page}>
        <div className={views.pageHead}>
          <div>
            <h1>Agents</h1>
            <p className={views.pageSub}>
              Not connected to the claude-dispatcher. Set <code>CLAUDE_DISPATCHER_TOKEN</code> in the dashboard's{" "}
              <code>.env</code> to the dispatcher's <code>RUNS_API_TOKEN</code>.
            </p>
          </div>
        </div>
      </div>
    );
  }

  const agents = data?.agents ?? [];
  const runs = data?.runs ?? [];
  const byName = new Map(agents.map((a) => [a.name, a]));
  const week = agents.reduce((n, a) => n + a.week.runs, 0);
  const weekCost = agents.reduce((n, a) => n + a.week.costUsd, 0);
  const runFor = agents.find((a) => a.name === params.get("run") && a.triggers.manual);

  return (
    <div className={views.page}>
      <div className={views.pageHead}>
        <div>
          <h1>Agents</h1>
          <p className={views.pageSub}>
            {data == null
              ? error
                ? "Couldn't reach the claude-dispatcher."
                : "Loading…"
              : `${agents.length} agent${agents.length === 1 ? "" : "s"} · ${data.limits.running} running, ` +
                `${data.limits.queued} queued · ` +
                `${data.limits.runsToday} of ${data.limits.jobsPerDay} runs today · ${week} this week · ` +
                `${cost(weekCost)} API-equivalent`}
          </p>
        </div>
        {data && (
          <div className={styles.headActions}>
            <NewAgentButton />
            <Link className="btn btn-ghost" to="/settings/discord">
              <DiscordLogoIcon size={14} /> Discord
            </Link>
            <a
              className="btn btn-ghost"
              href={`${data.signozUrl}/logs/logs-explorer`}
              target="_blank"
              rel="noopener noreferrer"
            >
              <ArrowSquareOutIcon size={14} /> Logs in SigNoz
            </a>
          </div>
        )}
      </div>

      <div className={styles.agentGrid}>
        {agents.map((a) => (
          <AgentCard key={a.name} agent={a} onRun={() => setParams({ run: a.name })} />
        ))}
      </div>

      <div className={styles.sectionHead}>
        <h2 className={styles.h2}>Runs</h2>
        <div className={styles.chips}>
          <button
            type="button"
            className={`${styles.chip} ${agentFilter === null ? styles.chipOn : ""}`}
            onClick={() => setAgentFilter(null)}
          >
            All agents
          </button>
          {agents.map((a) => (
            <button
              type="button"
              key={a.name}
              className={`${styles.chip} ${agentFilter === a.name ? styles.chipOn : ""}`}
              onClick={() => setAgentFilter(agentFilter === a.name ? null : a.name)}
            >
              {agentTitle(a.name)}
            </button>
          ))}
          <span className={styles.chipGap} />
          {STATUSES.map((s) => (
            <button
              type="button"
              key={s}
              className={`${styles.chip} ${statusFilter === s ? styles.chipOn : ""}`}
              onClick={() => setStatusFilter(statusFilter === s ? null : s)}
            >
              {s[0].toUpperCase() + s.slice(1)}
            </button>
          ))}
        </div>
      </div>
      <Card className={styles.runsCard}>
        <table className={styles.runsTable}>
          <thead>
            <tr>
              <th className={styles.runId}>Run</th>
              <th>Status</th>
              <th>Agent</th>
              <th className={styles.runInput}>Card</th>
              <th>Started by</th>
              <th className={styles.num}>Started</th>
              <th className={`${styles.num} ${styles.colExtra}`}>Took</th>
              <th className={`${styles.num} ${styles.colExtra}`}>Turns</th>
              <th className={`${styles.num} ${styles.colExtra}`}>Cost</th>
              <th>Result</th>
            </tr>
          </thead>
          <tbody>
            {groupRuns(runs).map((g) =>
              g.runs.length === 1 ? (
                <RunRow key={g.key} run={g.runs[0]} agent={byName.get(g.runs[0].profile)} />
              ) : (
                <ConversationRows key={g.key} runs={g.runs} agent={byName.get(g.runs[0].profile)} />
              ),
            )}
            {data && runs.length === 0 && (
              <tr>
                <td colSpan={10} className={styles.emptyRow}>
                  No runs
                  {agentFilter || statusFilter ? " match these filters" : " yet"}.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </Card>
      <p className={styles.footNote}>
        Cost is the API-equivalent figure Claude Code reports. Runs use the subscription token, so it isn't billed.
      </p>
      {runFor && data?.enabled && (
        <RunDialog
          agent={runFor}
          quota={{ used: data.limits.runsToday, limit: data.limits.jobsPerDay }}
          onClose={() => setParams({})}
        />
      )}
    </div>
  );
}
