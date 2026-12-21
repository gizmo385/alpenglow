#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws which Docker networks each service joins, in the server diagram's style.

Writes docs/networks.svg:

    uv run docs/diagram/networks.py

Each shared network is a vertical rail; each service is a row with a dot on
every rail it joins (a ring marks the service that owns the network). Networks
only one service uses (its own backend or default network) are listed at the
end of its row instead of getting a rail. Everything is read from the
*/compose.yaml files, including networks pulled in through docker-proxy's
profiles.yaml.
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import generate as g  # noqa: E402  (same style, drawing helpers and service names as the server diagram)

C, a, box, rect, text, path = g.C, g.a, g.box, g.rect, g.text, g.path
REPO = g.REPO

# Containers worth their own row: the dispatcher's parts sit on very different networks
SPLIT = {"claude-dispatcher"}
# Networks created on the host, and the service each belongs to
OWNERS = {"caddy": "caddy", "postgres": "postgres", "redis": "redis", "otel": "signoz"}
# Rail order and colours; the colours match the server diagram's shared services
RAILS = [
    ("caddy", C["caddy"]), ("postgres", "#a68cf2"), ("redis", "#e3c44c"), ("otel", "#6fb7f0"),
    ("signoz-network", "#6fb7f0"), ("ai", "#9fd36a"), ("docker-proxy", "#9aa3b5"), ("mosquitto", "#40c4b2"),
    ("board", "#d9a066"), ("agents-bot", "#7fd1e8"), ("proving-api", "#e08a45"),
]
BROKER_PREFIX = "claude-brokers-"  # one network per broker target; drawn as a group of rails
BROKER_COLOR = "#e07ad6"
SOFT = "#c3bdca"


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
    """→ rows [(row id, project, label)], joins {row id: {network: owner?}}, extra {row id: [notes]}"""
    rows, joins, extra = [], {}, {}
    defined = {}
    for compose in sorted(REPO.glob("*/compose.yaml")):
        sid = compose.parent.name
        doc = yaml.safe_load(compose.read_text()) or {}
        top = doc.get("networks") or {}
        for key, net in top.items():
            net = net or {}
            if not net.get("external"):
                defined[net.get("name", f"{sid}_{key}")] = sid
        for cname, c in (doc.get("services") or {}).items():
            c = c or {}
            row = f"{sid}/{cname}" if sid in SPLIT else sid
            joins.setdefault(row, set())
            extra.setdefault(row, [])
            if row not in [r for r, *_ in rows]:
                rows.append((row, sid, cname))
            if c.get("network_mode"):
                extra[row].append((c["network_mode"], cname))
                continue
            keys = c.get("networks")
            keys = ["default"] if keys is None else list(keys)
            ext = c.get("extends")
            if isinstance(ext, dict) and "file" in ext:
                keys += _profile_networks((compose.parent / ext["file"]).resolve(), ext["service"])
            for key in keys:
                net = top.get(key) or {}
                if net.get("external"):
                    name = net.get("name", key)
                elif "name" in net:
                    name = net["name"]
                elif key in top or key == "default":
                    name = f"{sid}_{key}"
                else:  # joined through a profile: the profile's name is the real one
                    name = key
                joins[row].add(name)
    owner = {**defined, **OWNERS}
    return rows, joins, extra, owner


# ── Layout ────────────────────────────────────────────────────────────────
def draw():
    rows, joins, extra, owner = load()
    services = g.load_services()
    meta_cat = {s.id: s.category for s in services.values()}
    label = {s.id: s.label for s in services.values()}

    used = {}  # network → rows on it (the split containers count separately)
    for r, nets in joins.items():
        for n in nets:
            used.setdefault(n, set()).add(r)
    shared = {n for n, users in used.items() if len(users) > 1}
    rails = [(n, col) for n, col in RAILS if n in shared]
    rails += [(n, BROKER_COLOR) for n in sorted(shared - {n for n, _ in rails}) if n.startswith(BROKER_PREFIX)]
    rails += [(n, SOFT) for n in sorted(shared - {n for n, _ in rails})]  # anything new
    rail_names = [n for n, _ in rails]

    # Rows: grouped like the server diagram's columns, busiest first within a group
    groups = [("Media and Home", {"Media", "Home"}), ("Productivity", {"Productivity"}),
              ("Infrastructure and Monitoring", {"Infrastructure", "Monitoring"})]
    def n_shared(r):
        return sum(1 for n in joins[r] if n in shared)
    grouped = []
    for title, cats in groups:
        members = [r for r in rows if meta_cat.get(r[1], g.DEFAULT_CATEGORY) in cats]
        projects = sorted({p for _, p, _ in members},
                          key=lambda p: (-max(n_shared(r) for r, q, _ in members if q == p), label.get(p, p).lower()))
        ordered = [r for p in projects for r in members if r[1] == p]
        grouped.append((title, ordered))

    def row_label(r):
        rid, sid, cname = r
        name = label.get(sid, g._title(sid))
        if sid in SPLIT:
            return name if cname in ("dispatcher", sid) else f"{name} · {cname}"
        return name

    def notes(r):
        rid = r[0]
        own = sorted(n for n in joins[rid] if n not in shared)
        out = [n[len(r[1]) + 1:] if n.startswith(r[1] + "_") else n for n in own]
        modes = {}
        for mode, cname in extra[rid]:
            modes.setdefault(mode, []).append(cname)
        out += [f"{mode}: {', '.join(names)}" for mode, names in modes.items()]
        return out

    # Geometry
    LX, LW = 64, 240  # row labels
    RAIL0, GAP = LX + LW + 44, 64
    rail_x = {n: RAIL0 + i * GAP for i, n in enumerate(rail_names)}
    last_rail = RAIL0 + (len(rail_names) - 1) * GAP
    NX = last_rail + 44  # notes column
    PITCH, CARD_H = 30, 24
    HEAD = 150  # rail labels sit above this
    y = HEAD + 30
    placed = []  # (kind, y, payload)
    for title, members in grouped:
        placed.append(("group", y, title))
        y += 30
        for r in members:
            placed.append(("row", y, r))
            y += PITCH
        y += 14
    body_b = y + 6
    W = NX + 300
    H = body_b + 90

    colors = sorted({col for _, col in rails})
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="Alpenglow Docker networks: which services join each shared network">')
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')

    # Boundaries, as in the other diagrams
    rect(20, 20, W - 40, H - 40, C["server"], rx=14)
    text(40, 60, "Alpenglow Server", 30, C["server"], anchor="start")
    rect(44, HEAD - 50, W - 88, body_b - HEAD + 50, C["docker"], C["docker_fill"], rx=12)
    text(W - 62, body_b - 12, "Docker Compose", 15, C["muted"], anchor="end")

    # Rail labels, staggered over two lines so neighbours don't collide
    broker_rails = [n for n in rail_names if n.startswith(BROKER_PREFIX)]
    for i, (n, col) in enumerate(rails):
        x = rail_x[n]
        name = n[len(BROKER_PREFIX):] if n in broker_rails else n
        ty = HEAD - 4 if i % 2 else HEAD - 26
        text(x, ty, name, 13, col, weight=600)
        path([(x, ty + 5), (x, HEAD + 4)], col, 1, "2 3")
    if broker_rails:
        x0, x1 = rail_x[broker_rails[0]] - 24, rail_x[broker_rails[-1]] + 24
        path([(x0, HEAD - 62), (x0, HEAD - 56), (x1, HEAD - 56), (x1, HEAD - 62)], BROKER_COLOR, 1.2)
        text((x0 + x1) / 2, HEAD - 68, f"{BROKER_PREFIX}*  (one per broker target)", 13, BROKER_COLOR, weight=600)
    text(NX, HEAD - 4, "Own networks", 13, SOFT, anchor="start", weight=600)

    # Rails
    for n, col in rails:
        path([(rail_x[n], HEAD + 6), (rail_x[n], body_b - 22)], col, 2)

    # Rows
    for kind, ry, payload in placed:
        if kind == "group":
            text(LX, ry + 4, payload, 14, C["muted"], anchor="start", weight=600)
            continue
        r = payload
        rid, sid = r[0], r[1]
        cy = ry + CARD_H / 2
        on = sorted((n for n in joins[rid] if n in rail_x), key=lambda n: rail_x[n])
        if on:
            path([(LX + LW, cy), (rail_x[on[-1]], cy)], C["card_line"], 1.2)
        box(LX, ry, LW, CARD_H, row_label(r), C["card_line"], 13)
        for n in on:
            col = dict(rails)[n]
            x = rail_x[n]
            if owner.get(n) == sid:
                a(f'<circle cx="{x:g}" cy="{cy:g}" r="7" fill="{C["bg"]}" stroke="{col}" stroke-width="2.2"/>')
                a(f'<circle cx="{x:g}" cy="{cy:g}" r="3" fill="{col}"/>')
            else:
                a(f'<circle cx="{x:g}" cy="{cy:g}" r="5" fill="{col}"/>')
        nt = notes(r)
        if nt:
            text(NX, cy + 4.5, ", ".join(nt), 12.5, SOFT, anchor="start")

    # Key
    ky = body_b + 44
    text(64, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    a(f'<circle cx="124" cy="{ky - 4}" r="5" fill="{C["caddy"]}"/>')
    text(136, ky, "Joins the network", 12.5, C["ink"], anchor="start")
    a(f'<circle cx="284" cy="{ky - 4}" r="7" fill="{C["bg"]}" stroke="{C["caddy"]}" stroke-width="2.2"/>')
    a(f'<circle cx="284" cy="{ky - 4}" r="3" fill="{C["caddy"]}"/>')
    text(298, ky, "Owns it (defines it, or it's named after it)", 12.5, C["ink"], anchor="start")
    text(620, ky, "Own networks: used by that service alone, so they get no rail", 12.5, SOFT, anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "networks.svg").write_text(draw())


if __name__ == "__main__":
    main()
