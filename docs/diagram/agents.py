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
    LANES = ["Agent A", "Agent B", "Agent C"]
    jx0, jx1 = 560, W - 40  # the job daemon box
    lane_w = (jx1 - jx0 - 32 - LANE_GAP * (len(LANES) - 1)) / len(LANES)
    lane_x = [jx0 + 16 + i * (lane_w + LANE_GAP) for i in range(len(LANES))]

    band_y, lane_y = 210, 262
    box_b = 470
    lane_b = box_b - 36
    proxy_y, proxy_h = lane_y + 36, 40
    job_h = 32
    job_y = lane_b - 22 - job_h
    server_b = box_b + 56
    H = server_b + 24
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

    # Every part is a tagged group, so the page's Agents tab can walk through one run:
    # `on` says which steps light it up, a `step` group holds that step's lines.
    J = lambda *n: [f"run:{i}" for i in n]  # noqa: E731
    el = g.el
    with el(chip="run", chip_label="One agent run", chip_color=C["caddy"]):
        pass

    # Outside
    with el(on=J(5)):
        box(cx - 80, 24, 160, 46, "Internet", C["pub"], 16, C["bg"], color=C["pub"])

    # Main daemon: the dispatcher and its neighbours
    L, R = 64, 252
    pos = {"vikunja": (L, 200), "dashboard": (L, 240), "discord": (L, 280), "postgres": (L, 330),
           "signoz": (L, 370), "docker-proxy": (L, 410), "dispatcher": (R, 240), "brokers": (R, 370)}
    names = {"vikunja": "Vikunja", "dashboard": "Dashboard", "discord": "Discord Bot", "postgres": "Postgres",
             "signoz": "SigNoz", "docker-proxy": "Docker Proxy", "dispatcher": "Claude Dispatcher",
             "brokers": "Credential Brokers"}
    steps = {"vikunja": J(1), "dashboard": J(1), "discord": J(1), "postgres": J(2), "signoz": J(7),
             "docker-proxy": J(7), "dispatcher": J(1, 2, 3), "brokers": J(6, 7)}
    colours = {"postgres": PG, "signoz": SIGNOZ, "dispatcher": C["caddy"]}
    for key, (x, y) in pos.items():
        col = colours.get(key, C["card_line"])
        with el(on=steps[key]):
            box(x, y, CARD_W, CARD_H, names[key], col, 13, color=colours.get(key, C["ink"]) if key != "dispatcher"
                else C["ink"], weight=600 if key == "dispatcher" else 500)

    def mid_r(k):
        x, y = pos[k]
        return x + CARD_W, y + CARD_H / 2

    def mid_l(k):
        x, y = pos[k]
        return x, y + CARD_H / 2

    def run_step(n, caption):
        return el(on=J(n), step=f"run:{n}", caption=caption)

    # Webhooks and the runs API into the dispatcher
    dx, dy = mid_l("dispatcher")
    with run_step(1, "A Vikunja card, the dashboard or the Discord bot asks the dispatcher to run an agent. "
                     "Vikunja's webhooks must carry its signature."):
        path([mid_r("vikunja"), (dx - 24, mid_r("vikunja")[1]), (dx - 24, dy - 8), (dx, dy - 8)], GREY, 1.4, arrow=True)
        path([mid_r("dashboard"), (dx, dy)], GREY, 1.4, arrow=True)
        path([mid_r("discord"), (dx - 24, mid_r("discord")[1]), (dx - 24, dy + 8), (dx, dy + 8)], GREY, 1.4, arrow=True)
    # The run table
    px, py = pos["dispatcher"]
    with run_step(2, "The dispatcher records the run in Postgres, which is also where the daily and concurrent "
                     "job limits are counted."):
        path([(px + 40, py + CARD_H), (px + 40, pos["postgres"][1] + CARD_H / 2), mid_r("postgres")], PG, 1.4, arrow=True)
    bx, by = pos["brokers"]
    with run_step(7, "The brokers hold the access the job can't be trusted with, such as SigNoz and the Docker API. "
                     "Anything that changes the server waits for a person's yes."):
        path([mid_l("brokers"), mid_r("signoz")], SIGNOZ, 1.4, arrow=True)
        path([(bx + 20, by + CARD_H), (bx + 20, pos["docker-proxy"][1] + CARD_H / 2), mid_r("docker-proxy")], GREY, 1.4, arrow=True)

    # The dispatcher drives the job daemon through its rootless socket
    sock_y = py + CARD_H / 2
    with run_step(3, "It starts the job on a separate rootless Docker daemon. The dispatcher only has that "
                     "daemon's socket, never the main one."):
        path([(px + CARD_W, sock_y), (jx0 - 2, sock_y)], C["caddy"], 1.6, arrow=True)
        text((px + CARD_W + jx0) / 2, sock_y - 10, "Docker socket", 11, C["muted"])

    # The one network with a way out
    with el(on=J(5)):
        rect(jx0 + 16, band_y, jx1 - jx0 - 32, 36, C["pub"], C["card"], rx=6, sw=1.4)
        text(jx0 + 32, band_y + 23, "claude-egress-out", 13, C["pub"], anchor="start", weight=600)
        text(jx1 - 32, band_y + 23, "internet access", 12, C["muted"], anchor="end")

    # One lane (internal network) per agent. The walkthrough follows the first; the others stay dim,
    # since an agent's job can't reach another agent's network.
    for i, (name, x) in enumerate(zip(LANES, lane_x)):
        first = i == 0
        mx = x + lane_w / 2
        with el(on=J(3, 4, 5, 6) if first else ()):
            rect(x, lane_y, lane_w, lane_b - lane_y, C["card_line"], "#111d23", rx=10, sw=1.2)
            text(x + 12, lane_y + 24, name, 13, C["ink"], anchor="start", weight=600)
        with el(on=J(4, 5, 6) if first else ()):
            box(x + 16, proxy_y, lane_w - 32, proxy_h, "Egress proxy", C["caddy"], 13, weight=600)
        with (run_step(5, "The proxy lets HTTPS through only to the agent's allowed hosts, over claude-egress-out, "
                          "and refuses any LAN, loopback or tailnet address.") if first else el()):
            path([(mx, proxy_y), (mx, band_y + 38)], C["pub"], 1.6, arrow=True)
            if first:
                path([(cx, band_y), (cx, 72)], C["pub"], 1.6, arrow=True)
        with el(on=J(3, 4) if first else ()):
            box(x + 32, job_y, lane_w - 64, job_h, "Job", C["card_line"], 13)
        with (run_step(4, "The job sits on its agent's own internal network, with no route out except its "
                          "egress proxy. Nothing from the host is mounted.") if first else el()):
            path([(mx, job_y), (mx, proxy_y + proxy_h + 2)], C["caddy"], 1.4, arrow=True)

    # The brokers' socket, which the job daemon mounts into the proxies of agents granted brokers
    sy = by + CARD_H / 2
    with run_step(6, "For an agent granted brokers, its proxy calls them over a Unix socket and adds the "
                     "agent's key itself, so the job never sees it."):
        path([(jx0 - 2, sy), (bx + CARD_W + 2, sy)], GREY, 1.4, "5 3", arrow=True)
        text((bx + CARD_W + jx0) / 2, sy - 10, "Unix socket", 11, C["muted"])

    # Key, one row under the two daemons
    kx, ky = 64, box_b + 32
    text(kx, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    for col, dash, label, x in [
        (C["pub"], None, "To the internet, allowed hosts only", kx + 50),
        (C["caddy"], None, "Job traffic and the Docker socket", kx + 340),
        (GREY, "5 3", "Unix socket to the brokers", kx + 620),
    ]:
        path([(x, ky - 4), (x + 34, ky - 4)], col, 1.6, dash)
        text(x + 44, ky, label, 12, C["ink"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "agents.svg").write_text(draw())


if __name__ == "__main__":
    main()
