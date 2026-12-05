"""What a run did, step by step, from Claude Code's ``stream-json`` output.

Jobs run ``claude -p --output-format stream-json --verbose``, which prints one
JSON event per line as it works: the session starting, each assistant message
(text, thinking, tool calls), each tool result, and finally the ``result``
event the dispatcher has always read the answer from. The runner reads these
lines while the job runs and turns each event into zero or more short steps,
which the run table keeps and the dashboard shows as the run's timeline.

Steps are summaries for a person, not a transcript: tool inputs are cut to the
one argument that says what the call did (the URL, the query, the file), long
text is shortened, and successful tool results are left out. The full events,
inputs and results are in SigNoz.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

TEXT_MAX = 1500
DETAIL_MAX = 300
# The input field that best says what a tool call did, in order of preference.
SUMMARY_KEYS = ("url", "query", "file_path", "pattern", "path", "command", "prompt", "description", "container",
                "service", "filter")


@dataclass(frozen=True)
class Step:
    kind: str  # start, think, text, tool, tool_error, end
    text: str = ""
    tool: str | None = None


def cut(text: str, limit: int) -> str:
    text = " ".join(str(text).split()) if limit <= DETAIL_MAX else str(text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tool_summary(tool_input) -> str:
    if not isinstance(tool_input, dict):
        return cut(json.dumps(tool_input), DETAIL_MAX)
    for key in SUMMARY_KEYS:
        if tool_input.get(key):
            return cut(tool_input[key], DETAIL_MAX)
    return cut(json.dumps(tool_input, separators=(",", ":")), DETAIL_MAX)


def _result_text(content) -> str:
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def steps_from_event(event, tools: dict[str, str] | None = None) -> list[Step]:
    """The steps in one stream-json event. ``tools`` carries tool names
    across a run's events (tool_use id → name), so a failed tool result can
    say which tool failed; pass the same dict for every event of a run."""
    if not isinstance(event, dict):
        return []
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        model = event.get("model")
        return [Step("start", f"Started{f' on {model}' if model else ''}")]
    if kind == "result":
        if event.get("is_error"):
            return [Step("end", f"Stopped: {event.get('subtype') or 'error'}")]
        return [Step("end", "Finished")]
    message = event.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    out: list[Step] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if kind == "assistant" and btype == "text" and str(block.get("text", "")).strip():
            out.append(Step("text", cut(block["text"], TEXT_MAX)))
        elif kind == "assistant" and btype == "thinking" and str(block.get("thinking", "")).strip():
            out.append(Step("think", cut(block["thinking"], TEXT_MAX)))
        elif kind == "assistant" and btype == "tool_use":
            name = str(block.get("name") or "tool")
            if tools is not None and block.get("id"):
                tools[str(block["id"])] = name
            out.append(Step("tool", tool_summary(block.get("input")), tool=name))
        elif kind == "user" and btype == "tool_result" and block.get("is_error"):
            name = tools.get(str(block.get("tool_use_id"))) if tools is not None else None
            out.append(Step("tool_error", cut(_result_text(block.get("content")), DETAIL_MAX), tool=name))
    return out


def steps_from_line(line: bytes | str, tools: dict[str, str] | None = None) -> list[Step]:
    try:
        return steps_from_event(json.loads(line), tools)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return []
