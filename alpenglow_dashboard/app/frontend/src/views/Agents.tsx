/* Agents (MOCKUP): the agent catalog and recent runs. Each agent card shows
 * what it can do (tools, sites, brokers), how it starts, and its last run,
 * with a Run button that opens a small input form. Data is hard-coded in
 * agents/mock.ts until the dispatcher has a run API. */

import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import {
  ArrowSquareOutIcon,
  CubeIcon,
  GitPullRequestIcon,
  GlobeIcon,
  KeyIcon,
  LockIcon,
  PlayIcon,
  PaperPlaneRightIcon,
  PlusIcon,
  SparkleIcon,
  XIcon,
} from "@phosphor-icons/react";

import { Button, Card } from "../components";
import { AGENTS, RUNS, type Agent, type Run } from "./agents/mock";
import { AgentIcon, RunStatusPill, Trigger } from "./agents/bits";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

function AgentCard({ agent, onRun }: { agent: Agent; onRun: () => void }) {
  const writes = agent.outputs.includes("Draft PR") ? agent.brokers.filter((b) => b.write) : [];
  return (
    <Card className={styles.agentCard}>
      <div className={styles.agentHead}>
        <AgentIcon name={agent.icon} />
        <div className={styles.agentTitle}>
          <div className={styles.agentName}>{agent.name}</div>
          <div className={styles.agentMeta}>
            {agent.model} · <LockIcon size={11} /> {agent.runtime} · {agent.limits.timeout} · {agent.limits.perDay}/day
          </div>
        </div>
        <Button variant="primary" onClick={onRun} title={`Start a ${agent.name} run`}>
          <PlayIcon size={13} weight="fill" /> Run
        </Button>
      </div>

      <p className={styles.agentDesc}>{agent.description}</p>

      <div className={styles.capRows}>
        <div className={styles.capRow}>
          <span className={styles.capLabel}>Starts on</span>
          <span className={styles.capVals}>
            {agent.triggers.map((t) => (
              <Trigger key={t.label} {...t} />
            ))}
          </span>
        </div>
        <div className={styles.capRow}>
          <span className={styles.capLabel}>Can reach</span>
          <span className={styles.capVals}>
            {agent.egress.length === 0 ? (
              <span className={styles.capNone}>No internet. Brokers only.</span>
            ) : (
              agent.egress.map((h) => (
                <span key={h} className={styles.host}>
                  <GlobeIcon size={11} /> {h}
                </span>
              ))
            )}
          </span>
        </div>
        <div className={styles.capRow}>
          <span className={styles.capLabel}>Can do</span>
          <span className={styles.capVals}>
            {agent.brokers.length === 0 ? (
              <span className={styles.readOnly}>Read-only. Replies only.</span>
            ) : (
              agent.brokers.map((b) => (
                <span key={b.name} className={`${styles.broker} ${b.write ? styles.brokerWrite : ""}`} title={b.action}>
                  <KeyIcon size={11} /> {b.name}: {b.action}
                </span>
              ))
            )}
          </span>
        </div>
        <div className={styles.capRow}>
          <span className={styles.capLabel}>Results to</span>
          <span className={styles.capVals}>
            {agent.outputs.map((o) => (
              <span key={o} className={styles.output}>
                {o}
              </span>
            ))}
          </span>
        </div>
      </div>

      <div className={styles.agentFoot}>
        <RunStatusPill status={agent.lastRun.status} />
        <span className={styles.lastSummary}>{agent.lastRun.summary}</span>
        <span className={styles.lastAgo}>{agent.lastRun.ago}</span>
        <span className={styles.footStats}>
          {agent.runsThisWeek} runs this week · {Math.round(agent.successRate * 100)}% ok · ${agent.costWeek.toFixed(2)}
        </span>
      </div>
      {writes.length > 0 && (
        <div className={styles.writeNote}>
          <GitPullRequestIcon size={12} /> Changes come back as drafts for you to merge.
        </div>
      )}
    </Card>
  );
}

function RunRow({ run }: { run: Run }) {
  const navigate = useNavigate();
  const agent = AGENTS.find((a) => a.id === run.agent)!;
  return (
    <tr className={styles.runRow} onClick={() => navigate(`/agents/runs/${run.id}`)}>
      <td className={styles.runId}>#{run.id}</td>
      <td>
        <RunStatusPill status={run.status} />
      </td>
      <td>
        <span className={styles.runAgent}>
          <AgentIcon name={agent.icon} size={14} /> {agent.name}
        </span>
      </td>
      <td className={styles.runInput}>{run.input}</td>
      <td>
        <Trigger {...run.trigger} />
      </td>
      <td className={styles.num}>{run.started}</td>
      <td className={styles.num}>{run.duration}</td>
      <td className={styles.num}>{run.turns ?? "—"}</td>
      <td className={styles.num}>{run.cost != null ? `$${run.cost.toFixed(2)}` : "—"}</td>
      <td>
        {run.result?.kind === "verdict" && (
          <span className={styles.verdict}>
            <span className={styles.verdictDot} style={{ background: run.result.color }} /> {run.result.label}
          </span>
        )}
        {run.result?.kind === "pr" && (
          <span className={styles.prLink}>
            <GitPullRequestIcon size={13} /> {run.result.label}
          </span>
        )}
        {run.result?.kind === "error" && <span className={styles.errText}>{run.result.label}</span>}
      </td>
    </tr>
  );
}

function RunDialog({ agent, onClose }: { agent: Agent; onClose: () => void }) {
  const inputs = agent.inputs ?? [{ name: "prompt", label: "What should it look at?", placeholder: "" }];
  return (
    <div className={styles.backdrop} onClick={onClose}>
      <div className={styles.dialog} onClick={(e) => e.stopPropagation()} role="dialog" aria-label={`Run ${agent.name}`}>
        <div className={styles.dialogHead}>
          <AgentIcon name={agent.icon} />
          <div>
            <div className={styles.agentName}>Run {agent.name}</div>
            <div className={styles.agentMeta}>{agent.description}</div>
          </div>
          <Button variant="icon" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </Button>
        </div>
        <div className={styles.dialogBody}>
          {inputs.map((f) => (
            <label key={f.name} className={styles.field}>
              <span className={styles.fieldLabel}>{f.label}</span>
              {f.kind === "select" ? (
                <select className="input" defaultValue={f.options?.[0]}>
                  {f.options?.map((o) => <option key={o}>{o}</option>)}
                </select>
              ) : (
                <input className="input" placeholder={f.placeholder} defaultValue={f.name === "version" ? "2.1.4" : ""} />
              )}
            </label>
          ))}
          <div className={styles.dialogScope}>
            <div className={styles.scopeHead}>This run can</div>
            <ul>
              <li>
                <CubeIcon size={13} /> Read a fresh copy of the alpenglow repo, in a {agent.runtime} sandbox with {agent.limits.memory} and {agent.limits.timeout}
              </li>
              <li>
                <GlobeIcon size={13} /> Reach {agent.egress.join(", ") || "no websites"}
              </li>
              {agent.brokers.map((b) => (
                <li key={b.name} className={b.write ? styles.scopeWrite : ""}>
                  <KeyIcon size={13} /> {b.action}
                </li>
              ))}
            </ul>
            <div className={styles.scopeFoot}>It never sees a GitHub token. Changing any of this is a reviewed change to agents/{agent.id}/agent.yaml.</div>
          </div>
        </div>
        <div className={styles.dialogFoot}>
          <span className={styles.quota}>2 of {agent.limits.perDay} runs used today</span>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" onClick={onClose}>
            <PlayIcon size={13} weight="fill" /> Start run
          </Button>
        </div>
      </div>
    </div>
  );
}

export function Agents() {
  const [params, setParams] = useSearchParams();
  const [filter, setFilter] = useState<string | null>(null);
  const runFor = AGENTS.find((a) => a.id === params.get("run"));
  const runs = filter ? RUNS.filter((r) => r.agent === filter) : RUNS;
  const running = RUNS.filter((r) => r.status === "running").length;
  const queued = RUNS.filter((r) => r.status === "queued").length;

  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={views.pageHead}>
        <div>
          <h1>Agents</h1>
          <p className={views.pageSub}>
            {AGENTS.length} agents · {running} running, {queued} queued · 43 runs this week · $23.50 API-equivalent ·{" "}
            <span className={styles.budget}>subscription at 31% of this week's limit</span>
          </p>
        </div>
        <div className={styles.headActions}>
          <a className="btn btn-ghost" href="#" onClick={(e) => e.preventDefault()}>
            <ArrowSquareOutIcon size={14} /> SigNoz traces
          </a>
          <Button variant="secondary" title="Agents are defined in git: this opens a template PR">
            <PlusIcon size={14} /> New agent
          </Button>
        </div>
      </div>

      <Card className={styles.askCard}>
        <div className={styles.askRow}>
          <AgentIcon name="robot" />
          <textarea
            className={`input ${styles.askBox}`}
            rows={2}
            placeholder="Ask for anything: “Could the Overview show container restarts? Mock it up first.”"
          />
          <Button variant="primary">
            <PaperPlaneRightIcon size={13} /> Start
          </Button>
        </div>
        <div className={styles.askFoot}>
          <span>
            <SparkleIcon size={12} /> Starts a <b>Workbench</b> session: a copy of the repo, its own sandbox, draft PRs only. It asks
            here before reaching anything new.
          </span>
        </div>
        <div className={styles.sessions}>
          <Link to="/agents/sessions/57" className={styles.sessionRow}>
            <RunStatusPill status="running" />
            <span className={styles.sessionTitle}>Show container restarts on the Overview</span>
            <span className={styles.needsYou}>Needs you: allow discord.com?</span>
            <span className={styles.sessionMeta}>3 turns · 26m ago</span>
          </Link>
          <Link to="/agents/sessions/57" className={styles.sessionRow}>
            <RunStatusPill status="done" />
            <span className={styles.sessionTitle}>Explore a sandboxed agent factory on the server</span>
            <span className={styles.sessionMeta}>Draft PR #213</span>
            <span className={styles.sessionMeta}>6 turns · 2h ago</span>
          </Link>
          <Link to="/agents/sessions/57" className={styles.sessionRow}>
            <RunStatusPill status="done" />
            <span className={styles.sessionTitle}>Why does Immich use 6 GB of memory overnight?</span>
            <span className={styles.sessionMeta}>Answer</span>
            <span className={styles.sessionMeta}>2 turns · 1d ago</span>
          </Link>
        </div>
      </Card>

      <div className={styles.agentGrid}>
        {AGENTS.map((a) => (
          <AgentCard key={a.id} agent={a} onRun={() => setParams({ run: a.id })} />
        ))}
      </div>

      <div className={styles.sectionHead}>
        <h2 className={styles.h2}>Runs</h2>
        <div className={styles.chips}>
          <button className={`${styles.chip} ${filter === null ? styles.chipOn : ""}`} onClick={() => setFilter(null)}>
            All
          </button>
          {AGENTS.map((a) => (
            <button
              key={a.id}
              className={`${styles.chip} ${filter === a.id ? styles.chipOn : ""}`}
              onClick={() => setFilter(filter === a.id ? null : a.id)}
            >
              {a.name}
            </button>
          ))}
        </div>
      </div>
      <Card className={styles.runsCard}>
        <table className={styles.runsTable}>
          <thead>
            <tr>
              <th>Run</th>
              <th>Status</th>
              <th>Agent</th>
              <th>Input</th>
              <th>Started by</th>
              <th className={styles.num}>Started</th>
              <th className={styles.num}>Took</th>
              <th className={styles.num}>Turns</th>
              <th className={styles.num}>Cost</th>
              <th>Result</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((r) => (
              <RunRow key={r.id} run={r} />
            ))}
          </tbody>
        </table>
      </Card>
      <p className={styles.footNote}>
        Cost is the API-equivalent figure Claude Code reports. Runs use the subscription token, so it isn't billed. <Link to="/agents/runs/1046">Example run</Link>
      </p>

      {runFor && <RunDialog agent={runFor} onClose={() => setParams({})} />}
    </div>
  );
}
