#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws how traffic reaches the server, in the server diagram's style.

Writes docs/traffic.svg, linked from the README's "Public vs. Tailnet Access":

    uv run docs/diagram/traffic.py

Two routes, one per kind of client: the public internet (through the router,
caddy-edge and Caddy's :10443 listener) and tailnet devices (Pi-hole for DNS,
then Caddy's :443 over Tailscale).
The lists of sites come from the Caddy labels in each */compose.yaml, the same
way generate.py reads them; the addresses and ports below are host facts.
"""
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import generate as g  # noqa: E402  (same style, drawing helpers and service reader as the server diagram)

C, a, box, rect, text, path = g.C, g.a, g.box, g.rect, g.text, g.path

# ── Host facts the repo can't tell us ─────────────────────────────────────
TAILNET_IP = "100.113.29.26"  # pihole/etc-dnsmasq.d/10-acbc-wildcards.conf
EDGE_PORT = ":11443"  # caddy/edge.Caddyfile; the router forwards public :443 here

PUB, TAIL, LAN = C["pub"], C["caddy"], C["home"]


def badge(x, y, n, col):
    a(f'<circle cx="{x:g}" cy="{y:g}" r="10" fill="{C["bg"]}" stroke="{col}" stroke-width="1.4"/>')
    text(x, y + 4.5, str(n), 12, col, weight=700)


def step(x, y, n, col, label):
    """A numbered step label sitting just above a line."""
    badge(x, y, n, col)
    # A halo in the background colour keeps the label clear of any boundary it crosses
    a(f'<text x="{x + 16:g}" y="{y + 4.5:g}" font-size="13" fill="{C["ink"]}" text-anchor="start" font-weight="500" '
      f'stroke="{C["bg"]}" stroke-width="4" stroke-linejoin="round" paint-order="stroke">{label}</text>')


def two_line_box(x, y, w, h, title, sub, stroke, color=C["ink"], fill=C["card"]):
    rect(x, y, w, h, stroke, fill, rx=5, sw=1.4)
    text(x + w / 2, y + h / 2 - 3, title, 14, color, weight=600)
    text(x + w / 2, y + h / 2 + 15, sub, 12, "#c3bdca")


def site_lists():
    services = g.load_services()
    public = sorted((s.label for s in services.values() if s.public), key=str.lower)
    tailnet = sorted((s.label for s in services.values()
                      if not s.public and any(not x.split(":")[0].endswith("internal.acbc.house") for x in s.sites)),
                     key=str.lower)
    return public, tailnet


def panel(x, y, w, title, sub, names, col):
    """A list of sites, two to a row. Returns its bottom edge."""
    rows = (len(names) + 1) // 2
    h = 52 + rows * 19 + 6
    rect(x, y, w, h, col, C["card"], rx=8, sw=1.4)
    text(x + 14, y + 22, title, 14, col, anchor="start", weight=600)
    text(x + w - 14, y + 22, sub, 12, "#c3bdca", anchor="end")
    for i, name in enumerate(names):
        text(x + 14 + (i % 2) * (w - 28) / 2, y + 48 + (i // 2) * 19, name, 12.5, C["ink"], anchor="start")
    return y + h


def draw():
    public, tailnet = site_lists()

    W = 0  # set below
    # Columns, left to right
    CL = 40  # clients
    RX = 400  # router
    SX = 650  # the server's left edge
    EX = SX + 50  # caddy-edge
    DX = SX + 280  # Docker Compose box
    PH = DX + 36  # Pi-hole
    CX0, CX1 = DX + 210, DX + 390  # Caddy
    TX, TW = CX1 + 46, 280  # site lists
    docker_r = TX + TW + 16
    server_r = docker_r + 16
    home_r = server_r + 18
    W = home_r + 20

    # Rows
    pub_y = 230
    tail_y, dns_t, ans_t = 420, 446, 476
    pi_y, pi_h = 520, 50

    # Site lists down the right, one per listener route
    pub_top = 166
    pub_bot = pub_top + 52 + (len(public) + 1) // 2 * 19 + 6
    tail_top = max(pub_bot + 26, 330)
    tail_bot = tail_top + 52 + (len(tailnet) + 1) // 2 * 19 + 6

    docker_b = max(tail_bot, pi_y + pi_h) + 34
    server_b = docker_b + 50
    home_b = server_b + 50
    key_y = home_b + 40
    H = key_y + 30

    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="How traffic reaches Alpenglow: public and tailnet routes into Caddy">')
    a("<defs>" + "".join(
        f'<marker id="ah-{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" '
        f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
        for c in sorted({PUB, TAIL, LAN})) + "</defs>")
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')

    # ── Boundaries, as in the server diagram ──
    rect(RX - 30, 110, home_r - RX + 30, home_b - 110, LAN, rx=14)
    text(home_r - 20, home_b - 16, "Home Network", 34, LAN, anchor="end")
    rect(SX, 140, server_r - SX, server_b - 140, C["server"], rx=14)
    text(SX + 20, server_b - 18, "Alpenglow Server", 30, C["server"], anchor="start")
    rect(DX, 150, docker_r - DX, docker_b - 150, C["docker"], C["docker_fill"], rx=12)
    text(docker_r - 18, docker_b - 10, "Docker Compose", 15, C["muted"], anchor="end")

    # The Tailscale tunnel: from anywhere, through the home network's edge, to the server
    rect(CL + 196, tail_y - 58, SX + 6 - CL - 196, ans_t - tail_y + 94, C["tail"], C["tail_fill"], rx=10, sw=1.4, dash="6 4")
    text(CL + 212, tail_y - 36, "Tailscale", 14, "#b3a89f", anchor="start", weight=600)

    # Every part of the two routes is a tagged group, so the page's Traffic tab can walk
    # through them: `on` says which steps light it up, a `step` group holds that step's line.
    P = lambda *n: [f"public:{i}" for i in n]  # noqa: E731
    T = lambda *n: [f"tailnet:{i}" for i in n]  # noqa: E731
    el = g.el

    # ── Clients ──
    with el(on=P(1, 2, 3)):
        two_line_box(CL, pub_y - 25, 180, 50, "Public Client", "internet", PUB, PUB, C["bg"])
    with el(on=T(1, 2, 3)):
        two_line_box(CL, tail_y - 22, 180, 90, "Tailscale Client", "tailnet", TAIL, C["ink"], C["bg"])

    # ── Outside: Cloudflare holds the public records ──
    with el(on=P(1, 2)):
        two_line_box(RX, 26, 160, 54, "Cloudflare DNS", "*.acbc.house", PUB, PUB, C["bg"])

    # ── Network edge and the server ──
    with el(on=P(3, 4)):
        two_line_box(RX, pub_y - 25, 160, 50, "Router", "port forward", C["card_line"])
    with el(on=P(4, 5)):
        two_line_box(EX, pub_y - 25, 180, 50, "caddy-edge", f"{EDGE_PORT}, layer4 proxy", PUB, PUB)
    with el(on=T(1, 2)):
        two_line_box(PH, pi_y, 170, pi_h, "Pi-hole", "→ dnscrypt-proxy", C["card_line"])

    with el(on=P(5, 6) + T(3, 4)):
        rect(CX0, 166, CX1 - CX0, 336, C["caddy"], C["card"], rx=8, sw=1.4)
        text((CX0 + CX1) / 2, 190, "Caddy", 16, C["ink"], weight=600)
    with el(on=P(5, 6)):
        two_line_box(CX0 + 14, pub_y - 26, CX1 - CX0 - 28, 52, ":10443 (Public)", "CrowdSec bouncer", PUB, PUB)
    with el(on=T(3, 4)):
        two_line_box(CX0 + 14, tail_y - 22, CX1 - CX0 - 28, 70, ":443 (Tailnet)", "no bouncer", TAIL)

    with el(on=P(6) + T(4)):
        panel(TX, pub_top, TW, "Public sites", "*.acbc.house:10443", public, PUB)
    with el(on=T(4)):
        panel(TX, tail_top, TW, "Tailnet sites", "*.acbc.house", tailnet, TAIL)

    # ── Public route ──
    def public_step(n, caption):
        return el(on=P(n), step=f"public:{n}", caption=caption)

    q, ans = 46, 62
    with el(chip="public", chip_label="Public route", chip_color=PUB):
        pass
    with public_step(1, "The client asks Cloudflare DNS where the site is."):
        path([(CL + 70, pub_y - 25), (CL + 70, q), (RX - 2, q)], PUB, 1.6, arrow=True)
        step(CL + 100, q - 16, 1, PUB, "DNS query")
    with public_step(2, "Cloudflare answers with the home network's public IP."):
        path([(RX, ans), (CL + 110, ans), (CL + 110, pub_y - 29)], PUB, 1.6, arrow=True)
        step(CL + 130, ans + 22, 2, PUB, "Public IP")
    with public_step(3, "The client connects to the router on HTTPS :443."):
        path([(CL + 180, pub_y), (RX - 2, pub_y)], PUB, 2, arrow=True)
        step(CL + 220, pub_y - 18, 3, PUB, "HTTPS :443")
    with public_step(4, f"The router forwards :443 to caddy-edge on {EDGE_PORT}."):
        path([(RX + 160, pub_y), (EX - 2, pub_y)], PUB, 2, arrow=True)
        step(RX + 172, pub_y - 18, 4, PUB, EDGE_PORT)
    with public_step(5, "caddy-edge passes the connection on to Caddy's :10443 listener with the PROXY protocol, "
                        "so Caddy sees the client's real address."):
        path([(EX + 180, pub_y), (CX0 + 12, pub_y)], PUB, 2, arrow=True)
        step(EX + 192, pub_y - 18, 5, PUB, "PROXY protocol → :10443")
    with public_step(6, "The CrowdSec bouncer checks the client, then Caddy serves only the public sites."):
        path([(CX1 - 14, pub_y), (TX - 2, pub_y)], PUB, 2, arrow=True)
        badge(CX1 + 22, pub_y - 16, 6, PUB)

    # ── Tailnet route ──
    def tailnet_step(n, caption):
        return el(on=T(n), step=f"tailnet:{n}", caption=caption)

    with el(chip="tailnet", chip_label="Tailnet route", chip_color=TAIL):
        pass
    with tailnet_step(1, "A device on the tailnet asks Pi-hole where the site is."):
        path([(CL + 180, dns_t), (PH + 110, dns_t), (PH + 110, pi_y - 2)], TAIL, 1.6, arrow=True)
        step(CL + 270, dns_t + 15, 1, TAIL, "DNS query")
    with tailnet_step(2, f"Pi-hole answers with the server's Tailscale IP, {TAILNET_IP}."):
        path([(PH + 50, pi_y), (PH + 50, ans_t), (CL + 182, ans_t)], TAIL, 1.6, arrow=True)
        step(CL + 270, ans_t + 18, 2, TAIL, f"Tailscale IP ({TAILNET_IP})")
    with tailnet_step(3, "The client connects through the Tailscale tunnel to Caddy's :443 listener."):
        path([(CL + 180, tail_y), (CX0 + 12, tail_y)], TAIL, 2, arrow=True)
        step(CL + 270, tail_y - 18, 3, TAIL, "HTTPS :443")
    with tailnet_step(4, "With no bouncer in the way, Caddy serves every site: the tailnet ones and the public ones."):
        path([(CX1 - 14, tail_y), (TX - 2, tail_y)], TAIL, 2, arrow=True)
        path([(CX1 - 14, tail_y - 10), (CX1 + 12, tail_y - 10), (CX1 + 12, pub_bot - 14), (TX - 2, pub_bot - 14)],
             TAIL, 1.6, arrow=True)
        badge(CX1 + 30, tail_y + 16, 4, TAIL)

    # ── Key ──
    kx = 40
    text(kx, key_y, "Key", 14, C["muted"], anchor="start", weight=600)
    for col, label, x in [(PUB, "Public", kx + 50), (TAIL, "Tailnet", kx + 170)]:
        path([(x, key_y - 4), (x + 34, key_y - 4)], col, 2)
        text(x + 44, key_y, label, 12, C["ink"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "traffic.svg").write_text(draw())


if __name__ == "__main__":
    main()
