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
  asks before new sites     `sessions: true`, no brokers, max_concurrent 1
                            (config.py Profile.approvals)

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
PG, SIGNOZ, GREY = g.PROVIDER_STYLE["postgres"][0], "#6fb7f0", C["muted"]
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

    def proxy_note(ag):
        """The one thing about an agent's proxy worth showing, if any."""
        if ag["holds"]:
            return "asks before new sites", C["pub"]
        return None

    band_y, lane_y = 230, 290
    proxy_y, proxy_h = lane_y + 40, 52
    job_y, job_h = proxy_y + proxy_h + 40, 34
    lane_b = job_y + job_h + 20
    route_y = lane_b + 22
    box_b = max(route_y + 26, 690)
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

    # One lane per agent: its internal network, its proxy, its job
    text(jx0 + 16, lane_b + 22, "One internal network per agent, with no route out except its proxy", 12, C["muted"],
         anchor="start")
    for ag, x in zip(agents, lane_x):
        mx = x + lane_w / 2
        rect(x, lane_y, lane_w, lane_b - lane_y, C["card_line"], "#111d23", rx=10, sw=1.2)
        text(x + 12, lane_y + 22, ag["name"], 13, C["ink"], anchor="start", weight=600)
        rect(x + 10, proxy_y, lane_w - 20, proxy_h, C["caddy"], C["card"], rx=5, sw=1.6)
        note = proxy_note(ag)
        text(mx, proxy_y + (22 if note else 31), "Egress proxy", 13, C["ink"], weight=600)
        if note:
            text(mx, proxy_y + 40, note[0], 11, note[1])
        ox = x + lane_w - 28  # clear of the lane's name
        path([(ox, proxy_y), (ox, band_y + 38)], C["pub"], 1.6, arrow=True)
        box(x + 24, job_y, lane_w - 48, job_h, "Job", C["card_line"], 13)
        path([(mx, job_y), (mx, proxy_y + proxy_h + 2)], C["caddy"], 1.4, arrow=True)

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
    (HERE.parent / "agents.svg").write_text(draw(load_agents()))


if __name__ == "__main__":
    main()
