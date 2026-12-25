"use strict";
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const dir = fs.mkdtempSync(path.join(os.tmpdir(), "egress-gateway-"));
process.env.CONFIG_FILE = path.join(dir, "gateway.json");
process.env.SEEN_FILE = path.join(dir, "seen.json");
process.env.HELLO_MS = "1500";

const test = require("node:test");
const assert = require("node:assert");
const net = require("node:net");
const tls = require("node:tls");
const gw = require("./gateway.js");

function writeConfig(services) {
  fs.writeFileSync(process.env.CONFIG_FILE, JSON.stringify({ services }));
  // A new mtime even within the same millisecond.
  const t = new Date(Date.now() + Math.random() * 1e6);
  fs.utimesSync(process.env.CONFIG_FILE, t, t);
}

// The bytes a real TLS client sends first, for `servername`.
function clientHello(servername) {
  return new Promise((resolve, reject) => {
    const srv = net.createServer((sock) => {
      sock.once("data", (d) => {
        resolve(d);
        sock.destroy();
        srv.close();
      });
    });
    srv.listen(0, "127.0.0.1", () => {
      const c = tls.connect({ port: srv.address().port, host: "127.0.0.1", servername, rejectUnauthorized: false });
      c.on("error", () => {});
    });
    srv.on("error", reject);
  });
}

test("reads the server name from a real ClientHello", async () => {
  const hello = await clientHello("feeds.example.com");
  assert.strictEqual(gw.sniFrom(hello), "feeds.example.com");
  assert.strictEqual(gw.sniFrom(hello.subarray(0, 40)), null, "a partial hello needs more bytes");
});

test("a ClientHello split across two TLS records is put back together", async () => {
  const hello = await clientHello("split.example.com");
  const body = hello.subarray(5);
  const cut = 60;
  const record = (part) => Buffer.concat([Buffer.from([22, 3, 1, part.length >> 8, part.length & 255]), part]);
  const twoRecords = Buffer.concat([record(body.subarray(0, cut)), record(body.subarray(cut))]);
  assert.strictEqual(gw.sniFrom(twoRecords), "split.example.com");
});

test("a hello without SNI gives an empty name; other bytes are refused", async () => {
  const hello = await clientHello("");
  assert.strictEqual(gw.sniFrom(hello), "");
  assert.throws(() => gw.sniFrom(Buffer.from("GET / HTTP/1.1\r\n\r\n")), /not a TLS handshake/);
});

test("reads the Host header, without its port", () => {
  assert.strictEqual(gw.hostFrom(Buffer.from("GET /feed HTTP/1.1\r\nHost: example.org:8080\r\n\r\n")), "example.org");
  assert.strictEqual(gw.hostFrom(Buffer.from("GET / HTTP/1.1\r\nUser-Agent: x\r\n\r\n")), "");
  assert.strictEqual(gw.hostFrom(Buffer.from("GET / HTTP/1.1\r\nHost: exa")), null);
  assert.throws(() => gw.hostFrom(Buffer.from("\x16\x03\x01junk\r\n\r\n")), /not an HTTP/);
});

test("finds the service by subnet and decides by its mode", () => {
  const services = gw.loadConfig(JSON.stringify({
    services: {
      freshrss: { subnet: "172.31.1.0/24", mode: "listed", sites: ["github.com", "Feeds.Example.org."] },
      redis: { subnet: "172.31.2.0/24", mode: "none" },
      test: { subnet: "172.31.3.0/24", mode: "watch" },
    },
  }));
  const at = (ip) => gw.serviceFor(ip, services);
  assert.strictEqual(at("172.31.1.7").name, "freshrss");
  assert.strictEqual(at("::ffff:172.31.3.9").name, "test");
  assert.strictEqual(at("172.31.4.1"), null);
  assert.deepStrictEqual(gw.decide(at("172.31.1.7"), "api.github.com"), ["allow", "listed"]);
  assert.deepStrictEqual(gw.decide(at("172.31.1.7"), "feeds.example.org"), ["allow", "listed"]);
  assert.strictEqual(gw.decide(at("172.31.1.7"), "notgithub.com")[0], "deny");
  assert.strictEqual(gw.decide(at("172.31.2.5"), "github.com")[0], "deny");
  assert.strictEqual(gw.decide(at("172.31.3.5"), "anything.example")[0], "watch");
  assert.strictEqual(gw.decide(null, "github.com")[0], "deny");
  assert.strictEqual(gw.decide(at("172.31.3.5"), "")[0], "deny");
  assert.throws(() => gw.loadConfig(JSON.stringify({ services: { x: { subnet: "172.31.1.0/24", mode: "open" } } })));
  assert.throws(() => gw.loadConfig(JSON.stringify({ services: { x: { subnet: "nope", mode: "watch" } } })));
});

test("only host names pass, not addresses", () => {
  assert.ok(gw.validName("github.com"));
  assert.ok(!gw.validName("140.82.112.3"));
  assert.ok(!gw.validName("bad name.com"));
});

// ── through the listeners ─────────────────────────────────────────────────

// An upstream that records what it got and answers "hello from upstream".
function upstream() {
  return new Promise((resolve) => {
    const got = [];
    const srv = net.createServer((sock) => {
      sock.on("data", (d) => {
        got.push(d);
        sock.write("hello from upstream");
      });
      sock.on("error", () => {});
    });
    srv.listen(0, "127.0.0.1", () => resolve({ srv, got, port: srv.address().port }));
  });
}

async function gateway(up) {
  const lookups = [];
  const s = gw.servers({
    lookup: async (host) => {
      lookups.push(host);
      if (host.endsWith(".private")) return { address: "10.0.0.5" };
      return { address: "127.0.0.1" };
    },
    isPrivate: (ip) => ip !== "127.0.0.1" && gw.privateAddress(ip),
    tlsPort: up.port,
    httpPort: up.port,
  });
  await new Promise((r) => s.tls.listen(0, "127.0.0.1", r));
  await new Promise((r) => s.http.listen(0, "127.0.0.1", r));
  return { ...s, lookups, close: () => { s.tls.close(); s.http.close(); } };
}

// Sends `first` and resolves with what came back before the connection closed
// (or after a short wait).
function exchange(port, first) {
  return new Promise((resolve) => {
    const c = net.connect(port, "127.0.0.1", () => c.write(first));
    let got = "";
    c.on("data", (d) => {
      got += d;
      c.end();
    });
    c.on("error", () => {});
    c.on("close", () => resolve(got));
  });
}

test("listed: an allowed TLS site is passed through untouched, others are closed", async () => {
  writeConfig({ local: { subnet: "127.0.0.0/8", mode: "listed", sites: ["github.com"] } });
  const up = await upstream();
  const g = await gateway(up);
  try {
    const hello = await clientHello("api.github.com");
    assert.strictEqual(await exchange(g.tls.address().port, hello), "hello from upstream");
    assert.ok(Buffer.concat(up.got).equals(hello), "upstream got the exact ClientHello");

    up.got.length = 0;
    assert.strictEqual(await exchange(g.tls.address().port, await clientHello("tracker.example.net")), "");
    assert.strictEqual(up.got.length, 0);
    assert.ok(!g.lookups.includes("tracker.example.net"), "a refused name is never looked up");
  } finally {
    g.close();
    up.srv.close();
  }
});

test("listed: HTTP by Host header; a name resolving to a private address is refused", async () => {
  writeConfig({ local: { subnet: "127.0.0.0/8", mode: "listed", sites: ["example.org", "lan.private"] } });
  const up = await upstream();
  const g = await gateway(up);
  try {
    const req = "GET /feed.xml HTTP/1.1\r\nHost: www.example.org\r\n\r\n";
    assert.strictEqual(await exchange(g.http.address().port, req), "hello from upstream");
    assert.strictEqual(Buffer.concat(up.got).toString(), req);
    assert.strictEqual(await exchange(g.http.address().port, "GET / HTTP/1.1\r\nHost: lan.private\r\n\r\n"), "");
  } finally {
    g.close();
    up.srv.close();
  }
});

test("watch: named TLS reaches the upstream", async () => {
  writeConfig({ local: { subnet: "127.0.0.0/8", mode: "watch" } });
  const up = await upstream();
  const g = await gateway(up);
  try {
    assert.strictEqual(await exchange(g.tls.address().port, await clientHello("cdn.example.net")), "hello from upstream");
  } finally {
    g.close();
    up.srv.close();
  }
});

test("a connection from outside every egress subnet is refused", async () => {
  writeConfig({ other: { subnet: "172.31.9.0/24", mode: "watch" } });
  const up = await upstream();
  const g = await gateway(up);
  try {
    assert.strictEqual(await exchange(g.tls.address().port, await clientHello("github.com")), "");
    assert.strictEqual(up.got.length, 0);
  } finally {
    g.close();
    up.srv.close();
  }
});

test("a client that sends nothing is dropped after the hello timeout", async () => {
  writeConfig({ local: { subnet: "127.0.0.0/8", mode: "watch" } });
  const up = await upstream();
  const g = await gateway(up);
  try {
    const started = Date.now();
    await new Promise((resolve) => {
      const c = net.connect(g.tls.address().port, "127.0.0.1");
      c.on("error", () => {});
      c.on("close", resolve);
    });
    assert.ok(Date.now() - started >= 1000);
  } finally {
    g.close();
    up.srv.close();
  }
});

test("a config that doesn't load keeps the last good one", () => {
  writeConfig({ a: { subnet: "172.31.1.0/24", mode: "watch" } });
  assert.strictEqual(gw.currentConfig().length, 1);
  fs.writeFileSync(process.env.CONFIG_FILE, "{not json");
  const t = new Date(Date.now() + 5e6);
  fs.utimesSync(process.env.CONFIG_FILE, t, t);
  assert.strictEqual(gw.currentConfig()[0].name, "a");
});

test("watch history evicts least recently used pairs and preserves the CLI format", () => {
  const history = gw.watchHistory({
    a: { "one.org": { count: 4, last: "2026-03-01" }, "old.org": { count: 1, last: "2026-01-01" } },
    b: { "two.org": { count: 1, last: "2026-02-01" } },
  }, 2);
  assert.ok(history.trimmed);
  assert.ok(!history.toJSON().a["old.org"]);
  history.record("b", "TWO.org.");
  history.record("c", "three.org");
  const saved = JSON.parse(JSON.stringify(history));
  assert.deepEqual(Object.keys(saved), ["b", "c"]);
  assert.equal(saved.b["two.org"].count, 2);
  assert.equal(saved.c["three.org"].count, 1);
});

test("a refused upstream logs one decision with a reason", async (t) => {
  writeConfig({ local: { subnet: "127.0.0.0/8", mode: "watch" } });
  const up = await upstream();
  await new Promise((resolve) => up.srv.close(resolve));
  const g = await gateway(up);
  const logs = [];
  t.mock.method(console, "log", (line) => logs.push(JSON.parse(line)));
  try {
    await exchange(g.http.address().port, "GET / HTTP/1.1\r\nHost: example.org\r\n\r\n");
    const decisions = logs.filter((line) => line.host === "example.org");
    assert.equal(decisions.length, 1);
    assert.equal(decisions[0].verdict, "deny");
    assert.match(decisions[0].why, /connect: ECONNREFUSED/);
  } finally {
    g.close();
  }
});

test("the same listeners enforce watch, listed and none on consecutive connections", async () => {
  const up = await upstream();
  const g = await gateway(up);
  const hello = await clientHello("example.com");
  const req = "GET / HTTP/1.1\r\nHost: example.com\r\n\r\n";
  try {
    for (const [mode, sites, allowed] of [
      ["watch", [], true], ["listed", [], false], ["listed", ["example.com"], true],
      ["none", ["example.com"], false], ["watch", [], true],
    ]) {
      writeConfig({ local: { subnet: "127.0.0.0/8", mode, sites } });
      const before = g.lookups.length;
      const expected = allowed ? "hello from upstream" : "";
      assert.equal(await exchange(g.http.address().port, req), expected);
      assert.equal(await exchange(g.tls.address().port, hello), expected);
      assert.equal(g.lookups.length - before, allowed ? 2 : 0);
    }
  } finally {
    g.close();
    up.srv.close();
  }
});
