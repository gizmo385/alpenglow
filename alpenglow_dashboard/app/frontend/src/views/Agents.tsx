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
  GlobeIcon,
  PlayIcon,
  XIcon,
} from "@phosphor-icons/react";

import { ApiError, api } from "../api/client";
import { useAgents } from "../api/hooks";
import type { AgentInfo, AgentRun, RunStatus } from "../api/types";
import { Button, Card } from "../components";
import { relativeAgo } from "../lib/format";
import {
  AgentIcon,
  AgentLink,
  RunStatusPill,
  Trigger,
  Verdict,
  agentTitle,
  costSummary,
  runCost,
  duration,
  took,
  tookSecs,
  triggerOf,
} from "./agents/bits";
import { AgentList } from "./agents/AgentList";
import { NewAgentButton } from "./agents/NewAgentButton";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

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
          <AgentIcon name={run.profile} size={14} /> <AgentLink name={run.profile} quiet />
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
      <td className={`${styles.num} ${styles.colExtra}`}>{runCost(run)}</td>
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
  const spent = costSummary(runs.map((r) =>
    r.costBasis === "api" || r.costBasis === "mixed" ? r : { costUsd: null, estimateUsd: r.costUsd },
  ));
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
            <AgentIcon name={latest.profile} size={14} /> <AgentLink name={latest.profile} quiet />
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
        <td className={`${styles.num} ${styles.colExtra}`}>{spent}</td>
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
                <GlobeIcon size={13} /> Use {agent.model ?? "the default model"} through{" "}
                {agent.provider === "litellm" ? "LiteLLM" : "Anthropic"}
                {sites.length > 0 && ` and reach ${sites.join(", ")}`}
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
  const weekCost = costSummary(agents.map((a) => a.week));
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
                weekCost}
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

      <AgentList agents={agents} onRun={(name) => setParams({ run: name })} />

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
        API totals include known gateway spend. Estimates show direct Claude usage at API rates. Subscription and local gateway calls have no per-call price.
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
