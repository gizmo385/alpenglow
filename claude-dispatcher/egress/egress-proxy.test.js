"use strict";
process.env.EGRESS_ALLOW = "api.anthropic.com,github.com";
const os = require("node:os");
const path = require("node:path");
const SOCKET = path.join(os.tmpdir(), `brokers-test-${process.pid}.sock`);
process.env.BROKER_SOCKET = SOCKET;
process.env.BROKER_PROXY_KEY = "proxy-key-for-test";
process.env.BROKER_NAMES = "signoz,docker,proving,BAD-NAME";
const PROVING_SOCKET = path.join(os.tmpdir(), `proving-test-${process.pid}.sock`);
process.env.BROKER_SOCKETS = `proving=${PROVING_SOCKET},bad name=/x,docker=relative`;
const MODEL_PORT = 41000 + (process.pid % 1000);
process.env.MODEL_TOKEN = "sk-ant-oat-real";
process.env.RUN_TOKEN_KEY = "run-key";
process.env.MODEL_UPSTREAM = `http://127.0.0.1:${MODEL_PORT}`;
process.env.EGRESS_PROFILE = "assistant";
const test = require("node:test");
const assert = require("node:assert");
const http = require("node:http");
const crypto = require("node:crypto");
const {
  allowed, approved, privateAddress, otlpPath, otlpLogBody, brokerName, brokerSockets, runToken, modelPath, server,
} = require("./egress-proxy.js");

function mint(run, profile, expires, key = "run-key") {
  const sig = crypto.createHmac("sha256", key).update(`${run}.${profile}.${expires}`).digest("hex");
  return `${run}.${profile}.${expires}.${sig}`;
}

test("approved sites are exact names from the file, re-read when it changes", () => {
  const fs = require("node:fs");
  const file = path.join(os.tmpdir(), `approved-${process.pid}`);
  assert.ok(!approved("ghcr.io", file));
  fs.writeFileSync(file, "ghcr.io\nPKG.example.com\n");
  assert.ok(approved("ghcr.io", file) && approved("GHCR.io.", file) && approved("pkg.example.com", file));
  assert.ok(!approved("x.ghcr.io", file) && !approved("example.com", file));
  fs.writeFileSync(file, "");
  fs.utimesSync(file, new Date(), new Date(Date.now() + 5000));
  assert.ok(!approved("ghcr.io", file));
  fs.unlinkSync(file);
  assert.ok(!approved("ghcr.io", file) && !approved("ghcr.io", ""));
});

test("allowlist matches hosts and subdomains only", () => {
  assert.ok(allowed("api.anthropic.com"));
  assert.ok(allowed("codeload.github.com"));
  assert.ok(allowed("GitHub.com."));
  assert.ok(!allowed("evilgithub.com"));
  assert.ok(!allowed("anthropic.com"));
});

test("private, loopback, link-local and Tailnet addresses are refused", () => {
  for (const ip of ["10.0.0.1", "127.0.0.1", "172.16.5.4", "192.168.1.10", "169.254.169.254", "100.101.102.103", "::1", "fd00::1", "::ffff:10.0.0.1"]) {
    assert.ok(privateAddress(ip), ip);
  }
  for (const ip of ["140.82.112.3", "160.79.104.10", "172.32.0.1", "2606:4700::1"]) {
    assert.ok(!privateAddress(ip), ip);
  }
});

test("only POST /v1/metrics, /v1/logs and /v1/traces are relayed", () => {
  assert.equal(otlpPath({ method: "POST", url: "/v1/metrics" }), "/v1/metrics");
  assert.equal(otlpPath({ method: "POST", url: "/v1/logs" }), "/v1/logs");
  assert.equal(otlpPath({ method: "POST", url: "http://claude-egress-test:3128/v1/metrics" }), "/v1/metrics");
  assert.equal(otlpPath({ method: "GET", url: "/v1/metrics" }), null);
  assert.equal(otlpPath({ method: "POST", url: "/v1/traces" }), "/v1/traces");
  assert.equal(otlpPath({ method: "POST", url: "/v1/profiles" }), null);
  assert.equal(otlpPath({ method: "POST", url: "/v1/logs/../../admin" }), null);
  assert.equal(otlpPath({ method: "POST", url: "/" }), null);
});

test("decisions become OTLP/JSON log records tagged with the profile", () => {
  const body = otlpLogBody(
    [
      { time: "2026-12-02T05:00:00.000Z", verdict: "deny", host: "pypi.org:443", why: "not on the allowlist" },
      { time: "2026-12-02T05:00:01.500Z", verdict: "allow", host: "github.com:443", why: "140.82.112.3" },
    ],
    "upgrade",
  );
  const rl = body.resourceLogs[0];
  const attrs = Object.fromEntries(rl.resource.attributes.map((a) => [a.key, a.value.stringValue]));
  assert.deepEqual(attrs, { "service.name": "claude-egress", "job.profile": "upgrade" });
  const [deny, allow] = rl.scopeLogs[0].logRecords;
  assert.equal(deny.timeUnixNano, "1796187600000000000");
  assert.equal(deny.severityText, "WARN");
  assert.equal(deny.body.stringValue, "deny pypi.org:443 (not on the allowlist)");
  assert.equal(allow.severityNumber, 9);
  assert.equal(allow.timeUnixNano, "1796187601500000000");
});

test("only POST to /broker/<granted name>/mcp is relayed", () => {
  const req = (method, url) => ({ method, url });
  assert.equal(brokerName(req("POST", "/broker/signoz/mcp")), "signoz");
  assert.equal(brokerName(req("POST", "/broker/docker/mcp?x=1")), "docker");
  assert.equal(brokerName(req("POST", "http://elsewhere/broker/docker/mcp")), "docker");
  for (const [m, u] of [
    ["GET", "/broker/signoz/mcp"],
    ["POST", "/broker/github/mcp"],
    ["POST", "/broker/signoz/mcp/../../healthz"],
    ["POST", "/broker/signoz/mcpx"],
    ["POST", "/broker/BAD-NAME/mcp"],
    ["POST", "/healthz"],
  ]) {
    assert.equal(brokerName(req(m, u)), null, `${m} ${u}`);
  }
});

test("the relay builds its own request to the brokers' socket", async () => {
  const fs = require("node:fs");
  try { fs.unlinkSync(SOCKET); } catch {}
  const seen = [];
  const upstream = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ method: req.method, url: req.url, headers: req.headers, body });
      res.writeHead(200, { "content-type": "application/json", "x-extra": "dropped" });
      res.end('{"ok":true}');
    });
  });
  await new Promise((r) => upstream.listen(SOCKET, r));
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  try {
    const body = '{"jsonrpc":"2.0","id":1,"method":"ping"}';
    const reply = await new Promise((resolve, reject) => {
      const r = http.request(
        {
          host: "127.0.0.1", port, method: "POST", path: "/broker/docker/mcp?evil=1",
          headers: {
            "content-type": "application/json", authorization: "Bearer tok", "x-broker-proxy": "forged",
            "x-forwarded-for": "1.2.3.4", cookie: "a=b", "mcp-protocol-version": "2025-06-18",
          },
        },
        (res) => {
          let data = "";
          res.on("data", (c) => (data += c));
          res.on("end", () => resolve({ status: res.statusCode, data, headers: res.headers }));
        },
      );
      r.on("error", reject);
      r.end(body);
    });
    assert.equal(reply.status, 200);
    assert.equal(reply.data, '{"ok":true}');
    assert.equal(reply.headers["x-extra"], undefined);
    assert.equal(seen.length, 1);
    const got = seen[0];
    assert.equal(got.url, "/broker/docker/mcp");
    assert.equal(got.body, body);
    assert.equal(got.headers["x-broker-proxy"], "proxy-key-for-test");
    assert.equal(got.headers.authorization, "Bearer tok");
    assert.equal(got.headers["content-length"], String(body.length));
    assert.equal(got.headers.host, "brokers");
    for (const h of ["x-forwarded-for", "cookie", "transfer-encoding"]) assert.equal(got.headers[h], undefined, h);
  } finally {
    server.close();
    upstream.close();
  }
});

test("BROKER_SOCKETS names other sockets by broker, absolute paths only", () => {
  assert.deepEqual(brokerSockets(`proving=/brokers/proving.sock, docker=rel, BAD=/x, =/y, signoz`), {
    proving: "/brokers/proving.sock",
  });
  assert.deepEqual(brokerSockets(""), {});
});

test("the proving broker is relayed to its own socket", async () => {
  const fs = require("node:fs");
  for (const s of [SOCKET, PROVING_SOCKET]) try { fs.unlinkSync(s); } catch {}
  const seen = { main: 0, proving: 0 };
  const make = (which) => http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      seen[which] += 1;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(`{"from":"${which}"}`);
    });
  });
  const main = make("main");
  const proving = make("proving");
  await new Promise((r) => main.listen(SOCKET, r));
  await new Promise((r) => proving.listen(PROVING_SOCKET, r));
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  const call = (p) => new Promise((resolve, reject) => {
    const r = http.request({ host: "127.0.0.1", port, method: "POST", path: p,
      headers: { "content-type": "application/json" } }, (res) => {
      let data = "";
      res.on("data", (c) => (data += c));
      res.on("end", () => resolve(data));
    });
    r.on("error", reject);
    r.end("{}");
  });
  try {
    assert.equal(await call("/broker/proving/mcp"), '{"from":"proving"}');
    assert.equal(await call("/broker/docker/mcp"), '{"from":"main"}');
    assert.deepEqual(seen, { main: 1, proving: 1 });
  } finally {
    server.close();
    main.close();
    proving.close();
  }
});

test("run tokens: signed, for this profile, not expired", () => {
  const t = mint("0123456789ab", "assistant", 2000);
  assert.equal(runToken(t, 1000), "0123456789ab");
  assert.equal(runToken("Bearer " + t, 1000), "0123456789ab");
  assert.equal(runToken(t, 2001), null); // expired
  assert.equal(runToken(mint("0123456789ab", "ops", 2000), 1000), null); // another agent's
  assert.equal(runToken(mint("0123456789ab", "assistant", 2000, "other"), 1000), null);
  assert.equal(runToken(t.replace(".2000.", ".9999."), 1000), null);
  for (const junk of ["", "x", "sk-ant-oat-real", undefined, t + "0"]) assert.equal(runToken(junk, 1000), null);
});

test("only /anthropic/v1/... is the model API", () => {
  assert.equal(modelPath({ url: "/anthropic/v1/messages?beta=true" }), "/v1/messages?beta=true");
  assert.equal(modelPath({ url: "/anthropic/v1/messages/count_tokens" }), "/v1/messages/count_tokens");
  for (const url of ["/anthropic/api/oauth/profile", "/v1/messages", "/anthropic/v1/../admin", "/anthropic//v1/x"]) {
    assert.equal(modelPath({ url }), null, url);
  }
});

test("the model relay swaps the run token for the real one, streaming", async () => {
  const seen = [];
  const upstream = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ url: req.url, headers: req.headers, body });
      res.writeHead(200, { "content-type": "text/event-stream", "set-cookie": "x=y" });
      res.write("event: message_start\n\n");
      setTimeout(() => res.end("event: message_stop\n\n"), 20);
    });
  });
  await new Promise((r) => upstream.listen(MODEL_PORT, "127.0.0.1", r));
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  const send = (headers) =>
    new Promise((resolve, reject) => {
      const r = http.request({ host: "127.0.0.1", port, method: "POST", path: "/anthropic/v1/messages?beta=true", headers },
        (res) => {
          let data = "";
          res.on("data", (c) => (data += c));
          res.on("end", () => resolve({ status: res.statusCode, data, headers: res.headers }));
        });
      r.on("error", reject);
      r.end('{"model":"x"}');
    });
  try {
    const token = mint("0123456789ab", "assistant", Math.floor(Date.now() / 1000) + 60);
    const ok = await send({
      authorization: `Bearer ${token}`, "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json",
      "x-api-key": "attacker", cookie: "a=b", "x-forwarded-for": "1.2.3.4",
    });
    assert.equal(ok.status, 200);
    assert.equal(ok.data, "event: message_start\n\nevent: message_stop\n\n");
    assert.equal(ok.headers["set-cookie"], undefined);
    assert.equal(seen.length, 1);
    assert.equal(seen[0].url, "/v1/messages?beta=true");
    assert.equal(seen[0].body, '{"model":"x"}');
    assert.equal(seen[0].headers.authorization, "Bearer sk-ant-oat-real");
    assert.equal(seen[0].headers["anthropic-beta"], "oauth-2025-04-20");
    for (const h of ["x-api-key", "cookie", "x-forwarded-for"]) assert.equal(seen[0].headers[h], undefined, h);
    // No token, a forged one, or the real one: refused before reaching the API.
    for (const auth of [undefined, "Bearer junk", "Bearer sk-ant-oat-real", `Bearer ${mint("0123456789ab", "ops", 9e9)}`]) {
      const no = await send(auth ? { authorization: auth } : {});
      assert.equal(no.status, 401, auth);
    }
    assert.equal(seen.length, 1);
  } finally {
    server.close();
    upstream.close();
  }
});
