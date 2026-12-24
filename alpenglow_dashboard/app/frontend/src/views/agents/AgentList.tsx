/* The agents at the top of the Agents page: one row each, in the same plain
 * style as the agent editor. What an agent may do lives in the editor (Edit);
 * here is what starts it and how it's been doing. */

import { Link, useNavigate } from "react-router-dom";
import { PencilSimpleIcon, PlayIcon } from "@phosphor-icons/react";
import type { AgentInfo } from "../../api/types";
import { Button, Card } from "../../components";
import { relativeAgo } from "../../lib/format";
import { AgentIcon, AgentLink, RunStatusPill, agentTitle, costSummary } from "./bits";
import styles from "./list.module.css";

function startsFrom(a: AgentInfo): string {
  const out: string[] = [];
  if (a.triggers.manual) out.push(a.sessions ? "Ask box" : "Run button");
  for (const p of a.triggers.vikunja.projects) out.push(`Vikunja project ${p}`);
  return out.join(", ") || "Nothing yet";
}

function week(a: AgentInfo): string {
  if (!a.week.runs) return "No runs";
  const ok = Math.round(((a.week.runs - a.week.failed) / a.week.runs) * 100);
  return `${a.week.runs} run${a.week.runs === 1 ? "" : "s"} · ${ok}% ok · ${costSummary([a.week])}`;
}

export function AgentList({ agents, onRun }: { agents: AgentInfo[]; onRun: (name: string) => void }) {
  const navigate = useNavigate();
  return (
    <Card className={styles.card}>
      <div className={styles.head}>
        <span>Agent</span>
        <span>Starts from</span>
        <span>Latest run</span>
        <span>This week</span>
        <span />
      </div>
      {agents.map((a) => {
        const last = a.lastRun;
        return (
          <div key={a.name} className={styles.row}>
            <div className={styles.agent}>
              <AgentIcon name={a.name} size={16} />
              <div className={styles.text}>
                <div className={styles.name}>
                  <AgentLink name={a.name} quiet />
                </div>
                <div className={styles.desc} title={a.description}>{a.description}</div>
              </div>
            </div>
            <div className={styles.muted}>{startsFrom(a)}</div>
            <div>
              {last ? (
                <button type="button" className={styles.last} onClick={() => navigate(`/agents/runs/${last.id}`)}>
                  <RunStatusPill status={last.status} />
                  <span className={styles.lastTitle} title={last.title || last.id}>{last.title || last.id}</span>
                  <span className={styles.muted}>{relativeAgo(last.createdAt)}</span>
                </button>
              ) : (
                <span className={styles.muted}>None yet</span>
              )}
            </div>
            <div className={styles.muted}>
              {week(a)}
              {a.limits.runsPerDay != null && <div>{a.runsToday} of {a.limits.runsPerDay} today</div>}
            </div>
            <div className={styles.actions}>
              <Link className="btn btn-ghost" to={`/agents/${a.name}/edit`} title={`Edit ${agentTitle(a.name)}`}>
                <PencilSimpleIcon size={13} /> Edit
              </Link>
              {a.triggers.manual && (
                <Button variant="primary" onClick={() => onRun(a.name)}>
                  <PlayIcon size={12} weight="fill" /> {a.sessions ? "Ask" : "Run"}
                </Button>
              )}
            </div>
          </div>
        );
      })}
    </Card>
  );
}
