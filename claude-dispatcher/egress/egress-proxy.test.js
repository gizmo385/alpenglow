"use strict";
process.env.EGRESS_ALLOW = "api.anthropic.com,github.com";
const test = require("node:test");
const assert = require("node:assert");
const { allowed, privateAddress, otlpPath, otlpLogBody } = require("./egress-proxy.js");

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
