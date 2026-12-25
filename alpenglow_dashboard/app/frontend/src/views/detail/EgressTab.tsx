import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowClockwiseIcon, CheckIcon, PlusIcon } from "@phosphor-icons/react";
import { api, ApiError, type EgressEdit, type EgressMember, type WebMode } from "../../api/client";
import { Button } from "../../components";
import { useToast } from "../../store/toast";
import css from "./EgressTab.module.css";

const modes: [WebMode, string, string][] = [
  ["watch", "Watch", "Allow named web traffic and record destinations."],
  ["listed", "Listed", "Only allow listed sites and their subdomains."],
  ["none", "None", "Block all public web connections."],
];

function message(e: unknown) {
  return e instanceof ApiError ? e.detail : String(e);
}

export function EgressTab({ serviceId }: { serviceId: string }) {
  const toast = useToast();
  const [members, setMembers] = useState<EgressMember[]>();
  const [selected, select] = useState("");
  const [site, setSite] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const load = useCallback(async () => {
    const key = ++seq.current;
    try {
      const data = await api.egress(serviceId);
      if (key !== seq.current) return;
      setMembers(data.services);
      setError("");
    } catch (e) {
      if (key === seq.current) setError(message(e));
    }
  }, [serviceId]);
  useEffect(() => {
    void load();
    return () => { seq.current++; };
  }, [load]);
  const member = members?.find(m => m.name === selected) ?? members?.find(m => m.policy)
    ?? members?.find(m => m.name === serviceId) ?? members?.[0];
  const policy = member?.policy;

  async function change(edit: EgressEdit) {
    if (busy || !member) return;
    const name = member.name;
    const membership = edit.op === "enroll" || edit.op === "detach";
    const question = edit.op === "detach" ? "Remove gateway filtering and its site list? This recreates " + name + " with direct networking."
      : edit.op === "enroll" ? "Recreate " + name + " in Watch mode? Only named public HTTP and HTTPS will be allowed."
      : edit.op === "set_mode" ? "Switch " + name + " to " + edit.mode + " for new connections?"
      : edit.op === "remove_site" ? "Remove " + edit.site + " from the allowed sites for " + name + "?"
      : "";
    if (question && !window.confirm(question)) return;
    select(name);
    seq.current++;
    setBusy(true);
    setError("");
    try {
      const result = await api.changeEgress(serviceId, name, edit);
      if (edit.op === "add_site") setSite("");
      toast(result.warning || (membership ? "Updated networking for " : "Updated policy for ") + name);
      await load();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  const candidate = site.trim().toLowerCase().replace(/\.$/, "");
  const covered = (host: string) => policy?.sites.some(s => host === s || host.endsWith("." + s));
  return (
    <section className={css.wrap} aria-label="Internet access" aria-busy={busy}>
      <div className={css.row}>
        <h3>Internet access</h3>
        {members && members.length > 1 && <label>Compose service{" "}
          <select className="input" value={member?.name} disabled={busy} onChange={e => {
            select(e.target.value); setSite(""); setError("");
          }}>{members.map(m => <option key={m.name} value={m.name}>{m.name}</option>)}</select>
        </label>}
        <Button disabled={busy} onClick={() => void load()}><ArrowClockwiseIcon /> Refresh</Button>
      </div>
      {error && <div className={css.error} role="alert">{error}</div>}
      {!members && !error && <p>Loading egress settings…</p>}
      {members?.length === 0 && <p>No Compose services found.</p>}
      {member && !policy && <div className={css.panel}>
        <h3>Unmanaged</h3>
        <p>{member.name} uses its existing networks. {member.membershipReason ||
          "Start in Watch mode to learn which public sites it needs. This updates Compose and briefly recreates the running container."}</p>
        {!member.membershipReason && <Button variant="primary" disabled={busy}
          onClick={() => void change({op: "enroll", confirm: true})}>{busy ? "Updating…" : "Enable Watch mode"}</Button>}
      </div>}
      {member && policy && <>
        <div className={css.panel}>
          <div className={css.row}><h3>Gateway mode</h3><code>{policy.subnet}</code></div>
          <div className={css.modes}>
            {modes.map(([value, label, help]) => <button key={value} type="button" disabled={busy}
              aria-pressed={policy.mode === value} onClick={() => {
                if (policy.mode !== value) void change({op: "set_mode", mode: value});
              }}>
              <strong>{label}{policy.mode === value && <CheckIcon weight="bold" />}</strong>
              <span>{help}</span>
            </button>)}
          </div>
          <p>Changes apply to new connections. Other public ports are blocked in every mode. Private networks and DNS stay available.</p>
        </div>
        <div className={css.panel}>
          <div className={css.row}><h3>Allowed sites</h3><span>{policy.sites.length} saved</span></div>
          <p>Each entry includes subdomains. {policy.mode !== "listed" ? "This list takes effect in Listed mode."
            : policy.sites.length ? "" : "The empty list blocks all public web traffic."}</p>
          <form className={css.row} onSubmit={e => {
            e.preventDefault();
            if (candidate && !covered(candidate)) void change({op: "add_site", site: candidate});
          }}>
            <input className="input" aria-label="Domain name" value={site} placeholder="example.com" disabled={busy}
              maxLength={253} onChange={e => setSite(e.target.value)} />
            <Button variant="primary" type="submit" disabled={busy || !candidate || covered(candidate)}><PlusIcon /> Add site</Button>
          </form>
          {candidate && covered(candidate) && <p>Already covered by this list.</p>}
          {policy.sites.map(host => <div className={css.line} key={host}><code>{host}</code>
            <Button variant="ghost" disabled={busy} onClick={() => void change({op: "remove_site", site: host})}>Remove</Button></div>)}
        </div>
        <div className={css.panel}>
          <h3>Observed destinations</h3>
          <p>{policy.observed.total ? "Most recent successful Watch connections, up to 100 sites." : "No sites recorded in Watch mode yet."}</p>
          {Object.entries(policy.observed.recent).map(([host, info]) => <div className={css.line} key={host}>
            <div><code>{host}</code><p>{info.count} {info.count === 1 ? "connection" : "connections"} · {new Date(info.last).toLocaleString()}</p></div>
            {covered(host) ? <span>Listed</span> : <Button disabled={busy} onClick={() => void change({op: "add_site", site: host})}>Add to list</Button>}
          </div>)}
        </div>
        {!member.membershipReason && <div className={css.row}><span>Return to direct networking</span>
          <Button disabled={busy} onClick={() => void change({op: "detach", confirm: true})}>Remove from gateway</Button>
        </div>}
      </>}
    </section>
  );
}
