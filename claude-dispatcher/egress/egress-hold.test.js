"use strict";
// Holding a CONNECT for an unknown host while a person decides. Its own file
// (node --test runs each in its own process) because the proxy reads
// APPROVED_FILE, DENIED_FILE and HOLD_SECONDS when it's loaded.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "egress-hold-"));
const APPROVED = path.join(dir, "hosts");
const DENIED = path.join(dir, "denied");
process.env.EGRESS_ALLOW = "github.com";
process.env.APPROVED_FILE = APPROVED;
process.env.DENIED_FILE = DENIED;
process.env.HOLD_SECONDS = "1";
const test = require("node:test");
const assert = require("node:assert");
const net = require("node:net");
const { hold, unansweredHosts, server, WHY } = require("./egress-proxy.js");

// A later mtime than the last write, so the proxy sees a change even when
// two writes land in the same millisecond.
let tick = Date.now();
function write(file, hosts) {
  fs.writeFileSync(file, hosts.join("\n"));
  tick += 1000;
  fs.utimesSync(file, new Date(tick), new Date(tick));
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test.beforeEach(() => {
  write(APPROVED, []);
  write(DENIED, []);
});

test("an approval while held lets every waiting request through, asking once", async () => {
  let asked = 0;
  const onHold = () => asked++;
  const waits = [hold("pypi.org", 5000, { onHold, poll: 20 }), hold("PyPI.org.", 5000, { onHold, poll: 20 })];
  await sleep(60);
  write(APPROVED, ["pypi.org"]);
  assert.deepEqual(await Promise.all(waits), ["allow", "allow"]);
  assert.equal(asked, 1);
});

test("keep blocked answers at once", async () => {
  const started = Date.now();
  const wait = hold("evil.example", 5000, { poll: 20 });
  await sleep(40);
  write(DENIED, ["evil.example"]);
  assert.equal(await wait, "block");
  assert.ok(Date.now() - started < 1000);
});

test("no answer in time is remembered until the run's files are rewritten", async () => {
  assert.equal(await hold("slow.example", 100, { poll: 20 }), "timeout");
  assert.ok(unansweredHosts().has("slow.example"));
  write(DENIED, []);
  assert.ok(!unansweredHosts().has("slow.example"));
});

// Send a CONNECT through the proxy; resolves with the status line and how long it took.
function connect(port, target) {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const sock = net.connect(port, "127.0.0.1", () => sock.write(`CONNECT ${target} HTTP/1.1\r\nHost: ${target}\r\n\r\n`));
    let got = "";
    sock.on("data", (d) => {
      got += d;
      if (got.includes("\r\n")) {
        sock.destroy();
        resolve({ status: got.split("\r\n")[0], ms: Date.now() - started });
      }
    });
    sock.on("error", reject);
  });
}

test("the proxy holds, then refuses, approves or keeps blocked, and logs each", async (t) => {
  const records = [];
  const realLog = console.log;
  console.log = (line) => {
    try {
      records.push(JSON.parse(line));
    } catch {
      realLog(line);
    }
  };
  t.after(() => {
    console.log = realLog;
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => server.close());
  const { port } = server.address();
  const why = (host) => records.filter((r) => r.host === host).map((r) => `${r.verdict}: ${r.why}`);

  // Nobody answers: refused after the hold, then at once for the rest of the run.
  const first = await connect(port, "nobody.example:443");
  assert.match(first.status, /403/);
  assert.ok(first.ms >= 900, `held ${first.ms}ms`);
  const again = await connect(port, "nobody.example:443");
  assert.ok(again.ms < 500, `refused in ${again.ms}ms`);
  assert.deepEqual(why("nobody.example:443"), [
    "hold: waiting for approval", `deny: ${WHY.noAnswer}`, `deny: ${WHY.noAnswerEarlier}`,
  ]);
  assert.ok(records.find((r) => r.verdict === "hold").until);

  // Approved while held: the request carries on to DNS and the address check
  // (localhost is private, so that's where it stops).
  const pending = connect(port, "localhost:443");
  await sleep(200);
  write(APPROVED, ["localhost"]);
  assert.match((await pending).status, /403/);
  // (127.0.0.1 or ::1, depending on the machine's resolver.)
  const [held, after] = why("localhost:443");
  assert.equal(held, "hold: waiting for approval");
  assert.match(after, /^deny: resolves to a private address (127\.0\.0\.1|::1)$/);

  // Kept blocked while held, then refused at once without asking again.
  const blocked = connect(port, "kept.example:443");
  await sleep(200);
  write(DENIED, ["kept.example"]);
  assert.ok((await blocked).ms < 900);
  await connect(port, "kept.example:443");
  assert.deepEqual(why("kept.example:443"), ["hold: waiting for approval", `deny: ${WHY.blocked}`, `deny: ${WHY.blocked}`]);
});
