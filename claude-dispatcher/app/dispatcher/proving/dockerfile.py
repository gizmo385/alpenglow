"""What a proving stack's Dockerfile may ask for.

A build is the one place a stack's own text is handed to Docker, so it's
read here first. The daemon, not a container, carries out two instructions,
and it does so on the host's network and with every image it has:

- ``ADD <url>`` is fetched by the daemon, past the proving firewall, so it
  could read the LAN or the server's own localhost. ``ADD`` is refused
  outright (a variable could hide the URL); ``COPY`` does the rest of its
  job, and ``RUN curl`` downloads through the firewall.
- ``FROM`` and ``COPY --from`` take any image the daemon holds, the real
  services' included. Every image they name is returned as a base, which
  the runner pulls from an allowed registry and checks before the build,
  and the build itself never pulls.

``ONBUILD`` is refused (it would run instructions nobody read in a later
build, and a base image's own ``ONBUILD`` is checked by the runner), as are
``# escape=`` (it changes how lines join, and this reader must join them
exactly as Docker does) and ``FROM --platform``.
"""

from __future__ import annotations

import re

_ESCAPE = re.compile(r"#\s*escape\s*=", re.I)
_STAGE = re.compile(r"[a-z][a-z0-9_.-]*")
# Read by the daemon or naming an image: never allowed to hide on a
# continuation line, where a difference between this reader and Docker's
# would let one through.
_WATCHED = {"add", "onbuild", "from", "copy"}


def _word(line: str) -> str:
    parts = line.split(None, 1)
    return parts[0].lower() if parts else ""


def instructions(text: str, problems: list[str]) -> list[tuple[str, str]]:
    """The Dockerfile as (instruction, the rest) pairs, joined as the classic
    builder joins them: a line ending in a backslash continues, and comment
    and blank lines inside one are skipped."""
    out: list[tuple[str, str]] = []
    current: str | None = None

    def close() -> None:
        nonlocal current
        if current is not None and current.strip():
            parts = current.strip().split(None, 1)
            out.append((parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""))
        current = None

    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if _ESCAPE.match(line):
                problems.append("the `# escape=` directive isn't allowed")
            continue
        if current is not None and _word(line) in _WATCHED:
            problems.append(f"`{line[:60]}` starts a continued line with {_word(line).upper()}; "
                            "put it on the line before")
        # Joined with nothing added, as Docker does: `AD\` then `D x` is ADD.
        piece = raw.rstrip() if current is not None else line
        continues = piece.endswith("\\")
        current = (current or "") + (piece[:-1] if continues else piece)
        if not continues:
            close()
    close()
    return out


def check(text: str, where: str = "Dockerfile") -> tuple[list[str], list[str]]:
    """The images a Dockerfile builds on, and why it can't be built (if so).

    Bases are as written, in order, without repeats; the caller checks each
    is a full reference to an allowed registry."""
    problems: list[str] = []
    bases: list[str] = []
    stages: set[str] = set()
    found: list[str] = []
    for word, rest in instructions(text, found):
        if word == "add":
            found.append("ADD isn't allowed (the Docker daemon would fetch a URL from the server's own network); "
                         "use COPY for files and `RUN curl` or `RUN wget` for downloads")
        elif word == "onbuild":
            found.append("ONBUILD isn't allowed")
        elif word == "from":
            tokens = rest.split()
            flags = [t for t in tokens if t.startswith("--")]
            tokens = [t for t in tokens if not t.startswith("--")]
            if flags:
                found.append(f"FROM {flags[0].split('=')[0]} isn't allowed")
            if not tokens:
                found.append("FROM needs an image")
                continue
            image = tokens[0]
            if "$" in image:
                found.append(f"FROM {image}: write the image out; a variable isn't allowed there")
            elif image.lower() != "scratch" and image.lower() not in stages:
                bases.append(image)
            if len(tokens) >= 3 and tokens[1].lower() == "as":
                stage = tokens[2].lower()
                if _STAGE.fullmatch(stage):
                    stages.add(stage)
                else:
                    found.append(f"FROM ... AS {tokens[2]}: not a stage name")
        elif word == "copy":
            for token in rest.split():
                if not token.startswith("--"):
                    break
                if token.lower().startswith("--from="):
                    source = token.split("=", 1)[1]
                    if "$" in source:
                        found.append(f"COPY {token}: write the stage or image out; a variable isn't allowed there")
                    elif not source.isdigit() and source.lower() not in stages:
                        bases.append(source)
    if not any(word == "from" for word, _ in instructions(text, [])):
        found.append("no FROM")
    problems += [f"{where}: {p}" for p in dict.fromkeys(found)]
    return list(dict.fromkeys(bases)), problems
