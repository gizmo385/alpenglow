/* Proving stacks: the throwaway trials at https://<name>.proving.acbc.house
 * (proving/README.md), which run on a Docker daemon of their own.
 *
 *   /proving           every stack, the daemon's health, and the stacks taken
 *                      down whose files are still kept
 *   /proving/:name     one stack: Services, Files, Controls, Logs, Activity
 *
 * Data: GET /api/proving (10s) and /api/proving/stacks/:name (5s), passed
 * through the claude-dispatcher to its brokers, who hold the proving daemon.
 * Restart, +7 days, Take down and Run again are POSTs there; the brokers name
 * the signed-in person in the stack's history. */

import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ArrowClockwiseIcon,
  ArrowSquareOutIcon,
  CheckIcon,
  CopyIcon,
  ClockIcon,
  DownloadSimpleIcon,
  FileCodeIcon,
  FlaskIcon,
  FolderIcon,
  GlobeIcon,
  HourglassIcon,
  LockSimpleIcon,
  PlayIcon,
  RobotIcon,
  ShieldCheckIcon,
  TerminalIcon,
  TerminalWindowIcon,
  TrashIcon,
  WarningIcon,
  XIcon,
} from "@phosphor-icons/react";

import { api, ApiError } from "../api/client";
import { useProving, useProvingStack } from "../api/hooks";
import type {
  ProvingDaemon,
  ProvingEvent,
  ProvingFile,
  ProvingFiles,
  ProvingLink,
  ProvingPast,
  ProvingService,
  ProvingStack as Stack,
} from "../api/types";
import { Button, Card } from "../components";
import { formatBytes, relativeAgo } from "../lib/format";
import { highlight, languageOf } from "../lib/highlight";
import hl from "../lib/highlight.module.css";
import { download, makeZip } from "../lib/zip";
import { useToast } from "../store/toast";
import { AgentLink } from "./agents/bits";
import css from "./proving/proving.module.css";
import views from "./views.module.css";

type Action = "restart" | "extend" | "down" | "run-again" | "delete";

// ── words ────────────────────────────────────────────────────────────────

/** "agent:assistant" → "the assistant", "cli" → "the command line". */
function whoName(who: string | null | undefined): string {
  if (!who) return "someone";
  if (who === "cli") return "the command line";
  if (who === "reaper") return "the reaper";
  if (who.startsWith("agent:")) return `the ${who.slice(6)}`;
  return who.replace(/ \(dashboard\)$/, "");
}

function capital(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}

function Owner({ owner, runId }: { owner: string; runId?: string | null }) {
  if (owner.startsWith("agent:")) {
    return (
      <span className={css.owner}>
        <RobotIcon size={12} /> <AgentLink name={owner.slice(6)}>{capital(owner.slice(6))}</AgentLink>
        {runId && (
          <>
            {" · "}
            <Link to={`/agents/runs/${runId}`}>run</Link>
          </>
        )}
      </span>
    );
  }
  return (
    <span className={css.owner}>
      <TerminalIcon size={12} /> {owner === "cli" ? "Command line" : owner}
    </span>
  );
}

/** Seconds from now → "6d 13h", "4h 10m", "expired". */
function untilText(unix: number): string {
  const secs = unix - Date.now() / 1000;
  if (secs <= 0) return "expired";
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  return d > 0 ? `${d}d ${h}h` : h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function dateText(iso: string | number | null | undefined): string {
  if (iso == null) return "—";
  const d = typeof iso === "number" ? new Date(iso * 1000) : new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function stateText(s: ProvingService): string {
  if (s.state === "running") return s.startedAt ? `up since ${relativeAgo(s.startedAt).replace(" ago", "")}` : "running";
  const why = s.oomKilled ? "out of memory" : s.exitCode != null ? `exit ${s.exitCode}` : "";
  const restarts = s.restarts ? `, ${s.restarts} restart${s.restarts === 1 ? "" : "s"}` : "";
  return `${s.state}${why ? ` (${why})` : ""}${restarts}`;
}

function SvcDot({ state }: { state: string }) {
  const color = state === "running" ? "var(--color-ok)" : state === "restarting" ? "var(--color-busy)" : "var(--color-down)";
  return (
    <span
      className={`status-dot${state === "restarting" ? " busy" : ""}`}
      style={{ width: 8, height: 8, background: color }}
    />
  );
}

function health(s: Stack): { label: string; cls: string } {
  if (s.working) return { label: s.working, cls: css.busy };
  if (s.services.length === 0) return { label: "no containers", cls: css.bad };
  const bad = s.services.filter((x) => x.state !== "running");
  if (bad.length === 0) return { label: `${s.services.length} of ${s.services.length} running`, cls: css.ok };
  const how = bad.some((b) => b.state === "restarting") ? "crash-looping" : "stopped";
  return { label: `${bad.map((b) => b.name).join(", ")} ${how}`, cls: css.bad };
}

function errText(e: unknown, fallback: string): string {
  return e instanceof ApiError ? e.detail : fallback;
}

/** Restart, +7 days, Take down and Run again, with a toast for each. */
function useActions(refresh: () => void) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  async function act(name: string, action: Action, snapshot?: number | null): Promise<boolean> {
    setBusy(`${name}:${action}`);
    try {
      const res = await api.provingAction(name, action, snapshot);
      toast(
        action === "extend" && res.expires
          ? `${name} now expires ${dateText(res.expires)}`
          : action === "down"
            ? `${name} is gone; its files are kept`
            : action === "delete"
              ? `Deleted what was kept of ${name}`
              : action === "run-again"
                ? `Starting ${name} again`
                : `Restarted ${name}`,
      );
      refresh();
      return true;
    } catch (e) {
      toast(errText(e, `Couldn't ${action.replace("-", " ")} ${name}`));
      return false;
    } finally {
      setBusy(null);
    }
  }
  return { act, busy };
}

async function downloadFiles(name: string, snapshot?: number | null) {
  const snap = await api.provingFiles(name, snapshot);
  const enc = new TextEncoder();
  const files = snap.files
    .filter((f) => f.text != null || f.b64 != null)
    .map((f) => ({
      path: `${name}/${f.path}`,
      data: f.text != null ? enc.encode(f.text) : Uint8Array.from(atob(f.b64!), (c) => c.charCodeAt(0)),
    }));
  download(makeZip(files), `${name}.zip`);
}

// ── take down dialog ─────────────────────────────────────────────────────

function TakeDown({ stack, onClose, onDone }: { stack: Stack; onClose: () => void; onDone: () => void }) {
  const { act, busy } = useActions(onDone);
  const keptUntil = new Date(Date.now() + 30 * 86400_000);
  return (
    <div className={css.backdrop} onClick={onClose}>
      <div className={css.dialog} role="dialog" aria-label={`Take down ${stack.name}`} onClick={(e) => e.stopPropagation()}>
        <div className={css.dialogHead}>
          <div>
            <div className={css.dialogTitle}>Take down {stack.name}?</div>
            <div className={css.dim}>
              {stack.owner.startsWith("agent:") ? (
                <>
                  The <AgentLink name={stack.owner.slice(6)}>{stack.owner.slice(6)}</AgentLink> started it.
                </>
              ) : (
                "Started from the command line."
              )}
            </div>
          </div>
          <Button variant="icon" onClick={onClose} aria-label="Close">
            <XIcon size={16} />
          </Button>
        </div>
        <div className={css.dialogBody}>
          <div className={css.scopeHead}>This removes</div>
          <ul className={css.removes}>
            <li>
              {stack.services.length} container{stack.services.length === 1 ? "" : "s"}:{" "}
              {stack.services.map((s) => s.name).join(", ") || "none"}
            </li>
            <li>Its volumes, with whatever data is in them</li>
            <li>The images built or pulled only for it</li>
            <li>Its network and its address{stack.urls.length > 1 ? "es" : ""}</li>
          </ul>
          <div className={css.keeps}>
            <FileCodeIcon size={15} />
            <div>
              <b>The code is kept until {keptUntil.toLocaleDateString(undefined, { month: "short", day: "numeric" })}.</b>{" "}
              The files from its last up stay under Recently taken down, where you can download them or run it again
              (with empty volumes).
            </div>
          </div>
        </div>
        <div className={css.dialogFoot}>
          <span className={css.dim} style={{ marginRight: "auto" }}>
            Recorded in its history with your name.
          </span>
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="secondary"
            className={css.dangerSolid}
            disabled={busy !== null}
            onClick={async () => {
              if (await act(stack.name, "down")) onClose();
            }}
          >
            <TrashIcon size={14} /> {busy ? "Taking down…" : "Take down"}
          </Button>
        </div>
      </div>
    </div>
  );
}

// ── the list ─────────────────────────────────────────────────────────────

function DaemonCard({ daemon, reapedAt, reapError, stacks }: {
  daemon: ProvingDaemon;
  reapedAt: number | null;
  reapError?: string | null;
  stacks: Stack[];
}) {
  if (!daemon.reachable) {
    return (
      <Card className={css.daemonCard}>
        <div className={css.daemonHead}>
          <WarningIcon size={15} weight="fill" color="var(--color-down)" /> The proving daemon isn't reachable
        </div>
        <div className={css.dim}>{daemon.error}</div>
      </Card>
    );
  }
  const checks: [boolean | undefined, string][] = [
    [daemon.rootless, daemon.rootless ? "Rootless, user proving" : "Not rootless: stacks won't start"],
    [daemon.limits, daemon.limits ? "Memory, CPU and process limits enforced" : "Can't enforce limits"],
    [daemon.ingress, daemon.ingress ? `Ingress up, ${stacks.filter((s) => s.urls.length).length} stacks routed` : "Ingress isn't running"],
    // Not yet run is fine (it runs as the brokers start); a failed pass isn't.
    [
      !reapError,
      reapError
        ? `Reaper failed: ${reapError}`
        : reapedAt != null
          ? `Reaper ran ${relativeAgo(new Date(reapedAt * 1000).toISOString())}`
          : "Reaper starting",
    ],
  ];
  const ok = checks.every(([good]) => good);
  return (
    <Card className={css.daemonCard}>
      <div className={css.daemonHead}>
        {ok ? (
          <ShieldCheckIcon size={15} weight="fill" color="var(--color-ok)" />
        ) : (
          <WarningIcon size={15} weight="fill" color="#f2b84b" />
        )}
        Proving daemon
        <span className={css.daemonMeta}>
          Docker {daemon.version ?? "?"} · {daemon.containers ?? 0} containers · {daemon.images ?? 0} images
        </span>
      </div>
      <ul className={css.checks}>
        {checks.map(([good, text]) => (
          <li key={text} className={good ? undefined : css.checkBad}>
            {good ? <CheckIcon size={12} /> : <WarningIcon size={12} />} {text}
          </li>
        ))}
      </ul>
    </Card>
  );
}

function StackCard({ s, onAct, busy, onDown }: {
  s: Stack;
  onAct: (name: string, a: Action) => void;
  busy: string | null;
  onDown: () => void;
}) {
  const h = health(s);
  const soon = s.expires && s.expires - Date.now() / 1000 < 2 * 86400;
  const memory = s.services.map((x) => x.memory ?? 0);
  return (
    <Card className={css.stack}>
      <div className={css.stackHead}>
        <FlaskIcon size={18} className={css.flask} />
        <div className={css.stackTitle}>
          <Link to={`/proving/${s.name}`} className={css.stackName}>
            {s.name}
          </Link>
          {s.urls[0] && (
            <a className={css.url} href={s.urls[0]} target="_blank" rel="noreferrer">
              {s.urls[0].replace("https://", "")} <ArrowSquareOutIcon size={11} />
            </a>
          )}
        </div>
        <span className={`${css.health} ${h.cls}`}>{h.label}</span>
      </div>
      <div className={css.metaRow}>
        <Owner owner={s.owner} runId={s.runId} />
        {s.expires > 0 && (
          <span className={soon ? css.soon : undefined}>
            <HourglassIcon size={12} /> expires in {untilText(s.expires)}
          </span>
        )}
      </div>
      {s.lastUp && <div className={css.lastUp}>Last up: {s.lastUp}</div>}
      <ul className={css.svcList}>
        {s.services.map((v) => (
          <li key={v.name}>
            <SvcDot state={v.state} />
            <span className={css.svcName}>{v.name}</span>
            {v.url && <span className="tag tag-outline">routed</span>}
            <span className={css.svcNote}>{stateText(v)}</span>
          </li>
        ))}
      </ul>
      <div className={css.controlsRow}>
        <span className={css.ctl}>
          <GlobeIcon size={12} /> Internet
        </span>
        <span className={css.ctl}>
          <LockSimpleIcon size={12} /> Home network blocked
        </span>
        {memory.length > 0 && <span className={css.ctl}>up to {formatBytes(Math.max(...memory), 0)} a service</span>}
      </div>
      <div className={css.actions}>
        <Link to={`/proving/${s.name}?tab=logs`} className={`btn btn-ghost ${css.actBtn}`}>
          <TerminalWindowIcon size={13} /> Logs
        </Link>
        <Button variant="ghost" className={css.actBtn} disabled={busy !== null || !!s.working} onClick={() => onAct(s.name, "restart")}>
          <ArrowClockwiseIcon size={13} /> Restart
        </Button>
        <Button variant="ghost" className={css.actBtn} disabled={busy !== null || !!s.working} onClick={() => onAct(s.name, "extend")}>
          <HourglassIcon size={13} /> +7 days
        </Button>
        <Button variant="ghost" className={`${css.actBtn} ${css.danger}`} disabled={!!s.working} onClick={onDown}>
          <TrashIcon size={13} /> Take down
        </Button>
      </div>
    </Card>
  );
}

function PastRow({
  p,
  onAgain,
  onDelete,
  busy,
}: {
  p: ProvingPast;
  onAgain: () => void;
  onDelete: () => void;
  busy: boolean;
}) {
  const toast = useToast();
  const how = p.how === "expired" ? "expired" : p.how === "down" ? `taken down by ${whoName(p.who)}` : "gone";
  return (
    <div className={css.goneRow}>
      <Link to={`/proving/${p.stack}?tab=files`} className={css.svcName}>
        {p.stack}
      </Link>
      <span className={css.dim}>
        {how}
        {p.goneAt ? `, ${relativeAgo(p.goneAt)}` : ""} · {p.files} file{p.files === 1 ? "" : "s"} kept until{" "}
        {new Date(p.keptUntil).toLocaleDateString(undefined, { month: "short", day: "numeric" })}
      </span>
      <span className={css.goneBtns}>
        <Link to={`/proving/${p.stack}?tab=files`} className={`btn btn-ghost ${css.actBtn}`}>
          <FileCodeIcon size={13} /> Files
        </Link>
        <Button
          variant="ghost"
          className={css.actBtn}
          onClick={() => downloadFiles(p.stack).catch((e) => toast(errText(e, "Couldn't download the files")))}
        >
          <DownloadSimpleIcon size={13} /> Zip
        </Button>
        <Button variant="ghost" className={css.actBtn} disabled={busy} onClick={onAgain}>
          <PlayIcon size={13} /> Run again
        </Button>
        <Button variant="ghost" className={css.actBtn} disabled={busy} onClick={onDelete}>
          <TrashIcon size={13} /> Delete
        </Button>
      </span>
    </div>
  );
}

export function Proving() {
  const { data, error, refresh } = useProving();
  const { act, busy } = useActions(refresh);
  const [downing, setDowning] = useState<Stack | null>(null);

  if (!data) {
    return (
      <div className={`${views.page} ${views.wide}`}>
        <h1>Proving</h1>
        <p className={views.pageSub}>{error ? `Couldn't load proving stacks: ${errText(error, "")}` : "Loading…"}</p>
      </div>
    );
  }
  if (!data.enabled) {
    return (
      <div className={`${views.page} ${views.wide}`}>
        <h1>Proving</h1>
        <p className={views.pageSub}>Not connected to the claude-dispatcher (CLAUDE_DISPATCHER_TOKEN isn't set).</p>
      </div>
    );
  }
  const agentCounts = Object.entries(data.limits).map(([agent, max]) => {
    const n = data.stacks.filter((s) => s.owner === `agent:${agent}`).length;
    return (
      <span key={agent}>
        {" · "}the <AgentLink name={agent}>{agent}</AgentLink> has {n} of {max}
      </span>
    );
  });
  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={views.pageHead}>
        <div>
          <h1>Proving</h1>
          <p className={views.pageSub}>
            {data.stacks.length} stack{data.stacks.length === 1 ? "" : "s"} on the proving daemon
            {agentCounts} · trials off the home network, gone after a
            week
          </p>
        </div>
      </div>

      <DaemonCard daemon={data.daemon} reapedAt={data.reapedAt} reapError={data.reapError} stacks={data.stacks} />

      {data.stacks.length === 0 ? (
        <Card className={css.empty}>
          <FlaskIcon size={34} color="var(--color-accent-300)" />
          <div className={css.emptyTitle}>No proving stacks running</div>
          <p className={css.dim}>
            Ask the assistant to “spin up” something, or run <code>sudo proving/proving up</code> in a folder with a
            compose.yaml.
          </p>
        </Card>
      ) : (
        <div className={css.grid}>
          {data.stacks.map((s) => (
            <StackCard key={s.name} s={s} busy={busy} onAct={(n, a) => void act(n, a)} onDown={() => setDowning(s)} />
          ))}
        </div>
      )}

      {data.past.length > 0 && (
        <section className={css.gone}>
          <h2 className={css.goneHead}>Recently taken down</h2>
          {data.past.map((p) => (
            <PastRow
              key={p.stack}
              p={p}
              busy={busy !== null}
              onAgain={() => void act(p.stack, "run-again")}
              onDelete={() => {
                if (window.confirm(`Delete everything kept of ${p.stack}: its files, history and links? This can't be undone.`))
                  void act(p.stack, "delete");
              }}
            />
          ))}
        </section>
      )}

      {downing && <TakeDown stack={downing} onClose={() => setDowning(null)} onDone={refresh} />}
    </div>
  );
}

// ── one stack ────────────────────────────────────────────────────────────

const TABS = ["services", "files", "controls", "logs", "activity"] as const;
type Tab = (typeof TABS)[number];

function ServicesTab({ stack, onLogs }: { stack: Stack; onLogs: (service: string) => void }) {
  const crashed = stack.services.filter((v) => v.state !== "running");
  return (
    <>
      {crashed.length > 0 && (
        <p className={css.warn}>
          <WarningIcon size={14} /> {crashed.map((c) => c.name).join(", ")} {crashed.length === 1 ? "isn't" : "aren't"}{" "}
          running. The logs usually say why.
        </p>
      )}
      <Card className={css.tableCard}>
        <table className={css.table}>
          <thead>
            <tr>
              <th>Service</th>
              <th>Image</th>
              <th>State</th>
              <th>Limits</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {stack.services.map((v) => (
              <tr key={v.name}>
                <td>
                  <span className={css.svcCell}>
                    <SvcDot state={v.state} /> <b>{v.name}</b> {v.url && <span className="tag tag-outline">routed</span>}
                  </span>
                </td>
                <td className={css.mono}>{v.image}</td>
                <td>{stateText(v)}</td>
                <td className={css.mono}>
                  {v.memory ? formatBytes(v.memory, 0) : "—"} · {v.cpus ?? "—"} CPU
                </td>
                <td className={css.rowBtns}>
                  <Button variant="ghost" className={css.actBtn} onClick={() => onLogs(v.name)}>
                    <TerminalWindowIcon size={13} /> Logs
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
    </>
  );
}

function FilesTab({ name, ups }: { name: string; ups: { id: number; at: string }[] }) {
  const [params, setParams] = useSearchParams();
  const toast = useToast();
  const snapshot = params.get("snapshot") ? Number(params.get("snapshot")) : null;
  const [snap, setSnap] = useState<ProvingFiles | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [file, setFile] = useState<string | null>(params.get("file"));
  useEffect(() => {
    let live = true;
    setErr(null);
    api
      .provingFiles(name, snapshot)
      .then((s) => live && setSnap(s))
      .catch((e) => live && setErr(errText(e, "Couldn't load the files")));
    return () => {
      live = false;
    };
  }, [name, snapshot]);

  const ordered = useMemo(() => {
    // compose.yaml first, then the rest by path.
    const files = snap?.files ?? [];
    return [...files].sort((a, b) =>
      a.path === "compose.yaml" ? -1 : b.path === "compose.yaml" ? 1 : a.path.localeCompare(b.path),
    );
  }, [snap]);
  if (err) return <p className={css.warn}>{err}</p>;
  if (!snap) return <p className={css.dim}>Loading…</p>;
  const shown: ProvingFile | undefined = ordered.find((f) => f.path === file) ?? ordered[0];
  const total = snap.files.reduce((n, f) => n + f.size, 0);
  return (
    <div className={css.filesWrap}>
      <Card className={css.tableCard}>
        <div className={css.filesHead}>
          <FolderIcon size={14} /> <b>{snap.files.length} files</b>
          <span className={css.dim}>
            from the up {relativeAgo(snap.at)} by{" "}
            {snap.owner?.startsWith("agent:") ? (
              <>
                the <AgentLink name={snap.owner.slice(6)}>{snap.owner.slice(6)}</AgentLink>
              </>
            ) : (
              whoName(snap.owner)
            )}
            {snap.runId && (
              <>
                {" "}
                (<Link to={`/agents/runs/${snap.runId}`}>run</Link>)
              </>
            )}{" "}
            · {formatBytes(total)}
          </span>
          <span className={css.filesBtns}>
            {ups.length > 1 && (
              <select
                className={`input ${css.upPick}`}
                value={snapshot ?? ups[0].id}
                onChange={(e) => setParams({ tab: "files", snapshot: e.target.value })}
                aria-label="Which up"
              >
                {ups.map((u, i) => (
                  <option key={u.id} value={u.id}>
                    {i === 0 ? "Latest up" : "Earlier up"}, {dateText(u.at)}
                  </option>
                ))}
              </select>
            )}
            <Button
              variant="ghost"
              className={css.actBtn}
              onClick={() => downloadFiles(name, snapshot).catch((e) => toast(errText(e, "Couldn't download the files")))}
            >
              <DownloadSimpleIcon size={13} /> Download zip
            </Button>
          </span>
        </div>
        <div className={css.filesBody}>
          <ul className={css.tree}>
            {ordered.map((f) => (
              <li key={f.path} className={f.path === shown?.path ? css.treeOn : undefined} onClick={() => setFile(f.path)}>
                <span className={css.mono}>{f.path}</span>
                <span className={css.dim}>{formatBytes(f.size)}</span>
              </li>
            ))}
          </ul>
          {shown && <Code file={shown} />}
        </div>
      </Card>
      <p className={css.dim}>
        Kept from every up, so this is exactly what was started. A stack's files stay 30 days after it's taken down.
      </p>
    </div>
  );
}

/** Copies a file's text; says "Copied" for a moment. */
function CopyButton({ text, what }: { text: string; what: string }) {
  const toast = useToast();
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const t = setTimeout(() => setCopied(false), 1500);
    return () => clearTimeout(t);
  }, [copied]);
  return (
    <Button
      variant="ghost"
      className={`${css.actBtn} ${css.copyBtn}`}
      aria-label={`Copy ${what}`}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
        } catch {
          toast("Could not copy to clipboard");
        }
      }}
    >
      {copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />} {copied ? "Copied" : "Copy"}
    </Button>
  );
}

function Code({ file }: { file: ProvingFile }) {
  const lang = languageOf(file.path);
  if (file.text == null) {
    return (
      <div className={css.codePane}>
        <div className={css.codeName}>{file.path}</div>
        <p className={css.binary}>
          {file.omitted ? "Too big to keep." : "Not text; it's in the zip."} {formatBytes(file.size)}.
        </p>
      </div>
    );
  }
  const lines = file.text.replace(/\n$/, "").split("\n");
  const text = file.text;
  return (
    <div className={css.codePane}>
      <div className={css.codeName}>
        {file.path} <span className={css.dim}>{lang ?? "text"}</span>
        <CopyButton text={text} what={file.path} />
      </div>
      <pre className={`${css.code} ${hl.hl}`}>
        <span className={css.gutter} aria-hidden>
          {lines.map((_, i) => i + 1).join("\n")}
        </span>
        <code className={css.codeText} dangerouslySetInnerHTML={{ __html: highlight(file.text, lang) }} />
      </pre>
    </div>
  );
}

type Control = { name: string; state: string; tone: "ok" | "open" | "fixed"; detail: string; enforced: string };

function controlsOf(stack: Stack, links: ProvingLink[] = []): Control[] {
  const open = links.filter((l) => l.state === "allowed");
  const mem = Math.max(0, ...stack.services.map((s) => s.memory ?? 0));
  const cpus = Math.max(0, ...stack.services.map((s) => s.cpus ?? 0));
  const sites = stack.urls.map((u) => u.replace("https://", "")).join(", ") || "No site";
  return [
    { name: "Internet", state: "Open", tone: "open", detail: "Anything outside the home network, except outgoing mail ports.", enforced: "Host firewall on the proving user" },
    { name: "Home network, Tailnet, the server", state: "Blocked", tone: "ok", detail: "LAN, Tailnet devices, the server's own ports and the real services' containers.", enforced: "Host firewall" },
    open.length
      ? { name: "Real services", state: `${open.length} linked`, tone: "open", detail: `${open.map((l) => `${l.detail.target}:${l.detail.port}`).join(", ")}, because a person allowed it. Straight to that port, not through Caddy. See Links below.`, enforced: "Link relay, one socket per link" }
      : { name: "Real services", state: "Blocked", tone: "ok", detail: "None, unless a person allows a link to one port of one service. See Links below.", enforced: "Host firewall, no shared networks" },
    { name: "Other stacks", state: "Blocked", tone: "ok", detail: "Its own network only; it can't see or claim another stack's address.", enforced: "Proving daemon networks" },
    { name: "Reachable from", state: "Tailnet only", tone: "ok", detail: `${sites}, through the main Caddy; never from the internet.`, enforced: "Main Caddy and the proving ingress" },
    { name: "Browser", state: "Contained", tone: "ok", detail: "Real services refuse requests from its pages (Origin check); its cookies stay on its own hostname.", enforced: "Main Caddy" },
    { name: "Limits", state: `${mem ? formatBytes(mem, 0) : "?"} · ${cpus || "?"} CPU`, tone: "fixed", detail: "At most, per service. 512 processes, 30 MB of logs, no swap, no-new-privileges, fewer capabilities.", enforced: "Proving daemon (cgroups)" },
    { name: "Images", state: "Checked", tone: "ok", detail: "No caddy or proving labels, under 4 GB; containers run the exact image checked.", enforced: "Runner, at every up" },
    { name: "Expiry", state: dateText(stack.expires), tone: "fixed", detail: "Taken down with its volumes and images after this. +7 days moves it, up to 30 days from now.", enforced: "Reaper, every 10 minutes" },
  ];
}

const TONE: Record<Control["tone"], string> = { ok: css.tOk, open: css.tOpen, fixed: css.tFixed };

const LINK_STATE: Record<string, { label: string; cls: string }> = {
  waiting: { label: "Waiting for you", cls: "tAsk" },
  allowed: { label: "Allowed", cls: "tOpen" },
  blocked: { label: "Blocked", cls: "tOk" },
};

/** A stack's links to real services: the ones an agent asked for and is
 *  waiting on, the ones allowed (with Revoke), and the ones kept blocked. */
function LinksCard({ links, onChange }: { links: ProvingLink[]; onChange: () => void }) {
  const [busy, setBusy] = useState<number | null>(null);
  const toast = useToast();
  const answer = async (link: ProvingLink, allow: boolean) => {
    setBusy(link.id);
    try {
      const res = await api.provingLinkAnswer(link.id, allow);
      toast(res.detail ?? (allow ? "Linked." : "Blocked."));
    } catch (e) {
      toast(errText(e, "That didn't go through."));
    } finally {
      setBusy(null);
      onChange();
    }
  };
  return (
    <>
      <h3 className={css.ctlHead}>Links to real services</h3>
      <p className={css.ctlIntro}>
        A link lets this stack open connections to one port of one real service, for trying an integration. Agents
        can ask for one; only you can allow it. It goes straight to that port, not through Caddy, and ends when the
        stack is taken down.
      </p>
      {links.length === 0 ? (
        <p className={css.dim}>
          None. From the server: <code>sudo proving/proving link NAME CONTAINER:PORT</code>
        </p>
      ) : (
        <Card className={css.tableCard}>
          <table className={css.table}>
            <thead>
              <tr>
                <th>Real service</th>
                <th>State</th>
                <th>Asked by</th>
                <th>The stack connects to</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {links.map((l) => {
                const st = LINK_STATE[l.state] ?? { label: l.state, cls: "tFixed" };
                return (
                  <tr key={l.id}>
                    <td>
                      <b>
                        {l.detail.target}:{l.detail.port}
                      </b>
                      {l.detail.guarded && (
                        <div className={css.linkWarn}>
                          <WarningIcon size={12} /> Caddy puts a login in front of this service. A link goes around
                          it.
                        </div>
                      )}
                    </td>
                    <td>
                      <span className={`${css.tone} ${css[st.cls]}`}>{st.label}</span>
                      {l.by && <div className={css.dim}>by {l.by}</div>}
                    </td>
                    <td className={css.ctlDetail}>
                      <Owner owner={l.detail.requestedBy} runId={l.detail.runId} />
                      {l.detail.reason && <div className={css.dim}>“{l.detail.reason}”</div>}
                    </td>
                    <td>
                      <code>{l.detail.address}</code>
                    </td>
                    <td className={css.linkBtns}>
                      {l.state === "allowed" ? (
                        <Button variant="secondary" disabled={busy !== null} onClick={() => void answer(l, false)}>
                          Revoke
                        </Button>
                      ) : (
                        <>
                          {l.state === "waiting" && (
                            <Button variant="secondary" disabled={busy !== null} onClick={() => void answer(l, false)}>
                              Keep blocked
                            </Button>
                          )}
                          <Button variant="primary" disabled={busy !== null} onClick={() => void answer(l, true)}>
                            {busy === l.id ? "Allowing…" : "Allow"}
                          </Button>
                        </>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </Card>
      )}
    </>
  );
}

function ControlsTab({ stack, links, onChange }: { stack: Stack; links: ProvingLink[]; onChange: () => void }) {
  return (
    <>
      <p className={css.ctlIntro}>
        What this stack can reach, who can reach it, and what holds it in. These are the proving ground's rules, the
        same for every stack; a link is the one thing you can open, per stack.
      </p>
      <Card className={css.tableCard}>
        <table className={css.table}>
          <thead>
            <tr>
              <th>Control</th>
              <th>State</th>
              <th>What it means</th>
              <th>Enforced by</th>
            </tr>
          </thead>
          <tbody>
            {controlsOf(stack, links).map((c) => (
              <tr key={c.name}>
                <td>
                  <b>{c.name}</b>
                </td>
                <td>
                  <span className={`${css.tone} ${TONE[c.tone]}`}>{c.state}</span>
                </td>
                <td className={css.ctlDetail}>{c.detail}</td>
                <td className={css.dim}>{c.enforced}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
      <LinksCard links={links} onChange={onChange} />
    </>
  );
}

function LogsTab({ stack }: { stack: Stack }) {
  const [params, setParams] = useSearchParams();
  const service =
    params.get("service") ?? stack.services.find((s) => s.state !== "running")?.name ?? stack.services[0]?.name;
  const [text, setText] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!service) return;
    let live = true;
    api
      .provingLogs(stack.name, service, 300)
      .then((r) => {
        if (live) {
          setText(r.text);
          setErr(null);
        }
      })
      .catch((e) => live && setErr(errText(e, "Couldn't load the logs")));
    return () => {
      live = false;
    };
  }, [stack.name, service, tick]);
  if (!service) return <p className={css.dim}>No containers.</p>;
  return (
    <Card className={css.tableCard}>
      <div className={css.logHead}>
        {stack.services.map((s) => (
          <button
            key={s.name}
            type="button"
            className={`${css.chip} ${s.name === service ? css.chipOn : ""}`}
            onClick={() => setParams({ tab: "logs", service: s.name })}
          >
            {s.name}
          </button>
        ))}
        <span className={css.dim} style={{ marginLeft: "auto" }}>
          last 300 lines
        </span>
        <Button variant="ghost" className={css.actBtn} onClick={() => setTick((t) => t + 1)}>
          <ArrowClockwiseIcon size={13} /> Refresh
        </Button>
      </div>
      {err ? <p className={css.warn}>{err}</p> : <pre className={css.logs}>{text ?? "Loading…"}</pre>}
    </Card>
  );
}

const ACTION_WORDS: Record<string, string> = {
  up: "ran up",
  restart: "restarted it",
  extend: "moved its expiry",
  down: "took it down",
  expired: "took it down (expired)",
  failed: "couldn't start it again",
};

function ActivityTab({ events }: { events: ProvingEvent[] }) {
  if (events.length === 0) return <p className={css.dim}>Nothing recorded yet.</p>;
  return (
    <Card className={css.tableCard}>
      <ul className={css.activity}>
        {events.map((e, i) => (
          <li key={i}>
            <span className={css.when}>{dateText(e.at)}</span>
            <div>
              <b>
                {e.who?.startsWith("agent:") ? (
                  <>
                    The <AgentLink name={e.who.slice(6)}>{e.who.slice(6)}</AgentLink>
                  </>
                ) : whoName(e.who).startsWith("the ") ? (
                  capital(whoName(e.who))
                ) : (
                  whoName(e.who)
                )}
              </b>{" "}
              {ACTION_WORDS[e.action] ?? e.action}
              {e.runId && (
                <>
                  {" "}
                  (<Link to={`/agents/runs/${e.runId}`}>run</Link>)
                </>
              )}
              {e.detail && <div className={css.eventDetail}>{e.detail}</div>}
            </div>
          </li>
        ))}
      </ul>
    </Card>
  );
}

export function ProvingStack() {
  const { name = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const { data, error, refresh } = useProvingStack(name);
  const { act, busy } = useActions(refresh);
  const [downing, setDowning] = useState(false);
  const stack = data?.stack ?? null;
  const gone = data != null && stack == null;
  const tabs: Tab[] = gone ? ["files", "activity"] : [...TABS];
  const asked = params.get("tab") as Tab | null;
  const tab: Tab = asked && tabs.includes(asked) ? asked : tabs[0];

  if (!data) {
    return (
      <div className={`${views.page} ${views.wide}`}>
        <div className={css.crumb}>
          <Link to="/proving">Proving</Link> / {name}
        </div>
        <p className={views.pageSub}>{error ? errText(error, "Couldn't load this stack.") : "Loading…"}</p>
      </div>
    );
  }
  const h = stack ? health(stack) : null;
  const lastUp = data.ups[0];
  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={css.crumb}>
        <Link to="/proving">Proving</Link> / {name}
      </div>
      <div className={views.pageHead}>
        <div className={css.detailHead}>
          <span className={css.bigFlask}>
            <FlaskIcon size={22} />
          </span>
          <div>
            <h1 className={css.detailTitle}>{name}</h1>
            <p className={`${views.pageSub} ${css.metaRow}`}>
              {stack?.urls[0] && (
                <a href={stack.urls[0]} className={css.url} target="_blank" rel="noreferrer">
                  {stack.urls[0].replace("https://", "")} <ArrowSquareOutIcon size={11} />
                </a>
              )}
              <Owner owner={stack?.owner ?? lastUp?.owner ?? ""} runId={stack?.runId ?? lastUp?.runId} />
              {stack && stack.expires > 0 && (
                <span>
                  <HourglassIcon size={12} /> expires {dateText(stack.expires)}
                </span>
              )}
              {gone && (
                <span>
                  <ClockIcon size={12} /> taken down; its files are kept
                </span>
              )}
              {h && <span className={`${css.health} ${h.cls}`}>{h.label}</span>}
            </p>
          </div>
        </div>
        <div className={css.headBtns}>
          {stack ? (
            <>
              <Button variant="secondary" disabled={busy !== null || !!stack.working} onClick={() => void act(name, "restart")}>
                <ArrowClockwiseIcon size={14} /> Restart
              </Button>
              <Button variant="secondary" disabled={busy !== null || !!stack.working} onClick={() => void act(name, "extend")}>
                <HourglassIcon size={14} /> +7 days
              </Button>
              <Button variant="secondary" className={css.danger} disabled={!!stack.working} onClick={() => setDowning(true)}>
                <TrashIcon size={14} /> Take down
              </Button>
            </>
          ) : (
            <Button
              variant="secondary"
              disabled={busy !== null || data.ups.length === 0}
              onClick={() => void act(name, "run-again", params.get("snapshot") ? Number(params.get("snapshot")) : null)}
            >
              <PlayIcon size={14} /> Run again
            </Button>
          )}
        </div>
      </div>

      {data.failed && (
        <p className={css.warn}>
          <WarningIcon size={14} /> Running it again failed: {data.failed}
        </p>
      )}
      {stack?.working && (
        <p className={css.working}>
          <span className="status-dot busy" style={{ width: 8, height: 8, background: "var(--color-busy)" }} />{" "}
          {capital(stack.working)}…
        </p>
      )}
      {stack?.lastUp && <p className={css.warn}>Last up: {stack.lastUp}</p>}
      {stack && (data.links ?? []).some((l) => l.state === "waiting") && tab !== "controls" && (
        <p className={css.warn}>
          <WarningIcon size={14} />
          <span>
            It asked to reach a real service and is waiting for your answer.{" "}
            <Link to={`/proving/${name}?tab=controls`}>See Controls</Link>
          </span>
        </p>
      )}

      <div className={css.tabs}>
        {tabs.map((t) => (
          <button key={t} type="button" className={`${css.tab} ${tab === t ? css.tabOn : ""}`} onClick={() => setParams({ tab: t })}>
            {capital(t)}
          </button>
        ))}
      </div>

      {tab === "services" && stack && <ServicesTab stack={stack} onLogs={(service) => setParams({ tab: "logs", service })} />}
      {tab === "files" &&
        (data.ups.length > 0 ? (
          <FilesTab name={name} ups={data.ups} />
        ) : (
          <p className={css.dim}>No files are kept for this stack. Stacks started before files were kept have none.</p>
        ))}
      {tab === "controls" && stack && <ControlsTab stack={stack} links={data.links ?? []} onChange={refresh} />}
      {tab === "logs" && stack && <LogsTab stack={stack} />}
      {tab === "activity" && <ActivityTab events={data.events} />}

      {downing && stack && (
        <TakeDown
          stack={stack}
          onClose={() => setDowning(false)}
          onDone={() => {
            refresh();
            navigate("/proving");
          }}
        />
      )}
    </div>
  );
}
