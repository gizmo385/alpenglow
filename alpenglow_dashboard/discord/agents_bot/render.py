"""Turning a run into Discord messages.

Agent text is untrusted (anything the agent read could have steered it), and
Discord does two things with message text that the dashboard doesn't:

- It fetches every URL to build a preview, so a link in an answer would be
  requested by Discord with whatever the agent put in it. Every message the
  bot sends suppresses embeds (bot.py), and masked links ``[text](url)`` are
  rewritten to show the real URL, so a link can't pose as another.
- It pings on ``@everyone`` and role mentions. Every message sets allowed
  mentions to none except the bot's own ping of the caller (bot.py).

Discord also has a 2,000-character message limit and no Markdown tables, so
long answers are split and tables become fixed-width code blocks.
"""

from __future__ import annotations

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
            emit()
        cur.append(raw)
        size += len(raw) + 1
        if raw.strip().startswith("```"):
            fence = None if fence else raw.strip()
    if cur and any(c.strip() for c in cur):
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()]


def header(agent: str, request: str) -> str:
    first = activity.cut(request.splitlines()[0] if request.strip() else "", 150)
    return f"**{activity.escape(agent)}** · {activity.escape(first)}"


def refused_note(blocked: dict[str, int] | None) -> str:
    if not blocked:
        return ""
    hosts = ", ".join(f"{activity.escape(h)} ({n}×)" for h, n in sorted(blocked.items(), key=lambda kv: -kv[1])[:5])
    return f"-# Refused: {hosts}. Add a site to this agent's egress in agent.yaml to allow it."


def run_messages(agent: str, request: str, run: dict, steps: list[dict]) -> tuple[list[str], str | None]:
    """The message texts for a run: the first one (edited in place as the run
    goes) and any that follow it, plus the whole answer as a file's text when
    it's too long to post. While it's running there's only the first."""
    top = [header(agent, request), activity.line(steps, run.get("status", "queued"))]
    if run.get("status") not in ("done", "failed"):
        return ["\n".join(top)], None
    answer = clean(run.get("result") or "(no answer)")
    note = refused_note(run.get("blocked"))
    attach = None
    if len(answer) > ATTACH_OVER:
        attach = answer
        answer = split(answer, LIMIT - 400)[0] + "\n\n-# The full answer is attached as answer.md."
    head = "\n".join(top)
    parts = split(answer, LIMIT - len(head) - 1)
    messages = ["\n".join([head, parts[0]]), *parts[1:]]
    if note:
        if len(messages[-1]) + len(note) + 1 <= LIMIT:
            messages[-1] += "\n" + note
        else:
            messages.append(note)
    return messages, attach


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
