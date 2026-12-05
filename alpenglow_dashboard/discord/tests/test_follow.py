import pytest

from agents_bot.follow import follow


class FakeDispatcher:
    def __init__(self, script):
        self.script = list(script)  # (new steps, run) per poll

    async def steps(self, run_id, after):
        return [s for s in self.script[0][0] if s["seq"] > after]

    async def run(self, run_id):
        new, run = self.script[0]
        if len(self.script) > 1:
            self.script.pop(0)
        return run


async def test_publishes_progress_then_the_answer():
    s1 = {"seq": 0, "kind": "tool", "tool": "Read", "text": "a.py", "at_ms": 0}
    s2 = {"seq": 1, "kind": "tool", "tool": "Grep", "text": "x", "at_ms": 10}
    d = FakeDispatcher([
        ([s1], {"status": "running"}),
        ([s1, s2], {"status": "running"}),
        ([s1, s2], {"status": "done", "result": "All good."}),
    ])
    seen = []

    async def publish(messages, attach, run):
        seen.append((messages[0], run["status"]))

    final = await follow(d, "r1", "upgrade", "Is it safe?", publish, poll=0, min_gap=0)
    assert final["status"] == "done"
    assert seen[0][0].endswith("*reading a.py*")
    assert seen[-1] == ("> Is it safe?\nAll good.\n-# upgrade · ✓ Read a file, Ran a code search", "done")


async def test_rate_limits_edits_but_always_publishes_the_end():
    d = FakeDispatcher([([], {"status": "running"})] * 5 + [([], {"status": "failed", "result": "Boom"})])
    seen = []

    async def publish(messages, attach, run):
        seen.append(run["status"])

    await follow(d, "r1", "upgrade", "q", publish, poll=0, min_gap=3600)
    assert seen == ["running", "failed"]


async def test_a_failing_publish_doesnt_stop_following():
    d = FakeDispatcher([([], {"status": "running"}), ([], {"status": "done", "result": "ok"})])
    calls = []

    async def publish(messages, attach, run):
        calls.append(run["status"])
        if run["status"] == "running":
            raise RuntimeError("Discord hiccup")

    assert (await follow(d, "r1", "a", "q", publish, poll=0, min_gap=0))["status"] == "done"
    assert calls == ["running", "done"]


async def test_watch_sees_every_poll():
    d = FakeDispatcher([([], {"status": "running", "holds": [{"host": "a", "state": "waiting"}]}),
                        ([], {"status": "done", "result": "ok", "holds": [{"host": "a", "state": "allowed"}]})])
    seen = []

    async def publish(messages, attach, run):
        pass

    async def watch(run):
        seen.append(run["holds"][0]["state"])

    await follow(d, "r1", "a", "q", publish, poll=0, min_gap=0, watch=watch)
    assert seen == ["waiting", "allowed"]
