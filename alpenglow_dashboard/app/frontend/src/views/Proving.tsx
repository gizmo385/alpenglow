/* MOCKUP: Proving stacks. Hard-coded data, no API yet.
 *
 *   /proving           every stack on the proving daemon, with what's waiting on you
 *   /proving/:name     one stack: services, controls, logs, activity
 *
 * The real version would read through a read-only list proxy on the proving
 * daemon, and send Restart / Extend / Take down / link answers through the
 * dispatcher's proving-api, never straight to the daemon. */

import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import {
  ArrowClockwiseIcon,
  ArrowSquareOutIcon,
  CheckIcon,
  ClockIcon,
  DownloadSimpleIcon,
  FileCodeIcon,
  GitPullRequestIcon,
  PlayIcon,
  FolderIcon,
  FlaskIcon,
  GlobeIcon,
  HourglassIcon,
  LinkSimpleIcon,
  LockSimpleIcon,
  ProhibitIcon,
  RobotIcon,
  ShieldCheckIcon,
  TerminalWindowIcon,
  TrashIcon,
  UserIcon,
  WarningIcon,
  XIcon,
} from "@phosphor-icons/react";

import { Button, Card, Meter } from "../components";
import { highlight, languageOf } from "../lib/highlight";
import hl from "../lib/highlight.module.css";
import css from "./proving/proving.module.css";
import views from "./views.module.css";

type Svc = {
  name: string;
  image: string;
  state: "running" | "exited" | "restarting";
  note: string;
  mem: string;
  memPct: number;
  routed?: boolean;
};
type LinkGrant = { target: string; port: number; by: string; at: string };
type LinkAsk = { target: string; port: number; why: string; from: string; at: string };
type Stack = {
  name: string;
  url: string;
  owner: "you" | "assistant";
  run?: string;
  purpose: string;
  started: string;
  expiresIn: string;
  expiresAt: string;
  expiringSoon?: boolean;
  services: Svc[];
  links: LinkGrant[];
  asks: LinkAsk[];
  volumes: string[];
  notes: string[];
};

const STACKS: Stack[] = [
  {
    name: "audiobookshelf",
    url: "audiobookshelf.proving.acbc.house",
    owner: "you",
    purpose: "Trying Audiobookshelf against the YouTube RSS feeds",
    started: "Dec 9, 21:14",
    expiresIn: "1d 4h",
    expiresAt: "Dec 13, 10:14",
    expiringSoon: true,
    services: [
      { name: "audiobookshelf", image: "ghcr.io/advplyr/audiobookshelf:2.19.4", state: "running", note: "up 2 days", mem: "212 MB", memPct: 41, routed: true },
    ],
    links: [],
    asks: [
      {
        target: "youtube_rss_manager",
        port: 8000,
        why: "Subscribe Audiobookshelf to the podcast feeds youtube-rss-manager serves.",
        from: "the assistant, run #418",
        at: "6 min ago",
      },
    ],
    volumes: ["config", "metadata"],
    notes: [],
  },
  {
    name: "weather-tracker",
    url: "weather-tracker.proving.acbc.house",
    owner: "assistant",
    run: "#412",
    purpose: "“Build me a service that tracks the weather in 27 places”",
    started: "Dec 11, 19:40",
    expiresIn: "6d 13h",
    expiresAt: "Dec 18, 19:40",
    services: [
      { name: "web", image: "built here · python:3.13-slim", state: "running", note: "up 10 hours", mem: "96 MB", memPct: 19, routed: true },
      { name: "worker", image: "built here · python:3.13-slim", state: "running", note: "up 10 hours", mem: "71 MB", memPct: 14 },
      { name: "redis", image: "redis:8.12.2", state: "running", note: "up 10 hours", mem: "9 MB", memPct: 2 },
    ],
    links: [],
    asks: [],
    volumes: ["readings"],
    notes: ["ports dropped from web (the ingress routes to it)"],
  },
  {
    name: "paperless-trial",
    url: "paperless-trial.proving.acbc.house",
    owner: "assistant",
    run: "#421",
    purpose: "“Spin up Paperless so I can try the OCR on a few receipts”",
    started: "Dec 12, 05:31",
    expiresIn: "6d 23h",
    expiresAt: "Dec 19, 05:31",
    services: [
      { name: "webserver", image: "ghcr.io/paperless-ngx/paperless-ngx:2.17.1", state: "restarting", note: "exited (1) 40 s ago, 6 restarts", mem: "0 MB", memPct: 0, routed: true },
      { name: "db", image: "postgres:17.6", state: "running", note: "up 32 min", mem: "38 MB", memPct: 7 },
      { name: "broker", image: "redis:8.12.2", state: "running", note: "up 32 min", mem: "7 MB", memPct: 1 },
    ],
    links: [{ target: "ollama", port: 11434, by: "Chris", at: "Dec 12, 05:44" }],
    asks: [],
    volumes: ["data", "media", "pgdata"],
    notes: ["restart: unless-stopped dropped"],
  },
];

const GONE = [
  { name: "example", how: "expired, taken down by the reaper", when: "2 days ago", kept: "Jan 9", files: 3 },
  { name: "n8n-flows", how: "taken down by you", when: "4 days ago", kept: "Jan 7", files: 9 },
];

function Owner({ s }: { s: Stack }) {
  return s.owner === "you" ? (
    <span className={css.owner}><UserIcon size={12} /> You</span>
  ) : (
    <span className={css.owner}>
      <RobotIcon size={12} /> Assistant · <Link to="/agents/runs/412">run {s.run}</Link>
    </span>
  );
}

function SvcDot({ state }: { state: Svc["state"] }) {
  const color = state === "running" ? "var(--color-ok)" : state === "restarting" ? "var(--color-busy)" : "var(--color-down)";
  return <span className={`status-dot${state === "restarting" ? " busy" : ""}`} style={{ width: 8, height: 8, background: color }} />;
}

function health(s: Stack) {
  const bad = s.services.filter((x) => x.state !== "running");
  if (bad.length === 0) return { label: `${s.services.length} of ${s.services.length} running`, cls: css.ok };
  return { label: `${bad.map((b) => b.name).join(", ")} ${bad[0].state === "restarting" ? "crash-looping" : "stopped"}`, cls: css.bad };
}

/** The shared permission-request card (PR 88's shape), for a link. */
function LinkAskCard({ s, a }: { s: Stack; a: LinkAsk }) {
  return (
    <div className={css.ask} role="alert">
      <div className={css.askHead}>
        <LinkSimpleIcon size={14} /> Waiting for you: a link from a proving stack to a real service
      </div>
      <div className={css.askBody}>
        <div className={css.askWhat}>
          <code>{s.name}</code> <span className={css.arrow}>→</span> <code>{a.target}:{a.port}</code>
        </div>
        <div className={css.askWhy}>
          “{a.why}” <span className={css.dim}>Asked by {a.from}, {a.at}.</span>
        </div>
        <div className={css.askScope}>
          Lets every container in <b>{s.name}</b> reach that one port, through the link relay, until the stack is
          taken down or expires ({s.expiresAt}). Nothing else on the home network opens.
        </div>
      </div>
      <div className={css.askBtns}>
        <button className="btn btn-secondary"><ProhibitIcon size={13} /> Keep blocked</button>
        <button className="btn btn-primary"><CheckIcon size={13} /> Allow for this stack</button>
      </div>
    </div>
  );
}

function StackCard({ s }: { s: Stack }) {
  const h = health(s);
  return (
    <Card className={css.stack}>
      <div className={css.stackHead}>
        <FlaskIcon size={18} className={css.flask} />
        <div className={css.stackTitle}>
          <Link to={`/proving/${s.name}`} className={css.stackName}>{s.name}</Link>
          <a className={css.url} href="#">{s.url} <ArrowSquareOutIcon size={11} /></a>
        </div>
        <span className={`${css.health} ${h.cls}`}>{h.label}</span>
      </div>
      <div className={css.purpose}>{s.purpose}</div>
      <div className={css.metaRow}>
        <Owner s={s} />
        <span className={s.expiringSoon ? css.soon : undefined}>
          <HourglassIcon size={12} /> expires in {s.expiresIn}
        </span>
        <span><ClockIcon size={12} /> started {s.started}</span>
      </div>
      <ul className={css.svcList}>
        {s.services.map((v) => (
          <li key={v.name}>
            <SvcDot state={v.state} />
            <span className={css.svcName}>{v.name}</span>
            {v.routed && <span className="tag tag-outline">routed</span>}
            <span className={css.svcNote}>{v.note}</span>
          </li>
        ))}
      </ul>
      <div className={css.controlsRow}>
        <span className={css.ctl}><GlobeIcon size={12} /> Internet</span>
        <span className={css.ctl}><LockSimpleIcon size={12} /> Home network blocked</span>
        <span className={`${css.ctl} ${s.links.length ? css.ctlOpen : ""} ${s.asks.length ? css.ctlAsk : ""}`}>
          <LinkSimpleIcon size={12} />
          {s.links.length
            ? s.links.map((l) => `${l.target}:${l.port}`).join(", ")
            : s.asks.length
              ? "1 link waiting"
              : "No links"}
        </span>
      </div>
      <div className={css.actions}>
        <Button variant="ghost" className={css.actBtn}><TerminalWindowIcon size={13} /> Logs</Button>
        <Button variant="ghost" className={css.actBtn}><ArrowClockwiseIcon size={13} /> Restart</Button>
        <Button variant="ghost" className={css.actBtn}><HourglassIcon size={13} /> +7 days</Button>
        <Button variant="ghost" className={`${css.actBtn} ${css.danger}`}><TrashIcon size={13} /> Take down</Button>
      </div>
    </Card>
  );
}

export function Proving() {
  const asks = STACKS.flatMap((s) => s.asks.map((a) => ({ s, a })));
  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={views.pageHead}>
        <div>
          <h1>Proving</h1>
          <p className={views.pageSub}>
            3 stacks on the proving daemon · 1 needs an answer from you · the assistant is using 2 of its 3
          </p>
        </div>
        <span className={css.mock}>Mockup</span>
      </div>

      <div className={css.daemonStrip}>
        <Card className={css.daemonCard}>
          <div className={css.daemonHead}><ShieldCheckIcon size={15} weight="fill" color="var(--color-ok)" /> Proving daemon</div>
          <ul className={css.checks}>
            <li><CheckIcon size={12} /> Rootless, user <code>proving</code></li>
            <li><CheckIcon size={12} /> Firewall rules loaded</li>
            <li><CheckIcon size={12} /> Ingress up, 3 stacks routed</li>
            <li><CheckIcon size={12} /> Reaper ran 4 min ago</li>
          </ul>
        </Card>
        <Card className={css.daemonCard}>
          <Meter label="/var/lib/proving" value="18.4 / 50 GB" pct={37} />
          <Meter label="Memory, all stacks" value="433 MB" pct={9} color="var(--color-ok)" />
          <div className={css.dim}>7 containers · 6 volumes · 4 images</div>
        </Card>
      </div>

      {asks.map(({ s, a }) => (
        <LinkAskCard key={s.name + a.target} s={s} a={a} />
      ))}

      <div className={css.grid}>
        {STACKS.map((s) => (
          <StackCard key={s.name} s={s} />
        ))}
      </div>

      <section className={css.gone}>
        <h2 className={css.goneHead}>Recently taken down</h2>
        {GONE.map((g) => (
          <div key={g.name} className={css.goneRow}>
            <span className={css.svcName}>{g.name}</span>
            <span className={css.dim}>{g.how}, {g.when} · {g.files} files kept until {g.kept}</span>
            <span className={css.goneBtns}>
              <Button variant="ghost" className={css.actBtn}><FileCodeIcon size={13} /> Files</Button>
              <Button variant="ghost" className={css.actBtn}><DownloadSimpleIcon size={13} /> Zip</Button>
              <Button variant="ghost" className={css.actBtn}><PlayIcon size={13} /> Run again</Button>
            </span>
          </div>
        ))}
      </section>
    </div>
  );
}

/* ── one stack ── */

const TABS = ["services", "files", "controls", "logs", "activity"] as const;

type Control = {
  name: string;
  state: string;
  tone: "ok" | "open" | "ask" | "fixed";
  detail: string;
  enforced: string;
  set: string;
  action?: string;
};

function controlsOf(s: Stack): Control[] {
  const links: Control[] = s.links.map((l) => ({
    name: `Link to ${l.target}:${l.port}`,
    state: "Allowed",
    tone: "open",
    detail: "Containers in this stack reach it as " + l.target + ":" + l.port + ".",
    enforced: "Link relay (per-stack secret)",
    set: `${l.by}, ${l.at}`,
    action: "Revoke",
  }));
  const asks: Control[] = s.asks.map((a) => ({
    name: `Link to ${a.target}:${a.port}`,
    state: "Waiting for you",
    tone: "ask",
    detail: a.why,
    enforced: "Link relay",
    set: `asked by ${a.from}`,
  }));
  return [
    ...asks,
    ...links,
    { name: "Internet", state: "Open", tone: "open", detail: "Anything outside the home network, except outgoing mail ports.", enforced: "Host firewall on user proving", set: "default" },
    { name: "Home network, Tailnet, the server", state: "Blocked", tone: "ok", detail: "LAN, Tailnet devices, host ports and real services' containers.", enforced: "Host firewall", set: "default" },
    { name: "Other stacks", state: "Blocked", tone: "ok", detail: "Its own network only; can't see or claim another stack's address.", enforced: "Proving daemon networks", set: "default" },
    { name: "Reachable from", state: "Tailnet only", tone: "ok", detail: s.url + " through the main Caddy; never from the internet.", enforced: "Main Caddy + ingress", set: "default" },
    { name: "Browser", state: "Contained", tone: "ok", detail: "Requests with this Origin get 403 from real services; Set-Cookie loses its Domain.", enforced: "Main Caddy", set: "default" },
    { name: "Limits", state: "512 MB · 1 CPU", tone: "fixed", detail: "Per service, 512 processes, 30 MB logs, no swap, no-new-privileges.", enforced: "Proving daemon (cgroup v2)", set: "compose file" },
    { name: "Images", state: "Checked", tone: "ok", detail: "No caddy or proving labels, under 4 GB; containers run the exact image checked.", enforced: "Runner", set: "at up" },
    { name: "Expiry", state: s.expiresAt, tone: "fixed", detail: "Taken down with its volumes and images after this.", enforced: "Reaper, every 10 min", set: "7 days at up", action: "+7 days" },
  ];
}

const FILES = [
  { path: "compose.yaml", size: "1.4 KB" },
  { path: "Dockerfile", size: "0.6 KB" },
  { path: "README.md", size: "1.1 KB" },
  { path: "config/paperless.conf", size: "2.3 KB" },
  { path: "scripts/seed-receipts.py", size: "4.9 KB" },
  { path: "scripts/receipts/sample-01.txt", size: "3.9 KB" },
];

const COMPOSE = `services:
  webserver:
    build: .
    depends_on: [db, broker]
    environment:
      PAPERLESS_REDIS: redis://broker:6379
      PAPERLESS_DBHOST: db
      PAPERLESS_DBPASS: paperless
      PAPERLESS_OCR_LANGUAGE: eng
    volumes:
      - data:/usr/src/paperless/data
      - media:/usr/src/paperless/media
    labels:
      proving: "http://paperless-trial.proving.acbc.house"
      proving.reverse_proxy: "{{upstreams 8000}}"

  db:
    image: postgres:17.6
    environment:
      POSTGRES_DB: paperless
      POSTGRES_USER: paperless
      POSTGRES_PASSWORD: paperles
    volumes:
      - pgdata:/var/lib/postgresql/data

  broker:
    image: redis:8.12.2

volumes:
  data:
  media:
  pgdata:`;

const DOCKERFILE = `# Paperless with the extra OCR languages baked in
FROM ghcr.io/paperless-ngx/paperless-ngx:2.17.1

RUN apt-get update \\
 && apt-get install -y --no-install-recommends tesseract-ocr-deu \\
 && rm -rf /var/lib/apt/lists/*

COPY config/paperless.conf /usr/src/paperless/paperless.conf
COPY scripts/ /usr/src/paperless/scripts/

ENV PAPERLESS_CONFIGURATION_PATH=/usr/src/paperless/paperless.conf
EXPOSE 8000`;

const SEED = `"""Load the sample receipts so the OCR has something to chew on."""

import pathlib
import time

import requests

API = "http://localhost:8000/api"
RECEIPTS = pathlib.Path(__file__).parent / "receipts"


def upload(path: pathlib.Path, token: str) -> int:
    with path.open("rb") as f:
        r = requests.post(f"{API}/documents/post_document/",
                          headers={"Authorization": f"Token {token}"},
                          files={"document": f}, timeout=30)
    r.raise_for_status()
    return len(r.content)


if __name__ == "__main__":
    for receipt in sorted(RECEIPTS.glob("*.txt")):
        print(receipt.name, upload(receipt, "dev-token"))
        time.sleep(0.5)`;

const SOURCES: Record<string, string> = {
  "compose.yaml": COMPOSE,
  Dockerfile: DOCKERFILE,
  "scripts/seed-receipts.py": SEED,
  "README.md": "# paperless-trial\n\nA quick look at **Paperless-ngx** OCR on a few receipts.\n\n- Open https://paperless-trial.proving.acbc.house\n- Run \`scripts/seed-receipts.py\` to load the samples\n",
  "config/paperless.conf": "# Paperless settings for the trial\n[paperless]\nPAPERLESS_OCR_MODE = skip\nPAPERLESS_OCR_LANGUAGES = deu\nPAPERLESS_TIME_ZONE = America/Denver\n",
  "scripts/receipts/sample-01.txt": "COFFEE SHOP\n1x Latte      4.50\nTOTAL         4.50\n",
};

const TONE: Record<Control["tone"], string> = { ok: css.tOk, open: css.tOpen, ask: css.tAsk, fixed: css.tFixed };

export function ProvingStack() {
  const { name } = useParams();
  const [params, setParams] = useSearchParams();
  const tab = (params.get("tab") as (typeof TABS)[number]) ?? "services";
  const [confirm, setConfirm] = useState(params.get("confirm") === "down");
  const [file, setFile] = useState(params.get("file") ?? "compose.yaml");
  const text = SOURCES[file] ?? SOURCES["compose.yaml"];
  const lines = text.split("\n");
  const s = STACKS.find((x) => x.name === name) ?? STACKS[2];
  const h = health(s);
  return (
    <div className={`${views.page} ${views.wide}`}>
      <div className={css.crumb}><Link to="/proving">Proving</Link> / {s.name}</div>
      <div className={views.pageHead}>
        <div className={css.detailHead}>
          <span className={css.bigFlask}><FlaskIcon size={22} /></span>
          <div>
            <h1 className={css.detailTitle}>{s.name}</h1>
            <p className={`${views.pageSub} ${css.metaRow}`}>
              <a href="#" className={css.url}>{s.url} <ArrowSquareOutIcon size={11} /></a>
              <Owner s={s} />
              <span><HourglassIcon size={12} /> expires {s.expiresAt}</span>
              <span className={`${css.health} ${h.cls}`}>{h.label}</span>
            </p>
          </div>
        </div>
        <div className={css.headBtns}>
          <Button variant="secondary"><ArrowClockwiseIcon size={14} /> Restart</Button>
          <Button variant="secondary"><HourglassIcon size={14} /> +7 days</Button>
          <Button variant="secondary" className={css.danger} onClick={() => setConfirm(true)}><TrashIcon size={14} /> Take down</Button>
        </div>
      </div>

      <div className={css.tabs}>
        {TABS.map((t) => (
          <button
            key={t}
            className={`${css.tab} ${tab === t ? css.tabOn : ""}`}
            onClick={() => setParams({ tab: t })}
          >
            {t[0].toUpperCase() + t.slice(1)}
            {t === "controls" && s.asks.length > 0 && <span className={css.tabBadge}>1</span>}
          </button>
        ))}
      </div>

      {tab === "services" && (
        <>
          {s.services.some((v) => v.state !== "running") && (
            <p className={css.warn}>
              <WarningIcon size={14} /> webserver keeps exiting with code 1. Last lines: <code>django.db.utils.OperationalError: connection to server at "db" failed: FATAL: password authentication failed for user "paperless"</code>
            </p>
          )}
          <Card className={css.tableCard}>
            <table className={css.table}>
              <thead>
                <tr><th>Service</th><th>Image</th><th>State</th><th>Memory</th><th /></tr>
              </thead>
              <tbody>
                {s.services.map((v) => (
                  <tr key={v.name}>
                    <td><span className={css.svcCell}><SvcDot state={v.state} /> <b>{v.name}</b> {v.routed && <span className="tag tag-outline">routed</span>}</span></td>
                    <td className={css.mono}>{v.image}</td>
                    <td>{v.note}</td>
                    <td className={css.memCell}>
                      <div className={css.memBar}><div style={{ width: `${v.memPct}%` }} /></div>
                      <span className={css.mono}>{v.mem} / 512 MB</span>
                    </td>
                    <td className={css.rowBtns}>
                      <Button variant="ghost" className={css.actBtn}><TerminalWindowIcon size={13} /> Logs</Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Card>
          <div className={css.twoCol}>
            <Card className={css.factCard}>
              <div className={css.factHead}>Volumes</div>
              <div className={css.mono}>{s.volumes.map((v) => `proving-${s.name}_${v}`).join("  ·  ")}</div>
              <div className={css.dim}>Kept across a new up; removed with Take down.</div>
            </Card>
            <Card className={css.factCard}>
              <div className={css.factHead}>Notes from up</div>
              {s.notes.map((n) => <div key={n} className={css.dim}>{n}</div>)}
            </Card>
          </div>
        </>
      )}


      {tab === "files" && (
        <div className={css.filesWrap}>
          <Card className={css.tableCard}>
            <div className={css.filesHead}>
              <FolderIcon size={14} /> <b>6 files</b>
              <span className={css.dim}>from the up at 05:31 by the assistant (run #421) · 14.2 KB</span>
              <span className={css.filesBtns}>
                <Button variant="ghost" className={css.actBtn}><DownloadSimpleIcon size={13} /> Download zip</Button>
                <Button variant="secondary" className={css.actBtn}><GitPullRequestIcon size={13} /> Make it a real service</Button>
              </span>
            </div>
            <div className={css.filesBody}>
              <ul className={css.tree}>
                {FILES.map((f) => (
                  <li key={f.path} className={f.path === file ? css.treeOn : undefined} onClick={() => setFile(f.path)}>
                    <span className={css.mono}>{f.path}</span>
                    <span className={css.dim}>{f.size}</span>
                  </li>
                ))}
              </ul>
              <div className={css.codePane}>
                <div className={css.codeName}>{file} <span className={css.dim}>{languageOf(file) ?? "text"}</span></div>
                <pre className={`${css.code} ${hl.hl}`}>
                  <span className={css.gutter} aria-hidden>{lines.map((_, i) => i + 1).join("\n")}</span>
                  <code className={css.codeText} dangerouslySetInnerHTML={{ __html: highlight(text, languageOf(file)) }} />
                </pre>
              </div>
            </div>
          </Card>
          <p className={css.dim}>
            Saved by the broker on every up, so this is exactly what's running. Earlier ups: 05:12, 04:58 (compare).
            Kept for 30 days after the stack is taken down.
          </p>
        </div>
      )}

      {tab === "controls" && (
        <>
          {s.asks.map((a) => <LinkAskCard key={a.target} s={s} a={a} />)}
          <p className={css.ctlIntro}>
            What this stack can reach, who can reach it, and what holds it in. Defaults come from the proving ground
            itself; links and expiry are per stack, and only a person can open one.
          </p>
          <Card className={css.tableCard}>
            <table className={css.table}>
              <thead>
                <tr><th>Control</th><th>State</th><th>What it means</th><th>Enforced by</th><th>Set</th><th /></tr>
              </thead>
              <tbody>
                {controlsOf(s).map((c) => (
                  <tr key={c.name}>
                    <td><b>{c.name}</b></td>
                    <td><span className={`${css.tone} ${TONE[c.tone]}`}>{c.state}</span></td>
                    <td className={css.ctlDetail}>{c.detail}</td>
                    <td className={css.dim}>{c.enforced}</td>
                    <td className={css.dim}>{c.set}</td>
                    <td className={css.rowBtns}>
                      {c.action && <Button variant="ghost" className={`${css.actBtn} ${c.action === "Revoke" ? css.danger : ""}`}>{c.action}</Button>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Card>
          <p className={css.dim}>
            Later: per-stack overrides (e.g. no internet, a stricter memory cap) and the CVE scanner's findings for the
            stack's images would land in this table as more rows.
          </p>
        </>
      )}

      {tab === "logs" && (
        <Card className={css.tableCard}>
          <div className={css.logHead}>
            <span className={`${css.chip} ${css.chipOn}`}>webserver</span>
            <span className={css.chip}>db</span>
            <span className={css.chip}>broker</span>
            <span className={css.dim} style={{ marginLeft: "auto" }}>last 100 lines · live</span>
          </div>
          <pre className={css.logs}>{`[init-start]   paperless-ngx docker container starting...
[init-db-wait] Waiting for postgresql to report ready
[init-db-wait] Waiting for PostgreSQL to start...
[init-db-wait] Connected to PostgreSQL
[init-migrations] Apply database migrations...
Traceback (most recent call last):
  File "/usr/src/paperless/src/manage.py", line 10, in <module>
    execute_from_command_line(sys.argv)
django.db.utils.OperationalError: connection to server at "db" (172.30.4.3), port 5432 failed:
FATAL:  password authentication failed for user "paperless"
[init-start] container exited with code 1`}</pre>
        </Card>
      )}

      {tab === "activity" && (
        <Card className={css.tableCard}>
          <ul className={css.activity}>
            <li><span className={css.dim}>05:58</span> webserver restarted (6th time), exit code 1</li>
            <li><span className={css.dim}>05:44</span> <b>Chris</b> allowed the link to <code>ollama:11434</code> from the dashboard</li>
            <li><span className={css.dim}>05:43</span> The assistant asked for a link to <code>ollama:11434</code>: “Use the local model for document classification.”</li>
            <li><span className={css.dim}>05:31</span> The assistant (run #421) ran <b>up</b>: 3 services, 2 images pulled, 1 note</li>
            <li><span className={css.dim}>05:30</span> The assistant ran <b>check</b>: OK</li>
          </ul>
        </Card>
      )}

      {confirm && (
        <div className={css.backdrop} onClick={() => setConfirm(false)}>
          <div className={css.dialog} role="dialog" onClick={(e) => e.stopPropagation()}>
            <div className={css.dialogHead}>
              <div>
                <div className={css.dialogTitle}>Take down {s.name}?</div>
                <div className={css.dim}>The assistant started it in run {s.run}.</div>
              </div>
              <Button variant="icon" onClick={() => setConfirm(false)} aria-label="Close"><XIcon size={16} /></Button>
            </div>
            <div className={css.dialogBody}>
              <div className={css.scopeHead}>This removes</div>
              <ul className={css.removes}>
                <li>3 containers: webserver, db, broker</li>
                <li>3 volumes: data, media, pgdata <span className={css.dim}>(1.2 GB)</span></li>
                <li>2 images pulled only for it <span className={css.dim}>(1.4 GB)</span></li>
                <li>Its network, its address and its link to <code>ollama:11434</code></li>
              </ul>
              <div className={css.keeps}>
                <FileCodeIcon size={15} />
                <div>
                  <b>The code is kept until Jan 11.</b> All 6 files from the last up stay on the Files tab under
                  Recently taken down, where you can download them, run the stack again (with empty volumes) or turn it
                  into a real service.
                </div>
              </div>
            </div>
            <div className={css.dialogFoot}>
              <span className={css.dim} style={{ marginRight: "auto" }}>The assistant is told on its next turn.</span>
              <Button variant="secondary" onClick={() => setConfirm(false)}>Cancel</Button>
              <Button variant="secondary" className={css.dangerSolid}><TrashIcon size={14} /> Take down</Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
