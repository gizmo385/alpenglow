#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws how Claude agent jobs are contained, in the server diagram's style.

Writes docs/agents.svg, linked from claude-dispatcher/README.md:

    uv run docs/diagram/agents.py

It shows the model, not any one agent's settings: every agent gets the same
shape (an internal network, an egress proxy, a job), so the lanes are generic.
It only needs redrawing if that model changes (jobs.py, egress-proxy.js).
"""
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import generate as g  # noqa: E402  (same style and drawing helpers as the server diagram)

C, a, box, rect, text, path, dot = g.C, g.a, g.box, g.rect, g.text, g.path, g.dot
PG, SIGNOZ, GREY = g.PROVIDER_STYLE["postgres"][0], "#6fb7f0", C["muted"]
CARD_W, CARD_H = 160, 30


def draw():
    W = 1500
    LANE_GAP = 16
    LANES = ["Agent A", "Agent B", None]  # None: the "and so on" lane
    jx0, jx1 = 560, W - 40  # the job daemon box
    lane_w = (jx1 - jx0 - 32 - LANE_GAP * (len(LANES) - 1)) / len(LANES)
    lane_x = [jx0 + 16 + i * (lane_w + LANE_GAP) for i in range(len(LANES))]

    band_y, lane_y = 230, 290
    proxy_y, proxy_h = lane_y + 40, 52
    job_y, job_h = proxy_y + proxy_h + 40, 34
    lane_b = job_y + job_h + 20
    rules_y = lane_b + 28
    RULES = [
        "Allowed hosts: a CONNECT tunnel; TLS stays end to end, so no CA",
        "Model API: relayed, with the job's run token swapped for the real one",
        "Other sites: refused, or held up to 60 s while a person decides",
        "Never a LAN, loopback or Tailnet address, whatever the name",
        "Every decision logged; the dispatcher reads the log",
    ]
    rules_b = rules_y + 34 + 18 * len(RULES) + 8
    box_b = max(rules_b + 40, 690)
    server_b = box_b + 30
    H = server_b + 30
    cx = (jx0 + jx1) / 2

    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
      'font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, sans-serif" '
      'role="img" aria-label="Claude agent jobs: each in its own internal network, out only through its egress proxy">')
    a("<defs>" + "".join(
        f'<marker id="ah-{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" '
        f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
        for c in sorted({C["pub"], C["caddy"], GREY, PG, SIGNOZ})) + "</defs>")
    a(f'<rect width="{W}" height="{H}" fill="{C["bg"]}"/>')

    # Boundaries, as in the server diagram
    rect(20, 100, W - 40, server_b - 100, C["server"], rx=14)
    text(40, 140, "Alpenglow Server", 30, C["server"], anchor="start")
    rect(44, 180, 392, box_b - 180, C["docker"], C["docker_fill"], rx=12)
    text(420, box_b - 10, "Docker Compose (main daemon)", 15, C["muted"], anchor="end")
    rect(jx0, 180, jx1 - jx0, box_b - 180, C["docker"], C["docker_fill"], rx=12, dash="8 5")
    text(jx1 - 18, box_b - 10, "Job Docker daemon (rootless, claude-jobs user)", 15, C["muted"], anchor="end")

    # Outside
    box(cx - 80, 24, 160, 46, "Internet", C["pub"], 16, C["bg"], color=C["pub"])

    # Main daemon: the dispatcher and its neighbours
    L, R = 64, 252
    pos = {"vikunja": (L, 220), "dashboard": (L, 270), "discord": (L, 320), "postgres": (L, 420),
           "signoz": (L, 470), "docker-proxy": (L, 520), "dispatcher": (R, 270), "brokers": (R, 470)}
    names = {"vikunja": "Vikunja", "dashboard": "Dashboard", "discord": "Discord Bot", "postgres": "Postgres",
             "signoz": "SigNoz", "docker-proxy": "Docker Proxy", "dispatcher": "Claude Dispatcher",
             "brokers": "Credential Brokers"}
    colours = {"postgres": PG, "signoz": SIGNOZ, "dispatcher": C["caddy"]}
    for key, (x, y) in pos.items():
        col = colours.get(key, C["card_line"])
        box(x, y, CARD_W, CARD_H, names[key], col, 13, color=colours.get(key, C["ink"]) if key != "dispatcher"
            else C["ink"], weight=600 if key == "dispatcher" else 500)

    def mid_r(k):
        x, y = pos[k]
        return x + CARD_W, y + CARD_H / 2

    def mid_l(k):
        x, y = pos[k]
        return x, y + CARD_H / 2

    # Webhooks and the runs API into the dispatcher
    dx, dy = mid_l("dispatcher")
    path([mid_r("vikunja"), (dx - 24, mid_r("vikunja")[1]), (dx - 24, dy - 8), (dx, dy - 8)], GREY, 1.4, arrow=True)
    path([mid_r("dashboard"), (dx, dy)], GREY, 1.4, arrow=True)
    path([mid_r("discord"), (dx - 24, mid_r("discord")[1]), (dx - 24, dy + 8), (dx, dy + 8)], GREY, 1.4, arrow=True)
    text(dx - 30, pos["vikunja"][1] - 6, "webhooks, runs API", 11, C["muted"], anchor="middle")
    # The run table
    px, py = pos["dispatcher"]
    path([(px + 40, py + CARD_H), (px + 40, 435), mid_r("postgres")], PG, 1.4, arrow=True)
    bx, by = pos["brokers"]
    path([(bx + 40, by), (bx + 40, 445), (L + CARD_W, 445)], PG, 1.4, arrow=True)
    path([mid_l("brokers"), mid_r("signoz")], SIGNOZ, 1.4, arrow=True)
    path([(bx + 20, by + CARD_H), (bx + 20, 535), mid_r("docker-proxy")], GREY, 1.4, arrow=True)

    # The dispatcher drives the job daemon through its rootless socket
    sock_y = py + CARD_H / 2
    path([(px + CARD_W, sock_y), (jx0 - 2, sock_y)], C["caddy"], 1.6, arrow=True)
    text((px + CARD_W + jx0) / 2, sock_y - 10, "Docker socket", 11, C["muted"])

    # The one network with a way out
    rect(jx0 + 16, band_y, jx1 - jx0 - 32, 36, C["pub"], C["card"], rx=6, sw=1.4)
    text(jx0 + 32, band_y + 23, "claude-egress-out", 13, C["pub"], anchor="start", weight=600)
    text(jx1 - 32, band_y + 23, "internet access", 12, C["muted"], anchor="end")
    path([(cx, band_y), (cx, 72)], C["pub"], 1.6, arrow=True)

    # One lane per agent, all the same shape
    for name, x in zip(LANES, lane_x):
        mx = x + lane_w / 2
        if name is None:
            rect(x, lane_y, lane_w, lane_b - lane_y, C["card_line"], rx=10, sw=1.2, dash="6 4")
            text(mx, (lane_y + lane_b) / 2 - 4, "one per agent", 13, C["muted"])
            text(mx, (lane_y + lane_b) / 2 + 14, "same shape", 11, C["muted"])
            continue
        rect(x, lane_y, lane_w, lane_b - lane_y, C["card_line"], "#111d23", rx=10, sw=1.2)
        text(x + 12, lane_y + 22, name, 13, C["ink"], anchor="start", weight=600)
        text(x + lane_w - 12, lane_y + 22, "internal network", 11, C["muted"], anchor="end")
        box(x + 10, proxy_y, lane_w - 20, proxy_h, "Egress proxy", C["caddy"], 13, weight=600)
        ox = x + lane_w - 40
        path([(ox, proxy_y), (ox, band_y + 38)], C["pub"], 1.6, arrow=True)
        box(x + 24, job_y, lane_w - 48, job_h, "Job", C["card_line"], 13)
        path([(mx, job_y), (mx, proxy_y + proxy_h + 2)], C["caddy"], 1.4, arrow=True)

    # What every proxy does, said once
    rect(jx0 + 16, rules_y, jx1 - jx0 - 32, rules_b - rules_y, C["caddy"], C["card"], rx=6, sw=1.2, dash="4 3")
    text(jx0 + 32, rules_y + 24, "Every egress proxy", 13, C["ink"], anchor="start", weight=600)
    for i, rule in enumerate(RULES):
        text(jx0 + 32, rules_y + 46 + 18 * i, rule, 12, C["ink"], anchor="start")
    text(jx1 - 32, rules_y + 24, "A job has no route anywhere else", 12, C["muted"], anchor="end")

    # The brokers' socket, which the job daemon mounts into the proxies of agents granted brokers
    sy = by + CARD_H / 2
    path([(jx0 - 2, sy), (bx + CARD_W + 2, sy)], GREY, 1.4, "5 3", arrow=True)
    text((bx + CARD_W + jx0) / 2, sy - 10, "broker socket", 11, C["muted"])

    # Key
    kx, ky = 64, 596
    text(kx, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    for j, (col, dash, label) in enumerate([
        (C["pub"], None, "To the internet, allowed hosts only"),
        (C["caddy"], None, "Job traffic and the Docker socket"),
        (GREY, "5 3", "Broker socket"),
    ]):
        y = ky + 22 + j * 22
        path([(kx, y - 4), (kx + 34, y - 4)], col, 1.6, dash)
        text(kx + 44, y, label, 12, C["ink"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "agents.svg").write_text(draw())


if __name__ == "__main__":
    main()
