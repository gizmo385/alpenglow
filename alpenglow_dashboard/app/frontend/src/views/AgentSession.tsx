/* Agent session (MOCKUP): one-off, open-ended work. Instead of a fixed agent
 * with a fixed input, you write a request and get a conversation with the
 * general-purpose "workbench" agent. The session keeps its workspace between
 * turns (a volume per session, resumed with `claude --resume`), so follow-ups
 * build on what it already did. It works like the other agents underneath:
 * gVisor sandbox, egress proxy, brokers, and drafts only. The difference is
 * that it can ask for more mid-run (a site, a broker action), and you approve
 * that once from the page. */

import { Link } from "react-router-dom";
import {
  ArrowLeftIcon,
  ArrowSquareOutIcon,
  BrainIcon,
  CheckCircleIcon,
  CubeIcon,
  FileTextIcon,
  GitPullRequestIcon,
  GlobeIcon,
  ImageIcon,
  KeyIcon,
  PaperPlaneRightIcon,
  ProhibitIcon,
  ShieldWarningIcon,
  SpinnerIcon,
  WrenchIcon,
} from "@phosphor-icons/react";

import { Button, Card } from "../components";
import { AgentIcon, RunStatusPill } from "./agents/bits";
import styles from "./agents/agents.module.css";
import views from "./views.module.css";

function Steps({ items }: { items: { icon: "tool" | "think" | "deny" | "ok"; text: React.ReactNode }[] }) {
  return (
    <ul className={styles.miniSteps}>
      {items.map((s, i) => (
        <li key={i} className={s.icon === "deny" ? styles.stepDeny : s.icon === "think" ? styles.stepThink : ""}>
          {s.icon === "tool" && <WrenchIcon size={13} />}
          {s.icon === "think" && <BrainIcon size={13} />}
          {s.icon === "deny" && <ProhibitIcon size={13} />}
          {s.icon === "ok" && <CheckCircleIcon size={13} weight="fill" className={styles.stepIconOk} />}
          <span>{s.text}</span>
        </li>
      ))}
    </ul>
  );
}

export function AgentSession() {
  return (
    <div className={`${views.page} ${views.detail}`}>
      <Link to="/agents" className={`btn btn-ghost ${views.backBtn}`}>
        <ArrowLeftIcon size={14} /> Agents
      </Link>
      <div className={views.pageHead}>
        <div className={styles.runHead}>
          <AgentIcon name="robot" size={22} />
          <div>
            <h1 className={styles.runTitle}>
              Show container restarts on the Overview <span className={styles.runIdBig}>session #57</span>
            </h1>
            <p className={views.pageSub}>Workbench agent · started by Chris 26m ago · 3 turns · 41 turns of work · $2.84</p>
          </div>
        </div>
        <div className={styles.headActions}>
          <RunStatusPill status="running" />
          <a className="btn btn-secondary" href="#" onClick={(e) => e.preventDefault()}>
            <ArrowSquareOutIcon size={14} /> Trace in SigNoz
          </a>
          <Button variant="secondary">Stop</Button>
        </div>
      </div>

      <div className={styles.runGrid}>
        <div className={styles.runMain}>
          {/* turn 1 */}
          <div className={styles.msgUser}>
            <div className={styles.msgWho}>Chris · 26m ago</div>
            I'd like to see which containers keep restarting. Could the Overview show a restart count per service, maybe with a
            sparkline? Mock it up first.
          </div>
          <Card className={styles.msgAgent}>
            <div className={styles.msgWho}>Workbench · 12 min of work</div>
            <Steps
              items={[
                { icon: "tool", text: <>Read <code className={styles.toolArg}>alpenglow_dashboard/</code> (ServiceCard.tsx, beszel.py, mock.py)</> },
                { icon: "think", text: "Beszel already records container restarts, so the backend can get counts without a new collector." },
                { icon: "tool", text: <>Edited 4 files, ran <code className={styles.toolArg}>npm run build</code> and the backend tests (38 passed)</> },
                { icon: "tool", text: "Started the dashboard with mock data and took screenshots at desktop and phone width" },
              ]}
            />
            <p className={styles.msgText}>
              Here's a mockup. Each service card gets a restart count for the last 7 days, and a red dot when it restarted in the last
              hour. Clicking it opens the Logs tab at the restart.
            </p>
            <div className={styles.artifacts}>
              <div className={styles.artifact}>
                <div className={styles.thumb}>
                  <ImageIcon size={22} />
                </div>
                <div>
                  <div className={styles.artName}>overview-restarts.png</div>
                  <div className={styles.artMeta}>1600 × 1000 · desktop</div>
                </div>
              </div>
              <div className={styles.artifact}>
                <div className={styles.thumb}>
                  <ImageIcon size={22} />
                </div>
                <div>
                  <div className={styles.artName}>overview-restarts-phone.png</div>
                  <div className={styles.artMeta}>390 × 844 · phone</div>
                </div>
              </div>
              <div className={styles.artifact}>
                <div className={styles.thumb}>
                  <FileTextIcon size={22} />
                </div>
                <div>
                  <div className={styles.artName}>mockup.diff</div>
                  <div className={styles.artMeta}>4 files · +212 −9</div>
                </div>
              </div>
            </div>
          </Card>

          {/* turn 2 */}
          <div className={styles.msgUser}>
            <div className={styles.msgWho}>Chris · 9m ago</div>
            Looks good, but drop the sparkline, it's noisy. Then open a PR.
          </div>
          <Card className={styles.msgAgent}>
            <div className={styles.msgWho}>Workbench · 6 min of work</div>
            <Steps
              items={[
                { icon: "tool", text: "Removed the sparkline, kept the count and the red dot, re-took the screenshots" },
                { icon: "tool", text: "Added a test for the restart count in test_beszel.py (39 passed)" },
                { icon: "ok", text: <><KeyIcon size={12} /> github.open_draft_pr, allowed by broker</> },
              ]}
            />
            <div className={styles.prCard}>
              <GitPullRequestIcon size={20} className={styles.prIcon} />
              <div>
                <div className={styles.prTitle}>alpenglow_dashboard: show container restarts on service cards</div>
                <div className={styles.prMeta}>Draft PR #214 · claude/session-57 · 5 files, +188 −9</div>
              </div>
              <a className="btn btn-primary" href="#" onClick={(e) => e.preventDefault()}>
                Review <ArrowSquareOutIcon size={13} />
              </a>
            </div>
          </Card>

          {/* turn 3, in progress, with a pending approval */}
          <div className={styles.msgUser}>
            <div className={styles.msgWho}>Chris · 2m ago</div>
            Could restarts also go to Discord when a service restarts 3 times in an hour?
          </div>
          <Card className={styles.msgAgent}>
            <div className={styles.msgWho}>
              <SpinnerIcon size={12} className={styles.spin} /> Workbench · working
            </div>
            <Steps
              items={[
                { icon: "tool", text: <>Read <code className={styles.toolArg}>servo_bot/</code> and the dashboard's Discord digest code</> },
                { icon: "deny", text: <>Egress proxy held <code className={styles.toolArg}>discord.com</code>: not on this session's allowlist</> },
              ]}
            />
            <div className={styles.approval}>
              <div className={styles.approvalHead}>
                <ShieldWarningIcon size={16} /> Claude is asking for more access
              </div>
              <p>
                <b>Reach discord.com</b> to read the webhook API docs. It won't get a webhook URL or post anything. Posting would go
                through the discord broker in the PR, after review.
              </p>
              <div className={styles.approvalActions}>
                <Button variant="primary">Allow for this session</Button>
                <Button variant="secondary">Allow once</Button>
                <Button variant="ghost">Deny</Button>
              </div>
            </div>
          </Card>

          <Card className={styles.replyCard}>
            <textarea className={`input ${styles.replyBox}`} rows={2} placeholder="Reply, or start a new idea…" />
            <div className={styles.replyFoot}>
              <span className={styles.stepNote}>Replies continue this session with its workspace as it is.</span>
              <Button variant="primary">
                <PaperPlaneRightIcon size={13} /> Send
              </Button>
            </div>
          </Card>
        </div>

        <aside className={styles.runSide}>
          <Card className={styles.sideCard}>
            <div className="card-kicker">Workspace</div>
            <dl className={styles.kv}>
              <dt>Repo</dt>
              <dd>alpenglow on claude/session-57</dd>
              <dt>Kept</dt>
              <dd>until you close it, or 7 days idle</dd>
              <dt>Runtime</dt>
              <dd>
                <CubeIcon size={12} /> gVisor · 4 GB · 2 CPU
              </dd>
              <dt>Per turn</dt>
              <dd>60 min · 150 turns</dd>
              <dt>Model</dt>
              <dd>Opus 5.5</dd>
            </dl>
          </Card>

          <Card className={styles.sideCard}>
            <div className="card-kicker">Network and brokers</div>
            <div className={styles.netRow}>
              <GlobeIcon size={13} /> registry.npmjs.org <span className={styles.netCount}>base</span>
            </div>
            <div className={styles.netRow}>
              <GlobeIcon size={13} /> pypi.org <span className={styles.netCount}>base</span>
            </div>
            <div className={styles.netRow}>
              <GlobeIcon size={13} /> github.com <span className={styles.netCount}>base</span>
            </div>
            <div className={`${styles.netRow} ${styles.netDeny}`}>
              <ProhibitIcon size={13} /> discord.com <span className={styles.netCount}>waiting on you</span>
            </div>
            <div className={`${styles.netRow} ${styles.netBroker}`}>
              <KeyIcon size={13} /> github broker <span className={styles.netCount}>draft PRs</span>
            </div>
            <p className={styles.sideNote}>
              Grants made here last only for this session. To give an agent more access for good, change its agent.yaml.
            </p>
          </Card>

          <Card className={styles.sideCard}>
            <div className="card-kicker">Files</div>
            <div className={styles.netRow}>
              <ImageIcon size={13} /> overview-restarts.png
            </div>
            <div className={styles.netRow}>
              <ImageIcon size={13} /> overview-restarts-phone.png
            </div>
            <div className={styles.netRow}>
              <FileTextIcon size={13} /> mockup.diff
            </div>
          </Card>
        </aside>
      </div>
    </div>
  );
}
