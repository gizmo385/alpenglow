/* The agent editor: an agent's agent.yaml and prompt.md as a form, then a
 * review of the change (permissions added and removed, the diff) before it's
 * committed on the server or opened as a pull request. The dispatcher's own
 * loader checks every version (backend agent_edit.py). */

import { Fragment, type ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ArrowLeftIcon, PlusIcon } from "@phosphor-icons/react";
import { ApiError, api } from "../api/client";
import type {
  AgentCatalogue,
  AgentCommit,
  AgentDefinition,
  AgentPreview,
  AgentSaveResult,
  AgentSpec,
  BrokerGrant,
  CatalogueBroker,
} from "../api/types";
import { Button, Card } from "../components";
import { relativeAgo } from "../lib/format";
import views from "./views.module.css";
import { agentTitle } from "./agents/bits";
import { Diff } from "./agents/Diff";
import { PromptEditor } from "./agents/PromptEditor";
import styles from "./agents/edit.module.css";

type Tab = "general" | "prompt" | "tools" | "limits" | "routing" | "history";
const TABS: [Tab, string][] = [
  ["general", "General"],
  ["prompt", "Prompt"],
  ["tools", "Tools"],
  ["limits", "Limits & triggers"],
  ["routing", "Routing"],
  ["history", "History"],
];
type ToolState = "off" | "allowed" | "ask";
const LIMITS: [string, string, string][] = [
  ["max_turns", "Max turns", ""],
  ["timeout_minutes", "Timeout", "minutes"],
  ["memory", "Memory", "like 2g"],
  ["cpus", "CPUs", ""],
  ["runs_per_day", "Runs per day", "from midnight UTC"],
  ["max_concurrent", "At once", ""],
];
const ROUTING_MAX = 800;

const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
const cx = (...c: (string | false | null | undefined)[]) => c.filter(Boolean).join(" ");

function toolState(g: BrokerGrant | undefined, tool: string): ToolState {
  if (!g || !g.allow.includes(tool)) return "off";
  return g.approve.includes(tool) || g.approve.includes("*") ? "ask" : "allowed";
}

function withTool(g: BrokerGrant, b: CatalogueBroker, tool: string, state: ToolState): BrokerGrant {
  const order = (xs: string[]) => b.tools.filter((t) => xs.includes(t));
  const allow = g.allow.filter((t) => t !== tool);
  // approve: ["*"] covers every tool it allows; written out once changed.
  const approve = (g.approve.includes("*") ? g.allow : g.approve).filter((t) => t !== tool && t !== "*");
  if (state !== "off") allow.push(tool);
  if (state === "ask") approve.push(tool);
  return { ...g, allow: order(allow), approve: order(approve) };
}

/** How many separate things differ, for the Review button. */
function countChanges(a: AgentSpec, b: AgentSpec): number {
  const sym = (x: string[], y: string[]) => x.filter((v) => !y.includes(v)).length + y.filter((v) => !x.includes(v)).length;
  let n = 0;
  for (const k of ["description", "provider", "model", "backgroundModel", "manual", "sessions", "directApply", "repo", "routing", "prompt"] as const) {
    if (!same(a[k], b[k])) n++;
  }
  n += sym(a.models, b.models) + sym(a.tools, b.tools) + sym(a.egress, b.egress);
  for (const k of LIMITS.map((l) => l[0])) if (!same(a.limits[k] ?? null, b.limits[k] ?? null)) n++;
  for (const name of new Set([...Object.keys(a.brokers), ...Object.keys(b.brokers)])) {
    const x = a.brokers[name];
    const y = b.brokers[name];
    const tools = new Set([...(x?.allow ?? []), ...(y?.allow ?? [])]);
    for (const t of tools) if (toolState(x, t) !== toolState(y, t)) n++;
    const { allow: _a, approve: _b, ...xs } = x ?? { allow: [], approve: [] };
    const { allow: _c, approve: _d, ...ys } = y ?? { allow: [], approve: [] };
    if (x?.allow.length && y?.allow.length && !same(xs, ys)) n++;
  }
  return n;
}

export function AgentEdit() {
  const { name = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const session = params.get("session");
  const tab = (params.get("tab") as Tab) || "general";
  const [def, setDef] = useState<AgentDefinition | null>(null);
  const [spec, setSpec] = useState<AgentSpec | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [review, setReview] = useState<AgentPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<AgentSaveResult | null>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const d = await api.agentDefinition(name);
      setDef(d);
      if (session) {
        const fromSession = await api.sessionAgentFiles(session, name);
        setSpec(fromSession.spec);
      } else {
        setSpec(d.spec);
      }
    } catch (e) {
      setLoadError(e instanceof ApiError ? e.detail : String(e));
    }
  }, [name, session]);

  useEffect(() => {
    void load();
  }, [load]);

  const changes = def && spec ? countChanges(def.spec, spec) : 0;
  const setTab = (t: Tab) => setParams((p) => { p.set("tab", t); return p; }, { replace: true });
  const update = (f: (s: AgentSpec) => AgentSpec) => setSpec((s) => (s ? f(s) : s));

  async function startReview() {
    if (!def || !spec) return;
    setBusy(true);
    setError(null);
    try {
      setReview(await api.agentPreview(name, { spec, version: def.version }));
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    } finally {
      setBusy(false);
    }
  }

  const title = def?.exists === false ? `New agent: ${name}` : agentTitle(name);

  if (loadError) {
    return (
      <div className={views.page}>
        <Crumbs name={name} />
        <h1>{title}</h1>
        <p className={styles.errorNote}>{loadError}</p>
      </div>
    );
  }
  if (!def || !spec) {
    return (
      <div className={views.page}>
        <Crumbs name={name} />
        <p className={views.pageSub}>Loading…</p>
      </div>
    );
  }

  if (saved) {
    return <SavedView name={name} result={saved} onDone={() => { setSaved(null); setReview(null); void load(); }} />;
  }

  if (review) {
    return (
      <ReviewView
        name={name}
        def={def}
        spec={spec}
        review={review}
        session={session}
        onBack={() => setReview(null)}
        onSaved={setSaved}
      />
    );
  }

  return (
    <div className={views.page}>
      <Crumbs name={name} />
      <div className={views.pageHead}>
        <div>
          <h1>{title}</h1>
          <p className={views.pageSub}>
            claude-dispatcher/agents/{name}
            {session && <> · changes from <Link to={`/agents/runs/${session}`}>a conversation</Link></>}
          </p>
        </div>
        <div className={styles.headActions}>
          <Button variant="ghost" disabled={!changes} onClick={() => setSpec(def.spec)}>
            Discard
          </Button>
          <Button variant="primary" disabled={!changes || busy} onClick={() => void startReview()}>
            {busy ? "Checking…" : changes ? `Review changes (${changes})` : "No changes"}
          </Button>
        </div>
      </div>
      {error && <p className={styles.errorNote}>{error}</p>}

      <div className={styles.tabs} role="tablist">
        {TABS.filter(([t]) => def.exists || t !== "history").map(([t, label]) => (
          <button key={t} type="button" role="tab" aria-selected={tab === t} className={cx(styles.tab, tab === t && styles.tabOn)}
            onClick={() => setTab(t)}>
            {label}
          </button>
        ))}
      </div>

      {tab === "general" && <GeneralTab def={def} spec={spec} update={update} />}
      {tab === "prompt" && (
        <Card className={styles.card}>
          <div className={styles.cardHead}>
            <h2>Prompt</h2>
            <span className={styles.muted}>Added to Claude Code's system prompt · {spec.prompt.split("\n").length} lines</span>
          </div>
          <PromptEditor value={spec.prompt} original={def.spec.prompt} onChange={(prompt) => update((s) => ({ ...s, prompt }))} />
        </Card>
      )}
      {tab === "tools" && <ToolsTab cat={def.catalogue} orig={def.spec} spec={spec} update={update} />}
      {tab === "limits" && <LimitsTab def={def} spec={spec} update={update} goRouting={() => setTab("routing")} />}
      {tab === "routing" && <RoutingTab orig={def.spec} spec={spec} update={update} />}
      {tab === "history" && <HistoryTab name={name} />}
    </div>
  );
}

function Crumbs({ name, extra }: { name: string; extra?: string }) {
  return (
    <div className={styles.crumbs}>
      <Link to="/agents">Agents</Link> / <Link to={`/agents/${name}/edit`}>{agentTitle(name)}</Link>
      {extra && <> / {extra}</>}
    </div>
  );
}

function Field({ label, children, changed, top }: { label: string; children: ReactNode; changed?: boolean; top?: boolean }) {
  return (
    <div className={cx(styles.field, changed && styles.changed, top && styles.fieldTop)}>
      <label className={styles.label}>{label}</label>
      <div className={styles.fieldBody}>{children}</div>
    </div>
  );
}

function Check({ checked, onChange, children, disabled, title }: {
  checked: boolean; onChange: (v: boolean) => void; children: ReactNode; disabled?: boolean; title?: string;
}) {
  return (
    <label className={cx(styles.check, disabled && styles.disabled)} title={title}>
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      {children}
    </label>
  );
}

// ── General ─────────────────────────────────────────────────────────────

function GeneralTab({ def, spec, update }: { def: AgentDefinition; spec: AgentSpec; update: (f: (s: AgentSpec) => AgentSpec) => void }) {
  const o = def.spec;
  const gateway = spec.provider === "litellm";
  const available = def.catalogue.litellmModels ?? [];
  const choices = gateway ? available : def.catalogue.models;
  // Keep saved selections visible and removable if the catalogue changes.
  const models = [...new Set([...choices, ...spec.models, spec.model, spec.backgroundModel]
    .filter((m): m is string => !!m))];
  const label = (m: string) => gateway && !available.includes(m) ? `${m} (unavailable)` : m;
  function selectProvider(provider: AgentSpec["provider"]) {
    update((s) => {
      if (provider === o.provider) {
        return { ...s, provider, model: o.model, models: o.models, backgroundModel: o.backgroundModel };
      }
      return { ...s, provider, model: null, models: provider === "anthropic" ? def.catalogue.models : [],
        backgroundModel: null };
    });
  }
  const repo = spec.repo ?? { name: "", ref: "", paths: [] };
  const setRepo = (r: Partial<typeof repo>) =>
    update((s) => {
      const next = { ...repo, ...r };
      return { ...s, repo: next.name || next.ref || next.paths.length ? next : null };
    });
  return (
    <div className={styles.cols}>
      <Card className={cx(styles.card, styles.wide)}>
        <h2>General</h2>
        <Field label="Name">
          <span className={styles.mono}>{def.name}</span>
        </Field>
        <Field label="Description" changed={spec.description !== o.description} top>
          <textarea className={cx("input", styles.textarea)} rows={3} value={spec.description}
            onChange={(e) => update((s) => ({ ...s, description: e.target.value }))} />
        </Field>
        <Field label="Model provider" changed={spec.provider !== o.provider}>
          <select aria-label="Model provider" className={cx("input", styles.select)} value={spec.provider}
            onChange={(e) => selectProvider(e.target.value === "litellm" ? "litellm" : "anthropic")}>
            <option value="anthropic">Anthropic (Claude subscription)</option>
            <option value="litellm" disabled={!available.length}>LiteLLM</option>
          </select>
        </Field>
        {def.catalogue.litellmError && <p className={styles.muted}>{def.catalogue.litellmError}</p>}
        {spec.provider !== o.provider && (
          <p className={styles.muted}>
            New jobs send prompts and tool results to {gateway ? "LiteLLM" : "Anthropic"}.
            {spec.sessions && " Start a new conversation after switching providers."}
          </p>
        )}
        <Field label="Default model" changed={spec.model !== o.model}>
          <select aria-label="Default model" className={cx("input", styles.select)} value={spec.model ?? ""}
            onChange={(e) => {
              const model = e.target.value || null;
              update((s) => ({ ...s, model, backgroundModel: gateway ? s.backgroundModel ?? model : null }));
            }}>
            <option value="" disabled={gateway}>{gateway ? "Choose a model" : "Claude Code default (Sonnet)"}</option>
            {models.map((m) => <option key={m} value={m} disabled={gateway && !available.includes(m)}>{label(m)}</option>)}
          </select>
        </Field>
        {gateway && (
          <Field label="Background model" changed={spec.backgroundModel !== o.backgroundModel}>
            <select aria-label="Background model" className={cx("input", styles.select)} value={spec.backgroundModel ?? ""}
              onChange={(e) => update((s) => ({ ...s, backgroundModel: e.target.value }))}>
              <option value="" disabled>Choose a model for background calls</option>
              {models.map((m) => <option key={m} value={m} disabled={!available.includes(m)}>{label(m)}</option>)}
            </select>
          </Field>
        )}
        <Field label="Models people can pick" changed={!same([...spec.models].sort(), [...o.models].sort())}>
          <div className={styles.checks}>
            {models.map((m) => (
              <Check key={m} checked={spec.models.includes(m)}
                onChange={(v) => update((s) => ({ ...s, models: models.filter((x) => (x === m ? v : s.models.includes(x))) }))}>
                {label(m)}
              </Check>
            ))}
          </div>
        </Field>
        <Field label="Conversations" changed={spec.sessions !== o.sessions}>
          <Check checked={spec.sessions} disabled={!spec.manual && !spec.sessions}
            title={!spec.manual ? "Needs the Run button (Limits & triggers): conversations start from the dashboard" : undefined}
            onChange={(v) => update((s) => ({ ...s, sessions: v, directApply: v && s.directApply }))}>
            Replies continue the same session
          </Check>
        </Field>
        <Field label="Apply to server" changed={spec.directApply !== o.directApply}>
          <Check checked={spec.directApply} disabled={!spec.directApply && !(spec.sessions && spec.repo)}
            title={!(spec.sessions && spec.repo) ? "Needs conversations and a repo copy" : undefined}
            onChange={(v) => update((s) => ({ ...s, directApply: v }))}>
            Admins can apply its diff to the server's checkout
          </Check>
        </Field>
      </Card>
      <div className={styles.side}>
        <Card className={styles.card}>
          <h2>Repo copy</h2>
          <Field label="Repo" changed={repo.name !== (o.repo?.name ?? "")}>
            <input className="input" placeholder="owner/name, or empty for none" value={repo.name}
              onChange={(e) => setRepo({ name: e.target.value.trim() })} />
          </Field>
          <Field label="Ref" changed={repo.ref !== (o.repo?.ref ?? "")}>
            <input className="input" placeholder="default branch" value={repo.ref} onChange={(e) => setRepo({ ref: e.target.value.trim() })} />
          </Field>
          <Field label="Paths" changed={!same(repo.paths, o.repo?.paths ?? [])}>
            <input className="input" placeholder="whole repo" value={repo.paths.join(", ")}
              onChange={(e) => setRepo({ paths: e.target.value.split(",").map((p) => p.trim()).filter(Boolean) })} />
          </Field>
        </Card>
        <Card className={styles.card}>
          <h2>Image</h2>
          <p className={styles.muted}>
            {def.customImage ? "Built from its own image/Dockerfile." : "Uses the shared job image."} A custom{" "}
            <span className={styles.mono}>image/Dockerfile</span> can only be added or changed through a pull request.
          </p>
        </Card>
      </div>
    </div>
  );
}

// ── Tools ───────────────────────────────────────────────────────────────

function ToolsTab({ cat, orig, spec, update }: {
  cat: AgentCatalogue; orig: AgentSpec; spec: AgentSpec; update: (f: (s: AgentSpec) => AgentSpec) => void;
}) {
  const [site, setSite] = useState("");
  const [adding, setAdding] = useState(false);
  const byName = Object.fromEntries(cat.brokers.map((b) => [b.name, b]));
  const shown = cat.brokers.filter((b) => spec.brokers[b.name]).map((b) => b.name);
  const missing = cat.brokers.filter((b) => !spec.brokers[b.name]);

  // The loader's rule: something private read without asking can't sit with
  // a way to send it out (web or write tools, sites, proving stacks).
  const freeSensitive = cat.brokers.flatMap((b) =>
    b.sensitiveTools.filter((t) => toolState(spec.brokers[b.name], t) === "allowed").map((t) => `${b.name}.${t}`),
  );
  const sendingTools = spec.tools.filter((t) => cat.sendingTools.includes(t));
  // Tools that make a service send requests where the agent says (an Uptime
  // Kuma monitor on any URL): a way out, approved or not.
  const outbound = cat.brokers.flatMap((b) =>
    b.outboundTools.filter((t) => toolState(spec.brokers[b.name], t) !== "off").map((t) => `${b.name}.${t}`),
  );
  const sends =
    sendingTools.length > 0 || spec.egress.length > 0 || !!spec.brokers.proving?.allow.length || outbound.length > 0;
  const sendsWhy = [
    sendingTools.length ? sendingTools.join(", ") : "",
    spec.egress.length ? "sites" : "",
    spec.brokers.proving?.allow.length ? "proving stacks" : "",
    outbound.join(", "),
  ].filter(Boolean).join(", ");

  const setState = (b: CatalogueBroker, tool: string, state: ToolState) =>
    update((s) => ({ ...s, brokers: { ...s.brokers, [b.name]: withTool(s.brokers[b.name], b, tool, state) } }));
  const setGrant = (name: string, g: Partial<BrokerGrant>) =>
    update((s) => ({ ...s, brokers: { ...s.brokers, [name]: { ...s.brokers[name], ...g } } }));

  function addBroker(b: CatalogueBroker) {
    const g: BrokerGrant = { allow: [], approve: [] };
    if (b.scope === "containers") g.containers = ["*"];
    if (b.scope === "services") g.services = b.name === "egress" ? [] : ["*"];
    update((s) => ({ ...s, brokers: { ...s.brokers, [b.name]: g } }));
    setAdding(false);
  }

  function addSite() {
    const host = site.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/.*$/, "");
    if (host && !spec.egress.includes(host)) update((s) => ({ ...s, egress: [...s.egress, host] }));
    setSite("");
  }

  return (
    <div className={styles.cols}>
      <Card className={cx(styles.card, styles.wide)}>
        <h2>Server tools</h2>
        <p className={styles.muted}>
          Each call to a tool set to <i>Ask each time</i> waits for Allow on the run page or in Discord.
        </p>
        {shown.length === 0 && <p className={styles.muted}>None yet.</p>}
        {shown.map((name) => {
          const b = byName[name];
          const g = spec.brokers[name];
          const o = orig.brokers[name];
          return (
            <div key={name} className={styles.broker}>
              <div className={styles.brokerHead}>
                <span>{b.title}</span>
                <BrokerScope b={b} g={g} o={o} set={(x) => setGrant(name, x)} />
              </div>
              {b.tools.map((tool) => {
                const state = toolState(g, tool);
                const always = b.writeTools.includes(tool);
                const privateRead = b.sensitiveTools.includes(tool);
                // A request to any URL can carry what a free private read returned.
                const outboundWhy =
                  b.outboundTools.includes(tool) && freeSensitive.length
                    ? "Can send requests anywhere, and this agent reads private things without asking."
                    : null;
                const allowedWhy =
                  outboundWhy ??
                  (always
                    ? "Changes the server, so every call waits for a person."
                    : privateRead && sends
                      ? `Reads private things, and this agent can send them out (${sendsWhy}). Turn those off first.`
                      : null);
                const askWhy =
                  outboundWhy ??
                  (!spec.sessions ? "Needs conversations (General): a person answers on the conversation's page." : null);
                return (
                  <div key={tool} className={cx(styles.toolRow, state !== toolState(o, tool) && styles.changed)}>
                    <span className={styles.mono}>{tool}</span>
                    <StateSelect value={state} allowedWhy={state === "allowed" ? null : allowedWhy}
                      askWhy={state === "ask" ? null : askWhy} onChange={(v) => setState(b, tool, v)} />
                  </div>
                );
              })}
            </div>
          );
        })}
        <div className={styles.addWrap}>
          <Button variant="secondary" disabled={!missing.length} onClick={() => setAdding(!adding)}>
            <PlusIcon size={13} /> Add
          </Button>
          {adding && (
            <div className={styles.menu} role="menu">
              <div className={styles.menuHead}>Not yet granted</div>
              {missing.map((b) => {
                const why = b.name === "proving" && freeSensitive.length
                  ? `Can't sit with ${freeSensitive.join(", ")} allowed without asking`
                  : null;
                return (
                  <button key={b.name} type="button" role="menuitem" className={styles.menuItem} disabled={!!why}
                    onClick={() => addBroker(b)}>
                    {b.title}
                    <span className={styles.menuSub}>{why ?? b.description}</span>
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </Card>

      <div className={styles.side}>
        <Card className={styles.card}>
          <h2>Built-in tools</h2>
          {freeSensitive.length > 0 && cat.sendingTools.some((t) => !spec.tools.includes(t)) && (
            <p className={styles.muted}>
              Tools that can send data out are off while server tools that read private data (logs, metrics,
              container details) are allowed without asking.
            </p>
          )}
          <div className={styles.list}>
            {cat.builtinTools.map((t) => {
              const blocked = cat.sendingTools.includes(t) && freeSensitive.length > 0 && !spec.tools.includes(t);
              return (
                <div key={t} className={cx(styles.listRow, spec.tools.includes(t) !== orig.tools.includes(t) && styles.changed)}>
                  <Check checked={spec.tools.includes(t)} disabled={blocked}
                    title={blocked ? `Can't sit with ${freeSensitive.join(", ")} allowed without asking` : undefined}
                    onChange={(v) => update((s) => ({ ...s, tools: cat.builtinTools.filter((x) => (x === t ? v : s.tools.includes(x))).concat(s.tools.filter((x) => !cat.builtinTools.includes(x))) }))}>
                    <span className={styles.mono}>{t}</span>
                  </Check>
                </div>
              );
            })}
          </div>
        </Card>
        <Card className={styles.card}>
          <h2>Sites</h2>
          <p className={styles.muted}>Reachable without asking, subdomains included.</p>
          <div className={styles.list}>
            {spec.egress.length === 0 && <p className={styles.muted}>Only the Claude API.</p>}
            {spec.egress.map((h) => (
              <div key={h} className={cx(styles.listRow, !orig.egress.includes(h) && styles.changed)}>
                <span className={styles.mono}>{h}</span>
                <button type="button" className={styles.linkBtn} onClick={() => update((s) => ({ ...s, egress: s.egress.filter((x) => x !== h) }))}>
                  Remove
                </button>
              </div>
            ))}
          </div>
          <form className={styles.addRow} onSubmit={(e) => { e.preventDefault(); addSite(); }}>
            <input className="input" placeholder={freeSensitive.length ? "Not while private reads are allowed" : "Add a site"} value={site}
              disabled={freeSensitive.length > 0} onChange={(e) => setSite(e.target.value)} />
          </form>
        </Card>
      </div>
    </div>
  );
}

function BrokerScope({ b, g, o, set }: { b: CatalogueBroker; g: BrokerGrant; o?: BrokerGrant; set: (g: Partial<BrokerGrant>) => void }) {
  const list = (key: "containers" | "services" | "metrics" | "agents", label: string) => (
    <label className={cx(styles.scope, !same(g[key] ?? [], o?.[key] ?? []) && styles.scopeChanged)}>
      {label}
      <input className="input" value={(g[key] ?? []).join(", ")} placeholder={key === "agents" ? "assistant" : '"*" for all'}
        onChange={(e) => set({ [key]: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })} />
    </label>
  );
  const num = (key: "max_stacks" | "ttl_days" | "max_hours" | "log_lines", label: string, dflt: number) => (
    <label className={cx(styles.scope, (g[key] ?? null) !== (o?.[key] ?? null) && styles.scopeChanged)}>
      {label}
      <input className={cx("input", styles.num)} type="number" min={1} value={g[key] ?? ""} placeholder={String(dflt)}
        onChange={(e) => set({ [key]: e.target.value === "" ? undefined : Number(e.target.value) })} />
    </label>
  );
  if (b.name === "egress") return (
    <span className={styles.scopes}>
      <label className={cx(styles.scope, !same(g.services ?? [], o?.services ?? []) && styles.scopeChanged)}>
        Services (names or * for all managed)
        <input className="input" defaultValue={(g.services ?? []).join(", ")} placeholder="egress-test or *"
          onChange={(e) => set({ services: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })} />
      </label>
    </span>
  );
  if (b.name === "docker") return <span className={styles.scopes}>{list("containers", "Containers")}{num("log_lines", "Log lines", 300)}</span>;
  if (b.name === "signoz")
    return <span className={styles.scopes}>{list("services", "Services")}{list("metrics", "Metrics")}{num("max_hours", "Hours back", 24)}</span>;
  if (b.name === "proving") return <span className={styles.scopes}>{num("max_stacks", "Stacks", 3)}{num("ttl_days", "Days", 7)}</span>;
  if (b.name === "agents") return <span className={styles.scopes}>{list("agents", "Agents it may start")}</span>;
  if (b.name === "vikunja") return (
    <span className={styles.scopes}>
      <label className={cx(styles.scope, !same(g.projects ?? [], o?.projects ?? []) && styles.scopeChanged)}>
        Project ids
        <input className="input" defaultValue={(g.projects ?? []).join(", ")} placeholder="7, 8"
          onChange={(e) => set({ projects: e.target.value.split(",").map((x) => Number(x.trim())).filter((n) => Number.isInteger(n) && n > 0) })} />
      </label>
    </span>
  );
  return <span className={styles.muted}>{b.description}</span>;
}

function StateSelect({ value, allowedWhy, askWhy, onChange }: {
  value: ToolState; allowedWhy: string | null; askWhy: string | null; onChange: (v: ToolState) => void;
}) {
  return (
    <select className={cx("input", styles.select, styles.stateSelect)} value={value}
      title={[allowedWhy && `Allowed: ${allowedWhy}`, askWhy && `Ask each time: ${askWhy}`].filter(Boolean).join("\n") || undefined}
      onChange={(e) => onChange(e.target.value as ToolState)}>
      <option value="off">Off</option>
      <option value="allowed" disabled={!!allowedWhy}>
        {allowedWhy ? `Allowed (unavailable: ${allowedWhy})` : "Allowed"}
      </option>
      <option value="ask" disabled={!!askWhy}>
        {askWhy ? `Ask each time (unavailable: ${askWhy})` : "Ask each time"}
      </option>
    </select>
  );
}

// ── Limits & triggers ───────────────────────────────────────────────────

function LimitsTab({ def, spec, update, goRouting }: {
  def: AgentDefinition; spec: AgentSpec; update: (f: (s: AgentSpec) => AgentSpec) => void; goRouting: () => void;
}) {
  const o = def.spec;
  const d = def.defaults;
  const hasBrokers = Object.values(spec.brokers).some((g) => g.allow.length);
  return (
    <div className={styles.cols2}>
      <Card className={styles.card}>
        <h2>Limits</h2>
        {LIMITS.map(([key, label, unit]) => (
          <Field key={key} label={label} changed={(spec.limits[key] ?? null) !== (o.limits[key] ?? null)}>
            <span className={styles.inline}>
              <input className={cx("input", styles.num)} value={spec.limits[key] ?? ""} placeholder={d[key] != null ? String(d[key]) : ""}
                inputMode={key === "memory" ? "text" : "decimal"}
                onChange={(e) => {
                  const raw = e.target.value.trim();
                  const v = raw === "" ? null : key === "memory" ? raw : Number(raw);
                  update((s) => ({ ...s, limits: { ...s.limits, [key]: v } }));
                }} />
              {unit && <span className={styles.muted}>{unit}</span>}
            </span>
          </Field>
        ))}
        <p className={styles.muted}>
          Empty fields use defaults.yaml{Object.keys(d).length ? `: ${Object.entries(d).map(([k, v]) => `${k.replace(/_/g, " ")} ${v}`).join(", ")}` : ""}.
        </p>
      </Card>
      <Card className={styles.card}>
        <h2>What starts it</h2>
        <div className={styles.list}>
          <div className={cx(styles.listRow, spec.manual !== o.manual && styles.changed)}>
            <Check checked={spec.manual}
              onChange={(v) => update((s) => ({ ...s, manual: v, sessions: v && s.sessions, directApply: v && s.directApply, routing: v ? s.routing : null }))}>
              Run button and Ask box on the dashboard
            </Check>
          </div>
          <div className={cx(styles.listRow, styles.stack, !!spec.routing !== !!o.routing && styles.changed)}>
            <Check checked={!!spec.routing} disabled={!spec.manual}
              onChange={(v) => update((s) => ({ ...s, routing: v ? (o.routing ?? { when: "", examples: [] }) : null }))}>
              Mentions of the Discord bot, when the router picks it
            </Check>
            <span className={styles.hint}>
              Set up on the <button type="button" className={styles.linkBtn} onClick={goRouting}>Routing tab</button>.
            </span>
          </div>
          <div className={cx(styles.listRow, styles.stack)}>
            <Check checked={spec.vikunja} disabled onChange={() => undefined}>
              Vikunja cards
            </Check>
            <span className={styles.hint}>
              {hasBrokers
                ? "Not available: agents with server tools can't be started from cards."
                : "Set in agent.yaml (projects, buckets, verdicts) through a pull request."}
            </span>
          </div>
        </div>
      </Card>
    </div>
  );
}

// ── Routing ─────────────────────────────────────────────────────────────

function RoutingTab({ orig, spec, update }: { orig: AgentSpec; spec: AgentSpec; update: (f: (s: AgentSpec) => AgentSpec) => void }) {
  const [example, setExample] = useState("");
  if (!spec.routing) {
    return (
      <Card className={styles.card}>
        <h2>Routing</h2>
        <p className={styles.muted}>
          Mentions of the Discord bot aren't routed to this agent.{" "}
          {spec.manual ? (
            <button type="button" className={styles.linkBtn} onClick={() => update((s) => ({ ...s, routing: { when: "", examples: [] } }))}>
              Route them here
            </button>
          ) : "It needs the Run button first (Limits & triggers)."}
        </p>
      </Card>
    );
  }
  const r = spec.routing;
  const o = orig.routing;
  const setR = (x: Partial<typeof r>) => update((s) => ({ ...s, routing: { ...r, ...x } }));
  return (
    <div className={styles.cols}>
      <Card className={cx(styles.card, styles.wide)}>
        <h2>When the router should pick it</h2>
        <p className={styles.muted}>
          Read by the Discord bot's router to choose between agents. {r.when.length} of {ROUTING_MAX} characters.
        </p>
        <textarea className={cx("input", styles.textarea, r.when !== (o?.when ?? "") && styles.changedInput)} rows={9} maxLength={ROUTING_MAX}
          value={r.when} onChange={(e) => setR({ when: e.target.value })} />
      </Card>
      <div className={styles.side}>
        <Card className={styles.card}>
          <h2>Example requests</h2>
          <p className={styles.muted}>{r.examples.length} of 20</p>
          <div className={styles.list}>
            {r.examples.map((e, i) => (
              <div key={`${i}-${e}`} className={cx(styles.listRow, !(o?.examples ?? []).includes(e) && styles.changed)}>
                <span>{e}</span>
                <button type="button" className={styles.linkBtn} onClick={() => setR({ examples: r.examples.filter((_, j) => j !== i) })}>
                  Remove
                </button>
              </div>
            ))}
          </div>
          <form className={styles.addRow} onSubmit={(ev) => {
            ev.preventDefault();
            if (example.trim() && r.examples.length < 20) setR({ examples: [...r.examples, example.trim()] });
            setExample("");
          }}>
            <input className="input" placeholder="Add an example" value={example} disabled={r.examples.length >= 20}
              onChange={(e) => setExample(e.target.value)} />
          </form>
          <p className={styles.muted}>
            After changing these, score the router again: <span className={styles.mono}>python -m dispatcher.router_eval</span>.
          </p>
        </Card>
      </div>
    </div>
  );
}

// ── History ─────────────────────────────────────────────────────────────

function HistoryTab({ name }: { name: string }) {
  const [commits, setCommits] = useState<AgentCommit[] | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [patch, setPatch] = useState<string | null>(null);
  useEffect(() => {
    api.agentHistory(name).then((r) => setCommits(r.commits)).catch(() => setCommits([]));
  }, [name]);
  async function show(c: string) {
    if (open === c) {
      setOpen(null);
      return;
    }
    setOpen(c);
    setPatch(null);
    setPatch((await api.agentHistoryDiff(name, c)).patch);
  }
  return (
    <Card className={styles.card}>
      <h2>Changes to this agent</h2>
      <p className={styles.muted}>
        Commits touching <span className={styles.mono}>claude-dispatcher/agents/{name}/</span> on the server's checkout.
      </p>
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

function ReviewView({ name, def, spec, review, session, onBack, onSaved }: {
  name: string; def: AgentDefinition; spec: AgentSpec; review: AgentPreview; session: string | null;
  onBack: () => void; onSaved: (r: AgentSaveResult) => void;
}) {
  const defaultMessage = useMemo(() => suggestMessage(name, review), [name, review]);
  const [message, setMessage] = useState(defaultMessage);
  const [mode, setMode] = useState<"server" | "pr">("server");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const yamlDiff = review.diffs.filter((d) => d.file === "agent.yaml");
  const other = review.diffs.filter((d) => d.file !== "agent.yaml");

  async function save() {
    setBusy(true);
    setError(null);
    try {
      onSaved(await api.agentSave(name, { spec, version: def.version, sha256: review.sha256, message, mode }));
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={views.page}>
      <Crumbs name={name} extra="Review changes" />
      <div className={views.pageHead}>
        <div>
          <h1>Review changes</h1>
          <p className={views.pageSub}>
            {review.ok ? "The dispatcher loads this version without errors." : "The dispatcher wouldn't load this version."}
            {session && " From a conversation's changes."}
          </p>
        </div>
      </div>
      {!review.ok && <p className={styles.errorNote}>{review.error}</p>}
      <div className={styles.reviewCol}>
        <Card className={styles.card}>
          <h2>Permission changes</h2>
          {review.permissions.length === 0 ? (
            <p className={styles.muted}>{review.ok ? "None: it may do the same things as before." : "Fix the problem above first."}</p>
          ) : (
            <table className={styles.table}>
              <thead>
                <tr><th className={styles.signCol} /><th>Permission</th><th>Before</th><th>After</th></tr>
              </thead>
              <tbody>
                {review.permissions.map((p) => (
                  <tr key={p.key}>
                    <td className={cx(styles.mono, p.change === "added" ? styles.plus : p.change === "removed" ? styles.minus : styles.muted)}>
                      {p.change === "added" ? "+" : p.change === "removed" ? "−" : "~"}
                    </td>
                    <td className={styles.mono}>{p.key}</td>
                    <td className={styles.muted}>{p.before ?? "Off"}</td>
                    <td>{p.after ?? "Off"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {other.length > 0 && (
            <p className={styles.muted}>
              Other files:{" "}
              {other.map((d) => (
                <span key={d.file} className={styles.mono}>
                  {d.file} <span className={styles.plus}>+{d.added}</span> <span className={styles.minus}>−{d.removed}</span>{" "}
                </span>
              ))}
            </p>
          )}
        </Card>

        <Card className={styles.card}>
          {yamlDiff.length + other.length === 0 ? (
            <p className={styles.muted}>Nothing changes in the files.</p>
          ) : (
            <Diff diff={[...yamlDiff, ...other].map((d) => d.patch).join("")} title="The change" />
          )}
        </Card>

        <Card className={styles.card}>
          <h2>Save</h2>
          <label className={styles.label} htmlFor="commit-message">Commit message</label>
          <textarea id="commit-message" className={cx("input", styles.textarea)} rows={4} value={message}
            onChange={(e) => setMessage(e.target.value)} />
          <div className={styles.modes}>
            <label className={styles.mode}>
              <input type="radio" name="mode" checked={mode === "server"} onChange={() => setMode("server")} />
              <span>
                <b>Commit to the server</b>
                <span className={styles.muted}>Commits on the server's checkout and reloads the dispatcher. A run of this agent that's in progress can't use server tools until its next reply.</span>
              </span>
            </label>
            <label className={styles.mode}>
              <input type="radio" name="mode" checked={mode === "pr"} onChange={() => setMode("pr")} />
              <span>
                <b>Open a pull request</b>
                <span className={styles.muted}>A draft pull request on GitHub. Takes effect once merged and pulled.</span>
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

function suggestMessage(name: string, review: AgentPreview): string {
  const added = review.permissions.filter((p) => p.change === "added").map((p) => p.key);
  const removed = review.permissions.filter((p) => p.change === "removed").map((p) => p.key);
  const parts = [];
  if (added.length) parts.push(`allow ${added.slice(0, 2).join(", ")}${added.length > 2 ? ", …" : ""}`);
  if (removed.length) parts.push(`drop ${removed.slice(0, 2).join(", ")}${removed.length > 2 ? ", …" : ""}`);
  if (!parts.length) parts.push(review.diffs.map((d) => d.file).join(" and ") || "update");
  return `Agents: ${name}: ${parts.join("; ")}`;
}

function SavedView({ name, result, onDone }: { name: string; result: AgentSaveResult; onDone: () => void }) {
  const navigate = useNavigate();
  const reloadOk = result.reload && !result.reload.error;
  return (
    <div className={views.page}>
      <Crumbs name={name} extra="Saved" />
      <h1>{result.mode === "pr" ? "Pull request opened" : "Saved"}</h1>
      <Card className={styles.card}>
        {result.mode === "pr" && result.pullRequest ? (
          <p>
            <a href={result.pullRequest.url} target="_blank" rel="noopener noreferrer">Pull request #{result.pullRequest.number}</a>{" "}
            is open as a draft. Nothing changes on the server until it's merged and pulled.
          </p>
        ) : (
          <>
            <p>
              Committed on the server's checkout as <span className={styles.mono}>{result.commit?.slice(0, 12)}</span>.{" "}
              {reloadOk
                ? "The dispatcher has reloaded its agents: the next run uses the new version."
                : `The dispatcher didn't reload (${result.reload?.error ?? "unknown"}): restart it to use the new version.`}
            </p>
            {reloadOk && result.reload?.brokers && !result.reload.brokers.ok && (
              <p className={styles.errorNote}>The brokers didn't reload ({result.reload.brokers.detail}): restart them before the next run.</p>
            )}
          </>
        )}
        <div className={styles.saveRow}>
          <Button variant="ghost" onClick={() => navigate("/agents")}>Back to agents</Button>
          <Button variant="secondary" onClick={onDone}>Keep editing</Button>
        </div>
      </Card>
    </div>
  );
}

/** The "New agent" dialog on the Agents page: a name, then the editor. */
