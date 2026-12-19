/* A stack's Settings tab: each service's memory and CPUs, when it expires,
 * and its links to real services. Limits and the expiry are applied
 * together with Apply; a link is made, allowed or revoked at once. */

import { useEffect, useMemo, useState } from "react";
import { ApiError, api } from "../../api/client";
import type { ProvingLink, ProvingLinkable, ProvingStack } from "../../api/types";
import { Button, Card } from "../../components";
import { useToast } from "../../store/toast";
import css from "./proving.module.css";
import rs from "./rules.module.css";
import { Suggest } from "./Suggest";

const errText = (e: unknown) => (e instanceof ApiError ? e.detail : String(e));

/** "512m", "1.5g", "2048k" or plain bytes → bytes; null if it isn't one. */
export function parseSize(raw: string): number | null {
  const m = /^\s*(\d+(?:\.\d+)?)\s*([kmg]?)b?\s*$/i.exec(raw);
  if (!m) return null;
  const mult = { "": 1, k: 1024, m: 1024 ** 2, g: 1024 ** 3 }[m[2].toLowerCase() as "" | "k" | "m" | "g"];
  return Math.round(Number(m[1]) * mult);
}

/** Bytes → "512m" or "1.5g". */
export function sizeText(n: number | null | undefined): string {
  if (!n) return "";
  const g = Math.round((n / 1024 ** 3) * 10) / 10;
  if (g >= 1 && Math.abs(g * 1024 ** 3 - n) < 1024 ** 2) return `${g}g`;
  return `${Math.round(n / 1024 ** 2)}m`;
}

/** A unix time as the value of a date input, in local time. */
function dayOf(unix: number): string {
  const d = new Date(unix * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** The same time of day as `unix`, on `day`. */
function onDay(unix: number, day: string): number {
  const d = new Date(unix * 1000);
  const [y, m, dd] = day.split("-").map(Number);
  d.setFullYear(y, m - 1, dd);
  return Math.floor(d.getTime() / 1000);
}

const shortDate = (unix: number) =>
  new Date(unix * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });

type Row = { memory: string; cpus: string };

export function SettingsTab({ stack, links, onChange }: { stack: ProvingStack; links: ProvingLink[]; onChange: () => void }) {
  const toast = useToast();
  const start = useMemo(
    () => Object.fromEntries(stack.services.map((s) => [s.name, { memory: sizeText(s.memory), cpus: s.cpus != null ? String(s.cpus) : "" }])),
    [stack.services],
  ) as Record<string, Row>;
  const [rows, setRows] = useState<Record<string, Row>>(start);
  const [day, setDay] = useState(dayOf(stack.expires));
  const [busy, setBusy] = useState(false);
  // Fresh values after an apply (or a change elsewhere), unless mid-edit.
  const startKey = JSON.stringify(start);
  useEffect(() => setRows(start), [startKey]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => setDay(dayOf(stack.expires)), [stack.expires]);

  const changedSvcs = stack.services.filter((s) => {
    const r = rows[s.name];
    return r && (r.memory !== start[s.name].memory || r.cpus !== start[s.name].cpus);
  });
  const expiryChanged = day !== dayOf(stack.expires);
  const changes = changedSvcs.length + (expiryChanged ? 1 : 0);
  const bad = changedSvcs.filter((s) => parseSize(rows[s.name].memory) == null || !(Number(rows[s.name].cpus) > 0));

  async function apply() {
    setBusy(true);
    try {
      if (expiryChanged) {
        const r = await api.provingSetExpiry(stack.name, onDay(stack.expires, day));
        toast(`${stack.name} now expires ${shortDate(r.expires)}`);
      }
      if (changedSvcs.length) {
        const services = Object.fromEntries(
          changedSvcs.map((s) => [s.name, { memory: parseSize(rows[s.name].memory)!, cpus: Number(rows[s.name].cpus) }]),
        );
        const r = await api.provingSetLimits(stack.name, services);
        toast(r.detail ?? "Limits applied.");
      }
    } catch (e) {
      toast(errText(e));
    } finally {
      setBusy(false);
      onChange();
    }
  }

  return (
    <>
      <div className={css.settingsBar}>
        <Button variant="ghost" disabled={!changes || busy} onClick={() => { setRows(start); setDay(dayOf(stack.expires)); }}>
          Discard
        </Button>
        <Button variant="primary" disabled={!changes || busy || bad.length > 0 || !!stack.working} onClick={() => void apply()}>
          {busy ? "Applying…" : changes ? `Apply (${changes})` : "No changes"}
        </Button>
      </div>
      {bad.length > 0 && (
        <p className={css.warn}>Memory is a size like 512m or 1.5g, and CPUs a number above 0 ({bad.map((s) => s.name).join(", ")}).</p>
      )}
      <div className={css.settingsGrid}>
        <Card className={css.settingsCard}>
          <h2>Services</h2>
          <table className={css.table}>
            <thead>
              <tr><th>Service</th><th>Memory</th><th>CPUs</th><th>State</th></tr>
            </thead>
            <tbody>
              {stack.services.map((s) => {
                const r = rows[s.name] ?? start[s.name];
                const set = (p: Partial<Row>) => setRows((x) => ({ ...x, [s.name]: { ...r, ...p } }));
                return (
                  <tr key={s.name}>
                    <td>
                      <span className={css.mono}>{s.name}</span> {s.url && <span className="tag tag-outline">routed</span>}
                    </td>
                    <td>
                      <input className={`input ${rs.small} ${r.memory !== start[s.name].memory ? css.inputChanged : ""}`} value={r.memory}
                        aria-label={`${s.name} memory`} onChange={(e) => set({ memory: e.target.value.trim() })} />
                    </td>
                    <td>
                      <input className={`input ${rs.small} ${r.cpus !== start[s.name].cpus ? css.inputChanged : ""}`} value={r.cpus}
                        inputMode="decimal" aria-label={`${s.name} CPUs`} onChange={(e) => set({ cpus: e.target.value.trim() })} />
                    </td>
                    <td className={css.dim}>
                      {s.state}
                      {s.oomKilled && " · out of memory"}
                      {s.restarts > 0 && ` · ${s.restarts} restarts`}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </Card>
        <div className={css.settingsSide}>
          <Card className={css.settingsCard}>
            <h2>Expiry</h2>
            <div className={rs.row}>
              <input type="date" className={`input ${expiryChanged ? css.inputChanged : ""}`} value={day} aria-label="Expires on"
                onChange={(e) => e.target.value && setDay(e.target.value)} />
              {expiryChanged && <span className={rs.was}>was {shortDate(stack.expires)}</span>}
            </div>
          </Card>
          <LinksCard stack={stack} links={links} onChange={onChange} />
        </div>
      </div>
    </>
  );
}

const LINK_STATE: Record<string, { label: string; cls: string }> = {
  waiting: { label: "Requested", cls: "tAsk" },
  allowed: { label: "Allowed", cls: "tOpen" },
  blocked: { label: "Blocked", cls: "tOk" },
};

function LinksCard({ stack, links, onChange }: { stack: ProvingStack; links: ProvingLink[]; onChange: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [linkable, setLinkable] = useState<ProvingLinkable[] | null>(null);
  const [pick, setPick] = useState<ProvingLinkable | null>(null);
  const [port, setPort] = useState("");
  const [other, setOther] = useState(false);

  useEffect(() => {
    api.provingLinkable(stack.name).then((r) => setLinkable(r.services)).catch(() => setLinkable([]));
  }, [stack.name]);

  const items = useMemo(
    () =>
      (linkable ?? []).map((l) => ({
        key: l.container,
        label: l.container,
        sub: l.host ?? (l.running ? undefined : "not running"),
        right: l.port != null ? `:${l.port}` : l.ports.length ? `${l.ports.length} ports` : "",
      })),
    [linkable],
  );

  async function run(f: () => Promise<{ detail?: string; ok?: boolean }>, done: string) {
    setBusy(true);
    try {
      const r = await f();
      toast(r.detail ?? done);
    } catch (e) {
      toast(errText(e));
    } finally {
      setBusy(false);
      onChange();
    }
  }

  function choose(container: string) {
    const l = linkable?.find((x) => x.container === container) ?? null;
    setPick(l);
    setPort(l?.port != null ? String(l.port) : "");
    setOther(l != null && l.port == null);
  }

  const portNum = Number(port);
  return (
    <Card className={css.settingsCard}>
      <h2>Links</h2>
      {links.length > 0 && (
        <table className={css.table}>
          <tbody>
            {links.map((l) => {
              const st = LINK_STATE[l.state] ?? { label: l.state, cls: "tFixed" };
              return (
                <tr key={l.id}>
                  <td>
                    <span className={css.mono}>{l.detail.target}</span>
                    {l.detail.reason && <div className={css.dim}>“{l.detail.reason}”</div>}
                    {l.detail.guarded && <div className={css.linkWarn}>Goes around Caddy's login</div>}
                  </td>
                  <td className={css.mono}>:{l.detail.port}</td>
                  <td><span className={`${css.tone} ${css[st.cls]}`}>{st.label}</span></td>
                  <td className={css.linkBtns}>
                    {l.state === "allowed" ? (
                      <Button variant="ghost" disabled={busy} onClick={() => void run(() => api.provingLinkAnswer(l.id, false), "Revoked.")}>
                        Revoke
                      </Button>
                    ) : (
                      <>
                        <Button variant="ghost" disabled={busy} onClick={() => void run(() => api.provingLinkAnswer(l.id, true), "Linked.")}>
                          Allow
                        </Button>
                        {l.state === "waiting" && (
                          <Button variant="ghost" disabled={busy} onClick={() => void run(() => api.provingLinkAnswer(l.id, false), "Blocked.")}>
                            Deny
                          </Button>
                        )}
                      </>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {pick ? (
        <div className={css.linkPick}>
          <span className={css.mono}>{pick.container}</span>
          {other || pick.port == null ? (
            <>
              <input className={`input ${rs.small}`} value={port} placeholder="port" inputMode="numeric" list="link-ports"
                aria-label="Port" onChange={(e) => setPort(e.target.value.trim())} />
              <datalist id="link-ports">
                {pick.ports.map((p) => <option key={p} value={p} />)}
              </datalist>
            </>
          ) : (
            <span className={css.mono}>:{pick.port}</span>
          )}
          <Button variant="primary" disabled={busy || !(portNum > 0 && portNum < 65536)}
            onClick={() => void run(() => api.provingAddLink(stack.name, pick.container, portNum), "Linked.").then(() => setPick(null))}>
            Link
          </Button>
          <Button variant="ghost" onClick={() => setPick(null)}>Cancel</Button>
          {pick.guarded && <div className={css.linkWarn}>Caddy puts a login in front of this service. A link goes around it.</div>}
        </div>
      ) : (
        <Suggest items={items} onPick={choose} placeholder={linkable == null ? "Loading services…" : "Link a service…"}
          showAllOnFocus ariaLabel="Link a service" />
      )}
      <p className={css.dim}>
        Port comes from the service's Caddy route.{" "}
        {pick && !other && pick.port != null && (
          <button type="button" className={css.textBtn} onClick={() => setOther(true)}>Other port</button>
        )}
      </p>
    </Card>
  );
}
