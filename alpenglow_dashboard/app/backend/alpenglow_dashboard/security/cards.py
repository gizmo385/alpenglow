"""The Security project on Vikunja: one card per service with open findings.

After each sync:

* a service with open findings no card has covered yet gets a card, and the
  claude-dispatcher's ``security`` profile assesses it;
* new findings on a service with an open card update the card and get an
  ``@claude`` comment, so Claude assesses again with the whole list;
* when some of an open card's findings are gone (an upgrade, a rebuilt image,
  a scanner fix) but others remain, the card's list is rewritten. If Claude
  had said "Act now", it's asked to assess again, since the urgent finding
  may be the one that went; a milder verdict can't get worse by losing
  findings, so those cards only get a note;
* when the running image changes (an upgrade, a rebuild) and findings are
  still open, the card is rewritten for the new image and Claude is asked to
  assess again, whatever it said before: a verdict is about one image, and
  the fix it was waiting for may have arrived or stopped being the answer;
* an open card is closed once a clean scan of the service shows none of its
  findings (usually after an upgrade);
* a card closed by hand (say, "Not affected") isn't refiled for the same
  findings, only when new ones appear.

Each card's description carries three marker lines the sync reads back: the
service id, the ids of the findings it covers, and the images they were found
in.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field

from ..upgrades.verdicts import VERDICT_PREFIX
from ..upgrades.vikunja import Card, Vikunja
from .findings import OpenFinding, ServiceFindings

log = logging.getLogger("alpenglow.security")

SERVICE_LINE = "Security service:"
FINDINGS_LINE = "Findings covered:"
_SERVICE_RE = re.compile(rf"{re.escape(SERVICE_LINE)}\s*([\w.-]+)")
IMAGES_LINE = "Images assessed:"
_FINDINGS_RE = re.compile(rf"{re.escape(FINDINGS_LINE)}\s*([^<\n]*)")
_IMAGES_RE = re.compile(rf"{re.escape(IMAGES_LINE)}\s*([^<\n]*)")

# The comment the sync leaves when new findings arrive on an open card.
NEW_FINDINGS_MARK = "New findings since the last assessment"
# The comment it leaves when some of an open card's findings are gone.
GONE_FINDINGS_MARK = "No longer open since the last assessment"
# The comment it leaves when the service runs a different image than the one assessed.
IMAGE_CHANGED_MARK = "The running image changed since the last assessment"
# The comment a person's "Reassess" leaves (the dashboard button, or the API).
REASSESS_MARK = "Reassessment requested from the dashboard"

TIER_TEXT = {
    "public": "Public (reachable from the internet on :10443)",
    "tailnet": "Tailnet only",
    "management": "Tailnet only (management)",
    "internal": "No ingress (other containers on shared networks can still reach it)",
}


@dataclass
class SecurityCard:
    card: Card
    service: str | None
    covers: set[str]
    # The images the card was written for (short ids); None on a card filed
    # before cards recorded them.
    images: frozenset[str] | None = None

    @classmethod
    def parse(cls, card: Card) -> SecurityCard:
        desc = html.unescape(card.description or "")
        sid = _SERVICE_RE.search(desc)
        ids = _FINDINGS_RE.search(desc)
        imgs = _IMAGES_RE.search(desc)
        covers = {i.strip() for i in ids.group(1).split(",") if i.strip()} if ids else set()
        images = frozenset(i.strip() for i in imgs.group(1).split(",") if i.strip()) if imgs else None
        return cls(card, sid.group(1) if sid else None, covers, images)


def image_ids(sf: ServiceFindings) -> frozenset[str]:
    """What identifies the images a service runs: their ids, shortened."""
    return frozenset(i.image_id.removeprefix("sha256:")[:12] or i.ref for i in sf.images)


@dataclass
class Context:
    """What the card shows beyond the findings, per service."""

    name: str
    tier: str = "internal"
    url: str | None = None
    pending: str | None = None  # "to 26.8.3"
    compose_url: str | None = None
    # From the update tracker: the version running, and whether a newer
    # release is out. ``tracked`` is False when the tracker doesn't follow the
    # service, so nothing is known either way.
    current: str | None = None
    tracked: bool = False


@dataclass
class Plan:
    create: list[str] = field(default_factory=list)
    add: list[tuple[SecurityCard, str, list[str]]] = field(default_factory=list)
    close: list[tuple[SecurityCard, str]] = field(default_factory=list)
    # open card, service, findings it covered that aren't open any more
    prune: list[tuple[SecurityCard, str, list[str]]] = field(default_factory=list)
    # open card, service, findings gone: the running image isn't the one assessed
    reassess: list[tuple[SecurityCard, str, list[str]]] = field(default_factory=list)


def is_act_now(card: Card) -> bool:
    want = f"{VERDICT_PREFIX}act now".casefold()
    return any(str(label.get("title") or "").strip().casefold() == want
               for label in card.raw.get("labels") or [])


def plan(services: dict[str, ServiceFindings], cards: list[SecurityCard]) -> Plan:
    """Decide what to do. Pure, so it can be tested without Vikunja."""
    out = Plan()
    by_service: dict[str, list[SecurityCard]] = {}
    for c in cards:
        if c.service:
            by_service.setdefault(c.service, []).append(c)

    for sid, sf in sorted(services.items()):
        existing = by_service.get(sid, [])
        open_cards = [c for c in existing if not c.card.done]
        current = sf.open_ids
        if not current:
            if sf.scanned:
                out.close += [(c, sid) for c in open_cards]
            continue
        covered = set().union(*(c.covers for c in existing)) if existing else set()
        new = sorted(current - covered)
        if not new:
            if not open_cards or not sf.scanned:
                continue
            gone = sorted(open_cards[0].covers - current)
            if open_cards[0].images != image_ids(sf):
                out.reassess.append((open_cards[0], sid, gone))
            elif gone:
                out.prune.append((open_cards[0], sid, gone))
            continue
        if open_cards:
            out.add.append((open_cards[0], sid, new))
        else:
            out.create.append(sid)
    return out


# What the card says when nothing newer can be pulled, and what it adds when a
# rebuild is possible. ``nothing_to_take`` reads these back.
NO_RELEASE_TEXT = "There is no newer release to upgrade to."
REBUILD_TEXT = "The image is built on the server"


def nothing_to_take(description: str | None) -> bool:
    """True when the card told the reviewer there's no release to upgrade to
    and no rebuild to do: no fix exists that we could take today."""
    desc = html.unescape(description or "")
    return NO_RELEASE_TEXT in desc and REBUILD_TEXT not in desc


def version_line(ctx: Context, sf: ServiceFindings) -> str:
    """What the reviewer needs to know about upgrading: is there anything to upgrade to?"""
    local = any(i.local_build for i in sf.images)
    rebuild = (f" {REBUILD_TEXT}, so rebuilding it with --pull picks up "
               "base-image and dependency fixes without a new release.") if local else ""
    if not ctx.tracked:
        return ("Version: not followed by the update tracker, so it isn't known whether a newer "
                "release exists." + rebuild)
    running = f"running {ctx.current}" if ctx.current else "running version unknown"
    if ctx.pending:
        return f"Version: {running}; a newer release is out (upgrade {ctx.pending})." + rebuild
    return f"Version: {running}, the latest release. {NO_RELEASE_TEXT}" + rebuild


def card_title(ctx: Context, sf: ServiceFindings) -> str:
    n = len(sf.open)
    return f"{ctx.name}: {n} open security finding{'s' if n != 1 else ''}"


def _finding_line(o: OpenFinding) -> str:
    e = html.escape
    f = o.finding
    ident = f'<a href="{e(f.url)}">{e(f.id)}</a>' if f.url else e(f.id)
    aliases = f" ({e(', '.join(f.aliases))})" if f.aliases else ""
    fix = f" → fixed in {e(', '.join(f.fixed_in))}" if f.fixed_in else " (no fixed version yet)"
    bits = [f"{e(f.severity)}"]
    if f.kev:
        bits.append("on CISA's known-exploited list")
    if f.epss is not None:
        bits.append(f"EPSS {f.epss:.1%}")
    head = f"{ident}{aliases}: {', '.join(bits)}. {e(f.package)} {e(f.version)}{fix} [{e(f.type or f.source)}] in {e(o.image)}"
    return head + (f"<br>{e(f.summary)}" if f.summary else "")


# A package with more open findings than this gets its first few in full and
# the rest as a list of ids, so one big component (a bundled browser, say)
# doesn't turn the card into hundreds of lines for Claude to read.
FULL_PER_PACKAGE = 5


def _open_lines(sf: ServiceFindings) -> list[str]:
    e = html.escape
    by_package: dict[tuple[str, str], list[OpenFinding]] = {}
    for o in sf.open:  # most serious first, so each package's head is its worst
        by_package.setdefault((o.finding.package, o.finding.version), []).append(o)
    lines = []
    for (package, version), group in by_package.items():
        lines += [_finding_line(o) for o in group[:FULL_PER_PACKAGE]]
        rest = group[FULL_PER_PACKAGE:]
        if rest:
            fixed = sorted({v for o in rest for v in o.finding.fixed_in})
            fix = f", fixed in {e(', '.join(fixed[-3:]))}" if fixed else ""
            lines.append(f"…and {len(rest)} more in {e(package)} {e(version)}{fix}: "
                         + e(", ".join(o.id for o in rest)))
    return lines


def _ignored_text(sf: ServiceFindings) -> str:
    """One entry per ignore rule, so a package rule covering hundreds of
    findings is one line, not hundreds."""
    e = html.escape
    by_rule: dict = {}
    for o, i in sf.ignored:
        by_rule.setdefault(i, []).append(o)
    parts = []
    for i, group in by_rule.items():
        reason = e(i.reason or "no reason given")
        if i.package and not i.id:
            parts.append(f"{e(i.label)}, {len(group)} finding{'s' if len(group) != 1 else ''} ({reason})")
        else:
            parts += [f"{e(o.id)} ({reason})" for o in group]
    return ", ".join(parts)


def card_description(sid: str, ctx: Context, sf: ServiceFindings) -> str:
    e = html.escape
    lines = [
        f"Service: {e(ctx.name)}",
        f"Exposure: {e(TIER_TEXT.get(ctx.tier, ctx.tier))}" + (f" at {e(ctx.url)}" if ctx.url else ""),
    ]
    for img in sf.images:
        bits = [e(img.ref)]
        if img.digest:
            bits.append(f"digest {e(img.digest[:19])}…")
        if img.local_build:
            bits.append("built on the server from this repo")
        lines.append("Image: " + ", ".join(bits))
    lines.append(e(version_line(ctx, sf)))
    if ctx.compose_url:
        lines.append(f'Compose file: <a href="{e(ctx.compose_url)}">{e(ctx.compose_url)}</a>')
    out = "".join(f"<p>{line}</p>" for line in lines)
    out += f"<p>Open findings ({len(sf.open)}):</p><ul>"
    out += "".join(f"<li>{line}</li>" for line in _open_lines(sf))
    out += "</ul>"
    if sf.ignored:
        out += "<p>Ignored in cve-scanner/ignore.yaml: " + _ignored_text(sf) + "</p>"
    out += f"<p>{SERVICE_LINE} {e(sid)}</p><p>{FINDINGS_LINE} {e(', '.join(sorted(sf.open_ids)))}</p>"
    out += f"<p>{IMAGES_LINE} {e(', '.join(sorted(image_ids(sf))))}</p>"
    return out


async def reassess(sc: SecurityCard, sid: str, ctx: Context, sf: ServiceFindings, api: Vikunja) -> None:
    """Ask Claude for a fresh verdict on an open card, on today's facts.

    The description is rewritten first, so the review sees the version and
    findings as they are now rather than as they were when the card was filed.
    """
    await api.update(sc.card, title=card_title(ctx, sf), description=card_description(sid, ctx, sf))
    await api.comment(sc.card, f"@claude {REASSESS_MARK}. The description lists the image running now "
                               "and everything open in it. Please assess the whole list again and give "
                               "a fresh verdict.")
    log.info("security: reassessment requested on card %s (%s)", sc.card.id, sid)


async def sync(services: dict[str, ServiceFindings], contexts: dict[str, Context], api: Vikunja) -> Plan:
    """Bring the Security project in line with the scan. Returns what it did."""
    cards = [SecurityCard.parse(c) for c in await api.cards()]
    todo = plan(services, cards)

    def ctx(sid: str) -> Context:
        return contexts.get(sid) or Context(name=sid)

    for sid in todo.create:
        sf = services[sid]
        await api.create(card_title(ctx(sid), sf), card_description(sid, ctx(sid), sf))
        log.info("security: filed a card for %s (%d findings)", sid, len(sf.open))
    for sc, sid, new in todo.add:
        sf = services[sid]
        gone = sorted(sc.covers - sf.open_ids)
        await api.update(sc.card, title=card_title(ctx(sid), sf), description=card_description(sid, ctx(sid), sf))
        await api.comment(sc.card, f"@claude {NEW_FINDINGS_MARK}: {', '.join(new)}. "
                                   + (f"{GONE_FINDINGS_MARK}: {', '.join(gone)}. " if gone else "")
                                   + "The description lists everything open now. Please assess again.")
        log.info("security: %d new findings on card %s (%s)", len(new), sc.card.id, sid)
    for sc, sid, gone in todo.prune:
        sf = services[sid]
        await api.update(sc.card, title=card_title(ctx(sid), sf), description=card_description(sid, ctx(sid), sf))
        if is_act_now(sc.card):
            await api.comment(sc.card, f"@claude {GONE_FINDINGS_MARK}: {', '.join(gone)}. "
                                       "The description lists what's still open. Please assess again.")
        else:
            await api.comment(sc.card, f"{GONE_FINDINGS_MARK}: {', '.join(gone)}. "
                                       "The description now lists only what's still open.")
        log.info("security: %d findings gone from card %s (%s)", len(gone), sc.card.id, sid)
    for sc, sid, gone in todo.reassess:
        sf = services[sid]
        await api.update(sc.card, title=card_title(ctx(sid), sf), description=card_description(sid, ctx(sid), sf))
        await api.comment(sc.card, f"@claude {IMAGE_CHANGED_MARK}. "
                                   + (f"{GONE_FINDINGS_MARK}: {', '.join(gone)}. " if gone else "")
                                   + "The description lists the image running now and everything still "
                                     "open in it. Please assess again.")
        log.info("security: card %s (%s) is for an older image; asked for a new assessment", sc.card.id, sid)
    for sc, sid in todo.close:
        await api.update(sc.card, done=True)
        await api.comment(sc.card, "Closed by the security scan: a clean scan of the running "
                                   "images no longer shows these findings.")
        log.info("security: closed card %s: %s is clean", sc.card.id, sid)
    return todo
