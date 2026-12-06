#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Draws how the Claude agents' jobs are wired up, in the server diagram's style.

Writes docs/agents.svg, linked from claude-dispatcher/README.md. Run it after
adding an agent or changing one's egress, brokers or sessions:

    uv run docs/diagram/agents.py

Where each part comes from:
  one lane per agent        claude-dispatcher/agents/*/agent.yaml
  hosts in each proxy       its `egress` list
  holds unknown sites       `sessions: true`, no brokers, max_concurrent 1
                            (config.py Profile.approvals)
  line to the brokers       its `brokers`

The rest (the networks, the dispatcher's neighbours) is how jobs.py and
claude-dispatcher/compose.yaml set things up, drawn by hand below.
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import generate as g  # noqa: E402  (same style and drawing helpers as the server diagram)

C, a, box, rect, text, path, dot = g.C, g.a, g.box, g.rect, g.text, g.path, g.dot
AGENTS = g.REPO / "claude-dispatcher" / "agents"
PG, SIGNOZ, GREY, BAD = g.PROVIDER_STYLE["postgres"][0], "#6fb7f0", C["muted"], "#e05a5a"
CARD_W, CARD_H = 160, 30


def load_agents():
    defaults = yaml.safe_load((AGENTS / "defaults.yaml").read_text()) or {}
    agents = []
    for f in sorted(AGENTS.glob("*/agent.yaml")):
        raw = yaml.safe_load(f.read_text()) or {}
        limits = {**(defaults.get("limits") or {}), **(raw.get("limits") or {})}
        brokers = raw.get("brokers") or {}
        brokers = sorted(brokers) if isinstance(brokers, dict) else sorted(brokers)
        sessions = bool(raw.get("sessions"))
        agents.append({
            "name": f.parent.name,
            "egress": [str(h) for h in raw.get("egress") or []],
            "brokers": brokers,
            "sessions": sessions,
            "holds": sessions and not brokers and int(limits.get("max_concurrent", 1)) == 1,
        })
    return agents


def draw(agents):
    W = 1500
    LANE_GAP = 16
    jx0, jx1 = 560, W - 40  # the job daemon box
    lane_w = (jx1 - jx0 - 32 - LANE_GAP * (len(agents) - 1)) / len(agents)
    lane_x = [jx0 + 16 + i * (lane_w + LANE_GAP) for i in range(len(agents))]

    def proxy_lines(ag):
        lines = [(h, C["ink"]) for h in ag["egress"]] or [("no egress hosts", C["muted"])]
        if ag["brokers"]:
            lines.append(("brokers: " + ", ".join(ag["brokers"]), GREY))
        if ag["holds"]:
            lines.append(("asks before other sites (60 s)", C["pub"]))
        return lines

    band_y, lane_y, proxy_y = 230, 290, 344
    proxy_h = 34 + 15 * max(len(proxy_lines(ag)) for ag in agents) + 8
    job_y = proxy_y + proxy_h + 44
    lane_b = job_y + 56 + 46
    route_y = lane_b + 22
    box_b = route_y + 26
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
    text((px + CARD_W + jx0) / 2, sock_y - 26, "rootless", 11, C["muted"])
    text((px + CARD_W + jx0) / 2, sock_y - 12, "Docker socket", 11, C["muted"])
    text((px + CARD_W + jx0) / 2, sock_y + 22, "starts jobs,", 11, C["muted"])
    text((px + CARD_W + jx0) / 2, sock_y + 36, "reads proxy logs,", 11, C["muted"])
    text((px + CARD_W + jx0) / 2, sock_y + 50, "writes approvals", 11, C["muted"])

    # The one network with a way out
    rect(jx0 + 16, band_y, jx1 - jx0 - 32, 36, C["pub"], C["card"], rx=6, sw=1.4)
    text(jx0 + 32, band_y + 23, "claude-egress-out", 13, C["pub"], anchor="start", weight=600)
    text(jx1 - 32, band_y + 23, "internet access", 12, C["muted"], anchor="end")
    path([(cx, band_y), (cx, 72)], C["pub"], 1.6, arrow=True)

    # One lane per agent: its internal network, its proxy, its job
    for ag, x in zip(agents, lane_x):
        mx = x + lane_w / 2
        rect(x, lane_y, lane_w, lane_b - lane_y, C["card_line"], "#111d23", rx=10, sw=1.2)
        text(x + 12, lane_y + 20, f"claude-jobs-{ag['name']}", 12, C["ink"], anchor="start", weight=600)
        text(x + 12, lane_y + 36, "internal: no route out", 11, C["muted"], anchor="start")
        # Proxy: on the lane's network and on claude-egress-out
        rect(x + 10, proxy_y, lane_w - 20, proxy_h, C["caddy"], C["card"], rx=5, sw=1.6)
        text(x + 22, proxy_y + 22, f"claude-egress-{ag['name']}", 13, C["ink"], anchor="start", weight=600)
        for i, (line, col) in enumerate(proxy_lines(ag)):
            text(x + 22, proxy_y + 42 + 15 * i, line, 11, col, anchor="start")
        ox = x + lane_w - 28  # clear of the lane's name
        path([(ox, proxy_y), (ox, band_y + 38)], C["pub"], 1.6, arrow=True)
        # Job
        box(x + 24, job_y, lane_w - 48, 56, "", C["card_line"], 13)
        text(mx, job_y + 24, "Job container", 13, C["ink"], weight=600)
        text(mx, job_y + 42, "conversation" if ag["sessions"] else "one-off runs", 11, C["muted"])
        path([(mx, job_y), (mx, proxy_y + proxy_h + 2)], C["caddy"], 1.4, arrow=True)
        text(mx + 6, job_y - 16, "HTTPS_PROXY", 10.5, C["muted"], anchor="start")
        # Anything else: no route
        path([(mx, job_y + 56), (mx, lane_b - 16)], BAD, 1.4, "4 3")
        a(f'<path d="M{mx - 6:g},{lane_b - 22:g} l12,12 M{mx + 6:g},{lane_b - 22:g} l-12,12" '
          f'stroke="{BAD}" stroke-width="2"/>')

    # Proxies of agents with brokers reach them over a unix socket
    for ag, x in zip(agents, lane_x):
        if ag["brokers"]:
            sx = x - LANE_GAP / 2
            y_mid = proxy_y + proxy_h - 12
            path([(x + 10, y_mid), (sx, y_mid), (sx, route_y), (jx0 - 12, route_y), (jx0 - 12, bx_mid := by + CARD_H / 2),
                  (bx + CARD_W, bx_mid)], GREY, 1.4, "5 3", arrow=True)
            text(jx0 - 18, route_y - 8, "broker socket", 11, C["muted"], anchor="end")

    # Key
    kx, ky = 64, 596
    text(kx, ky, "Key", 14, C["muted"], anchor="start", weight=600)
    for j, (col, dash, label) in enumerate([
        (C["pub"], None, "Out to the internet (HTTPS CONNECT only)"),
        (C["caddy"], None, "Job to its proxy, dispatcher to the job daemon"),
        (BAD, "4 3", "Anything else: no route"),
        (GREY, "5 3", "Unix socket to the brokers"),
    ]):
        y = ky + 22 + j * 22
        path([(kx, y - 4), (kx + 34, y - 4)], col, 1.6, dash)
        text(kx + 44, y, label, 12, C["ink"], anchor="start")
    text(kx, ky + 22 * 5 + 4, "Every proxy also relays the model API and telemetry.", 11, C["muted"], anchor="start")
    a("</svg>")
    return "\n".join(g.out) + "\n"


def main():
    (HERE.parent / "agents.svg").write_text(draw(load_agents()))


if __name__ == "__main__":
    main()
