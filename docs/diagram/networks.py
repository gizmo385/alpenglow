#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws the Docker networks as overlapping zones, in the server diagram's style.

Writes docs/networks.svg:

    uv run docs/diagram/networks.py

The big shared networks are zones and each service sits inside every zone it
joins, so overlaps show which services share more than one network. The
small ones (two or three members, mostly the Claude dispatcher's) are listed
beside the map, and so are the services only on `caddy`.

The layout is placed by hand below (ZONES and SPOTS), but it's checked against
the compose files: if a service joins or leaves a zone's network, or a new
one appears, the script stops and says what to move.
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import generate as g  # noqa: E402  (same style, drawing helpers and service names as the server diagram)

C, a, box, rect, text, path = g.C, g.a, g.box, g.rect, g.text, g.path
REPO = g.REPO
SOFT = "#c3bdca"

# Containers that get their own card: the dispatcher's parts sit on very different networks
SPLIT = {"claude-dispatcher"}
CARD_W, CARD_H = 116, 28

# ── Layout, by hand ───────────────────────────────────────────────────────
# network: (x0, y0, x1, y1, colour, owner[, side of the name badge]). Colours match the server diagram's shared services.
ZONES = {
    "otel": (80, 60, 440, 250, "#6fb7f0", "signoz"),
    "postgres": (300, 180, 1060, 690, "#a68cf2", "postgres"),
    "redis": (100, 300, 690, 560, "#e3c44c", "redis", "left"),
    "ai": (520, 360, 1200, 560, "#9fd36a", "ollama"),
    "docker-proxy": (560, 80, 1260, 420, "#9aa3b5", "docker-proxy"),
    "mosquitto": (1100, 600, 1300, 740, "#40c4b2", "mosquitto"),
}
SPOTS = {  # card top-left
    "pihole": (110, 110), "servo_bot": (110, 160), "youtube_rss_manager": (312, 205),
    "copyparty": (140, 420),
    "dawarich": (320, 330), "immich": (320, 380), "nextcloud": (320, 430),
    "signoz": (566, 318), "twenty": (540, 455),
    "linkwarden": (720, 455), "tandoor": (720, 505), "claude-dispatcher/dispatcher": (880, 455),
    "updates-tracker": (1074, 378),
    "claude-dispatcher/brokers": (720, 230),
    "caddy": (600, 120), "alpenglow_dashboard": (760, 120), "cve-scanner": (920, 120), "glances": (1100, 230),
    "airtrail": (340, 610), "freshrss": (500, 610), "keycloak": (660, 610), "vikunja": (820, 610),
    "amniotic": (1142, 640), "home_assistant": (1142, 690),
}


# ── Reading the repo ──────────────────────────────────────────────────────
def _profile_networks(file, name, seen=()):
    if not file.exists():  # e.g. immich's hwaccel files, which live only on the host
        return []
    doc = yaml.safe_load(file.read_text()) or {}
    svc = (doc.get("services") or {}).get(name) or {}
    nets = list(svc.get("networks") or [])
    parent = svc.get("extends")
    if parent and name not in seen:
        pname = parent if isinstance(parent, str) else parent.get("service")
        pfile = file if isinstance(parent, str) or "file" not in parent else (file.parent / parent["file"]).resolve()
        nets += _profile_networks(pfile, pname, (*seen, name))
    return nets


def load():
    """→ joins {card id: set of networks}"""
    joins = {}
    for compose in sorted(REPO.glob("*/compose.yaml")):
        sid = compose.parent.name
        doc = yaml.safe_load(compose.read_text()) or {}
        top = doc.get("networks") or {}
        for cname, c in (doc.get("services") or {}).items():
            c = c or {}
            card = f"{sid}/{cname}" if sid in SPLIT else sid
            nets = joins.setdefault(card, set())
            if c.get("network_mode"):
                continue
            keys = c.get("networks")
            keys = ["default"] if keys is None else list(keys)
            ext = c.get("extends")
            if isinstance(ext, dict) and "file" in ext:
                keys += _profile_networks((compose.parent / ext["file"]).resolve(), ext["service"])
            for key in keys:
                net = top.get(key) or {}
                if net.get("external"):
                    nets.add(net.get("name", key))
                elif "name" in net:
                    nets.add(net["name"])
                elif key in top or key == "default":
                    nets.add(f"{sid}_{key}")
                else:  # joined through a profile, under the profile's own name
                    nets.add(key)
    return joins


def check(joins):
    """The hand layout has to agree with the compose files."""
    problems = []
    for card, nets in joins.items():
        # A zone's owner sits on its edge, not inside it
        want = {n for n, z in ZONES.items() if n in nets and z[5] != card}
        if card not in SPOTS:
            if want:
                problems.append(f"{card} joins {sorted(want)} but has no spot in SPOTS")
            continue
        x, y = SPOTS[card]
        got = {n for n, (x0, y0, x1, y1, *_) in ZONES.items()
               if x0 < x and x + CARD_W < x1 and y0 < y and y + CARD_H < y1}
        if got != want:
            problems.append(f"{card} sits in {sorted(got)} but joins {sorted(want)}")
    for card in SPOTS:
        if card not in joins:
            problems.append(f"{card} is in SPOTS but not in any compose file")
    if problems:
        sys.exit("networks.py: the layout is out of date:\n  " + "\n  ".join(problems))


# ── Drawing ───────────────────────────────────────────────────────────────
def draw():
    joins = load()
    check(joins)
    services = g.load_services()
    label = {s.id: s.label for s in services.values()}

    def name(card):
        sid, _, cname = card.partition("/")
        if sid in SPLIT:
            return {"dispatcher": "Dispatcher", "brokers": "Brokers", "proving-api": "Proving API",
                    "proving-links": "Proving links"}.get(cname, cname)
        return label.get(sid, g._title(sid))

    zone_owner = {z[5] for z in ZONES.values()} - set(SPOTS)
    used = {}
    for card, nets in joins.items():
        for n in nets:
            used.setdefault(n, set()).add(card)
    small = sorted((n for n, cards in used.items() if len(cards) > 1 and n not in ZONES and n != "caddy"),
                   key=lambda n: (n.startswith("claude-brokers-"), n))
    only_caddy = sorted((c for c, nets in joins.items()
                         if "caddy" in nets and c not in SPOTS and c not in zone_owner
                         and not any(n in small for n in nets)), key=lambda c: name(c).lower())
    loners = sorted(c for c, nets in joins.items()
                    if c not in SPOTS and c not in zone_owner and c not in only_caddy
                    and not any(n in small or n == "caddy" for n in nets))

    W, H = 1700, 850
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="Alpenglow Docker networks as overlapping zones">')
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')
    rect(20, 20, W - 40, H - 40, C["server"], rx=14)
    text(40, H - 40, "Alpenglow Server", 30, C["server"], anchor="start")

    # Zones: a light wash so overlaps read as overlaps, then the borders on top
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        a(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="14" fill="{col}" fill-opacity="0.07"/>')
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        rect(x0, y0, x1 - x0, y1 - y0, col, rx=14, sw=1.8)
    # Each zone's name and the service that runs it, on the zone's top edge
    for n, (x0, y0, x1, y1, col, owner, *side) in ZONES.items():
        w = (len(n) + len(label.get(owner, owner))) * 7.4 + 40
        bx = x0 + 16 if side == ["left"] else x1 - w - 16
        rect(bx, y0 - 14, w, 28, col, C["bg"], rx=14, sw=1.6)
        text(bx + w / 2, y0 + 5, f'{n} <tspan fill="{SOFT}" font-weight="400">· {label.get(owner, owner)}</tspan>',
             13, col, weight=700)

    # Service cards; dashed when the service isn't on caddy (no web UI), as in the server diagram
    for card, (x, y) in SPOTS.items():
        dashed = "caddy" not in joins[card]
        box(x, y, CARD_W, CARD_H, name(card), C["card_line"], 13, dash="4 3" if dashed else None)

    # The side panel: small networks and services on caddy alone
    PX = 1340
    y = 70
    text(PX, y, "Small networks", 15, C["ink"], anchor="start", weight=600)
    y += 26
    for n in small:
        members = ", ".join(name(c) for c in sorted(used[n], key=lambda c: name(c).lower()))
        text(PX, y, n, 13, "#e07ad6" if n.startswith("claude-brokers-") else C["caddy"], anchor="start", weight=600)
        text(PX, y + 18, members, 12.5, SOFT, anchor="start")
        y += 42
    y += 10
    text(PX, y, "Only on caddy", 15, C["ink"], anchor="start", weight=600)
    y += 24
    names = [name(c) for c in only_caddy]
    for i in range(0, len(names), 2):
        text(PX, y, names[i], 12.5, SOFT, anchor="start")
        if i + 1 < len(names):
            text(PX + 150, y, names[i + 1], 12.5, SOFT, anchor="start")
        y += 19
    if loners:
        y += 14
        text(PX, y, "On no shared network", 15, C["ink"], anchor="start", weight=600)
        text(PX, y + 22, ", ".join(name(c) for c in loners), 12.5, SOFT, anchor="start")

    # Key
    ky = H - 82
    text(100, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    box(150, ky - 17, 60, 22, "", C["card_line"], 12)
    text(220, ky, "Also on caddy", 12.5, C["ink"], anchor="start")
    box(340, ky - 17, 60, 22, "", C["card_line"], 12, dash="4 3")
    text(410, ky, "Not on caddy", 12.5, C["ink"], anchor="start")
    text(530, ky, "A card sits inside every zone whose network it joins. Dispatcher and Brokers are the Claude dispatcher's containers.", 12.5, SOFT, anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "networks.svg").write_text(draw())


if __name__ == "__main__":
    main()
