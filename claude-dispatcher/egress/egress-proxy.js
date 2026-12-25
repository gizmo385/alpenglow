// Egress proxy for Claude jobs: the only way out of a job's network.
//
// An HTTPS CONNECT proxy that allows port 443 to the hosts in EGRESS_ALLOW
// (comma-separated; "example.com" also allows its subdomains) and refuses
// everything else. It also refuses any allowed name that resolves to a
// private, loopback, link-local or Tailnet address, so a job can't reach the
// LAN by pointing an allowed name at it. Plain HTTP is refused.
//
// With OTLP_UPSTREAM set it also relays Claude Code's telemetry: POST /v1/metrics,
// /v1/logs and /v1/traces go to that one URL and nothing else does. Alloy's OTLP endpoint sits behind
// Caddy, so a plain allowlist entry would let a job pick any internal site by
// Host header; here the job only ever chooses the body.
//
// With OTLP_UPSTREAM set it also sends its own allow and deny decisions there
// as OTLP logs (service.name=claude-egress, job.profile=EGRESS_PROFILE), every
// few seconds, so they can be read in SigNoz next to the job's own telemetry.
// Alloy only collects logs from the main Docker daemon, so without this they
// would stay in `docker logs` on the job daemon.
//
// With BROKER_SOCKET set (an agent with brokers: in its agent.yaml), it also
// relays POST /broker/<name>/mcp, for the names in BROKER_NAMES only, to the
// credential brokers' unix socket, which the dispatcher mounts into this
// container and nothing else. The request to the brokers is built from
// scratch: a fixed path, the body read in full (capped) and sent with our own
// Content-Length, a short list of headers, and X-Broker-Proxy set to this
// agent's BROKER_PROXY_KEY, which the job never sees. One connection per
// request, so nothing a job sends can be read as a second request.
//
// With MODEL_TOKEN set it also relays the model API, so the Claude token never
// enters the job. The job runs Claude Code with ANTHROPIC_BASE_URL pointing
// at /anthropic here and a per-run token in place of the real one. Requests
// to /anthropic/v1/... carrying a run token signed with RUN_TOKEN_KEY, for
// this profile and not expired, are sent to MODEL_UPSTREAM
// (https://api.anthropic.com) with the real token swapped in; anything else
// is refused. The job can't reach api.anthropic.com any other way: it isn't
// on the CONNECT allowlist.
//
// With MODEL_GATEWAY=litellm, MODEL_UPSTREAM is a LiteLLM proxy that turns
// those calls into another provider's (app/dispatcher/gateway.py) and
// MODEL_TOKEN is a LiteLLM key. Each call then carries the run's id as
// x-litellm-session-id, and the agent's name as a tag, so the dispatcher can
// read what the run cost from LiteLLM's spend logs. Any x-litellm-* header the
// job sent is dropped first, whichever the upstream, so a job can't name
// another run, or ask LiteLLM for anything else.
//
// With APPROVED_FILE set (a session agent), it also allows the exact hosts
// listed in that file, one per line: sites someone approved on a run's page
// for the conversation that's running now. The dispatcher writes the file
// (on a tmpfs inside this container) when a run starts, when a site is
// approved and when the run ends, so it only ever holds the running
// conversation's approvals. The private-address check still applies.
//
// With HOLD_SECONDS set too, a CONNECT to a host that's neither allowed nor
// approved isn't refused at once: the proxy logs a "hold" decision and waits
// up to that long for a person to answer on the run page or in Discord. The
// dispatcher follows this log, shows the prompt, and writes the answer into
// APPROVED_FILE (allow: the request carries on and the tool never knew) or
// DENIED_FILE (keep blocked: refused at once). No answer in time is a refusal,
// and the host is then refused at once for the rest of the run, so a tool's
// retries don't each wait again; the dispatcher rewrites DENIED_FILE when a
// run starts and ends, which starts that over. Nothing is looked up in DNS
// until the host is allowed, so a held name can't carry data out that way.
// Requests for a host already held wait on the same answer, and at most
// HOLD_MAX connections wait at once; any more are refused.
//
// Run by the dispatcher, one per job profile, on the job daemon:
//   EGRESS_ALLOW=api.anthropic.com,github.com node egress-proxy.js

"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const dns = require("node:dns").promises;
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");

const PORT = Number(process.env.EGRESS_PORT || 3128);
const ALLOW = (process.env.EGRESS_ALLOW || "")
  .split(",")
  .map((h) => h.trim().toLowerCase())
  .filter(Boolean);
const OTLP_UPSTREAM = (process.env.OTLP_UPSTREAM || "").replace(/\/$/, "");
const OTLP_PATHS = ["/v1/metrics", "/v1/logs", "/v1/traces"];
// Log and span batches carry whole prompts and tool inputs, so they get more room than metrics did.
const OTLP_MAX_BYTES = 4 * 1024 * 1024;
const PROFILE = process.env.EGRESS_PROFILE || "";
const BROKER_SOCKET = process.env.BROKER_SOCKET || "";
const BROKER_PROXY_KEY = process.env.BROKER_PROXY_KEY || "";
const BROKER_NAMES = (process.env.BROKER_NAMES || "")
  .split(",")
  .map((n) => n.trim())
  .filter((n) => /^[a-z]+$/.test(n));
const MODEL_TOKEN = process.env.MODEL_TOKEN || "";
const RUN_TOKEN_KEY = process.env.RUN_TOKEN_KEY || "";
const MODEL_UPSTREAM = new URL(process.env.MODEL_UPSTREAM || "https://api.anthropic.com");
const MODEL_PREFIX = "/anthropic";
const MODEL_GATEWAY = process.env.MODEL_GATEWAY || "";
// gateway.py SESSION_PREFIX: how a run is named in LiteLLM's spend logs.
const GATEWAY_SESSION_PREFIX = "alpenglow-run-";
// Headers not passed on to the model API: hop-by-hop ones, Host, and every
// way of presenting a credential, since we add the real one.
const MODEL_DROP = new Set([
  "host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te", "trailer", "upgrade",
  "authorization", "x-api-key", "cookie",
]);
const APPROVED_FILE = process.env.APPROVED_FILE || "";
const DENIED_FILE = process.env.DENIED_FILE || "";
const HOLD_MS = APPROVED_FILE ? Math.max(0, Number(process.env.HOLD_SECONDS || 0)) * 1000 : 0;
const HOLD_MAX = 16;
const HOLD_POLL_MS = 500;
// Why a host was refused for not being allowed, as logged. The dispatcher
// reads these back (jobs.py NOT_ALLOWED) to list a run's refused sites.
const WHY = {
  notAllowed: "not on the allowlist",
  blocked: "kept blocked by a person",
  noAnswer: "no answer in time",
  noAnswerEarlier: "no answer earlier in this run",
  tooMany: "too many requests waiting for approval",
};
const BROKER_MAX_BYTES = 256 * 1024;
const BROKER_MAX_REPLY_BYTES = 2 * 1024 * 1024;
const BROKER_TIMEOUT_MS = 90 * 1000;
// Request headers passed on to the brokers. Everything else is dropped,
// including Host, Content-Length, Transfer-Encoding, Connection and any
// X-Broker-Proxy the job sent.
const BROKER_HEADERS = ["authorization", "content-type", "accept", "mcp-protocol-version", "mcp-session-id"];
// Our own decisions, waiting to be sent as OTLP logs. Bounded so a dead
// upstream can't grow it without limit; the oldest are dropped first.
const LOG_FLUSH_MS = 5000;
const LOG_MAX_PENDING = 1000;
const pending = [];

function allowed(host) {
  host = host.toLowerCase().replace(/\.$/, "");
  return ALLOW.some((a) => host === a || host.endsWith("." + a));
}

// A file of host names, one per line, re-read when it changes: the hosts
// approved for the running conversation, or the ones a person kept blocked.
// Exact names only: approving a site doesn't approve its subdomains.
// `mtimeMs` is -1 for a missing file.
const fileCache = new Map();
function hostFile(file) {
  if (!file) return { mtimeMs: -1, hosts: new Set() };
  let stat;
  try {
    stat = fs.statSync(file);
  } catch {
    return { mtimeMs: -1, hosts: new Set() };
  }
  const cached = fileCache.get(file);
  if (cached && cached.mtimeMs === stat.mtimeMs) return cached;
  const hosts = fs.readFileSync(file, "utf8").split("\n").map((h) => h.trim().toLowerCase()).filter(Boolean);
  const entry = { mtimeMs: stat.mtimeMs, hosts: new Set(hosts) };
  fileCache.set(file, entry);
  return entry;
}

const bare = (host) => host.toLowerCase().replace(/\.$/, "");

function approved(host, file = APPROVED_FILE) {
  return hostFile(file).hosts.has(bare(host));
}

function denied(host, file = DENIED_FILE) {
  return hostFile(file).hosts.has(bare(host));
}

// Hosts that were held with no answer, for this run only: forgotten when the
// dispatcher rewrites DENIED_FILE (it does at the start and end of each run).
let unanswered = { mtimeMs: -1, hosts: new Set() };
function unansweredHosts(file = DENIED_FILE) {
  const { mtimeMs } = hostFile(file);
  if (mtimeMs !== unanswered.mtimeMs) unanswered = { mtimeMs, hosts: new Set() };
  return unanswered.hosts;
}

// Hosts waiting for an answer: host → promise of "allow", "block" or
// "timeout". Every request for that host waits on the same one.
const holds = new Map();
let waiting = 0;

// Wait for a person to allow or keep blocked `host`, for at most `ms`.
// Returns "allow", "block", "timeout" or "full" (too many waiting already).
async function hold(host, ms = HOLD_MS, { onHold = () => {}, poll = HOLD_POLL_MS } = {}) {
  host = bare(host);
  if (waiting >= HOLD_MAX) return "full";
  let pending = holds.get(host);
  if (!pending) {
    const until = Date.now() + ms;
    onHold(new Date(until).toISOString());
    pending = new Promise((resolve) => {
      const check = () => {
        if (approved(host)) return resolve("allow");
        if (denied(host)) return resolve("block");
        if (Date.now() >= until) return resolve("timeout");
        setTimeout(check, poll);
      };
      check();
    }).then((answer) => {
      holds.delete(host);
      if (answer === "timeout") unansweredHosts().add(host);
      return answer;
    });
    holds.set(host, pending);
  }
  waiting++;
  try {
    return await pending;
  } finally {
    waiting--;
  }
}

function privateAddress(ip) {
  if (net.isIPv4(ip)) {
    const [a, b] = ip.split(".").map(Number);
    return (
      a === 10 || a === 127 || a === 0 ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 168) ||
      (a === 169 && b === 254) ||
      (a === 100 && b >= 64 && b <= 127) // Tailnet / CGNAT
    );
  }
  const v6 = ip.toLowerCase();
  if (v6.startsWith("::ffff:")) return privateAddress(v6.slice(7));
  return v6 === "::1" || v6 === "::" || v6.startsWith("fc") || v6.startsWith("fd") || v6.startsWith("fe80");
}

function log(verdict, host, why, extra = {}) {
  const record = { time: new Date().toISOString(), verdict, host, why, ...extra };
  console.log(JSON.stringify(record));
  // Relaying telemetry is logged above but not sent on: one record per batch
  // the job sends would mostly be noise.
  if (OTLP_UPSTREAM && !(verdict === "allow" && OTLP_PATHS.includes(host))) {
    pending.push(record);
    if (pending.length > LOG_MAX_PENDING) pending.shift();
  }
}

const str = (v) => ({ stringValue: String(v ?? "") });

// An OTLP/JSON logs request body for our decisions.
function otlpLogBody(records, profile = PROFILE) {
  return {
    resourceLogs: [
      {
        resource: {
          attributes: [
            { key: "service.name", value: str("claude-egress") },
            { key: "job.profile", value: str(profile) },
          ],
        },
        scopeLogs: [
          {
            scope: { name: "egress-proxy" },
            logRecords: records.map((r) => ({
              timeUnixNano: String(BigInt(Date.parse(r.time)) * 1000000n),
              severityText: r.verdict === "deny" ? "WARN" : "INFO",
              severityNumber: r.verdict === "deny" ? 13 : 9,
              body: str(`${r.verdict} ${r.host}${r.why ? ` (${r.why})` : ""}`),
              attributes: [
                { key: "egress.verdict", value: str(r.verdict) },
                { key: "egress.host", value: str(r.host) },
                { key: "egress.reason", value: str(r.why) },
              ],
            })),
          },
        ],
      },
    ],
  };
}

async function flushLogs() {
  if (!pending.length) return;
  const batch = pending.splice(0, pending.length);
  try {
    const res = await fetch(`${OTLP_UPSTREAM}/v1/logs`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(otlpLogBody(batch)),
    });
    if (!res.ok) console.log(JSON.stringify({ time: new Date().toISOString(), logs: "upstream " + res.status }));
  } catch (err) {
    // Not log(): that would queue a record about failing to send records.
    console.log(JSON.stringify({ time: new Date().toISOString(), logs: "send failed: " + err.message }));
  }
}

// Jobs post here directly (NO_PROXY); a client going through HTTP_PROXY would
// send an absolute URL instead. Returns the OTLP path to relay, or null.
function otlpPath(req) {
  if (req.method !== "POST") return null;
  let path;
  try {
    path = new URL(req.url, "http://relay").pathname;
  } catch {
    return null;
  }
  return OTLP_PATHS.includes(path) ? path : null;
}

// The broker a request is for, or null. Only the exact paths
// /broker/<name>/mcp for this agent's brokers; the query string is ignored.
function brokerName(req) {
  if (!BROKER_SOCKET || req.method !== "POST") return null;
  let path;
  try {
    path = new URL(req.url, "http://relay").pathname;
  } catch {
    return null;
  }
  const m = /^\/broker\/([a-z]+)\/mcp$/.exec(path);
  return m && BROKER_NAMES.includes(m[1]) ? m[1] : null;
}

function brokerHeaders(incoming, length) {
  const headers = { host: "brokers", "content-length": String(length), "x-broker-proxy": BROKER_PROXY_KEY };
  for (const name of BROKER_HEADERS) {
    const value = incoming[name];
    if (typeof value === "string" && value.length <= 8192) headers[name] = value;
  }
  return headers;
}

async function relayBroker(name, req, res) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > BROKER_MAX_BYTES) {
      log("deny", `broker ${name}`, "request too large");
      return res.writeHead(413).end();
    }
    chunks.push(chunk);
  }
  const body = Buffer.concat(chunks);
  await new Promise((resolve) => {
    const upstream = http.request(
      {
        socketPath: BROKER_SOCKET,
        path: `/broker/${name}/mcp`,
        method: "POST",
        headers: brokerHeaders(req.headers, body.length),
        agent: false,
        timeout: BROKER_TIMEOUT_MS,
      },
      (up) => {
        const parts = [];
        let got = 0;
        up.on("data", (chunk) => {
          got += chunk.length;
          if (got > BROKER_MAX_REPLY_BYTES) {
            up.destroy();
            return;
          }
          parts.push(chunk);
        });
        up.on("end", () => {
          log("allow", `broker ${name}`, `${size} bytes, broker ${up.statusCode}`);
          res.writeHead(up.statusCode || 502, { "content-type": up.headers["content-type"] || "text/plain" });
          res.end(Buffer.concat(parts));
          resolve();
        });
        up.on("error", () => {
          if (!res.headersSent) res.writeHead(502);
          res.end();
          resolve();
        });
        up.on("close", () => {
          if (got > BROKER_MAX_REPLY_BYTES && !res.headersSent) {
            log("deny", `broker ${name}`, "reply too large");
            res.writeHead(502).end();
          }
          resolve();
        });
      },
    );
    upstream.on("timeout", () => upstream.destroy(new Error("timed out")));
    upstream.on("error", (err) => {
      log("deny", `broker ${name}`, "relay failed: " + err.message);
      if (!res.headersSent) res.writeHead(502);
      res.end();
      resolve();
    });
    upstream.end(body);
  });
}

// A run token: "<run id>.<profile>.<expires, unix seconds>.<hex HMAC-SHA256
// of the first three with RUN_TOKEN_KEY>". Returns the run id, or null.
function runToken(value, now = Date.now() / 1000, key = RUN_TOKEN_KEY, profile = PROFILE) {
  if (!key || typeof value !== "string") return null;
  const token = value.replace(/^Bearer\s+/i, "").trim();
  const m = /^([0-9a-f]{12})\.([a-z0-9_-]{1,64})\.([0-9]{1,12})\.([0-9a-f]{64})$/.exec(token);
  if (!m || m[2] !== profile || Number(m[3]) < now) return null;
  const want = crypto.createHmac("sha256", key).update(`${m[1]}.${m[2]}.${m[3]}`).digest();
  const got = Buffer.from(m[4], "hex");
  return got.length === want.length && crypto.timingSafeEqual(got, want) ? m[1] : null;
}

// The model API path a request is for (without /anthropic), or null.
function modelPath(req) {
  if (!MODEL_TOKEN) return null;
  let url;
  try {
    url = new URL(req.url, "http://relay");
  } catch {
    return null;
  }
  if (!url.pathname.startsWith(MODEL_PREFIX + "/v1/")) return null;
  const path = url.pathname.slice(MODEL_PREFIX.length);
  if (path.includes("..") || path.includes("//")) return null;
  return path + url.search;
}

function modelHeaders(incoming, run = "", gateway = MODEL_GATEWAY, profile = PROFILE) {
  const headers = {};
  for (const [name, value] of Object.entries(incoming)) {
    if (!MODEL_DROP.has(name) && !name.startsWith("x-forwarded") && !name.startsWith("x-litellm-")) {
      headers[name] = value;
    }
  }
  headers.host = MODEL_UPSTREAM.host;
  headers.authorization = `Bearer ${MODEL_TOKEN}`;
  if (gateway === "litellm" && run) {
    // Both, since LiteLLM takes a trace id over a session id, and either
    // over the session id Claude Code sends.
    headers["x-litellm-session-id"] = GATEWAY_SESSION_PREFIX + run;
    headers["x-litellm-trace-id"] = GATEWAY_SESSION_PREFIX + run;
    if (profile) headers["x-litellm-tags"] = `agent:${profile}`;
  }
  return headers;
}

// Streams both ways, so server-sent events arrive as they're written.
function relayModel(path, req, res) {
  const run = runToken(req.headers.authorization || req.headers["x-api-key"]);
  if (!run) {
    log("deny", "model api", "no valid run token");
    return res.writeHead(401, { "content-type": "application/json" })
      .end('{"type":"error","error":{"type":"authentication_error","message":"no valid run token"}}');
  }
  const client = MODEL_UPSTREAM.protocol === "http:" ? http : https;
  const upstream = client.request(
    {
      protocol: MODEL_UPSTREAM.protocol,
      hostname: MODEL_UPSTREAM.hostname,
      port: MODEL_UPSTREAM.port || undefined,
      path,
      method: req.method,
      headers: modelHeaders(req.headers, run),
    },
    (up) => {
      const headers = { ...up.headers };
      delete headers.connection;
      delete headers["set-cookie"];
      res.writeHead(up.statusCode || 502, headers);
      up.pipe(res);
      up.on("end", () => log("allow", "model api", `${req.method} ${path.split("?")[0]} ${up.statusCode} run ${run}`));
    },
  );
  upstream.on("error", (err) => {
    log("deny", "model api", "relay failed: " + err.message);
    if (!res.headersSent) res.writeHead(502);
    res.end();
  });
  // A job that hangs up mid-stream stops the upstream request too.
  req.on("error", () => upstream.destroy());
  res.on("close", () => upstream.destroy());
  req.pipe(upstream);
}

async function relayOtlp(path, req, res) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > OTLP_MAX_BYTES) {
      log("deny", path, "too large");
      return res.writeHead(413).end();
    }
    chunks.push(chunk);
  }
  const headers = {};
  for (const name of ["content-type", "content-encoding"]) {
    if (req.headers[name]) headers[name] = req.headers[name];
  }
  const upstream = await fetch(`${OTLP_UPSTREAM}${path}`, { method: "POST", headers, body: Buffer.concat(chunks) });
  log("allow", path, `${size} bytes, upstream ${upstream.status}`);
  res.writeHead(upstream.status, { "content-type": upstream.headers.get("content-type") || "application/x-protobuf" });
  res.end(Buffer.from(await upstream.arrayBuffer()));
}

const server = http.createServer((req, res) => {
  const model = modelPath(req);
  if (model) return relayModel(model, req, res);
  const broker = brokerName(req);
  if (broker) {
    return relayBroker(broker, req, res).catch((err) => {
      log("deny", `broker ${broker}`, "relay failed: " + err.message);
      if (!res.headersSent) res.writeHead(502);
      res.end();
    });
  }
  const path = OTLP_UPSTREAM && otlpPath(req);
  if (path) {
    return relayOtlp(path, req, res).catch((err) => {
      log("deny", path, "relay failed: " + err.message);
      if (!res.headersSent) res.writeHead(502);
      res.end();
    });
  }
  log("deny", req.headers.host || "", "plain http");
  res.writeHead(403).end("only HTTPS CONNECT is allowed\n");
});

server.on("connect", async (req, client, head) => {
  // Without a handler, a job resetting a refused connection would crash the
  // proxy, and with it every request in flight.
  client.on("error", () => {});
  const [host, portText] = (req.url || "").split(":");
  const port = Number(portText);
  const refuse = (why) => {
    log("deny", req.url, why);
    client.end("HTTP/1.1 403 Forbidden\r\n\r\n");
  };
  if (port !== 443) return refuse("port");
  let viaApproval = !allowed(host) && approved(host);
  if (!allowed(host) && !viaApproval) {
    if (denied(host)) return refuse(WHY.blocked);
    if (!HOLD_MS) return refuse(WHY.notAllowed);
    if (unansweredHosts().has(bare(host))) return refuse(WHY.noAnswerEarlier);
    const answer = await hold(host, HOLD_MS, {
      onHold: (until) => log("hold", req.url, "waiting for approval", { until }),
    });
    if (client.destroyed) return; // the tool gave up while it waited
    if (answer === "full") return refuse(WHY.tooMany);
    if (answer === "block") return refuse(WHY.blocked);
    if (answer === "timeout") return refuse(WHY.noAnswer);
    viaApproval = true;
  }
  let address;
  try {
    ({ address } = await dns.lookup(host));
  } catch (err) {
    return refuse("dns: " + err.code);
  }
  if (privateAddress(address)) return refuse("resolves to a private address " + address);
  const upstream = net.connect(port, address, () => {
    log("allow", req.url, viaApproval ? `${address}, approved for this conversation` : address);
    client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    if (head && head.length) upstream.write(head);
    upstream.pipe(client);
    client.pipe(upstream);
  });
  upstream.on("error", () => client.destroy());
  client.on("error", () => upstream.destroy());
});
server.on("clientError", (err, socket) => socket.destroy());

if (require.main === module) {
  server.listen(PORT, () => console.log(`egress proxy on :${PORT}, allowing ${ALLOW.join(", ")}`));
  if (OTLP_UPSTREAM) setInterval(flushLogs, LOG_FLUSH_MS).unref();
}

module.exports = {
  allowed, approved, denied, hold, unansweredHosts, WHY, privateAddress, otlpPath, otlpLogBody, brokerName, brokerHeaders, runToken, modelPath, modelHeaders, server,
};
