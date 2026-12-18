"""Per-turn diffs and session events: what's recorded live, what the run
page gets, and the backfill for conversations from before (history.py)."""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import random
import subprocess
import tarfile

import pytest

from dispatcher import config, history, repos
from dispatcher.jobs import JobResult
from dispatcher.store import Run, Session, SessionEvent

from test_dispatcher import FakeGitHubApp, make

T0 = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          env={"GIT_AUTHOR_NAME": "C", "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "C",
                               "GIT_COMMITTER_EMAIL": "c@x", "PATH": "/usr/bin:/bin", "HOME": str(repo)}).stdout.decode()


def write(repo, files: dict[str, str | None]):
    for path, text in files.items():
        f = repo / path
        if text is None:
            f.unlink(missing_ok=True)
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)


def diff_so_far(repo) -> str:
    git(repo, "add", "-A", "-N")
    return git(repo, "diff", "base")


def edit(rng: random.Random, text: str | None) -> str | None:
    lines = (text or "").split("\n")
    for _ in range(rng.randint(1, 4)):
        i = rng.randrange(len(lines) + 1)
        op = rng.choice("add del change")
        if op == "add" or not lines:
            lines.insert(i, f"new {rng.random():.4f}")
        elif op == "del" and i < len(lines):
            lines.pop(i)
        elif i < len(lines):
            lines[i] = lines[i] + " changed"
    out = "\n".join(lines)
    return out.rstrip("\n") if rng.random() < 0.2 else out.rstrip("\n") + "\n"


@pytest.mark.parametrize("seed", range(25))
def test_a_turns_own_diff_is_exact(tmp_path, seed):
    """Two diffs so far from git, against the same commit: what's worked out
    for the later turn takes the earlier turn's files to the later's."""
    rng = random.Random(seed)
    repo = tmp_path / "r"
    repo.mkdir()
    base = {f"f{i}.txt": "\n".join(f"line {j}" for j in range(rng.randint(0, 30))) + rng.choice(["\n", ""])
            for i in range(4)}
    write(repo, base)
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "tag", "base")

    def turn():
        changed = {}
        for path in rng.sample(sorted(set(base) | {"new.txt", "sub/also.md"}), 2):
            cur = (repo / path).read_text() if (repo / path).exists() else None
            changed[path] = None if cur is not None and rng.random() < 0.15 else edit(rng, cur)
        write(repo, changed)
        return {p: (repo / p).read_text() if (repo / p).exists() else None
                for p in set(base) | {"new.txt", "sub/also.md"}}

    one = turn()
    before = diff_so_far(repo)
    two = turn()
    after = diff_so_far(repo)
    base_files = {p: base.get(p) for p in history.touched(before, after)}
    assert {p: v for p, v in history.apply(base_files, before).items()} == {
        p: one[p] for p in history.apply(base_files, before)}
    got = history.between(base_files, before, after)
    # Applying the turn's diff to the earlier files gives the later ones.
    earlier = {p: one[p] for p in history.touched(got)}
    assert history.apply(earlier, got) == {p: two[p] for p in history.apply(earlier, got)}
    assert set(history.touched(got)) == {p for p in one if one[p] != two[p]}


def test_what_it_cant_work_out():
    with pytest.raises(history.Unknown):
        history.parse("diff --git a/x.png b/x.png\nBinary files a/x.png and b/x.png differ\n")
    with pytest.raises(history.Unknown):
        history.apply({"a.txt": "other\n"}, "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n")
    with pytest.raises(history.Unknown):
        history.between({}, "x" * history.TRUNCATED_AT, "")


def run(i: int, repo: str = "o/r@aaaa", changes: str | None = None, status: str = "done", turn=None) -> Run:
    at = T0 + dt.timedelta(minutes=10 * i)
    return Run(id=f"r{i}", profile="assistant", trigger="dashboard", task_id=None, title="t", requested_by="chris",
               status=status, created_at=at, started_at=at, finished_at=at + dt.timedelta(minutes=2),
               repo=repo, session_id="s", changes=changes, turn_changes=turn)


D1 = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n"
D2 = D1 + "diff --git a/b.txt b/b.txt\nnew file mode 100644\n--- /dev/null\n+++ b/b.txt\n@@ -0,0 +1 @@\n+hi\n"


def test_turn_diffs_for_a_conversation():
    asked: list[str] = []

    def base(label, paths):
        asked.append(label)
        return {"a.txt": "one\n", "b.txt": None}

    runs = [
        run(0),  # a question: nothing changed
        run(1, changes=D1),
        run(2, changes=None, status="failed"),  # stopped without saving: skipped
        run(3, changes=D2),
        run(4, repo="o/r@bbbb", changes=""),  # first after a merge: can't say
        run(5, repo="o/r@bbbb", changes=D1, turn="recorded live"),
        run(6, status="running"),
    ]
    got = history.turn_diffs(runs, base)
    assert got["r0"] == "" and "+two" in got["r1"]
    assert "b.txt" in got["r3"] and "a.txt" not in got["r3"]
    assert set(got) == {"r0", "r1", "r3"} and asked == ["o/r@aaaa", "o/r@aaaa"]


class Pulls(FakeGitHubApp):
    def pulls_for_branch(self, repo, branch):
        self.calls.append(branch)
        if branch.endswith("-2"):
            return [{"number": 62, "url": "u62", "opened_at": "2026-12-01T13:05:00Z", "state": "open", "at": None,
                     "by": None, "commits": ["2026-12-01T13:05:00Z"]}]
        return [{"number": 61, "url": "u61", "opened_at": "2026-12-01T12:25:00Z", "state": "merged",
                 "at": "2026-12-01T12:45:00Z", "by": "gizmo385",
                 "commits": ["2026-12-01T12:25:00Z", "2026-12-01T12:35:00Z"]}]


def test_events_from_github_and_the_session():
    sess = Session(id="s", profile="assistant", requested_by="chris", created_at=T0, updated_at=T0, pr_round=1,
                   applied_commit="c0ffee", applied_by="chris", applied_at=T0 + dt.timedelta(minutes=55))
    runs = [run(i) for i in range(7)]
    gh = Pulls()
    got = history.events(sess, runs, "assistant", "o/r", gh)
    assert gh.calls == ["claude/assistant-s", "claude/assistant-s-2"]
    assert [(e.kind, e.number, e.after_run) for e in got] == [
        ("pr-opened", 61, "r2"), ("pr-updated", 61, "r3"), ("pr-merged", 61, "r4"), ("applied", None, "r5"),
        ("pr-opened", 62, "r6"),
    ]
    assert got[2].by == "gizmo385" and all(e.backfilled for e in got)
    assert history.events(sess, runs, "assistant", None, gh)[0].kind == "applied"


def snapshot(files: dict[str, str]) -> repos.Snapshot:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"repo/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return repos.Snapshot(repo="o/r", commit="a" * 40, tar=buf.getvalue(), files=len(files))


def test_backfill_a_session_once(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    monkeypatch.setattr(repos, "fetch", lambda spec: snapshot({"a.txt": "one\n"}))
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="o/r"))
    d.sessions = SessionFiles(tmp_path / "sessions")
    first, _, _ = d.accept_manual("test", "change a", "chris")
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS", changes=D1)
    asyncio.run(d.handle_manual(first, "change a"))
    second, _, _ = d.accept_manual("test", "add b", "chris", first.session_id)
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS", changes=D2)
    asyncio.run(d.handle_manual(second, "add b"))
    sid = first.session_id
    # As if from before: no per-turn diffs, and not worked out yet.
    d.store._execute("UPDATE runs SET turn_changes = NULL, repo = 'o/r@aaaa' WHERE session_id = %s", (sid,))
    d.store._execute("UPDATE sessions SET history_done = (id <> %s)", (sid,))
    fetched = []

    def fetch(spec):
        fetched.append(spec.ref)
        return snapshot({"a.txt": "one\n"})

    assert history.backfill(d, fetch) == 1
    runs = d.store.session_runs(sid)
    assert "+two" in runs[0].turn_changes and "b.txt" in runs[1].turn_changes and "a.txt" not in runs[1].turn_changes
    assert fetched == ["aaaa"]
    assert history.backfill(d, fetch) == 0  # once


def test_live_events_and_whats_new_since(tmp_path, monkeypatch):
    """Opening and updating a pull request, a merge GitHub knows of before
    the next turn does, and a commit to the server, as the run page sees
    them."""
    from fastapi.testclient import TestClient

    from dispatcher.main import create_app
    from dispatcher.sessions import SessionFiles

    from test_dispatcher import SECRET

    snap = repos.Snapshot(repo="o/r", commit="a" * 40, tar=b"", files=0)
    monkeypatch.setattr(repos, "fetch", lambda spec: snap)
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="o/r"), direct_apply=True)
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    first, _, _ = d.accept_manual("test", "change a", "chris")
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS", changes=D1, turn_changes=D1)
    asyncio.run(d.handle_manual(first, "change a"))
    sid = first.session_id

    def page():
        with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
            return client.get(f"/sessions/{sid}", headers={"Authorization": "Bearer t0k"}).json()

    got = page()
    assert got["runs"][0]["turn_changes"] == D1 and got["events"] == [] and got["since"] is None
    assert asyncio.run(d.pull_request(sid, "chris"))[1] == "opened"
    got = page()
    assert [(e["kind"], e["after_run"], e["number"]) for e in got["events"]] == [("pr-opened", first.id, 9)]
    assert got["since"] == {"kind": "pr", "number": 9, "url": "https://github.com/o/r/pull/9", "diff": ""}

    # The next turn changes something: that's what's new since the pull request.
    second, _, _ = d.accept_manual("test", "add b", "chris", sid)
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS", changes=D2,
                         turn_changes="TURN2", since_pr="SINCE")
    asyncio.run(d.handle_manual(second, "add b"))
    assert page()["since"]["diff"] == "SINCE"

    # Merged on GitHub, before the next turn notices: shown as pending.
    d.github.state = "merged"
    d._pull_cache.clear()
    got = page()
    assert got["events"][-1]["kind"] == "pr-merged" and got["events"][-1]["pending"] is True
    assert got["since"]["kind"] == "merged" and got["since"]["diff"] == "SINCE"
    # The next turn records it, after the turn before it.
    third, _, _ = d.accept_manual("test", "more", "chris", sid)
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS", changes="AFTER", turn_changes="T3")
    asyncio.run(d.handle_manual(third, "more"))
    got = page()
    merged = [e for e in got["events"] if e["kind"] == "pr-merged"]
    assert len(merged) == 1 and merged[0]["after_run"] == second.id and merged[0]["by"] == "gizmo385"
    assert got["since"] == {"kind": "merged", "number": 9, "url": "https://github.com/o/r/pull/9", "diff": "AFTER"}

    # A commit to the server.
    sha = d.pending_patch(sid)[2]["sha256"]
    assert d.record_applied(sid, sha, "abc1234def", "chris") == (200, "recorded")
    got = page()
    assert got["events"][-1]["kind"] == "applied" and got["events"][-1]["after_run"] == third.id
    assert got["since"] == {"kind": "applied", "commit": "abc1234def", "diff": ""}


def test_the_session_wrapper_reports_the_turns_own_diff_and_since_the_pull_request(tmp_path):
    """SESSION_SH with a stub claude that edits one file: the turn's diff is
    only that edit, though the repo copy had earlier changes, and the change
    since the pull request is everything after its tag."""
    from dispatcher.jobs import SESSION_SH, SINCE_PR_MARK, TURN_MARK, split_marked, split_session_output

    work, scratch, bin_ = tmp_path / "work", tmp_path / "tmp", tmp_path / "bin"
    repo = work / "repo"
    for p in (repo, scratch, bin_):
        p.mkdir(parents=True)
    (bin_ / "claude").write_text(f"#!/bin/sh\ncat > /dev/null\necho 'turn' >> {repo}/notes.md\n"
                                 "echo '{\"result\": \"ok\"}'\n")
    (bin_ / "claude").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "C",
           "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@x"}
    (repo / "compose.yaml").write_text("image: v1\n")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "snapshot")
    git(repo, "tag", "dispatcher-snapshot")
    (repo / "compose.yaml").write_text("image: v2\n")  # an earlier turn, in the pull request
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "pr")
    git(repo, "tag", "dispatcher-pr")
    (repo / "README.md").write_text("after the pr\n")  # an earlier turn, after it

    script = SESSION_SH.replace("/tmp/", f"{scratch}/").replace("/work", str(work))
    out = subprocess.run(["sh", "-c", script, "claude"], input=b"hello", capture_output=True,
                         env={**env, "INPUT_BYTES": "0", "STATE_BYTES": "0"}).stdout.decode()
    turn, since = split_marked(out, TURN_MARK), split_marked(out, SINCE_PR_MARK)
    so_far = split_session_output(out)[1]
    assert "notes.md" in turn and "README.md" not in turn and "compose.yaml" not in turn
    assert "notes.md" in since and "README.md" in since and "compose.yaml" not in since
    assert {"notes.md", "README.md", "compose.yaml"} <= history.touched(so_far)

    # A turn that changes nothing reports an empty diff, not an unknown one;
    # without the tag there's no change since a pull request.
    (bin_ / "claude").write_text("#!/bin/sh\ncat > /dev/null\necho '{\"result\": \"ok\"}'\n")
    git(repo, "tag", "-d", "dispatcher-pr")
    out = subprocess.run(["sh", "-c", script, "claude"], input=b"hello", capture_output=True,
                         env={**env, "INPUT_BYTES": "0", "STATE_BYTES": "0"}).stdout.decode()
    assert split_marked(out, TURN_MARK) == "" and split_marked(out, SINCE_PR_MARK) is None
