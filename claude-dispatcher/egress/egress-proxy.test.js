"use strict";
process.env.EGRESS_ALLOW = "api.anthropic.com,github.com";
const os = require("node:os");
const path = require("node:path");
const SOCKET = path.join(os.tmpdir(), `brokers-test-${process.pid}.sock`);
process.env.BROKER_SOCKET = SOCKET;
process.env.BROKER_PROXY_KEY = "proxy-key-for-test";
process.env.BROKER_NAMES = "signoz,docker,BAD-NAME";
const test = require("node:test");
const assert = require("node:assert");
const http = require("node:http");
const { allowed, privateAddress, otlpPath, otlpLogBody, brokerName, server } = require("./egress-proxy.js");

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
