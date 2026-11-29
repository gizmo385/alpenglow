"""Claude's security verdicts, read back off the Security cards.

The dispatcher's ``security`` profile labels each card ``Verdict: Act now``,
``Verdict: Next upgrade``, ``Verdict: Waiting on upstream`` or ``Verdict: Not
affected``, and Claude's reply opens with the same verdict and one sentence on
why.

The verdicts are sorted by what a person can do. **Act now** and **Next
upgrade** both mean there's a step to take (now, or with an upgrade or rebuild
that exists today). **Waiting on upstream** and **Not affected** mean there
isn't, so they're ``quiet``: the digest only counts them.

One rule is enforced here rather than left to the reviewer. **Next upgrade**
needs something to take. When the card says we run the latest release and the
image isn't built on the server, there is nothing, so that verdict is shown as
**Waiting on upstream**, unless the reply has a ``Mitigation:`` line naming a
step we can take without a new image (a config change, say).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import asdict, dataclass

from ..upgrades.verdicts import VERDICT_PREFIX, html_to_text, reason_from_comments
from .cards import nothing_to_take, GONE_FINDINGS_MARK, IMAGE_CHANGED_MARK, NEW_FINDINGS_MARK, REASSESS_MARK, SecurityCard

ACT_NOW, NEXT_UPGRADE, NOT_AFFECTED = "Act now", "Next upgrade", "Not affected"
UPSTREAM = "Waiting on upstream"
WAITING = "Waiting for assessment"
# Display order: most urgent first. ``quiet`` groups have nothing to do in them.
GROUPS = [
    {"name": ACT_NOW, "emoji": "🔴", "color": "#e08a8a"},
    {"name": NEXT_UPGRADE, "emoji": "🟡", "color": "#f5b942"},
    {"name": UPSTREAM, "emoji": "🔵", "color": "#8fb4d9", "quiet": True},
    {"name": NOT_AFFECTED, "emoji": "🟢", "color": "#6bd39a", "quiet": True},
    {"name": WAITING, "emoji": "⏳", "color": "#9e9e9e", "quiet": True},
]
VERDICTS = (ACT_NOW, NEXT_UPGRADE, UPSTREAM, NOT_AFFECTED)
QUIET = frozenset(g["name"] for g in GROUPS if g.get("quiet"))
COLORS = {g["name"]: g["color"] for g in GROUPS}


@dataclass(frozen=True)
class Verdict:
    service: str
    title: str
    group: str
    note: str = ""
    url: str | None = None
    card_id: int | None = None
    assessed_at: str | None = None  # when Claude gave this verdict
    # Waiting only: why the last assessment didn't come back, so the dashboard
    # shows a failure with a Retry instead of "being assessed" forever.
    failed: str | None = None

    @property
    def name(self) -> str:
        """The service's name: the card's title without its count of findings."""
        return self.title.split(":", 1)[0].strip() or self.service

    @property
    def color(self) -> str:
        return COLORS[self.group]


def verdict_from_labels(labels: list[dict] | None) -> str | None:
    for label in labels or []:
        title = str(label.get("title") or "")
        if title.startswith(VERDICT_PREFIX):
            name = title[len(VERDICT_PREFIX):].strip()
            for v in VERDICTS:
                if v.casefold() == name.casefold():
                    return v
    return None


def is_current(comments: list[dict]) -> bool:
    """False when Claude was asked to assess again after its last verdict:
    new findings arrived, the running image changed, an "Act now" card lost
    some of its findings, or a person asked for a reassessment."""
    last_verdict = last_new = -1
    for i, comment in enumerate(comments):
        text = html_to_text(comment.get("comment"))
        asked = "@claude" in text and any(mark in text for mark in (GONE_FINDINGS_MARK, IMAGE_CHANGED_MARK, REASSESS_MARK))
        if NEW_FINDINGS_MARK in text or asked:
            last_new = i
        elif re.search(r"verdict\W*(" + "|".join(map(re.escape, VERDICTS)) + ")", text, re.I):
            last_verdict = i
    return last_new < last_verdict or last_new == -1


# What the claude-dispatcher posts on a card (claude-dispatcher/app/dispatcher/main.py).
WORKING_MARK = "Working on this"
FAILED_MARKS = ("The job failed:", "The dispatcher hit an error")
REPLY_FOOTER = "— Claude, "
# A request with no answer after this long is taken as lost: the dispatcher
# restarted mid-job, or was down when Vikunja sent the webhook (Vikunja
# doesn't retry). Jobs time out after 20 minutes, so this leaves room for a
# long queue of them.
NO_REPLY_AFTER = dt.timedelta(hours=6)


def _when(value) -> dt.datetime | None:
    try:
        when = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.UTC)


def _failure_reason(text: str) -> str:
    """The first line of a failure comment worth showing: the reason, not the preamble."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(REPLY_FOOTER)]
    for i, line in enumerate(lines):
        if line.startswith(FAILED_MARKS[0]):
            rest = line[len(FAILED_MARKS[0]):].strip()
            return rest or (lines[i + 1] if i + 1 < len(lines) else "")
        if line.startswith(FAILED_MARKS[1]):
            return line
    return lines[0] if lines else ""


def failure(comments: list[dict], created: str | None, now: dt.datetime | None = None) -> str | None:
    """Why the newest request on a card got no verdict, or None if one may still come.

    The dispatcher answers each request (the card being filed, or an
    ``@claude`` comment) with "Working on this" and then either Claude's reply
    or "The job failed: ...". A failure, or no answer at all within
    ``NO_REPLY_AFTER``, means nothing more is coming until someone asks again.
    """
    now = now or dt.datetime.now(dt.UTC)
    state, since, reason = "asked", _when(created), ""
    for comment in comments:
        text = html_to_text(comment.get("comment"))
        if text.lower().startswith("@claude"):
            state, since = "asked", _when(comment.get("created"))
        elif text.startswith(WORKING_MARK):
            state, since = "working", _when(comment.get("created"))
        elif any(text.startswith(m) for m in FAILED_MARKS):
            state, reason = "failed", _failure_reason(text)
        elif REPLY_FOOTER in text:
            state = "replied"
    if state == "failed":
        return reason or "The job failed."
    if state in ("asked", "working") and since and now - since > NO_REPLY_AFTER:
        hours = int((now - since).total_seconds() // 3600)
        return f"No reply from Claude after {hours} hours: the dispatcher may have restarted or missed the request."
    return None


def card_url(public_url: str | None, card_id: int) -> str | None:
    return f"{public_url.rstrip('/')}/tasks/{card_id}" if public_url else None


def from_cards(cards: list[SecurityCard], comments: dict[int, list[dict]], public_url: str | None,
               now: dt.datetime | None = None) -> list[Verdict]:
    """Pure: one verdict per open card, most urgent first."""
    out = []
    for sc in cards:
        if sc.card.done or not sc.service:
            continue
        verdict = verdict_from_labels(sc.card.raw.get("labels")) or WAITING
        cs = comments.get(sc.card.id, [])
        if verdict != WAITING and not is_current(cs):
            verdict = WAITING
        note = reason_from_comments(cs, verdict) if verdict != WAITING else ""
        if verdict == NEXT_UPGRADE and nothing_to_take(sc.card.description) and not has_mitigation(cs):
            verdict = UPSTREAM  # the note stays: it's still why
        at = assessed_at(cs) if verdict != WAITING else None
        failed = failure(cs, sc.card.raw.get("created"), now) if verdict == WAITING else None
        out.append(Verdict(sc.service, sc.card.title, verdict, note, card_url(public_url, sc.card.id),
                           sc.card.id, at, failed))
    order = {g["name"]: i for i, g in enumerate(GROUPS)}
    return sorted(out, key=lambda v: (order[v.group], v.title.casefold()))


def _latest_reply(comments: list[dict]) -> tuple[str, str | None]:
    for comment in reversed(comments):
        text = html_to_text(comment.get("comment"))
        if re.match(r"\W*verdict\W*(" + "|".join(map(re.escape, VERDICTS)) + ")", text, re.I):
            return text, str(comment.get("created") or "") or None
    return "", None


_MITIGATION_RE = re.compile(r"^\W*mitigation\s*:\s*\S", re.I | re.M)


def has_mitigation(comments: list[dict]) -> bool:
    """Whether Claude's newest reply names a step that needs no new image."""
    return bool(_MITIGATION_RE.search(_latest_reply(comments)[0]))


def latest_reply(comments: list[dict]) -> str:
    """Claude's newest reply on a card: the last comment that opens with a verdict."""
    return _latest_reply(comments)[0]


def assessed_at(comments: list[dict]) -> str | None:
    """When that reply was written (Vikunja's timestamp on the comment)."""
    return _latest_reply(comments)[1]


def payload(verdicts: list[Verdict], repos: dict[str, str]) -> dict:
    """The tracker's annotations JSON (image-updates-tracker, annotations.py).

    ``repos`` maps a service to the GitHub repo the tracker follows, where
    known. Nothing open means no items, and the digest leaves the section out.
    """
    items = []
    for v in verdicts:
        d = asdict(v)
        d["name"] = v.name
        d["repo"] = repos.get(v.service, "")
        items.append(d)
    accent = "red" if any(v.group == ACT_NOW for v in verdicts) else "amber"
    return {"title": "Security", "link_label": "Open card", "accent": accent,
            "groups": GROUPS, "items": items}
