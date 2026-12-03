/* One agent run: Claude's answer and verdict on the left; on the right, what
 * started it, what the agent was allowed to do, and links out to its Vikunja
 * card and its logs in SigNoz (filtered to job.id = this run). Polled every
 * 5s, so a queued or running run fills in when it finishes.
 *
 * Below the answer, the timeline: what the agent thought and did, step by
 * step, as the dispatcher read it from Claude Code's stream-json output. It
 * fills in while the run is going. Tool inputs are cut to the argument that
 * matters; SigNoz has the full prompts, inputs, results and egress decisions. */

import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeftIcon,
  ArrowSquareOutIcon,
  BrainIcon,
  ChatTextIcon,
  CheckCircleIcon,
  CubeIcon,
  GlobeIcon,
  KanbanIcon,
  PlayIcon,
  ProhibitIcon,
  GitBranchIcon,
  KeyIcon,
  WrenchIcon,
  PaperPlaneRightIcon,
  UserIcon,
} from "@phosphor-icons/react";

import { ApiError, api } from "../api/client";
import { useAgentRun } from "../api/hooks";
import type { AgentInfo, AgentRun as AgentRunT, AgentSession, AgentStep } from "../api/types";
import { Card } from "../components";
import { relativeAgo } from "../lib/format";
import { Markdown } from "../lib/markdown";
import { AgentIcon, RunStatusPill, Trigger, Verdict, agentTitle, cost, took, triggerOf } from "./agents/bits";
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
 *  is set to copy. */
function RepoRow({ run, agent }: { run: AgentRunT; agent: AgentInfo | null | undefined }) {
  const spec = agent?.inputs?.repo;
  const [name, commit] = run.repo ? run.repo.split("@") : [spec?.name, null];
  if (!name) return null;
  const paths = spec?.paths.length ? ` (${spec.paths.join(", ")})` : "";
  return (
    <>
      <dt>Repo</dt>
      <dd title="A copy in /work/repo">
        <GitBranchIcon size={12} />{" "}
        <span>
          {commit ? (
            <a href={`https://github.com/${name}/tree/${commit}`} target="_blank" rel="noopener noreferrer">
              {name}@{commit.slice(0, 7)}
            </a>
          ) : (
            `${name}${spec?.ref ? ` on ${spec.ref}` : ""}`
          )}
          {paths}
        </span>
      </dd>
    </>
  );
}

/** Earlier messages in this run's session, oldest first, each linking to its run. */
function Conversation({ session, current }: { session: AgentSession; current: AgentRunT }) {
  const at = session.runs.findIndex((r) => r.id === current.id);
  const earlier = at < 0 ? session.runs : session.runs.slice(0, at);
  if (!earlier.length) return null;
  return (
    <Card className={styles.resultCard}>
      <div className="card-kicker">Earlier in this conversation</div>
      <ol className={styles.turns}>
        {earlier.map((r) => (
          <li key={r.id} className={styles.turn}>
            <div className={styles.turnAsk}>
              <UserIcon size={13} /> <span className={styles.turnWho}>{r.requestedBy ?? "Someone"}</span>
              <span className={styles.turnText}>{r.request ?? r.title}</span>
            </div>
            <div className={`${styles.resultText} ${styles.turnReply}`}>
              {r.status === "failed" ? <em>This run failed.</em> : <Markdown text={r.result ?? ""} />}
            </div>
            <Link to={`/agents/runs/${r.id}`} className={styles.turnLink}>
              run {r.id}
            </Link>
          </li>
        ))}
      </ol>
    </Card>
  );
}

/** A session's change to its repo copy so far, as a diff. */
function Changes({ diff }: { diff: string }) {
  const lines = diff.replace(/\n$/, "").split("\n");
  const files = lines.filter((l) => l.startsWith("diff --git ")).length;
  const added = lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length;
  const removed = lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length;
  const cls = (l: string) =>
    l.startsWith("+") && !l.startsWith("+++")
      ? styles.diffAdd
      : l.startsWith("-") && !l.startsWith("---")
        ? styles.diffDel
        : l.startsWith("@@")
          ? styles.diffHunk
          : l.startsWith("diff --git")
            ? styles.diffFile
            : undefined;
  return (
    <Card className={styles.resultCard}>
      <div className={styles.timelineHead}>
        <div className="card-kicker">Changes to its repo copy</div>
        <span className={styles.stepNote}>
          {files} file{files === 1 ? "" : "s"} · +{added} −{removed}
        </span>
      </div>
      <pre className={styles.diff}>
        {lines.map((l, i) => (
          <span key={i} className={cls(l)}>
            {l}
            {"\n"}
          </span>
        ))}
      </pre>
      <p className={styles.sideNote}>Not pushed anywhere. It can't open pull requests yet.</p>
    </Card>
  );
}

/** Reply in the session: a new run that carries on from this one. */
function ReplyBox({ agent, sessionId }: { agent: AgentInfo; sessionId: string }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();
  const send = async () => {
    if (!text.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const { id } = await api.startAgentRun(agent.name, text, sessionId);
      setText("");
      navigate(`/agents/runs/${id}`);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't send the reply.");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Card className={styles.resultCard}>
      <div className="card-kicker">Reply</div>
      <textarea
        className={`input ${styles.replyBox}`}
        rows={3}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => (e.metaKey || e.ctrlKey) && e.key === "Enter" && void send()}
        placeholder="Answer its question, or ask for the next change. It carries on with the same files."
      />
      <div className={styles.replyFoot}>
        {error && <span className={styles.dialogError}>{error}</span>}
        <button className="btn btn-primary" onClick={() => void send()} disabled={busy || !text.trim()}>
          <PaperPlaneRightIcon size={14} /> {busy ? "Sending…" : "Send"}
        </button>
      </div>
    </Card>
  );
}

/** What the agent's brokers let it read. */
function BrokerRows({ agent }: { agent: AgentInfo }) {
  const b = agent.brokers;
  if (!b?.signoz && !b?.docker) return null;
  const list = (xs: string[]) => xs.map((x) => (x === "*" ? "all but the sensitive ones" : x)).join(", ");
  return (
    <>
      {b.signoz && (
        <>
          <dt>SigNoz</dt>
          <dd>
            <KeyIcon size={12} /> {b.signoz.allow.join(", ")} for {list(b.signoz.services)}
            {b.signoz.metrics?.length ? `; metrics: ${b.signoz.metrics.map((m) => (m === "*" ? "all" : m)).join(", ")}` : ""}
            {`, last ${b.signoz.maxHours}h`}
          </dd>
        </>
      )}
      {b.docker && (
        <>
          <dt>Docker</dt>
          <dd>
            <KeyIcon size={12} /> {b.docker.allow.join(", ")} for {list(b.docker.containers)}, up to {b.docker.logLines} log lines
          </dd>
        </>
      )}
    </>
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
  const { data, error } = useAgentRun(id);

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
  const latest = session?.runs[session.runs.length - 1];
  const canReply = Boolean(agent?.sessions && run.sessionId && latest?.id === run.id && run.status !== "queued" && run.status !== "running");
  const sites = agent?.egress.filter((h) => h !== "api.anthropic.com") ?? [];
  const busy = run.status === "queued" || run.status === "running";
  const hasBrokers = Boolean(agent?.brokers?.signoz || agent?.brokers?.docker);
  const meta = [
    `started ${relativeAgo(run.startedAt ?? run.createdAt)}`,
    run.startedAt ? `${run.finishedAt ? "took" : "running for"} ${took(run)}` : null,
    run.turns != null ? `${run.turns} turns` : null,
    run.costUsd != null ? `${cost(run.costUsd)} API-equivalent` : null,
  ].filter(Boolean);

  return (
    <div className={`${views.page} ${views.detail}`}>
      <Back />
      <div className={views.pageHead}>
        <div className={styles.runHead}>
          <AgentIcon name={run.profile} size={22} />
          <div>
            <h1 className={styles.runTitle}>
              {run.title || agentTitle(run.profile)} <span className={styles.runIdBig}>{run.id}</span>
            </h1>
            <p className={views.pageSub}>
              {agentTitle(run.profile)} agent · {meta.join(" · ")}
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
        </div>
      </div>

      <div className={styles.runGrid}>
        <div className={styles.runMain}>
          {session && <Conversation session={session} current={run} />}
          {run.sessionId && run.request && (
            <div className={styles.turnAsk}>
              <UserIcon size={13} /> <span className={styles.turnWho}>{run.requestedBy ?? "Someone"}</span>
              <span className={styles.turnText}>{run.request}</span>
            </div>
          )}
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
          {/* Right under the answer, so a long diff doesn't push it out of sight. */}
          {canReply && agent && run.sessionId && <ReplyBox agent={agent} sessionId={run.sessionId} />}
          {run.changes && <Changes diff={run.changes} />}
          {agent?.sessions && run.sessionId && latest && latest.id !== run.id && (
            <p className={styles.sideNote}>
              This conversation carried on: <Link to={`/agents/runs/${latest.id}`}>the latest reply</Link>.
            </p>
          )}
          <Timeline steps={steps ?? []} busy={busy} logsUrl={logsUrl} />
        </div>

        <aside className={styles.runSide}>
          <Card className={styles.sideCard}>
            <div className="card-kicker">Started by</div>
            <div className={styles.chain}>
              <div className={styles.chainItem}>
                <Trigger {...triggerOf(run)} />
              </div>
              <div className={`${styles.chainItem} ${styles.chainHere}`}>
                {agentTitle(run.profile)} run {run.id}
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
                <dd>{agent.model ?? "Claude Code's default"}</dd>
                <dt>Tools</dt>
                <dd>{agent.tools.join(", ")}</dd>
                <dt>Image</dt>
                <dd>{agent.customImage ? `claude-agent-${agent.name}` : "claude-job"}</dd>
                <RepoRow run={run} agent={agent} />
                <BrokerRows agent={agent} />
              </dl>
            </Card>
          )}

          {agent && (
            <Card className={styles.sideCard}>
              <div className="card-kicker">Can reach</div>
              <div className={styles.netRow}>
                <GlobeIcon size={13} /> api.anthropic.com
              </div>
              {sites.map((h) => (
                <div key={h} className={styles.netRow}>
                  <GlobeIcon size={13} /> {h}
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
            <code className={styles.toolArg}>claude-dispatcher/agents/{run.profile}/</code>
            <p className={styles.sideNote}>agent.yaml and prompt.md. Changing them is a reviewed change in git.</p>
          </Card>
        </aside>
      </div>
    </div>
  );
}
