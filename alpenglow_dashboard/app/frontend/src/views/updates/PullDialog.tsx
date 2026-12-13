/* Pull from GitHub: bring the server's checkout (/services) up to date with
 * GitHub's main, without a merge commit and without leaving it half-changed
 * (repo_pull.py).
 *
 * Opening the dialog runs the check (a fetch; nothing in the checkout
 * changes) and shows what a pull would do: the commits coming in, the
 * server's own commits that get replayed on top, the files, the services
 * they belong to, and the incoming diff. Pull sends back the two commits it
 * showed, so if GitHub or the checkout moved in between, nothing happens.
 *
 * Nothing restarts on its own. Afterwards each service whose files changed
 * gets Recreate (compose up -d, which picks up compose changes) or, for one
 * built from a Dockerfile, Rebuild. The dashboard's own Rebuild runs in its
 * helper container like the one on Custom builds.
 */

import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowsClockwiseIcon,
  CheckCircleIcon,
  GitBranchIcon,
  HammerIcon,
  WarningIcon,
  XIcon,
} from "@phosphor-icons/react";

import { ApiError, api } from "../../api/client";
import type { RepoCommit, RepoPullPlan, RepoPullResult } from "../../api/types";
import { relativeAgo } from "../../lib/format";
import { Diff } from "../agents/Diff";
import agentStyles from "../agents/agents.module.css";
import styles from "./updates.module.css";

/** https://github.com/owner/repo for a GitHub remote, else null. */
function githubBase(remote: string): string | null {
  const m = remote.match(/github\.com[:/]([\w.-]+\/[\w.-]+?)(?:\.git)?\/?$/i);
  return m ? `https://github.com/${m[1]}` : null;
}

function Sha({ sha, base }: { sha: string; base: string | null }) {
  const short = sha.slice(0, 7);
  return base ? (
    <a className={styles.sha} href={`${base}/commit/${sha}`} target="_blank" rel="noopener noreferrer">
      {short}
    </a>
  ) : (
    <code className={styles.sha}>{short}</code>
  );
}

function Commits({ commits, base, local }: { commits: RepoCommit[]; base: string | null; local?: boolean }) {
  return (
    <ul className={styles.commits}>
      {commits.map((c) => (
        <li key={c.sha} className={c.upstreamed ? styles.dropped : ""}>
          {local && c.upstreamed ? <code className={styles.sha}>{c.sha.slice(0, 7)}</code> : <Sha sha={c.sha} base={local ? null : base} />}
          <span className={styles.subject}>{c.subject}</span>
          {c.upstreamed && <span className={styles.droppedTag}>already on GitHub, dropped</span>}
          <span className={styles.commitMeta}>
            {c.author} · {relativeAgo(c.date)}
          </span>
        </li>
      ))}
    </ul>
  );
}

function summary(plan: RepoPullPlan): string {
  const n = plan.incomingTotal;
  const incoming = `${n} new commit${n === 1 ? "" : "s"} on GitHub`;
  if (plan.mode === "up-to-date") return `The server is up to date with ${plan.branch} on GitHub.`;
  if (plan.mode === "local-only")
    return `Nothing new on GitHub. The server has ${plan.local.length} commit${plan.local.length === 1 ? "" : "s"} of its own.`;
  if (plan.mode === "fast-forward") return `${incoming}. The server has no commits of its own, so this is a fast-forward.`;
  const replay = plan.local.filter((c) => !c.upstreamed).length;
  return `${incoming}. The server's ${replay} commit${replay === 1 ? "" : "s"} of its own will be replayed on top.`;
}

type Step = { label: string; note?: string; confirm?: boolean };

export function PullDialog({ onClose }: { onClose: () => void }) {
  const [plan, setPlan] = useState<RepoPullPlan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [done, setDone] = useState<RepoPullResult | null>(null);
  const [built, setBuilt] = useState<Set<string>>(new Set());
  const [steps, setSteps] = useState<Record<string, Step>>({});
  const close = useRef(onClose);
  close.current = onClose;

  // Checked once per opening: what the person reads is what Pull sends back.
  useEffect(() => {
    let live = true;
    api
      .repoCheck()
      .then((p) => live && setPlan(p))
      .catch((e) => live && setError(e instanceof ApiError ? e.detail : "Couldn't check GitHub."));
    api
      .builds()
      .then((b) => live && setBuilt(new Set(b.builds.map((x) => x.id))))
      .catch(() => undefined);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close.current();
    window.addEventListener("keydown", onKey);
    return () => {
      live = false;
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  const pull = async () => {
    if (!plan) return;
    setSending(true);
    setError(null);
    try {
      setDone(await api.repoPull({ head: plan.head, upstream: plan.upstream }));
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't pull.");
    } finally {
      setSending(false);
    }
  };

  const deploy = async (svc: string) => {
    const rebuild = built.has(svc);
    const confirm = !!steps[svc]?.confirm;
    setSteps((s) => ({ ...s, [svc]: { label: rebuild ? "Rebuilding…" : "Recreating…" } }));
    try {
      if (rebuild) await api.rebuild(svc, { confirm });
      else await api.action(svc, { action: "start", confirm });
      setSteps((s) => ({ ...s, [svc]: { label: "Started", note: rebuild ? "Rebuild started" : "Recreate started" } }));
    } catch (e) {
      const detail = e instanceof ApiError ? e.detail : "Couldn't start it";
      // A guarded service asks once more, like Update does.
      const guarded = e instanceof ApiError && e.status === 409 && detail.includes("confirm") && !confirm;
      setSteps((s) => ({ ...s, [svc]: { label: guarded ? "Confirm" : "Failed", note: detail, confirm: guarded } }));
    }
  };

  const base = plan ? githubBase(plan.remote) : null;
  const canPull = !!plan?.canPull && (plan.mode === "fast-forward" || plan.mode === "rebase");

  return (
    <div className={agentStyles.backdrop} onClick={onClose}>
      <div
        className={`${agentStyles.dialog} ${agentStyles.applyDialog}`}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-label="Pull from GitHub"
      >
        <div className={agentStyles.dialogHead}>
          <div>
            <div className={agentStyles.agentName}>Pull from GitHub</div>
            <div className={agentStyles.agentMeta}>
              Brings the server's checkout up to date with {plan?.branch ?? "main"} on GitHub. Never a merge commit;
              nothing restarts on its own.
            </div>
          </div>
          <button className="btn btn-ghost" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </button>
        </div>
        <div className={agentStyles.dialogBody}>
          {!plan && !error && <span className={agentStyles.stepNote}>Checking GitHub…</span>}
          {done ? (
            <Done done={done} base={base} built={built} steps={steps} deploy={deploy} />
          ) : (
            plan && (
              <>
                <p className={styles.pullSummary}>{summary(plan)}</p>
                {plan.problems.length > 0 && (
                  <div className={`${agentStyles.dialogError} ${agentStyles.applyProblems}`}>
                    <WarningIcon size={14} /> It can't pull, and nothing was changed:
                    <ul>
                      {plan.problems.map((p) => (
                        <li key={p}>{p}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {plan.incoming.length > 0 && (
                  <section>
                    <span className={agentStyles.fieldLabel}>From GitHub</span>
                    <Commits commits={plan.incoming} base={base} />
                    {plan.incomingTotal > plan.incoming.length && (
                      <span className={agentStyles.stepNote}>
                        and {plan.incomingTotal - plan.incoming.length} older
                      </span>
                    )}
                  </section>
                )}
                {plan.local.length > 0 && (
                  <section>
                    <span className={agentStyles.fieldLabel}>
                      {plan.mode === "local-only" ? "Only on the server" : "Only on the server, replayed on top"}
                    </span>
                    <Commits commits={plan.local} base={base} local />
                    {plan.mode === "rebase" && (
                      <span className={agentStyles.stepNote}>
                        They get new commit ids; the audit log records old → new.
                      </span>
                    )}
                  </section>
                )}
                {plan.services.length > 0 && (
                  <span className={agentStyles.stepNote}>
                    Services whose files change: {plan.services.join(", ")}
                    {plan.selfUpdate ? " (including the dashboard itself)" : ""}.
                  </span>
                )}
                {plan.uncommitted.length > 0 && plan.problems.length === 0 && (
                  <span className={agentStyles.stepNote}>
                    Uncommitted edits stay as they are: {plan.uncommitted.slice(0, 4).join(", ")}
                    {plan.uncommitted.length > 4 ? ` and ${plan.uncommitted.length - 4} more` : ""}.
                  </span>
                )}
                {plan.patch && (
                  <Diff diff={plan.patch} title="What changes on the server">
                    {plan.patchTruncated && (
                      <span className={agentStyles.stepNote}>It's long: only the start is shown.</span>
                    )}
                  </Diff>
                )}
              </>
            )
          )}
        </div>
        <div className={agentStyles.dialogFoot}>
          <span className={agentStyles.dialogError}>{error ?? ""}</span>
          <button className="btn btn-ghost" onClick={onClose}>
            {done || !canPull ? "Close" : "Cancel"}
          </button>
          {!done && canPull && (
            <button className="btn btn-primary" onClick={() => void pull()} disabled={sending}>
              <GitBranchIcon size={14} />{" "}
              {sending ? "Pulling…" : plan?.mode === "rebase" ? "Pull and rebase" : "Fast-forward"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

function Done({
  done,
  base,
  built,
  steps,
  deploy,
}: {
  done: RepoPullResult;
  base: string | null;
  built: Set<string>;
  steps: Record<string, Step>;
  deploy: (svc: string) => void;
}) {
  const replayed = done.rebased.filter((r) => r.new);
  const dropped = done.rebased.filter((r) => !r.new);
  return (
    <>
      <p>
        <CheckCircleIcon size={14} weight="fill" className={agentStyles.stepIconOk} /> The server's checkout is now at{" "}
        <Sha sha={done.now} base={replayed.length ? null : base} /> (was <code className={styles.sha}>{done.from.slice(0, 7)}</code>
        ), {done.incoming} commit{done.incoming === 1 ? "" : "s"} from GitHub
        {done.mode === "rebase" ? ` with ${replayed.length} of its own replayed on top` : ""}.
      </p>
      {done.rebased.length > 0 && (
        <ul className={styles.commits}>
          {done.rebased.map((r) => (
            <li key={r.old} className={r.new ? "" : styles.dropped}>
              <code className={styles.sha}>{r.old.slice(0, 7)}</code>
              <span className={styles.arrow}>→</span>
              <code className={styles.sha}>{r.new ? r.new.slice(0, 7) : "dropped"}</code>
              <span className={styles.subject}>{r.subject}</span>
            </li>
          ))}
        </ul>
      )}
      {dropped.length > 0 && (
        <span className={agentStyles.stepNote}>Dropped commits were already on GitHub as the same change.</span>
      )}
      {done.services.length > 0 ? (
        <section>
          <span className={agentStyles.fieldLabel}>Apply it to the running services</span>
          {done.services.map((svc) => {
            const rebuild = built.has(svc);
            const step = steps[svc];
            const busy = !!step && !step.confirm && step.label !== "Failed";
            return (
              <div key={svc} className={agentStyles.prRow}>
                <Link to={`/services/${svc}`}>{svc}</Link>
                {svc === "alpenglow_dashboard" && !step && (
                  <span className={agentStyles.stepNote}>this page reconnects when it's back</span>
                )}
                <span className={agentStyles.stepNote}>{step?.note ?? ""}</span>
                <button className="btn" onClick={() => deploy(svc)} disabled={busy}>
                  {rebuild ? <HammerIcon size={14} /> : <ArrowsClockwiseIcon size={14} />}{" "}
                  {step?.confirm ? "Confirm" : step && busy ? step.label : rebuild ? "Rebuild" : "Recreate"}
                </button>
              </div>
            );
          })}
        </section>
      ) : (
        <span className={agentStyles.stepNote}>None of the files belong to a service, so there's nothing to restart.</span>
      )}
    </>
  );
}
