"""Per-turn diffs and events for conversations from before they were recorded.

A session run used to keep only its change so far (``runs.changes``, the
whole diff against the repo copy it started from), so the run page couldn't
show what one turn did on its own, or say when a pull request was opened or
merged. New runs record both (jobs.py, main.py). This works them out once for
the sessions from before, in the background after a start:

- **Each turn's own diff.** Two turns' diffs so far are against the same
  commit (``runs.repo``), so applying each to that commit's files and
  diffing the two results gives exactly what the later turn changed. Only
  the files either diff touches are needed, out of GitHub's archive of the
  commit. A turn can't be worked out when its diff so far (or the one before
  it) was cut off at the size limit, has a binary file, failed without one,
  or is the first after a merge (it started from a different commit, with
  what came after the pull request carried over). Those get no per-turn diff.
- **Events.** Pull requests from the session's branches (``claude/<agent>-
  <session>``, then ``-2``, ``-3``…): when each was opened, each later
  commit (an update), and when it was merged or closed. The last commit to
  the server (``sessions.applied_*``); earlier ones weren't kept. Each goes
  after the last turn that had finished by then.

It never touches a session again once done (``sessions.history_done``), and
nothing it finds replaces what was recorded live.
"""

from __future__ import annotations

import datetime as dt
import difflib
import io
import logging
import re
import tarfile
from dataclasses import dataclass, field

import httpx

from . import repos
from .config import RepoInput
from .github_app import GitHubError
from .store import CHANGES_MAX_CHARS, Run, Session, SessionEvent

log = logging.getLogger("dispatcher.history")

# A diff this long may have been cut off at the limit.
TRUNCATED_AT = CHANGES_MAX_CHARS - 1024


class Unknown(Exception):
    """A diff that can't be applied or worked out exactly."""


# ── unified diffs ─────────────────────────────────────────────────────────


@dataclass
class FilePatch:
    old: str | None  # None: a new file
    new: str | None  # None: deleted
    hunks: list[tuple[int, list[str]]] = field(default_factory=list)  # (old start, lines with their +/-/space)


def parse(diff: str) -> list[FilePatch]:
    """git diff output, file by file. Raises Unknown for what it can't
    apply: binary files and anything it doesn't follow."""
    out: list[FilePatch] = []
    cur: FilePatch | None = None
    in_hunk = False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            m = re.fullmatch(r"diff --git a/(.*) b/(.*)", line)
            if not m:
                raise Unknown(f"can't read {line!r}")
            cur = FilePatch(old=m.group(1), new=m.group(2))
            out.append(cur)
            in_hunk = False
            continue
        if cur is None:
            if line:
                raise Unknown("text before the first file")
            continue
        if not in_hunk:
            if line.startswith("new file mode"):
                cur.old = None
            elif line.startswith("deleted file mode"):
                cur.new = None
            elif line.startswith("rename from "):
                cur.old = line[len("rename from "):]
            elif line.startswith("rename to "):
                cur.new = line[len("rename to "):]
            elif line.startswith(("Binary files", "GIT binary patch")):
                raise Unknown("a binary file")
        h = re.match(r"@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line)
        if h:
            cur.hunks.append((int(h.group(1)), []))
            in_hunk = True
            continue
        if in_hunk and line[:1] in ("+", "-", " ", "\\"):
            cur.hunks[-1][1].append(line)
        elif in_hunk and line == "":
            cur.hunks[-1][1].append(" ")  # a blank context line some tools trim
    # A trailing blank context line is the diff's own final newline.
    for p in out:
        if p.hunks and p.hunks[-1][1] and p.hunks[-1][1][-1] == " ":
            p.hunks[-1][1].pop()
    return out


def _lines(text: str) -> tuple[list[str], bool]:
    """A file as lines, and whether it ends with a newline."""
    if text == "":
        return [], True
    ends = text.endswith("\n")
    return (text[:-1] if ends else text).split("\n"), ends


def _text(lines: list[str], ends: bool) -> str:
    return "\n".join(lines) + ("\n" if ends and lines else "")


def apply(base: dict[str, str | None], diff: str) -> dict[str, str | None]:
    """The files ``diff`` touches, as they are after it's applied to
    ``base`` (None for a file that doesn't exist). Every hunk must match
    exactly where it says, as a diff git made from that base does."""
    after: dict[str, str | None] = {}
    for p in parse(diff):
        if p.old is None:
            src = ""
        else:
            src = base.get(p.old)
            if src is None:
                raise Unknown(f"{p.old} isn't in the commit")
        lines, ends = _lines(src)
        new: list[str] = []
        new_ends = ends
        pos = 0
        for start, hunk in p.hunks:
            at = max(start - 1, 0) if hunk and any(l[:1] in ("-", " ") for l in hunk) else start
            if at < pos or at > len(lines):
                raise Unknown(f"a hunk in {p.old or p.new} is out of place")
            new.extend(lines[pos:at])
            pos = at
            last = ""
            for line in hunk:
                kind, body = line[:1], line[1:]
                if kind == "\\":
                    if last in ("+", " "):
                        new_ends = False  # the new file's last line has no newline
                    last = kind
                    continue
                if kind in ("-", " "):
                    if pos >= len(lines) or lines[pos] != body:
                        raise Unknown(f"{p.old} doesn't match its diff")
                    pos += 1
                if kind in ("+", " "):
                    new.append(body)
                    if kind == "+":
                        new_ends = True
                last = kind
        if pos < len(lines):
            new_ends = ends  # the end of the file is as it was
        new.extend(lines[pos:])
        if p.old is not None and p.old != p.new:
            after[p.old] = None  # deleted, or renamed away
        if p.new is not None:
            after[p.new] = _text(new, new_ends)
    return after


def file_diff(path: str, old: str | None, new: str | None) -> str:
    """One file's change, as git diff would show it."""
    a, b = (old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True)
    head = [f"diff --git a/{path} b/{path}"]
    if old is None:
        head.append("new file mode 100644")
    elif new is None:
        head.append("deleted file mode 100644")
    head += [f"--- {'/dev/null' if old is None else 'a/' + path}", f"+++ {'/dev/null' if new is None else 'b/' + path}"]
    body = []
    for line in list(difflib.unified_diff(a, b, n=3))[2:]:
        # A last line without a newline is marked the way git marks it.
        body.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "\n".join(head) + "\n" + "".join(body)


def between(base: dict[str, str | None], before: str, after: str) -> str:
    """What changed from ``before`` to ``after``, two diffs of the same base."""
    if len(before) >= TRUNCATED_AT or len(after) >= TRUNCATED_AT:
        raise Unknown("a diff was cut off at the size limit")
    one, two = apply(base, before), apply(base, after)
    parts = []
    for path in sorted(set(one) | set(two)):
        old = one[path] if path in one else base.get(path)
        new = two[path] if path in two else base.get(path)
        if old != new:
            parts.append(file_diff(path, old, new))
    return "".join(parts)


def touched(*diffs: str) -> set[str]:
    paths: set[str] = set()
    for d in diffs:
        for p in parse(d):
            paths.update(x for x in (p.old, p.new) if x)
    return paths


def files_at(snapshot: repos.Snapshot, paths: set[str]) -> dict[str, str | None]:
    """``paths`` out of a repo snapshot (repos.build's tar), as text."""
    found: dict[str, str | None] = {p: None for p in paths}
    with tarfile.open(fileobj=io.BytesIO(snapshot.tar)) as tar:
        for m in tar:
            name = m.name.removeprefix("repo/")
            if m.isfile() and name in found:
                f = tar.extractfile(m)
                found[name] = f.read().decode(errors="replace") if f else None
    return found


# ── a session ─────────────────────────────────────────────────────────────


def turn_diffs(runs: list[Run], base_files) -> dict[str, str]:
    """Each run's own diff, where it can be worked out and isn't known yet.
    ``base_files(label, paths)`` gives the files at a run's starting commit."""
    out: dict[str, str] = {}
    prev: tuple[str | None, str | None] = (runs[0].repo if runs else None, "")
    for r in runs:
        if r.status in ("queued", "running"):
            break
        if r.changes is None and r.status != "done":
            continue  # stopped without saving: the next turn carries on from before it
        so_far = r.changes or ""
        if r.turn_changes is not None:
            prev = (r.repo, so_far)
            continue
        label, before = prev
        prev = (r.repo, so_far)
        if before is None or not r.repo or label != r.repo:
            continue  # unknown, or the first turn after a merge
        try:
            out[r.id] = between(base_files(r.repo, touched(before, so_far)), before, so_far) if (before or so_far) else ""
        except Unknown as err:
            log.info("run %s: no per-turn diff: %s", r.id, err)
            if len(so_far) >= TRUNCATED_AT:
                prev = (r.repo, None)
    return out


def _after(runs: list[Run], at: dt.datetime) -> str | None:
    """The last run that had finished by ``at``."""
    done = [r for r in runs if (r.finished_at or r.created_at) <= at]
    return done[-1].id if done else None


def _time(value) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def events(sess: Session, runs: list[Run], agent: str, repo: str | None, github) -> list[SessionEvent]:
    """What became of the session's changes, as far as GitHub and the
    session's row still say."""
    out: list[SessionEvent] = []
    if repo and github is not None:
        for n in range(sess.pr_round + 1):
            branch = f"claude/{agent}-{sess.id}" + (f"-{n + 1}" if n else "")
            try:
                pulls = github.pulls_for_branch(repo, branch)
            except (GitHubError, httpx.HTTPError) as err:
                log.info("session %s: couldn't look up %s: %s", sess.id, branch, err)
                continue
            for pr in pulls:
                common = {"number": pr["number"], "url": pr.get("url"), "backfilled": True}
                opened = _time(pr.get("opened_at"))
                commits = [t for t in (_time(c) for c in pr.get("commits", [])) if t]
                if opened:
                    out.append(SessionEvent("pr-opened", _after(runs, opened), opened, **common))
                for t in commits[1:]:
                    out.append(SessionEvent("pr-updated", _after(runs, t), t, **common))
                ended = _time(pr.get("at"))
                if pr.get("state") in ("merged", "closed") and ended:
                    kind = "pr-merged" if pr["state"] == "merged" else "pr-closed"
                    out.append(SessionEvent(kind, _after(runs, ended), ended, by=pr.get("by"), **common))
    if sess.applied_at and sess.applied_commit:
        out.append(SessionEvent("applied", _after(runs, sess.applied_at), sess.applied_at,
                                commit=sess.applied_commit, by=sess.applied_by, backfilled=True))
    return sorted(out, key=lambda e: e.at)


def backfill(dispatcher, fetch=repos.fetch) -> int:
    """Work out the history of every session that doesn't have it yet.
    Returns how many sessions were done."""
    store = dispatcher.store
    snapshots: dict[str, repos.Snapshot | None] = {}

    def base_files(label: str, paths: set[str]) -> dict[str, str | None]:
        if label not in snapshots:
            name, _, commit = label.partition("@")
            try:
                snapshots[label] = fetch(RepoInput(repo=name, ref=commit))
            except repos.RepoError as err:
                log.info("couldn't fetch %s: %s", label, err)
                snapshots[label] = None
        snap = snapshots[label]
        if snap is None:
            raise Unknown(f"couldn't fetch {label}")
        return files_at(snap, paths)

    done = 0
    while sessions := store.sessions_without_history():
        for sess in sessions:
            runs = store.session_runs(sess.id)
            profile = dispatcher.cfg.profiles.get(sess.profile)
            repo = profile.repo.repo if profile and profile.repo else None
            try:
                diffs = turn_diffs(runs, base_files)
                found = events(sess, runs, sess.profile, repo, dispatcher.github)
            except Exception:
                log.exception("session %s: couldn't work out its history", sess.id)
                diffs, found = {}, []
            # Anything logged live since the upgrade is the record from then on.
            live = [e.at for e in store.session_events(sess.id)]
            found = [e for e in found if not live or e.at < min(live)]
            store.history_found(sess.id, diffs, found)
            done += 1
            if len(snapshots) > 8:
                snapshots.clear()
    if done:
        log.info("worked out the per-turn history of %d older conversation(s)", done)
    return done


def backfill_logged(dispatcher) -> None:
    """backfill, for a background task: a failure is only logged, and the
    sessions it didn't get to are tried again on the next start."""
    try:
        backfill(dispatcher)
    except Exception:
        log.exception("couldn't work out the history of older conversations")
