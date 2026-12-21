#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws the Docker networks as overlapping zones, in the server diagram's style.

Writes docs/networks.svg:

    uv run docs/diagram/networks.py

The big shared networks are zones and each service sits inside every zone it
joins, so overlaps show which services share more than one network. The small
ones (two or three members, mostly the Claude dispatcher's) are lines between
their members, and the services only on `caddy` line up along the bottom.

The layout is placed by hand below (ZONES, SPOTS and LINKS), but it's checked against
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
# network: (x0, y0, x1, y1, colour, owner[, "left" or "bottom" for the name badge]). Colours match the server diagram's shared services.
ZONES = {
    "otel": (80, 60, 440, 250, "#6fb7f0", "signoz"),
    "postgres": (300, 180, 1060, 690, "#a68cf2", "postgres", "bottom"),
    "redis": (100, 300, 690, 560, "#e3c44c", "redis", "left"),
    "ai": (520, 360, 1200, 560, "#9fd36a", "ollama"),
    "docker-proxy": (560, 80, 1260, 420, "#9aa3b5", "docker-proxy"),
    "mosquitto": (1100, 600, 1300, 740, "#40c4b2", "mosquitto"),
}
SPOTS = {  # card top-left
    "pihole": (110, 110), "servo_bot": (110, 160), "youtube_rss_manager": (312, 205),
    "copyparty": (140, 420),
    "dawarich": (320, 330), "immich": (320, 380), "nextcloud": (320, 430),
    "keycloak": (442, 258), "signoz": (566, 302), "twenty": (540, 455),
    "linkwarden": (700, 440), "tandoor": (700, 500), "claude-dispatcher/dispatcher": (840, 440),
    "updates-tracker": (1074, 378),
    "claude-dispatcher/brokers": (900, 300),
    "caddy": (600, 120), "cve-scanner": (740, 120), "alpenglow_dashboard": (900, 120), "glances": (1110, 130),
    "airtrail": (340, 610), "freshrss": (500, 610), "vikunja": (820, 610),
    "amniotic": (1142, 640), "home_assistant": (1142, 690),
    # Outside every zone: the brokers' other targets
    "crowdsec": (1300, 304), "uptime_kuma": (1300, 354),
    # Outside caddy
    "claude-dispatcher/proving-api": (1490, 244), "ddclient": (1490, 680),
}
STRIP_Y = 790  # services on caddy and no other shared network line up along the bottom, in name order
# caddy is the area around everything on it. A few services inside it aren't on caddy: those
# cards carry a "no caddy" tag instead of being cut out. Anything outside it must not be on caddy.
CADDY = (40, 36, 1460, 850)
BROKERS = "#e07ad6"
# Networks with two or three members, drawn as lines: network → (colour, members, paths, label spot or None)
LINKS = {
    "claude-brokers-keycloak": (BROKERS, {"claude-dispatcher/brokers", "keycloak"},
                                [[(558, 272), (886, 272), (886, 306), (898, 306)]], None),
    "signoz-network": ("#6fb7f0", {"claude-dispatcher/brokers", "signoz"}, [[(682, 318), (898, 318)]],
                       (790, 312, "middle")),
    "claude-brokers-dashboard": (BROKERS, {"claude-dispatcher/brokers", "alpenglow_dashboard"},
                                 [[(958, 298), (958, 150)]], None),
    "claude-brokers-dispatcher": (BROKERS, {"claude-dispatcher/brokers", "claude-dispatcher/dispatcher"},
                                  [[(920, 330), (920, 438)]], None),
    "proving-api": ("#e08a45", {"claude-dispatcher/brokers", "claude-dispatcher/proving-api"},
                    [[(1018, 306), (1280, 306), (1280, 258), (1488, 258)]], (1150, 300, "middle")),
    "claude-brokers-crowdsec": (BROKERS, {"claude-dispatcher/brokers", "crowdsec"},
                                [[(1018, 318), (1298, 318)]], None),
    "claude-brokers-uptime": (BROKERS, {"claude-dispatcher/brokers", "uptime_kuma"},
                              [[(1288, 318), (1288, 368), (1298, 368)]], None),
    "board": ("#d9a066", {"vikunja", "alpenglow_dashboard", "claude-dispatcher/dispatcher"},
              [[(878, 608), (878, 470)], [(958, 448), (1042, 448), (1042, 128), (1018, 128)]],
              (886, 545, "start")),
    "agents-bot": ("#7fd1e8", {"alpenglow_dashboard", "claude-dispatcher/dispatcher"},
                   [[(958, 460), (1030, 460), (1030, 140), (1018, 140)]], (1050, 230, "start")),
}
# Where the label for all the claude-brokers-* lines goes
BROKER_LABEL = (700, 266, "middle")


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


def strip(joins):
    """Services on caddy and on no other shared network: they line up along the bottom."""
    owners = {z[5] for z in ZONES.values()}
    linked = {m for _, members, *_ in LINKS.values() for m in members}
    return sorted(c for c, nets in joins.items()
                  if "caddy" in nets and c not in SPOTS and c not in owners and c not in linked)


def _inside(x, y, r):
    x0, y0, x1, y1 = r
    return x0 < x and x + CARD_W < x1 and y0 < y and y + CARD_H < y1


def in_caddy(x, y):
    return _inside(x, y, CADDY)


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
        if "caddy" in nets and not in_caddy(x, y):
            problems.append(f"{card} is on caddy but sits outside the caddy area")
    used = {}
    for card, nets in joins.items():
        for n in nets:
            used.setdefault(n, set()).add(card)
    small = {n for n, cards in used.items() if len(cards) > 1 and n not in ZONES and n != "caddy"}
    for n in sorted(small - set(LINKS)):
        problems.append(f"{n} is shared by {sorted(used[n])} but isn't in LINKS")
    for n, (_, members, *_) in LINKS.items():
        if used.get(n, set()) != members:
            problems.append(f"LINKS has {n} joining {sorted(members)}, the compose files say {sorted(used.get(n, set()))}")
        for m in members:
            if m not in SPOTS and m not in strip(joins):
                problems.append(f"{m} is on {n} but has no card")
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

    spots = dict(SPOTS)
    caddy_only = sorted(strip(joins), key=lambda c: name(c).lower())
    STEP = CARD_W + 8
    sx0 = (CADDY[0] + CADDY[2] - len(caddy_only) * STEP + 8) / 2
    for i, card in enumerate(caddy_only):
        spots[card] = (sx0 + i * STEP, STRIP_Y)

    W, H = 1700, 980
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="Alpenglow Docker networks as overlapping zones">')
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')
    rect(20, 20, W - 40, H - 40, C["server"], rx=14)
    text(40, H - 40, "Alpenglow Server", 30, C["server"], anchor="start")

    # caddy: the area everything on it sits in
    cx0, cy0, cx1, cy1 = CADDY
    a(f'<rect x="{cx0}" y="{cy0}" width="{cx1 - cx0}" height="{cy1 - cy0}" rx="16" fill="{C["caddy"]}" fill-opacity="0.05"/>')
    rect(cx0, cy0, cx1 - cx0, cy1 - cy0, C["caddy"], rx=16, sw=1.8)

    # Zones: a light wash so overlaps read as overlaps, then the borders on top
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        a(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="14" fill="{col}" fill-opacity="0.07"/>')
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        rect(x0, y0, x1 - x0, y1 - y0, col, rx=14, sw=1.8)

    # Small networks as lines between their members. Each line gets a dark outline first, so
    # where two cross, the later one reads as passing over the earlier one.
    def halo_text(x, y, s, col, anchor):
        a(f'<text x="{x:g}" y="{y:g}" font-size="12" fill="{col}" text-anchor="{anchor}" font-weight="600" '
          f'stroke="{C["bg"]}" stroke-width="4" stroke-linejoin="round" paint-order="stroke">{s}</text>')

    for n, (col, members, paths, spot) in LINKS.items():
        for pts in paths:
            path(pts, C["bg"], 6)
            path(pts, col, 2)
    for n, (col, members, paths, spot) in LINKS.items():
        if spot:
            halo_text(*spot[:2], n, col, spot[2])
    halo_text(*BROKER_LABEL[:2], "claude-brokers-*", BROKERS, BROKER_LABEL[2])

    # Each zone's name and the service that runs it, on the zone's top edge
    w = (len("caddy") + len("Caddy")) * 7.4 + 40
    rect(cx1 - w - 16, cy1 - 14, w, 28, C["caddy"], C["bg"], rx=14, sw=1.6)
    text(cx1 - w / 2 - 16, cy1 + 5, f'caddy <tspan fill="{SOFT}" font-weight="400">· Caddy</tspan>', 13, C["caddy"], weight=700)
    for n, (x0, y0, x1, y1, col, owner, *side) in ZONES.items():
        w = (len(n) + len(label.get(owner, owner))) * 7.4 + 40
        bx = x0 + 16 if side == ["left"] else x1 - w - 16
        by = y1 if side == ["bottom"] else y0
        rect(bx, by - 14, w, 28, col, C["bg"], rx=14, sw=1.6)
        text(bx + w / 2, by + 5, f'{n} <tspan fill="{SOFT}" font-weight="400">· {label.get(owner, owner)}</tspan>',
             13, col, weight=700)

    # Service cards. The few inside the caddy area that aren't on caddy get a "no caddy" tag.
    NO = "#f27a9b"
    for card, (x, y) in spots.items():
        off = "caddy" not in joins[card] and in_caddy(x, y)
        box(x, y, CARD_W, CARD_H, name(card), NO if off else C["card_line"], 13)
        if off:
            rect(x + CARD_W - 66, y - 20, 66, 18, NO, C["bg"], rx=9, sw=1.2)
            text(x + CARD_W - 33, y - 6.5, "no caddy", 11, NO, weight=600)
    if "ddclient" in spots:
        x, y = spots["ddclient"]
        text(x + CARD_W / 2, y - 10, "no shared network", 12, SOFT)

    # Key: the line colours, then the card styles
    ky = H - 90
    text(100, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    x = 150
    for col, lbl in [(BROKERS, "claude-brokers-* (one network per pair)"), ("#e08a45", "proving-api"),
                     ("#6fb7f0", "signoz-network"), ("#d9a066", "board"), ("#7fd1e8", "agents-bot")]:
        path([(x, ky - 4), (x + 30, ky - 4)], col, 2)
        text(x + 38, ky, lbl, 12.5, C["ink"], anchor="start")
        x += 38 + len(lbl) * 7.2 + 30
    rect(x + 10, ky - 13, 66, 18, "#f27a9b", C["bg"], rx=9, sw=1.2)
    text(x + 43, ky, "no caddy", 11, "#f27a9b", weight=600)
    text(x + 86, ky, "In the caddy area but not on it", 12.5, C["ink"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "networks.svg").write_text(draw())


if __name__ == "__main__":
    main()
