// Egress gateway: a transparent proxy for services opted in through
// egress.yaml (README.md).
//
// An opted-in service's internet traffic leaves from a subnet only it uses.
// The host firewall (firewall/egress-firewall.sh) redirects that subnet's
// TCP 443 to TLS_PORT here and its TCP 80 to HTTP_PORT, and drops the rest of
// its traffic to public addresses. The service doesn't know: it connected
// straight to the site, with no proxy settings.
//
// For each connection we take the site's name from what the client sends
// first (the server name in a TLS ClientHello, or an HTTP request's Host
// header), find the service from the source address, and check the name
// against that service's mode:
//
//   watch   allowed, and the name is recorded in SEEN_FILE, so a service's
//           list can be built from what it really uses (`egress seen`)
//   listed  allowed only if it's on the service's sites
//   none    all public web connections refused here
//
// An allowed connection is made by us, to the name the client asked for (not
// to the address it used, which we don't see), after checking that the name
// doesn't resolve to a private address. Then the bytes are copied both ways
// untouched: TLS stays end to end and nothing is decrypted. Our own
// connection leaves from the host, not from the service's subnet, so the
// firewall rules don't apply to it.
//
// The config is CONFIG_FILE, written by `egress apply` from egress.yaml and
// re-read when it changes, so a new site needs no restart.
//
// Every decision is a JSON line on stdout: Alloy collects the main daemon's
// container logs, so they can be read in SigNoz.

"use strict";

const dns = require("node:dns").promises;
const fs = require("node:fs");
const net = require("node:net");

const CONFIG_FILE = process.env.CONFIG_FILE || "/policy/gateway.json";
const SEEN_FILE = process.env.SEEN_FILE || "/history/seen.json";
const TLS_PORT = Number(process.env.TLS_PORT || 15443);
const HTTP_PORT = Number(process.env.HTTP_PORT || 15080);
// How long a client has to send its first bytes, and how many we read for them.
const HELLO_MS = Number(process.env.HELLO_MS || 10000);
const HELLO_MAX = 64 * 1024;
const CONNECT_MS = 15000;
const SEEN_FLUSH_MS = 5000;

// Same rule as the agents' egress proxy (claude-dispatcher/egress/egress-proxy.js).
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

// ── config ────────────────────────────────────────────────────────────────

const ipNum = (ip) => ip.split(".").reduce((n, part) => n * 256 + Number(part), 0);

function parseCidr(cidr) {
  const [ip, bitsText] = String(cidr).split("/");
  const bits = Number(bitsText);
  if (!net.isIPv4(ip) || !Number.isInteger(bits) || bits < 8 || bits > 30) throw new Error(`bad subnet ${cidr}`);
  const size = 2 ** (32 - bits);
  const base = ipNum(ip) - (ipNum(ip) % size);
  return { base, size };
}

const MODES = new Set(["watch", "listed", "none"]);
const bare = (host) => String(host).toLowerCase().replace(/\.$/, "");

// The config as `egress apply` writes it: {"services": {name: {subnet, mode, sites}}}.
function loadConfig(text) {
  const raw = JSON.parse(text);
  const services = [];
  for (const [name, svc] of Object.entries(raw.services || {})) {
    if (!MODES.has(svc.mode)) throw new Error(`${name}: unknown mode ${svc.mode}`);
    services.push({ name, mode: svc.mode, sites: (svc.sites || []).map(bare), ...parseCidr(svc.subnet) });
  }
  return services;
}

let config = { mtimeMs: -2, services: [] };
function currentConfig(file = CONFIG_FILE) {
  let stat;
  try {
    stat = fs.statSync(file);
  } catch {
    if (config.mtimeMs !== -1) log({ verdict: "config", why: `no ${file}: every connection is refused` });
    config = { mtimeMs: -1, services: [] };
    return config.services;
  }
  if (stat.mtimeMs !== config.mtimeMs || stat.ino !== config.ino) {
    try {
      config = { mtimeMs: stat.mtimeMs, ino: stat.ino, services: loadConfig(fs.readFileSync(file, "utf8")) };
      log({ verdict: "config", why: `loaded ${config.services.length} services` });
    } catch (err) {
      // Keep the last good config, as the proving rules do.
      config.mtimeMs = stat.mtimeMs;
      config.ino = stat.ino;
      log({ verdict: "config", why: `not loaded, keeping the last good one: ${err.message}` });
    }
  }
  return config.services;
}

function serviceFor(address, services = currentConfig()) {
  const ip = String(address || "").replace(/^::ffff:/, "");
  if (!net.isIPv4(ip)) return null;
  const n = ipNum(ip);
  return services.find((s) => n >= s.base && n < s.base + s.size) || null;
}

// "example.com" on a list also allows its subdomains, as in the agents' allowlists.
function listed(host, sites) {
  host = bare(host);
  return sites.some((s) => host === s || host.endsWith("." + s));
}

// What happens to a connection from `service` to `host`: [verdict, why].
function decide(service, host) {
  if (!service) return ["deny", "not from an egress subnet"];
  if (!host) return ["deny", "no site name (TLS without SNI, or HTTP without Host)"];
  if (service.mode === "watch") return ["watch", "watch mode allows named web traffic"];
  if (service.mode === "listed") return listed(host, service.sites) ? ["allow", "listed"] : ["deny", "not on the list"];
  return ["deny", "mode none"];
}

// ── reading the site name ─────────────────────────────────────────────────

// The server name from a TLS ClientHello, which may span several records.
// Returns the name, "" when the hello has none, or null when more bytes are
// needed. Throws when the bytes aren't a ClientHello.
function sniFrom(buf) {
  let hs = Buffer.alloc(0);
  let off = 0;
  for (;;) {
    if (buf.length < off + 5) return null;
    if (buf[off] !== 22) throw new Error("not a TLS handshake");
    const len = buf.readUInt16BE(off + 3);
    if (buf.length < off + 5 + len) return null;
    hs = Buffer.concat([hs, buf.subarray(off + 5, off + 5 + len)]);
    off += 5 + len;
    if (hs.length >= 4) {
      if (hs[0] !== 1) throw new Error("not a ClientHello");
      const hlen = hs.readUIntBE(1, 3);
      if (hs.length >= 4 + hlen) return sniFromHello(hs.subarray(4, 4 + hlen));
    }
  }
}

function sniFromHello(h) {
  let p = 2 + 32; // version, random
  const need = (n) => {
    if (p + n > h.length) throw new Error("short ClientHello");
  };
  need(1);
  p += 1 + h[p]; // session id
  need(2);
  p += 2 + h.readUInt16BE(p); // cipher suites
  need(1);
  p += 1 + h[p]; // compression methods
  if (p === h.length) return "";
  need(2);
  const end = p + 2 + h.readUInt16BE(p);
  p += 2;
  if (end > h.length) throw new Error("short extensions");
  while (p + 4 <= end) {
    const type = h.readUInt16BE(p);
    const len = h.readUInt16BE(p + 2);
    p += 4;
    if (p + len > end) throw new Error("short extension");
    if (type === 0) {
      // server_name: a list of (type, name); type 0 is a host name.
      let q = p + 2;
      while (q + 3 <= p + len) {
        const nameType = h[q];
        const nameLen = h.readUInt16BE(q + 1);
        q += 3;
        if (q + nameLen > p + len) throw new Error("short server name");
        if (nameType === 0) return h.subarray(q, q + nameLen).toString("ascii");
        q += nameLen;
      }
      return "";
    }
    p += len;
  }
  return "";
}

// The host from an HTTP request head, without its port. null: more bytes needed.
function hostFrom(buf) {
  const end = buf.indexOf("\r\n\r\n");
  if (end < 0) return null;
  const lines = buf.subarray(0, end).toString("latin1").split("\r\n");
  if (!/^[A-Z]+ \S+ HTTP\/1\.[01]$/.test(lines[0])) throw new Error("not an HTTP/1 request");
  for (const line of lines.slice(1)) {
    const m = /^host:\s*(.+?)\s*$/i.exec(line);
    if (m) return m[1].replace(/:\d+$/, "").replace(/^\[(.*)\]$/, "$1");
  }
  return "";
}

const validName = (host) => /^[a-z0-9]([a-z0-9-]{0,62}\.)*[a-z0-9-]{1,63}\.?$/i.test(host) && !net.isIP(host);

// ── logging and watch-mode records ────────────────────────────────────────

function log(record) {
  console.log(JSON.stringify({ time: new Date().toISOString(), ...record }));
}

// Keep the most recently used (service, host) pairs across all services.
// Restore recency from timestamps while preserving the CLI's on-disk format.
function watchHistory(saved, limit = 10000) {
  const entries = new Map();
  function put(service, host, info) {
    const key = service + "/" + host;
    entries.delete(key);
    entries.set(key, { service, host, info });
    if (entries.size > limit) entries.delete(entries.keys().next().value);
  }
  const rows = Object.entries(saved).flatMap(([service, hosts]) =>
    Object.entries(hosts).map(([host, info]) => ({ service, host, info })));
  rows.sort((a, b) => a.info.last.localeCompare(b.info.last));
  for (const { service, host, info } of rows) put(service, host, info);
  return {
    trimmed: rows.length > limit,
    record(service, host) {
      host = bare(host);
      const count = entries.get(service + "/" + host)?.info.count || 0;
      put(service, host, { count: count + 1, last: new Date().toISOString() });
    },
    toJSON() {
      const result = Object.create(null);
      for (const { service, host, info } of entries.values()) {
        (result[service] ||= Object.create(null))[host] = info;
      }
      return result;
    },
  };
}

let seen;
try {
  seen = watchHistory(JSON.parse(fs.readFileSync(SEEN_FILE, "utf8")));
} catch (err) {
  if (err.code !== "ENOENT") log({ verdict: "config", why: "reading history: " + err.message });
  seen = watchHistory({});
}
let seenDirty = seen.trimmed;
function remember(service, host) {
  seen.record(service, host);
  seenDirty = true;
}
function flushSeen() {
  if (!seenDirty) return;
  try {
    fs.writeFileSync(SEEN_FILE + ".tmp", JSON.stringify(seen));
    fs.chmodSync(SEEN_FILE + ".tmp", 0o640);
    fs.renameSync(SEEN_FILE + ".tmp", SEEN_FILE);
    seenDirty = false;
  } catch (err) {
    log({ verdict: "config", why: `couldn't write ${SEEN_FILE}: ${err.message}` });
  }
}

// ── the listeners ─────────────────────────────────────────────────────────

function handle(client, kind, port, { lookup = dns.lookup, isPrivate = privateAddress, upstreamPort = port } = {}) {
  client.on("error", () => {});
  client.setTimeout(HELLO_MS, () => client.destroy());
  const service = serviceFor(client.remoteAddress);
  const from = { service: service ? service.name : "", source: client.remoteAddress, kind };
  let buf = Buffer.alloc(0);
  let done = false;

  const refuse = (host, why) => {
    log({ ...from, verdict: "deny", host, port, why });
    client.destroy();
  };

  const onData = async (chunk) => {
    if (done) return;
    buf = Buffer.concat([buf, chunk]);
    let host;
    try {
      host = kind === "tls" ? sniFrom(buf) : hostFrom(buf);
    } catch (err) {
      done = true;
      return refuse("", err.message);
    }
    if (host === null) {
      if (buf.length > HELLO_MAX) {
        done = true;
        refuse("", "first message too long");
      }
      return;
    }
    done = true;
    client.removeListener("data", onData);
    client.pause();
    if (host && !validName(host)) return refuse(host, "not a host name");
    const [verdict, why] = decide(service, host);
    if (verdict === "deny") return refuse(host, why);

    let address;
    try {
      ({ address } = await lookup(host));
    } catch (err) {
      return refuse(host, "dns: " + (err.code || err.message));
    }
    if (isPrivate(address)) return refuse(host, "resolves to a private address " + address);
    if (client.destroyed) return;

    let connected = false;
    const upstream = net.connect({ host: address, port: upstreamPort, timeout: CONNECT_MS });
    upstream.on("timeout", () => upstream.destroy(new Error("connect timed out")));
    upstream.on("connect", () => {
      connected = true;
      upstream.setTimeout(0);
      client.setTimeout(0);
      log({ ...from, verdict, host, port, address, why });
      if (verdict === "watch") remember(service.name, host);
      upstream.write(buf);
      upstream.pipe(client);
      client.pipe(upstream);
      client.resume();
    });
    upstream.on("error", (err) => {
      if (connected) return client.destroy();
      refuse(host, "connect: " + (err.code || err.message));
    });
    client.on("close", () => upstream.destroy());
    upstream.on("close", () => client.destroy());
  };
  client.on("data", onData);
}

// Options are for tests: a name lookup, the private-address check, and the
// upstream ports.
function servers(opts = {}) {
  return {
    tls: net.createServer((c) => handle(c, "tls", 443, { ...opts, upstreamPort: opts.tlsPort })),
    http: net.createServer((c) => handle(c, "http", 80, { ...opts, upstreamPort: opts.httpPort })),
  };
}

if (require.main === module) {
  const { tls, http } = servers();
  currentConfig();
  tls.listen(TLS_PORT, () => log({ verdict: "config", why: `TLS on :${TLS_PORT}` }));
  http.listen(HTTP_PORT, () => log({ verdict: "config", why: `HTTP on :${HTTP_PORT}` }));
  setInterval(flushSeen, SEEN_FLUSH_MS).unref();
  for (const sig of ["SIGTERM", "SIGINT"]) {
    process.on(sig, () => {
      flushSeen();
      process.exit(0);
    });
  }
}

module.exports = { watchHistory, currentConfig, privateAddress, parseCidr, loadConfig, serviceFor, listed, decide, sniFrom, hostFrom, validName, servers };
