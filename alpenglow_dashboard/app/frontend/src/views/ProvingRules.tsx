/* The Proving page's frame and its rules tabs: proving/rules.yaml as a form (the limits every
 * proving stack runs under, and the services a stack may never be linked
 * to), then a review of the change before it's committed on the server or
 * opened as a pull request. The brokers re-read the file when it changes and
 * are the judge of what loads (backend proving_rules.py). */

import { Fragment, type ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ArrowLeftIcon, XIcon } from "@phosphor-icons/react";
import { ApiError, api } from "../api/client";
import type {
  AgentCommit,
  ProvingRuleValues,
  ProvingRulesDef,
  ProvingRulesPreview,
  ProvingRulesSaveResult,
} from "../api/types";
import { Button, Card } from "../components";
import { relativeAgo } from "../lib/format";
import views from "./views.module.css";
import { agentTitle } from "./agents/bits";
import { Diff } from "./agents/Diff";
import styles from "./agents/edit.module.css";
import { Suggest } from "./proving/Suggest";
import rs from "./proving/rules.module.css";

type Tab = "stacks" | "limits" | "links" | "history";
const TABS: [Tab, string][] = [
  ["stacks", "Stacks"],
  ["limits", "Limits"],
  ["links", "Links"],
  ["history", "History"],
];

// [section, key, label, unit]; a unit of "size" takes values like 512m or 2g.
type Row = [string, string, string, string];
const CARDS: [string, Row[]][] = [
  ["Per service", [
    ["service", "memory", "Default memory", "size"],
    ["service", "max_memory", "Max memory", "size"],
    ["service", "cpus", "Default CPUs", ""],
    ["service", "max_cpus", "Max CPUs", ""],
    ["service", "processes", "Processes", ""],
    ["service", "logs_mb", "Logs", "MB"],
  ]],
  ["Per stack", [
    ["stack", "max_services", "Services", ""],
    ["stack", "max_files", "Files", ""],
    ["stack", "max_image", "Image size", "size"],
  ]],
  ["Builds", [
    ["build", "memory", "Memory", "size"],
    ["build", "cpus", "CPUs", ""],
    ["build", "timeout_minutes", "Timeout", "minutes"],
    ["build", "idle_minutes", "Idle timeout", "minutes"],
  ]],
  ["Expiry", [
    ["expiry", "lifetime_days", "Lifetime", "days"],
    ["expiry", "extend_days", "Extend by", "days"],
    ["expiry", "max_days", "Max expiry", "days"],
    ["expiry", "keep_files_days", "Keep files after takedown", "days"],
  ]],
];

type Value = string | number | string[];
const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
const cx = (...c: (string | false | null | undefined)[]) => c.filter(Boolean).join(" ");
const shown = (v: Value | undefined) => (Array.isArray(v) ? v.join(", ") : String(v ?? ""));
const errText = (e: unknown) => (e instanceof ApiError ? e.detail : String(e));

function never(v: ProvingRuleValues): string[] {
  const n = v.links?.never;
  return Array.isArray(n) ? n : [];
}

/** How many separate things differ, for the Review button. */
function countChanges(a: ProvingRuleValues, b: ProvingRuleValues): number {
  let n = 0;
  for (const [section, keys] of Object.entries(a)) {
    for (const key of Object.keys(keys)) {
      if (section === "links" && key === "never") continue;
      if (!same(a[section][key], b[section]?.[key])) n++;
    }
  }
  const x = never(a);
  const y = never(b);
  return n + x.filter((s) => !y.includes(s)).length + y.filter((s) => !x.includes(s)).length;
}

/** The Proving page: the Stacks tab (from Proving.tsx) beside the rules
 *  tabs. Rule edits survive a visit to Stacks, and the Review button stays
 *  in the header while there are any. */
export function ProvingPage({ stacks, stacksSub }: { stacks: ReactNode; stacksSub: ReactNode }) {
  const [params, setParams] = useSearchParams();
  const asked = params.get("tab") as Tab | null;
  const tab: Tab = asked && TABS.some(([t]) => t === asked) ? asked : "stacks";
  const [def, setDef] = useState<ProvingRulesDef | null>(null);
  const [values, setValues] = useState<ProvingRuleValues | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [review, setReview] = useState<ProvingRulesPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<ProvingRulesSaveResult | null>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const d = await api.provingRules();
      setDef(d);
      setValues(d.values);
    } catch (e) {
      setLoadError(errText(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const changes = def && values ? countChanges(def.values, values) : 0;
  const setTab = (t: Tab) => setParams(t === "stacks" ? {} : { tab: t }, { replace: true });
  const set = (section: string, key: string, v: Value) =>
    setValues((s) => (s ? { ...s, [section]: { ...s[section], [key]: v } } : s));

  async function startReview() {
    if (!def || !values) return;
    setBusy(true);
    setError(null);
    try {
      setReview(await api.provingRulesPreview({ values, version: def.version }));
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  if (def && values && saved) {
    return <SavedView result={saved} onDone={() => { setSaved(null); setReview(null); void load(); }} />;
  }
  if (def && values && review) {
    return <ReviewView def={def} values={values} review={review} onBack={() => setReview(null)} onSaved={setSaved} />;
  }

  const onRules = tab !== "stacks";
  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={views.pageHead}>
        <div>
          <h1>Proving</h1>
          <p className={views.pageSub}>
            {onRules
              ? <>proving/rules.yaml{def && !def.exists && " · not in the repo yet, using the defaults"}</>
              : stacksSub}
          </p>
        </div>
        {def && (onRules || changes > 0) && (
          <div className={styles.headActions}>
            <Button variant="ghost" disabled={!changes} onClick={() => setValues(def.values)}>
              Discard
            </Button>
            <Button variant="primary" disabled={!changes || busy} onClick={() => void startReview()}>
              {busy ? "Checking…" : changes ? `Review changes (${changes})` : "No changes"}
            </Button>
          </div>
        )}
      </div>
      {onRules && def?.error && <p className={styles.errorNote}>The brokers aren't using this file: {def.error}</p>}
      {error && <p className={styles.errorNote}>{error}</p>}

      <div className={styles.tabs} role="tablist">
        {TABS.map(([t, label]) => (
          <button key={t} type="button" role="tab" aria-selected={tab === t} className={cx(styles.tab, tab === t && styles.tabOn)}
            onClick={() => setTab(t)}>
            {label}
          </button>
        ))}
      </div>

      {tab === "stacks" && stacks}
      {onRules && (loadError ? (
        <p className={styles.errorNote}>Couldn't load the rules: {loadError}</p>
      ) : !def || !values ? (
        <p className={views.pageSub}>Loading…</p>
      ) : (
        <>
          {tab === "limits" && <LimitsTab def={def} values={values} set={set} />}
          {tab === "links" && <LinksTab def={def} values={values} set={set} />}
          {tab === "history" && <HistoryTab />}
        </>
      ))}
    </div>
  );
}

function Crumbs({ extra }: { extra?: string }) {
  return (
    <div className={styles.crumbs}>
      <Link to="/proving?tab=limits">Proving</Link>
      {extra && <> / {extra}</>}
    </div>
  );
}

function Field({ label, children, was }: { label: string; children: ReactNode; was?: string | null }) {
  return (
    <div className={cx(styles.field, was != null && styles.changed)}>
      <label className={styles.label}>{label}</label>
      <div className={styles.fieldBody}>
        {children}
        {was != null && <span className={rs.was}>was {was}</span>}
      </div>
    </div>
  );
}

// ── Limits ──────────────────────────────────────────────────────────────

function LimitsTab({ def, values, set }: {
  def: ProvingRulesDef; values: ProvingRuleValues; set: (section: string, key: string, v: Value) => void;
}) {
  const agents = Object.entries(def.grants);
  return (
    <div className={styles.cols2}>
      {CARDS.map(([title, rows]) => (
        <Card key={title} className={styles.card}>
          <h2>{title}</h2>
          {rows.map(([section, key, label, unit]) => {
            const v = values[section]?.[key];
            const o = def.values[section]?.[key];
            return (
              <Field key={key} label={label} was={same(v, o) ? null : shown(o)}>
                <span className={styles.inline}>
                  <input className={cx("input", styles.num)} value={shown(v)} placeholder={shown(def.defaults[section]?.[key])}
                    inputMode={unit === "size" ? "text" : "decimal"} aria-label={label}
                    onChange={(e) => {
                      const raw = e.target.value.trim();
                      // Kept as typed until it's a number; the preview says what's wrong.
                      set(section, key, unit === "size" || raw === "" || Number.isNaN(Number(raw)) ? raw : Number(raw));
                    }} />
                  {unit && unit !== "size" && <span className={styles.muted}>{unit}</span>}
                </span>
              </Field>
            );
          })}
        </Card>
      ))}
      <Card className={styles.card}>
        <h2>Agents</h2>
        {agents.length === 0 ? (
          <p className={styles.muted}>No agent can start stacks.</p>
        ) : (
          <table className={styles.table}>
            <thead>
              <tr><th>Agent</th><th>Stacks at once</th><th>Lifetime</th><th /></tr>
            </thead>
            <tbody>
              {agents.map(([name, g]) => (
                <tr key={name}>
                  <td>{agentTitle(name)}</td>
                  <td>{g.maxStacks}</td>
                  <td>{g.ttlDays} days</td>
                  <td><Link className={styles.linkBtn} to={`/agents/${name}/edit?tab=tools`}>Edit ›</Link></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}

// ── Links ───────────────────────────────────────────────────────────────

function LinksTab({ def, values, set }: {
  def: ProvingRulesDef; values: ProvingRuleValues; set: (section: string, key: string, v: Value) => void;
}) {
  const list = never(values);
  const before = never(def.values);
  const max = values.links?.max_per_stack;
  const maxWas = def.values.links?.max_per_stack;
  const removed = before.filter((s) => !list.includes(s));
  const items = useMemo(
    () => def.projects.filter((p) => !list.includes(p)).map((p) => ({ key: p, label: p })),
    [def.projects, list],
  );
  const add = (name: string) => {
    const n = name.trim();
    if (n && !list.includes(n)) set("links", "never", [...list, n]);
  };
  return (
    <div className={styles.cols2}>
      <Card className={styles.card}>
        <h2>Links</h2>
        <Field label="Max per stack" was={same(max, maxWas) ? null : shown(maxWas)}>
          <input className={cx("input", styles.num)} value={shown(max)} inputMode="decimal" aria-label="Max per stack"
            onChange={(e) => {
              const raw = e.target.value.trim();
              set("links", "max_per_stack", raw === "" || Number.isNaN(Number(raw)) ? raw : Number(raw));
            }} />
        </Field>
        <div className={cx(styles.field, styles.fieldTop)}>
          <label className={styles.label}>Services stacks can't link to</label>
          <div className={styles.fieldBody}>
            <div className={rs.chips}>
              {list.length === 0 && <span className={styles.muted}>None</span>}
              {list.map((s) => (
                <span key={s} className={cx(rs.chip, !before.includes(s) && rs.chipNew)}>
                  {s}
                  <button type="button" className={rs.x} aria-label={`Remove ${s}`}
                    onClick={() => set("links", "never", list.filter((x) => x !== s))}>
                    <XIcon size={11} />
                  </button>
                </span>
              ))}
            </div>
            {removed.length > 0 && (
              <p className={rs.was}>
                Removing{" "}
                {removed.map((s, i) => (
                  <Fragment key={s}>
                    {i > 0 && ", "}
                    <button type="button" className={styles.linkBtn} title="Put it back" onClick={() => add(s)}>{s}</button>
                  </Fragment>
                ))}
              </p>
            )}
            <div className={rs.addRow}>
              <Suggest items={items} onPick={add} placeholder="Add a service" allowFree ariaLabel="Add a service stacks can't link to" />
            </div>
          </div>
        </div>
      </Card>
    </div>
  );
}

// ── History ─────────────────────────────────────────────────────────────

function HistoryTab() {
  const [commits, setCommits] = useState<AgentCommit[] | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [patch, setPatch] = useState<string | null>(null);
  useEffect(() => {
    api.provingRulesHistory().then((r) => setCommits(r.commits)).catch(() => setCommits([]));
  }, []);
  async function show(c: string) {
    if (open === c) {
      setOpen(null);
      return;
    }
    setOpen(c);
    setPatch(null);
    setPatch((await api.provingRulesHistoryDiff(c)).patch);
  }
  return (
    <Card className={styles.card}>
      <h2>Changes</h2>
      {commits == null ? (
        <p className={styles.muted}>Loading…</p>
      ) : commits.length === 0 ? (
        <p className={styles.muted}>No commits found.</p>
      ) : (
        <table className={styles.table}>
          <thead>
            <tr><th>Commit</th><th>Date</th><th>Message</th><th>By</th><th>Lines</th><th /></tr>
          </thead>
          <tbody>
            {commits.map((c) => (
              <Fragment key={c.commit}>
                <tr>
                  <td className={cx(styles.mono, styles.muted)}>{c.commit.slice(0, 7)}</td>
                  <td title={c.date}>{relativeAgo(c.date)}</td>
                  <td>{c.subject}</td>
                  <td className={styles.muted}>{c.author}</td>
                  <td className={styles.mono}><span className={styles.plus}>+{c.added}</span> <span className={styles.minus}>−{c.removed}</span></td>
                  <td><button type="button" className={styles.linkBtn} onClick={() => void show(c.commit)}>{open === c.commit ? "Hide" : "View"}</button></td>
                </tr>
                {open === c.commit && (
                  <tr>
                    <td colSpan={6}>{patch == null ? <span className={styles.muted}>Loading…</span> : <Diff diff={patch} title={c.subject} />}</td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}

// ── Review and save ─────────────────────────────────────────────────────

function ReviewView({ def, values, review, onBack, onSaved }: {
  def: ProvingRulesDef; values: ProvingRuleValues; review: ProvingRulesPreview;
  onBack: () => void; onSaved: (r: ProvingRulesSaveResult) => void;
}) {
  const [message, setMessage] = useState(() => suggestMessage(review));
  const [mode, setMode] = useState<"server" | "pr">("server");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setBusy(true);
    setError(null);
    try {
      onSaved(await api.provingRulesSave({ values, version: def.version, sha256: review.sha256, message, mode }));
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={views.page}>
      <Crumbs extra="Review changes" />
      <div className={views.pageHead}>
        <div>
          <h1>Review changes</h1>
          <p className={views.pageSub}>{review.ok ? "The brokers load this version without errors." : "The brokers wouldn't load this version."}</p>
        </div>
      </div>
      {!review.ok && (
        <div className={styles.errorNote}>
          {review.problems.map((p) => <div key={p}>{p}</div>)}
        </div>
      )}
      <div className={styles.reviewCol}>
        <Card className={styles.card}>
          <h2>Changes</h2>
          {review.changes.length === 0 ? (
            <p className={styles.muted}>None.</p>
          ) : (
            <table className={styles.table}>
              <thead>
                <tr><th className={styles.signCol} /><th>Setting</th><th>Before</th><th>After</th></tr>
              </thead>
              <tbody>
                {review.changes.map((c) => (
                  <tr key={`${c.label}:${c.before}:${c.after}`}>
                    <td className={cx(styles.mono, c.kind === "added" ? styles.plus : c.kind === "removed" ? styles.minus : styles.muted)}>
                      {c.kind === "added" ? "+" : c.kind === "removed" ? "−" : "~"}
                    </td>
                    <td>{c.label}</td>
                    <td className={styles.muted}>{c.before ?? "—"}</td>
                    <td>{c.after ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Card>

        <Card className={styles.card}>
          {review.empty ? <p className={styles.muted}>Nothing changes in the file.</p> : <Diff diff={review.diff} title="proving/rules.yaml" />}
        </Card>

        <Card className={styles.card}>
          <h2>Save</h2>
          <label className={styles.label} htmlFor="commit-message">Commit message</label>
          <textarea id="commit-message" className={cx("input", styles.textarea)} rows={3} value={message}
            onChange={(e) => setMessage(e.target.value)} />
          <div className={styles.modes}>
            <label className={styles.mode}>
              <input type="radio" name="mode" checked={mode === "server"} onChange={() => setMode("server")} />
              <span>
                <b>Commit to the server</b>
                <span className={styles.muted}>Takes effect for the next stack that starts or is checked.</span>
              </span>
            </label>
            <label className={styles.mode}>
              <input type="radio" name="mode" checked={mode === "pr"} onChange={() => setMode("pr")} />
              <span>
                <b>Open a pull request</b>
                <span className={styles.muted}>Takes effect once merged and pulled.</span>
              </span>
            </label>
          </div>
          {error && <p className={styles.errorNote}>{error}</p>}
          <div className={styles.saveRow}>
            <Button variant="ghost" onClick={onBack}>
              <ArrowLeftIcon size={13} /> Back
            </Button>
            <Button variant="primary" disabled={!review.ok || review.empty || busy || !message.trim()} onClick={() => void save()}>
              {busy ? "Saving…" : mode === "server" ? "Commit to the server" : "Open a pull request"}
            </Button>
          </div>
        </Card>
      </div>
    </div>
  );
}

function suggestMessage(review: ProvingRulesPreview): string {
  const parts = review.changes.slice(0, 3).map((c) =>
    c.kind === "added" ? `never link ${c.after}` : c.kind === "removed" ? `allow links to ${c.before}` : `${c.label.toLowerCase()} ${c.after}`);
  if (review.changes.length > 3) parts.push("…");
  return `Proving rules: ${parts.join(", ") || "update"}`;
}

function SavedView({ result, onDone }: { result: ProvingRulesSaveResult; onDone: () => void }) {
  return (
    <div className={views.page}>
      <Crumbs extra="Saved" />
      <h1>{result.mode === "pr" ? "Pull request opened" : "Saved"}</h1>
      <Card className={styles.card}>
        {result.mode === "pr" && result.pullRequest ? (
          <p>
            <a href={result.pullRequest.url} target="_blank" rel="noopener noreferrer">Pull request #{result.pullRequest.number}</a>{" "}
            is open as a draft. Nothing changes until it's merged and pulled.
          </p>
        ) : (
          <p>
            Committed on the server's checkout as <span className={styles.mono}>{result.commit?.slice(0, 12)}</span>. The brokers pick
            it up on their next check.
          </p>
        )}
        <div className={styles.saveRow}>
          <Link className="btn btn-ghost" to="/proving">Back to proving</Link>
          <Button variant="secondary" onClick={onDone}>Keep editing</Button>
        </div>
      </Card>
    </div>
  );
}
