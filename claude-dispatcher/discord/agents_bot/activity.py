"""The one-line summary of what a run is doing, as Discord subtext.

Built from the dispatcher's steps (``GET /runs/<id>/steps``): each kind of
tool call counted once, in the order it first appeared, failures in italics at
the end, and while the run is going, what it's doing right now::

    -# ✓ Searched for tools, Ran 8 code searches, Read 5 files, *Failed 4 code searches*
    -# ◌ Searched the web, Read 3 files · *reading compose.yaml*
"""

from __future__ import annotations

from dataclasses import dataclass

DONE = "✓"
WORKING = "◌"
STOPPED = "✗"
DETAIL_MAX = 60


@dataclass(frozen=True)
class Kind:
    one: str  # "Read a file"
    many: str  # "Read {n} files"
    noun: tuple[str, str]  # what a failure is called: ("file read", "file reads")
    doing: str = ""  # "reading {}", for the run's current step
    distinct: bool = False  # count distinct arguments (files), not calls


SEARCH = Kind("Ran a code search", "Ran {n} code searches", ("code search", "code searches"), "searching for {}")
EDIT = Kind("Edited a file", "Edited {n} files", ("edit", "edits"), "editing {}", distinct=True)
KINDS: dict[str, Kind] = {
    "Grep": SEARCH,
    "Glob": SEARCH,
    "Read": Kind("Read a file", "Read {n} files", ("file read", "file reads"), "reading {}", distinct=True),
    "Edit": EDIT,
    "MultiEdit": EDIT,
    "Write": EDIT,
    "NotebookEdit": EDIT,
    "Bash": Kind("Ran a command", "Ran {n} commands", ("command", "commands"), "running {}"),
    "WebSearch": Kind("Searched the web", "Ran {n} web searches", ("web search", "web searches"), "searching the web for {}"),
    "WebFetch": Kind("Fetched a page", "Fetched {n} pages", ("page fetch", "page fetches"), "fetching {}"),
    "ToolSearch": Kind("Searched for tools", "Searched for tools", ("tool search", "tool searches"), "looking for tools"),
}
SIGNOZ = Kind("Queried SigNoz", "Queried SigNoz {n} times", ("SigNoz query", "SigNoz queries"), "querying SigNoz")
DOCKER = Kind("Checked containers", "Checked containers {n} times", ("container check", "container checks"),
              "checking containers")
SKIP = {"TodoWrite"}
CALL = ("tool call", "tool calls")


def kind_of(tool: str) -> Kind:
    if tool in KINDS:
        return KINDS[tool]
    low = tool.lower()
    if "signoz" in low:
        return SIGNOZ
    if "docker" in low:
        return DOCKER
    return Kind(f"Used {tool}", f"Used {tool} {{n}} times", (f"{tool} call", f"{tool} calls"), f"using {tool}")


def escape(text: str) -> str:
    """Plain text that Discord markdown won't reformat."""
    out = []
    for ch in text:
        if ch in "\\*_`~|>#[]()<":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def cut(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def summary(steps: list[dict]) -> tuple[list[str], list[str]]:
    """(what it did, what failed), each in first-seen order."""
    calls: dict[Kind, list[str]] = {}
    failed: dict[tuple[str, str], int] = {}
    for step in steps:
        tool = step.get("tool")
        if step.get("kind") == "tool" and tool and tool not in SKIP:
            calls.setdefault(kind_of(tool), []).append(str(step.get("text") or ""))
        elif step.get("kind") == "tool_error":
            noun = kind_of(tool).noun if tool else CALL
            failed[noun] = failed.get(noun, 0) + 1
    did = []
    for kind, args in calls.items():
        n = len(set(args)) if kind.distinct else len(args)
        did.append(kind.one if n == 1 else kind.many.format(n=n))
    fails = [f"Failed a {one}" if n == 1 else f"Failed {n} {many}" for (one, many), n in failed.items()]
    return did, fails


def current(steps: list[dict]) -> str:
    """What the run is doing now, from its latest step."""
    for step in reversed(steps):
        kind = step.get("kind")
        if kind == "tool" and step.get("tool") not in SKIP:
            k = kind_of(str(step.get("tool")))
            arg = cut(step.get("text") or "", DETAIL_MAX)
            return k.doing.format(arg) if "{}" in k.doing and arg else k.doing.replace(" {}", "")
        if kind == "think":
            return "thinking"
        if kind == "text":
            return "writing"
        if kind == "start":
            return "starting"
    return ""


def line(steps: list[dict], status: str) -> str:
    """The activity line for a run in ``status`` (queued, running, done or failed)."""
    did, fails = summary(steps)
    parts = [escape(p) for p in did] + [f"*{escape(f)}*" for f in fails]
    body = ", ".join(parts)
    if status in ("queued", "running"):
        now = "waiting for a slot" if status == "queued" else current(steps) or "starting"
        tail = f"*{escape(now)}*"
        return f"-# {WORKING} {body} · {tail}" if body else f"-# {WORKING} {tail}"
    mark = DONE if status == "done" else STOPPED
    if not body:
        body = "Answered without using any tools" if status == "done" else "Stopped"
    return f"-# {mark} {body}"
