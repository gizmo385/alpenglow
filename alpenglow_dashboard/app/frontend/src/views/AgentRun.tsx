/* Agent run detail (MOCKUP): one run, step by step. Left: the timeline of
 * what the agent thought and did, including every egress decision and broker
 * call, then its answer and a Reply box. Right: what produced it (input, who
 * started it), what it was allowed to do, and links out to SigNoz. While a
 * run is going, the timeline streams in from Claude Code's stream-json output. */

import { Link } from "react-router-dom";
import {
  ArrowBendDownRightIcon,
  ArrowLeftIcon,
  ArrowSquareOutIcon,
  BrainIcon,
  CheckCircleIcon,
  CubeIcon,
  GitPullRequestIcon,
  GlobeIcon,
  KeyIcon,
  PaperPlaneRightIcon,
  ProhibitIcon,
  WrenchIcon,
} from "@phosphor-icons/react";

import { Button, Card } from "../components";
import { AGENTS, RUNS, RUN_1046_RESULT, RUN_1046_STEPS, type Step } from "./agents/mock";
import { AgentIcon, RunStatusPill, Trigger } from "./agents/bits";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

function StepRow({ step }: { step: Step }) {
  switch (step.kind) {
    case "think":
      return (
        <li className={`${styles.step} ${styles.stepThink}`}>
          <span className={styles.stepT}>{step.t}</span>
          <BrainIcon size={14} className={styles.stepIcon} />
          <span>{step.text}</span>
        </li>
      );
    case "tool":
      return (
        <li className={styles.step}>
          <span className={styles.stepT}>{step.t}</span>
          <WrenchIcon size={14} className={styles.stepIcon} />
          <span>
            <span className={styles.toolName}>{step.tool}</span> <code className={styles.toolArg}>{step.arg}</code>
            {step.note && <span className={styles.stepNote}> · {step.note}</span>}
          </span>
        </li>
      );
    case "egress":
      return (
        <li className={`${styles.step} ${step.verdict === "deny" ? styles.stepDeny : styles.stepQuiet}`}>
          <span className={styles.stepT}>{step.t}</span>
          {step.verdict === "deny" ? (
            <ProhibitIcon size={14} className={styles.stepIcon} />
          ) : (
            <GlobeIcon size={14} className={styles.stepIcon} />
          )}
          <span>
            Egress proxy {step.verdict === "deny" ? "refused" : "allowed"} <code className={styles.toolArg}>{step.host}</code>
            {step.why && <span className={styles.stepNote}> · {step.why}</span>}
          </span>
        </li>
      );
    case "broker":
      return (
        <li className={`${styles.step} ${styles.stepBroker}`}>
          <span className={styles.stepT}>{step.t}</span>
          <KeyIcon size={14} className={styles.stepIcon} />
          <span>
            <span className={styles.toolName}>
              {step.broker}.{step.action}
            </span>{" "}
            <span className={styles.brokerOk}>
              <CheckCircleIcon size={12} weight="fill" /> allowed by broker
            </span>
            <div className={styles.stepNote}>{step.detail}</div>
          </span>
        </li>
      );
  }
}

export function AgentRun() {
  const run = RUNS.find((r) => r.id === 1046)!;
  const agent = AGENTS.find((a) => a.id === run.agent)!;

  return (
    <div className={`${views.page} ${views.detail}`}>
      <Link to="/agents" className={`btn btn-ghost ${views.backBtn}`}>
        <ArrowLeftIcon size={14} /> Agents
      </Link>
      <div className={views.pageHead}>
        <div className={styles.runHead}>
          <AgentIcon name={agent.icon} size={22} />
          <div>
            <h1 className={styles.runTitle}>
              {agent.name} <span className={styles.runIdBig}>#{run.id}</span>
            </h1>
            <p className={views.pageSub}>
              {run.input} · started {run.started} by <Trigger {...run.trigger} /> · took {run.duration} · {run.turns} turns · $
              {run.cost?.toFixed(2)}
            </p>
          </div>
        </div>
        <div className={styles.headActions}>
          <RunStatusPill status={run.status} />
          <a className="btn btn-secondary" href="#" onClick={(e) => e.preventDefault()}>
            <ArrowSquareOutIcon size={14} /> Trace in SigNoz
          </a>
          <Button variant="secondary">Run again</Button>
        </div>
      </div>

      <div className={styles.runGrid}>
        <div className={styles.runMain}>
          <Card className={styles.resultCard}>
            <div className="card-kicker">Result</div>
            <div className={styles.prCard}>
              <GitPullRequestIcon size={20} className={styles.prIcon} />
              <div>
                <div className={styles.prTitle}>tandoor: 2.1.3 → 2.1.4</div>
                <div className={styles.prMeta}>Draft PR #212 · alpenglow · claude/tandoor-2.1.4 · 1 file, +1 −1</div>
              </div>
              <a className="btn btn-primary" href="#" onClick={(e) => e.preventDefault()}>
                Review on GitHub <ArrowSquareOutIcon size={13} />
              </a>
            </div>
            <div className={styles.resultText}>
              {RUN_1046_RESULT.split("\n\n").map((para, i) =>
                para.startsWith("- ") ? (
                  <ul key={i}>
                    {para.split("\n").map((li) => (
                      <li key={li}>{li.slice(2)}</li>
                    ))}
                  </ul>
                ) : (
                  <p key={i}>{para}</p>
                ),
              )}
            </div>
          </Card>

          <Card className={styles.timelineCard}>
            <div className={styles.timelineHead}>
              <div className="card-kicker">What it did</div>
              <span className={styles.stepNote}>
                9 steps · 1 egress refused · 1 broker call
              </span>
            </div>
            <ol className={styles.timeline}>
              {RUN_1046_STEPS.map((s, i) => (
                <StepRow key={i} step={s} />
              ))}
              <li className={`${styles.step} ${styles.stepThink}`}>
                <span className={styles.stepT}>2:51</span>
                <CheckCircleIcon size={14} weight="fill" className={styles.stepIconOk} />
                <span>Finished. Answer posted to Discord and linked from run #1043.</span>
              </li>
            </ol>
          </Card>

          <Card className={styles.replyCard}>
            <div className={styles.replyHead}>
              <ArrowBendDownRightIcon size={14} /> Follow up
            </div>
            <textarea
              className={`input ${styles.replyBox}`}
              rows={2}
              placeholder="e.g. Also bump the tandoor-nginx sidecar to match. Starts run #1049 with this run as context."
            />
            <div className={styles.replyFoot}>
              <span className={styles.stepNote}>Same agent, same limits. The draft PR gets a new commit, never a merge.</span>
              <Button variant="primary">
                <PaperPlaneRightIcon size={13} /> Send
              </Button>
            </div>
          </Card>
        </div>

        <aside className={styles.runSide}>
          <Card className={styles.sideCard}>
            <div className="card-kicker">Started by</div>
            <div className={styles.chain}>
              <div className={styles.chainItem}>
                <Trigger kind="button" label="Chris on Updates page" />
              </div>
              <div className={styles.chainItem}>
                <Link to="/agents/runs/1043">Upgrade assessor #1043</Link> <span className={styles.verdict}><span className={styles.verdictDot} style={{ background: "#2e7d32" }} /> Easy</span>
              </div>
              <div className={`${styles.chainItem} ${styles.chainHere}`}>Upgrade PR #1046 (this run)</div>
            </div>
          </Card>

          <Card className={styles.sideCard}>
            <div className="card-kicker">Sandbox</div>
            <dl className={styles.kv}>
              <dt>Runtime</dt>
              <dd>
                <CubeIcon size={12} /> gVisor, rootless claude-jobs daemon
              </dd>
              <dt>Limits</dt>
              <dd>
                {agent.limits.memory} · 1 CPU · {agent.limits.timeout} · 30 turns
              </dd>
              <dt>Model</dt>
              <dd>{agent.model}</dd>
              <dt>Tools</dt>
              <dd>{agent.tools.join(", ")}</dd>
              <dt>Workspace</dt>
              <dd>alpenglow @ 45190c0, read-only copy</dd>
            </dl>
          </Card>

          <Card className={styles.sideCard}>
            <div className="card-kicker">Network and brokers</div>
            <div className={styles.netRow}>
              <GlobeIcon size={13} /> github.com <span className={styles.netCount}>4 allowed</span>
            </div>
            <div className={`${styles.netRow} ${styles.netDeny}`}>
              <ProhibitIcon size={13} /> pypi.org <span className={styles.netCount}>1 refused</span>
            </div>
            <div className={`${styles.netRow} ${styles.netBroker}`}>
              <KeyIcon size={13} /> github broker <span className={styles.netCount}>1 call · open_draft_pr</span>
            </div>
            <p className={styles.sideNote}>
              The run's token for the github broker expired when the run ended. It allows draft PRs on claude/* branches of
              alpenglow, changing compose.yaml files only.
            </p>
          </Card>

          <Card className={styles.sideCard}>
            <div className="card-kicker">Defined in</div>
            <code className={styles.toolArg}>claude-dispatcher/agents/upgrade-pr/</code>
            <p className={styles.sideNote}>agent.yaml at 45190c0 · prompt.md · CLAUDE.md</p>
          </Card>
        </aside>
      </div>
    </div>
  );
}
