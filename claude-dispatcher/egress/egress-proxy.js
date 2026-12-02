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
// Run by the dispatcher, one per job profile, on the job daemon:
//   EGRESS_ALLOW=api.anthropic.com,github.com node egress-proxy.js

"use strict";

const dns = require("node:dns").promises;
const http = require("node:http");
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
// Our own decisions, waiting to be sent as OTLP logs. Bounded so a dead
// upstream can't grow it without limit; the oldest are dropped first.
const LOG_FLUSH_MS = 5000;
const LOG_MAX_PENDING = 1000;
const pending = [];

function allowed(host) {
  host = host.toLowerCase().replace(/\.$/, "");
  return ALLOW.some((a) => host === a || host.endsWith("." + a));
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

function log(verdict, host, why) {
  const record = { time: new Date().toISOString(), verdict, host, why };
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
  const [host, portText] = (req.url || "").split(":");
  const port = Number(portText);
  const refuse = (why) => {
    log("deny", req.url, why);
    client.end("HTTP/1.1 403 Forbidden\r\n\r\n");
  };
  if (port !== 443) return refuse("port");
  if (!allowed(host)) return refuse("not on the allowlist");
  let address;
  try {
    ({ address } = await dns.lookup(host));
  } catch (err) {
    return refuse("dns: " + err.code);
  }
  if (privateAddress(address)) return refuse("resolves to a private address " + address);
  const upstream = net.connect(port, address, () => {
    log("allow", req.url, address);
    client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    if (head && head.length) upstream.write(head);
    upstream.pipe(client);
    client.pipe(upstream);
  });
  upstream.on("error", () => client.destroy());
  client.on("error", () => upstream.destroy());
});

if (require.main === module) {
  server.listen(PORT, () => console.log(`egress proxy on :${PORT}, allowing ${ALLOW.join(", ")}`));
  if (OTLP_UPSTREAM) setInterval(flushLogs, LOG_FLUSH_MS).unref();
}

module.exports = { allowed, privateAddress, otlpPath, otlpLogBody };
