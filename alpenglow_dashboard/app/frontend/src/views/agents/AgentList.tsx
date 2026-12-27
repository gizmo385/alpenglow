/* The agents at the top of the Agents page: one compact row each. What an
 * agent may do and what starts it live on its page (its name) and in the
 * editor; its runs are in the list below. Here: what it's for, its week on a
 * wide screen, and the buttons. */

import { Link } from "react-router-dom";
import { PencilSimpleIcon, PlayIcon } from "@phosphor-icons/react";
import type { AgentInfo } from "../../api/types";
import { Button, Card } from "../../components";
import { AgentIcon, AgentLink, agentTitle, costSummary } from "./bits";
import styles from "./list.module.css";

function week(a: AgentInfo): string {
  if (!a.week.runs) return "No runs";
  const ok = Math.round(((a.week.runs - a.week.failed) / a.week.runs) * 100);
  return `${a.week.runs} run${a.week.runs === 1 ? "" : "s"} · ${ok}% ok · ${costSummary([a.week])}`;
}

export function AgentList({ agents, onRun }: { agents: AgentInfo[]; onRun: (name: string) => void }) {
  return (
    <Card className={styles.card}>
      <div className={styles.head}>
        <span>Agent</span>
        <span>This week</span>
        <span />
      </div>
      {agents.map((a) => {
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
            <div className={`${styles.muted} ${styles.week}`}>
              {week(a)}
              {a.limits.runsPerDay != null && <div>{a.runsToday} of {a.limits.runsPerDay} today</div>}
            </div>
            <div className={styles.actions}>
              <Link className="btn btn-ghost" to={`/agents/${a.name}/edit`} title={`Edit ${agentTitle(a.name)}`}>
                <PencilSimpleIcon size={13} /> <span className={styles.editLabel}>Edit</span>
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
