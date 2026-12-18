"""Turning a run into Discord messages.

Agent text is untrusted (anything the agent read could have steered it), and
Discord does two things with message text that the dashboard doesn't:

- It fetches every URL to build a preview, so a link in an answer would be
  requested by Discord with whatever the agent put in it. Every message the
  bot sends suppresses embeds (bot.py), and masked links ``[text](url)`` are
  rewritten to show the real URL, so a link can't pose as another.
- It pings on ``@everyone`` and role mentions. Every message sets allowed
  mentions to none (bot.py).

Discord also has a 2,000-character message limit and no Markdown tables, so
long answers are split and tables become fixed-width code blocks.
"""

from __future__ import annotations

import datetime as dt
import re

from . import activity

LIMIT = 1900  # under Discord's 2,000, with room for a closing fence
ATTACH_OVER = 6000  # longer answers go in as answer.md instead of a stream of messages
MASKED = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^\s)]+)\)")


def unmask_links(text: str) -> str:
    """``[text](url)`` → ``text (<url>)``: the URL is shown, and in angle
    brackets Discord doesn't preview it."""
    return MASKED.sub(lambda m: f"{m.group(1)} (<{m.group(2)}>)", text)


def tables_to_code(text: str) -> str:
    """Markdown tables (runs of lines starting with ``|``) as code blocks,
    since Discord shows them as raw pipes otherwise."""
    out: list[str] = []
    table: list[str] = []
    fenced = False

    def flush() -> None:
        if table:
            out.extend(["```", *table, "```"])
            table.clear()

    for raw in text.split("\n"):
        if raw.strip().startswith("```"):
            flush()
            fenced = not fenced
            out.append(raw)
            continue
        if not fenced and raw.strip().startswith("|"):
            table.append(raw.rstrip())
            continue
        flush()
        out.append(raw)
    flush()
    return "\n".join(out)


def clean(text: str) -> str:
    return tables_to_code(unmask_links(text.strip()))


def _paragraph_tail(lines: list[str]) -> list[str]:
    """The lines after the last blank line, to move to the next piece so a
    break falls between paragraphs (and a heading stays with what follows
    it). Only when that's a short tail with no code fence in it."""
    for i in range(len(lines) - 1, 0, -1):
        if not lines[i].strip():
            tail = lines[i + 1:]
            if i < len(lines) // 2 or any(t.strip().startswith("```") for t in tail):
                return []
            return tail
    return []


def split(text: str, limit: int = LIMIT) -> list[str]:
    """Pieces of at most ``limit`` characters, broken between lines, closing
    and reopening a code fence that spans a break."""
    chunks: list[str] = []
    cur: list[str] = []
    size = 0
    fence: str | None = None  # the open fence line, e.g. "```yaml"

    def emit() -> None:
        nonlocal cur, size
        body = "\n".join(cur)
        if fence:
            body += "\n```"
        chunks.append(body)
        cur = [fence] if fence else []
        size = len(fence) + 1 if fence else 0

    for raw in text.split("\n"):
        while len(raw) > limit - 10:  # a single huge line
            head, raw = raw[: limit - 10], raw[limit - 10:]
            if cur:
                emit()
            cur.append(head)
            size = len(head)
            emit()
        if size + len(raw) + 1 + (4 if fence else 0) > limit and cur:
            carry = _paragraph_tail(cur) if fence is None else []
            if carry:
                del cur[len(cur) - len(carry):]
            emit()
            if carry:
                cur.extend(carry)
                size = sum(len(c) + 1 for c in cur)
        cur.append(raw)
        size += len(raw) + 1
        if raw.strip().startswith("```"):
            fence = None if fence else raw.strip()
    if cur and any(c.strip() for c in cur):
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()]


def header(request: str) -> str:
    """The question, quoted, so it reads apart from the answer under it."""
    first = activity.cut(request.splitlines()[0] if request.strip() else "", 150)
    return f"> {activity.escape(first)}"


def status_line(agent: str, steps: list[dict], status: str) -> str:
    """The activity line with the agent's name in front, as subtext:
    ``-# upgrade · ✓ Read 3 files``."""
    return activity.line(steps, status).replace("-# ", f"-# {activity.escape(agent)} · ", 1)


def refused_note(blocked: dict[str, int] | None) -> str:
    if not blocked:
        return ""
    hosts = ", ".join(f"{activity.escape(h)} ({n}×)" for h, n in sorted(blocked.items(), key=lambda kv: -kv[1])[:5])
    return f"-# Refused: {hosts}. Add a site to this agent's egress in agent.yaml to allow it."


def _when(value) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def took(run: dict) -> str:
    """How long the run took and what it cost, e.g. "1 min · $0.44"."""
    bits = []
    start, end = _when(run.get("started_at")), _when(run.get("finished_at"))
    if start and end:
        secs = max(0, (end - start).total_seconds())
        bits.append(f"{round(secs)} s" if secs < 60 else f"{round(secs / 60)} min")
    if isinstance(run.get("cost_usd"), (int, float)):
        bits.append(f"${run['cost_usd']:.2f}")
    return " · ".join(bits)


def footer(agent: str, run: dict, steps: list[dict]) -> str:
    """The finished run's subtext: which agent, what it did, then time and cost."""
    line = status_line(agent, steps, run.get("status", "done"))
    extra = took(run)
    return f"{line} · {extra}" if extra else line


def run_messages(agent: str, request: str, run: dict, steps: list[dict],
                 quote: bool = True) -> tuple[list[str], str | None]:
    """The message texts for a run: the first one (edited in place as the run
    goes) and any that follow it, plus the whole answer as a file's text when
    it's too long to post.

    While it runs there's one message, the quoted question over the agent's
    name and activity line. When it's done the answer follows the question directly, and the
    activity line moves to the end as a footer with the time and cost.

    ``quote=False`` leaves the question out, for a reply in a conversation's
    thread, where the person's own message is right above it."""
    head = header(request) if quote else ""
    if run.get("model"):
        agent = f"{agent} · {run['model']}"
    if run.get("status") not in ("done", "failed"):
        live = status_line(agent, steps, run.get("status", "queued"))
        return ["\n".join([head, live]) if head else live], None
    answer = clean(run.get("result") or "(no answer)")
    attach = None
    if len(answer) > ATTACH_OVER:
        attach = answer
        answer = split(answer, LIMIT - 400)[0] + "\n\n-# The full answer is attached as answer.md."
    tail = "\n".join(t for t in (footer(agent, run, steps), refused_note(run.get("blocked"))) if t)
    parts = split(answer, LIMIT - len(head) - 1)
    messages = ["\n".join([head, parts[0]]) if head else parts[0], *parts[1:]]
    if len(messages[-1]) + len(tail) + 1 <= LIMIT:
        messages[-1] += "\n" + tail
    else:
        messages.append(tail)
    return messages, attach


def _unix(value) -> int | None:
    when = _when(value)
    return int(when.timestamp()) if when else None


# How a waiting permission request of each kind is put to a person (the
# dispatcher's permissions.py has the kinds). ``{subject}`` is the thing asked
# for. A kind without an entry is still shown, in plain words.
ASKS = {"site": "It wants to reach {subject}."}


def hold_kind(hold: dict) -> tuple[str, str]:
    """A hold's kind and subject. Ones from before requests had kinds are
    sites, named by ``host``."""
    return str(hold.get("kind") or "site"), str(hold.get("subject") or hold.get("host") or "?")


def hold_text(hold: dict) -> str:
    """One thing an agent is waiting (or waited) on a person for: a site the
    egress proxy is holding, or any other kind of permission request."""
    kind, subject = hold_kind(hold)
    subject = f"`{subject.replace('`', '')}`"
    by = activity.escape(str(hold.get("by") or "someone"))
    state = hold.get("state")
    if state == "waiting":
        until = _unix(hold.get("until"))
        when = f", or it's refused <t:{until}:R>" if until else ""
        ask = ASKS.get(kind, f"It's asking for permission ({activity.escape(kind)}): {{subject}}.")
        return f"⏸ {ask.format(subject=subject)} Allow it for this conversation{when}?"
    if state == "allowed":
        return f"-# ✓ {subject} allowed by {by}"
    if state == "blocked":
        return f"-# ✗ {subject} denied by {by} for this conversation"
    return f"-# ✗ {subject} was refused: nobody answered in time."


def link_text(link: dict) -> str:
    """A link from a proving stack to a real service's port that an agent
    asked for: what it is, the agent's reason in its own words, and what
    allowing does."""
    d = link.get("detail") or {}
    stack = f"`{str(d.get('stack', '?')).replace('`', '')}`"
    target = f"`{str(d.get('target', '?')).replace('`', '')}:{d.get('port', '?')}`"
    by = activity.escape(str(link.get("by") or "someone"))
    state = link.get("state")
    if state == "allowed":
        return f"-# ✓ {stack} may reach {target}, allowed by {by}"
    if state == "blocked":
        return f"-# ✗ {stack} may not reach {target}, blocked by {by}"
    lines = [f"⏸ It wants its proving stack {stack} to reach {target} on the server."]
    if reason := str(d.get("reason") or "").strip():
        lines.append(f"> {activity.escape(reason[:300])}")
    if d.get("guarded"):
        lines.append("⚠ Caddy puts a login in front of this service. A link goes around it.")
    lines.append("Allow it for this stack? It connects straight to that one port, until the stack is taken down "
                 "or you revoke it on the dashboard.")
    return "\n".join(lines)


# The most of a call's arguments a card shows. The brokers refuse calls
# whose arguments are longer (brokers/actions.py, ARGS_SHOWN_MAX), so a card
# never cuts what it asks a person to allow; if one ever would, it shows no
# Allow button (action_fits) and points to the run page instead.
ARGS_MAX = 1200

BROKER_NAMES = {"docker": "Docker", "uptime": "Uptime Kuma", "keycloak": "Keycloak", "signoz": "SigNoz",
                "updates": "Updates", "crowdsec": "CrowdSec", "agents": "Other agents"}
FENCE = "`" * 3


def action_text(act: dict) -> str:
    """A broker call an agent is waiting on a person for (restart a
    container, change a monitor, create a Keycloak client): what it would do, its
    exact arguments, and what allowing does."""
    d = act.get("detail") or {}
    broker = str(d.get("broker") or "?")
    summary = activity.escape(str(d.get("summary") or d.get("tool") or "?")[:300])
    what = f"{BROKER_NAMES.get(broker, broker)}: {summary}"
    by = activity.escape(str(act.get("by") or "someone"))
    state = act.get("state")
    if state == "allowed":
        outcome = str(d.get("outcome") or "")
        outcome = outcome if outcome in ("ran", "failed") else ""
        return f"-# ✓ {what}, allowed by {by}" + (f" ({outcome})" if outcome else "")
    if state == "blocked":
        return f"-# ✗ {what}, kept blocked by {by}"
    if state == "refused":
        return f"-# ✗ {what}: nobody answered within a day."
    if not action_fits(act):
        return (f"⏸ It wants to run **{what}**, with arguments too long to show here in full. "
                "Answer it on the conversation's page in the dashboard, where they are.")
    args = str(d.get("args") or "").replace(FENCE, "` ` `")
    lines = [f"⏸ It wants to run **{what}**", f"{FENCE}json\n{args}\n{FENCE}"]
    if d.get("sensitive"):
        lines.append("⚠ What this returns goes to the agent, which can reach the internet.")
    lines.append("Allow this one call, exactly as shown? If the turn is over, allowing runs it and the "
                 "conversation carries on with the result.")
    return "\n".join(lines)


def action_fits(act: dict) -> bool:
    """Whether the card can show a call's arguments whole, which it must to
    offer Allow."""
    d = act.get("detail") or {}
    return len(str(d.get("args") or "").replace(FENCE, "` ` `")) <= ARGS_MAX


def starter(agent: str, request: str) -> str:
    """The channel message a conversation's thread hangs off: the question
    as written (not quoted, it's all there is above the subtext)."""
    sub = f"\n-# {activity.escape(agent)} · the conversation is in the thread below"
    text = activity.escape(request.strip())
    room = 1900 - len(sub)
    if len(text) > room:
        text = text[: room - 1]
        if (len(text) - len(text.rstrip("\\"))) % 2:  # cut between an escape and its character
            text = text[:-1]
        text = text.rstrip() + "…"
    return text + sub


def route_question(candidates: list[str], reason: str | None) -> str:
    """The reply to a mention the router wasn't sure about: which agent
    should take it, with a button for each likely one. ``reason`` is the
    router model's own words, so it's escaped and cut."""
    if candidates:
        text = "Which agent should take this?"
    else:
        text = "That didn't look like a job for any of the agents. If it was, pick one:"
    if reason and reason.strip():
        text += f"\n-# {activity.escape(activity.cut(' '.join(reason.split()), 200))}"
    return text


def thread_name(request: str) -> str:
    first = request.strip().splitlines()[0] if request.strip() else "Conversation"
    return activity.cut(first, 90)


def steps_text(steps: list[dict]) -> str:
    """The full timeline, for the Steps button."""
    if not steps:
        return "No steps recorded yet."
    lines = []
    for s in steps:
        secs = int(s.get("at_ms") or 0) // 1000
        stamp = f"{secs // 60:>3}:{secs % 60:02d}"
        kind = s.get("kind")
        if kind == "tool":
            lines.append(f"{stamp}  {str(s.get('tool'))[:12]:<12} {activity.cut(s.get('text') or '', 80)}")
        elif kind == "tool_error":
            lines.append(f"{stamp}  ✗ failed    {activity.cut(s.get('text') or '', 80)}")
        elif kind in ("start", "end"):
            lines.append(f"{stamp}  {activity.cut(s.get('text') or '', 90)}")
        elif kind == "think":
            lines.append(f"{stamp}  (thinking)  {activity.cut(s.get('text') or '', 70)}")
        elif kind == "text":
            lines.append(f"{stamp}  (wrote)     {activity.cut(s.get('text') or '', 70)}")
    body = "\n".join(lines).replace("```", "'''")
    if len(body) > LIMIT - 60:
        body = body[: LIMIT - 80].rsplit("\n", 1)[0] + "\n…"
    return f"```\n{body}\n```"


def _code(text: str) -> str:
    return "`" + str(text).replace("`", "'")[:120] + "`"


def apply_summary(preview: dict) -> str:
    """The Apply to server modal's text: what changes, and what it means."""
    files = preview.get("files") or []
    added = sum(int(f.get("added") or 0) for f in files)
    removed = sum(int(f.get("removed") or 0) for f in files)
    lines = [f"**{len(files)} file{'s' if len(files) != 1 else ''}, +{added} −{removed}**"
             + (" (only what changed since the last apply)" if preview.get("sinceApplied") else "")]
    for f in files[:10]:
        lines.append(f"- {_code(f.get('path'))} {f.get('status')}, +{f.get('added')} −{f.get('removed')}")
    if len(files) > 10:
        lines.append(f"- and {len(files) - 10} more")
    lines.append("")
    lines.append("Applies this diff to the server's local checkout and commits it there.")
    return "\n".join(lines)[:3800]


def applied_text(done: dict, public_url: str) -> str:
    """The thread's note once it's applied."""
    files = ", ".join(_code(f.get("path")) for f in (done.get("files") or [])[:10])
    commit = str(done.get("commit") or "")[:12]
    text = f"Applied to the server's checkout as {_code(commit)}: {files}. Not pushed to GitHub."
    services = done.get("services") or []
    if services:
        links = ", ".join(f"[{s}](<{public_url}/services/{s}>)" for s in services)
        text += f" Restart {links} to pick it up."
    return text
