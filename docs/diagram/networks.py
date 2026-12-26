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
their members. caddy is a zone like the others, so a service sits inside its outline
exactly when it's on caddy; the services only on caddy line up along the bottom.

The layout is placed by hand below (ZONES, SPOTS and LINKS), but it's checked against
the compose files: if a service joins or leaves a zone's network, or a new
one appears, the script stops and says what to move.
"""
import sys
from html import escape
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
    "otel": (80, 40, 440, 320, "#6fb7f0", "signoz"),
    "postgres": (300, 250, 1060, 760, "#a68cf2", "postgres", "bottom"),
    "redis": (100, 370, 690, 630, "#e3c44c", "redis", "left"),
    "ai": (520, 430, 1200, 630, "#9fd36a", "ollama"),
    "docker-proxy": (560, 150, 1260, 490, "#9aa3b5", "docker-proxy"),
    "mosquitto": (1320, 670, 1640, 810, "#40c4b2", "mosquitto"),
}
SPOTS = {  # card top-left
    "pihole": (110, 180), "youtube_rss_manager": (312, 275),
    "copyparty": (140, 490),
    "dawarich": (320, 400), "immich": (320, 450), "nextcloud": (320, 500),
    "keycloak": (442, 328), "signoz": (566, 372), "twenty": (540, 525),
    "linkwarden": (700, 510), "tandoor": (700, 570),
    "claude-dispatcher/brokers": (880, 370), "claude-dispatcher/dispatcher": (880, 510),
    "caddy": (580, 190), "cve-scanner": (720, 190), "glances": (1130, 170), "alpenglow_dashboard": (1090, 250),
    "updates-tracker": (1074, 448),
    "airtrail": (340, 680), "freshrss": (500, 680), "litellm": (700, 540), "vikunja": (852, 680),
    "home_assistant": (1330, 730), "amniotic": (1494, 730),
    # On caddy and nothing else, but the brokers reach them
    "crowdsec": (1300, 374), "uptime_kuma": (1300, 424),
    # On no shared network
    "claude-dispatcher/proving-api": (1490, 314), "ddclient": (1494, 540),
}
STRIP_Y = 860  # services on caddy and no other shared network line up along the bottom, in name order
# caddy is an area like the others: everything inside its outline is on caddy and nothing outside is.
# It's the outer edge of the map, with a bay cut in from the top for the dispatcher's
# brokers and dispatcher, which share postgres, docker-proxy and ai but aren't on caddy.
CADDY = [(40, 110), (848, 110), (848, 560), (1028, 560), (1028, 110), (1460, 110), (1460, 920), (40, 920)]
BROKERS = "#e07ad6"
# Networks with two or three members, drawn as lines: network → (colour, members, paths, label spot or None)
LINKS = {
    "claude-brokers-keycloak": (BROKERS, {"claude-dispatcher/brokers", "keycloak"},
                                [[(558, 342), (862, 342), (862, 378), (878, 378)]], None),
    "signoz-network": ("#6fb7f0", {"claude-dispatcher/brokers", "signoz"}, [[(682, 390), (878, 390)]],
                       (780, 384, "middle")),
    "claude-brokers-dashboard": (BROKERS, {"claude-dispatcher/brokers", "alpenglow_dashboard"},
                                 [[(960, 368), (960, 230), (1140, 230), (1140, 248)]], None),
    "claude-brokers-dispatcher": (BROKERS, {"claude-dispatcher/brokers", "claude-dispatcher/dispatcher"},
                                  [[(920, 400), (920, 508)]], None),
    "proving-api": ("#e08a45", {"claude-dispatcher/brokers", "claude-dispatcher/proving-api"},
                    [[(998, 376), (1280, 376), (1280, 328), (1488, 328)]], (1220, 370, "middle")),
    "claude-brokers-crowdsec": (BROKERS, {"claude-dispatcher/brokers", "crowdsec"},
                                [[(998, 388), (1298, 388)]], None),
    "claude-brokers-uptime": (BROKERS, {"claude-dispatcher/brokers", "uptime_kuma"},
                              [[(1288, 388), (1288, 438), (1298, 438)]], None),
    "claude-brokers-vikunja": (BROKERS, {"claude-dispatcher/brokers", "vikunja"},
                               [[(892, 400), (892, 470), (866, 470), (866, 678)]], None),
    "board": ("#d9a066", {"vikunja", "alpenglow_dashboard", "claude-dispatcher/dispatcher"},
              [[(910, 678), (910, 540)], [(998, 516), (1044, 516), (1044, 258), (1088, 258)]],
              (918, 615, "start")),
    "agents-bot": ("#7fd1e8", {"alpenglow_dashboard", "claude-dispatcher/dispatcher"},
                   [[(998, 528), (1058, 528), (1058, 270), (1088, 270)]], (1066, 318, "start")),
}
# Where the label for all the claude-brokers-* lines goes
BROKER_LABEL = (712, 336, "middle")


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


def _in_poly(px, py, poly):
    hit = False
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        if (y0 > py) != (y1 > py) and px < x0 + (py - y0) * (x1 - x0) / (y1 - y0):
            hit = not hit
    return hit


def caddy_side(x, y):
    """"in" or "out" if the card sits wholly inside or outside the caddy outline, None if it straddles it."""
    corners = [_in_poly(cx, cy, CADDY) for cx in (x, x + CARD_W) for cy in (y, y + CARD_H)]
    cut = any(x <= vx <= x + CARD_W and y <= vy <= y + CARD_H for vx, vy in CADDY)
    if all(corners) and not cut:
        return "in"
    if not any(corners) and not cut:
        return "out"
    return None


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
        side = caddy_side(x, y)
        if side is None:
            problems.append(f"{card} straddles the edge of the caddy area")
        elif ("caddy" in nets) != (side == "in"):
            problems.append(f"{card} is {'' if 'caddy' in nets else 'not '}on caddy but sits {side}side the caddy area")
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
def rounded(poly, r):
    """An SVG path for a polygon with its corners rounded off."""
    d = []
    n = len(poly)
    for i, (x, y) in enumerate(poly):
        (px, py), (nx, ny) = poly[i - 1], poly[(i + 1) % n]
        def toward(tx, ty):
            ln = ((tx - x) ** 2 + (ty - y) ** 2) ** 0.5
            k = min(r, ln / 2) / ln
            return x + (tx - x) * k, y + (ty - y) * k
        (ax, ay), (bx, by) = toward(px, py), toward(nx, ny)
        d.append(f"{'M' if i == 0 else 'L'}{ax:g},{ay:g} Q{x:g},{y:g} {bx:g},{by:g}")
    return " ".join(d) + " Z"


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
    cx0, cx1, cy1 = CADDY[0][0], CADDY[-2][0], CADDY[-1][1]
    sx0 = (cx0 + cx1 - len(caddy_only) * STEP + 8) / 2
    for i, card in enumerate(caddy_only):
        spots[card] = (sx0 + i * STEP, STRIP_Y)

    W, H = 1700, 1050
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="Alpenglow Docker networks as overlapping zones">')
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')
    rect(20, 20, W - 40, H - 40, C["server"], rx=14)
    text(40, H - 40, "Alpenglow Server", 30, C["server"], anchor="start")

    # Every network's drawing is a group tagged with its name (data-on), so the page's Networks
    # tab can light one up, or every network a service is on.
    el = g.el
    BROKER_NETS = "claude-brokers-*"

    def tags(n):
        return [n, BROKER_NETS] if n.startswith("claude-brokers-") else [n]

    # caddy: the area everything on it sits in
    d = rounded(CADDY, 16)
    with el(on=["caddy"], cls="zone"):
        a(f'<path d="{d}" fill="{C["caddy"]}" fill-opacity="0.06"/>')
        a(f'<path d="{d}" fill="none" stroke="{C["caddy"]}" stroke-width="2.6"/>')

    # Zones: a light wash so overlaps read as overlaps, then the borders on top
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        with el(on=[n], cls="zone"):
            a(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="14" fill="{col}" fill-opacity="0.07"/>')
    for n, (x0, y0, x1, y1, col, owner, *_) in ZONES.items():
        with el(on=[n], cls="zone"):
            rect(x0, y0, x1 - x0, y1 - y0, col, rx=14, sw=1.8)

    # Small networks as lines between their members. Each line gets a dark outline first, so
    # where two cross, the later one reads as passing over the earlier one.
    def halo_text(x, y, s, col, anchor):
        a(f'<text x="{x:g}" y="{y:g}" font-size="12" fill="{col}" text-anchor="{anchor}" font-weight="600" '
          f'stroke="{C["bg"]}" stroke-width="4" stroke-linejoin="round" paint-order="stroke">{s}</text>')

    chipped = set()
    for n, (col, members, paths, spot) in LINKS.items():
        key = tags(n)[-1]
        chip = {} if key in chipped else dict(chip=key, chip_label=key, chip_color=col)
        chipped.add(key)
        with el(on=tags(n), cls="link", **chip):
            for pts in paths:
                path(pts, C["bg"], 6)
                path(pts, col, 2)
    for n, (col, members, paths, spot) in LINKS.items():
        if spot:
            with el(on=tags(n)):
                halo_text(*spot[:2], n, col, spot[2])
    with el(on=[BROKER_NETS]):
        halo_text(*BROKER_LABEL[:2], BROKER_NETS, BROKERS, BROKER_LABEL[2])

    # Each zone's name and the service that runs it, on the zone's top edge
    w = (len("caddy") + len("Caddy")) * 7.4 + 40
    with el(on=["caddy"], cls="badge", chip="caddy", chip_label="caddy", chip_color=C["caddy"], owner=label.get("caddy", "Caddy")):
        rect(cx1 - w - 16, cy1 - 14, w, 28, C["caddy"], C["bg"], rx=14, sw=1.6)
        text(cx1 - w / 2 - 16, cy1 + 5, f'caddy <tspan fill="{SOFT}" font-weight="400">· Caddy</tspan>', 13, C["caddy"], weight=700)
    for n, (x0, y0, x1, y1, col, owner, *side) in ZONES.items():
        w = (len(n) + len(label.get(owner, owner))) * 7.4 + 40
        bx = x0 + 16 if side == ["left"] else x1 - w - 16
        by = y1 if side == ["bottom"] else y0
        with el(on=[n], cls="badge", chip=n, chip_label=n, chip_color=col, owner=label.get(owner, owner)):
            rect(bx, by - 14, w, 28, col, C["bg"], rx=14, sw=1.6)
            text(bx + w / 2, by + 5, f'{n} <tspan fill="{SOFT}" font-weight="400">· {label.get(owner, owner)}</tspan>',
                 13, col, weight=700)

    # Service cards. Hovering one shows every network it's on (when the SVG is opened on its own:
    # GitHub shows the README's copy as a plain image).
    a(f'<style>.card{{cursor:default}}.card:hover rect{{stroke:{C["ink"]};stroke-width:2}}</style>')
    drawn = {"caddy", *ZONES, *LINKS}
    for card, (x, y) in spots.items():
        nets = sorted(joins[card], key=lambda n: (n != "caddy", n))
        tip = f"{name(card)}\n" + ("\n".join(f"• {n}" for n in nets) if nets else "on no network")
        on = list(dict.fromkeys(t for n in nets if n in drawn for t in tags(n)))
        with el(cls="card", on=on, label=name(card), nets=nets):
            a(f'<title>{escape(tip)}</title>')
            box(x, y, CARD_W, CARD_H, name(card), C["card_line"], 13)
    if "ddclient" in spots:
        x, y = spots["ddclient"]
        text(x + CARD_W / 2, y - 10, "no shared network", 12, SOFT)

    # Key: the line colours, then what the caddy outline means
    ky = H - 90
    text(100, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    x = 150
    for col, lbl in [(BROKERS, "claude-brokers-* (one network per pair)"), ("#e08a45", "proving-api"),
                     ("#6fb7f0", "signoz-network"), ("#d9a066", "board"), ("#7fd1e8", "agents-bot")]:
        path([(x, ky - 4), (x + 30, ky - 4)], col, 2)
        text(x + 38, ky, lbl, 12.5, C["ink"], anchor="start")
        x += 38 + len(lbl) * 7.2 + 30
    a(f'<rect x="{x:g}" y="{ky - 13}" width="30" height="18" rx="5" fill="{C["caddy"]}" fill-opacity="0.08" stroke="{C["caddy"]}" stroke-width="1.6"/>')
    text(x + 38, ky, "caddy", 12.5, C["ink"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "networks.svg").write_text(draw())


if __name__ == "__main__":
    main()
