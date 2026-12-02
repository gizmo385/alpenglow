/* One agent run: Claude's answer and verdict on the left; on the right, what
 * started it, what the agent was allowed to do, and links out to its Vikunja
 * card and its logs in SigNoz (filtered to job.id = this run). Polled every
 * 5s, so a queued or running run fills in when it finishes.
 *
 * A step-by-step timeline of what the agent did comes with live progress in a
 * later phase; until then the SigNoz link shows every prompt, tool call and
 * egress decision. */

import { Link, useParams } from "react-router-dom";
import { ArrowLeftIcon, ArrowSquareOutIcon, CubeIcon, GlobeIcon, KanbanIcon } from "@phosphor-icons/react";

import { useAgentRun } from "../api/hooks";
import { Card } from "../components";
import { relativeAgo } from "../lib/format";
import { Markdown } from "../lib/markdown";
import { AgentIcon, RunStatusPill, Trigger, Verdict, agentTitle, cost, took, triggerOf } from "./agents/bits";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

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

  const { run, agent, cardUrl, logsUrl } = data;
  const sites = agent?.egress.filter((h) => h !== "api.anthropic.com") ?? [];
  const busy = run.status === "queued" || run.status === "running";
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
          <Card className={styles.resultCard}>
            <div className={styles.timelineHead}>
              <div className="card-kicker">{run.status === "failed" ? "What went wrong" : "Answer"}</div>
              <Verdict run={run} agent={agent} />
            </div>
            {busy ? (
              <p className={views.placeholder}>
                {run.status === "queued"
                  ? "Waiting for a free slot. Its agent or the dispatcher is already running as many jobs as it allows."
                  : "Working on it. The answer shows here, and on the card, when it's done."}
              </p>
            ) : run.result ? (
              <div className={`${styles.resultText} ${run.status === "failed" ? styles.resultFailed : ""}`}>
                <Markdown text={run.result} />
              </div>
            ) : (
              <p className={views.placeholder}>No answer was recorded.</p>
            )}
          </Card>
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
