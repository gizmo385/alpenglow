import asyncio
import json
from pathlib import Path

import httpx

from alpenglow_dashboard import models, security
from alpenglow_dashboard.integrations import updates as updates_mod
from alpenglow_dashboard.security import cards as c
from alpenglow_dashboard.security import findings as f
from alpenglow_dashboard.security import notify as n
from alpenglow_dashboard.security import verdicts as v
from alpenglow_dashboard.upgrades.vikunja import Card


def finding(id, severity="High", fixed=("1.1",), kev=False, epss=None, source="grype", package="libssl3"):
    return {"id": id, "severity": severity, "package": package, "version": "1.0", "type": "apk",
            "fixed_in": list(fixed), "fix_state": "fixed" if fixed else "not-fixed", "kev": kev,
            "epss": epss, "source": source}


def image(ref, sid, findings_, error=None):
    return {"image_id": f"sha256:{ref}", "ref": ref, "repo_digests": [f"{ref}@sha256:abc"],
            "containers": [{"name": sid, "working_dir": f"/services/{sid}"}],
            "packages": 10, "error": error, "findings": findings_}


DOC = {
    "scanned_at": "2026-11-22T04:10:00-07:00",
    "db": {"built": "2026-11-21T00:00:00Z"},
    "errors": [],
    "images": [
        image("caddy:1", "caddy", [
            finding("CVE-1"),                                    # high + fix: open
            finding("CVE-2", severity="Low"),                    # below the bar
            finding("CVE-3", severity="Medium", fixed=(), kev=True),  # KEV: open
            finding("CVE-4", severity="Critical", fixed=()),     # no fix: below the bar
            finding("CVE-5", severity="Medium", epss=0.4),       # EPSS: open
            finding("CVE-6"),                                    # ignored
        ]),
        image("caddy-edge:1", "caddy", [finding("CVE-1")]),     # same advisory, second image
        image("immich:v3", "immich", [finding("GHSA-x", severity="Low", source="ghsa", package="immich")]),
        image("vikunja:1", "vikunja", [], error="refused by proxy"),
        image("redis:8", "redis", []),
    ],
}
IGNORES = [f.Ignore("CVE-6", "caddy", "not reachable")]


def scan():
    return f.build(DOC, IGNORES, 0.1)


# ── findings ─────────────────────────────────────────────────────────────────


def test_build_filters_dedupes_and_sorts():
    s = scan()
    caddy = s.services["caddy"]
    assert [o.id for o in caddy.open] == ["CVE-3", "CVE-1", "CVE-5"]  # KEV first, then severity
    assert [o.id for o, _ in caddy.ignored] == ["CVE-6"]
    assert caddy.below_bar == 2
    assert caddy.worst == "High" and caddy.scanned
    assert [o.why for o in s.services["immich"].open] == ["advisory on the app's repo"]
    assert not s.services["vikunja"].scanned
    assert s.services["redis"].scanned and not s.services["redis"].open
    assert s.db_built == "2026-11-21T00:00:00Z"


def test_ignore_matches_image_name_and_aliases():
    fd = f.Finding.from_dict({**finding("GHSA-a"), "aliases": ["CVE-9"]})
    assert f.Ignore("CVE-9").matches({"x"}, fd)
    assert not f.Ignore("CVE-9", "caddy").matches({"redis"}, fd)
    assert f.strip_tag("docker.io/library/redis:8@sha256:x") == "redis"


def test_package_ignores_match_by_glob_and_image():
    chrome = f.Finding.from_dict(finding("CVE-50", package="chromium-common"))
    ssl = f.Finding.from_dict(finding("CVE-51"))
    rule = f.Ignore(package="chromium*", image="louislam/uptime-kuma", reason="no browser monitors")
    assert rule.matches({"louislam/uptime-kuma"}, chrome)
    assert not rule.matches({"louislam/uptime-kuma"}, ssl)
    assert not rule.matches({"jellyfin/jellyfin"}, chrome)  # only in the image named
    assert f.Ignore(package="CHROMIUM*").matches({"x"}, chrome)  # case doesn't matter
    assert not f.Ignore().matches({"x"}, chrome)  # needs an id or a package
    # id and package together: both must match
    assert not f.Ignore("CVE-50", package="libssl3").matches({"x"}, chrome)
    assert rule.label == "package chromium* (louislam/uptime-kuma)"


def test_repo_ignore_file_loads():
    path = Path(__file__).resolve().parents[4] / "cve-scanner" / "ignore.yaml"
    rules = f.load_ignores(path)
    assert rules and all((r.id or r.package) and r.reason for r in rules)


def test_card_groups_a_package_with_many_findings_and_its_ignore_rule():
    many = [finding(f"CVE-{100 + i}", package="chromium", fixed=("131.0",)) for i in range(40)]
    doc = {"scanned_at": "x", "images": [image("louislam/uptime-kuma:2", "kuma", many + [finding("CVE-1")])]}
    sf = f.build(doc, [], 0.1).services["kuma"]
    desc = c.card_description("kuma", c.Context("Uptime Kuma"), sf)
    assert desc.count("<li>") == c.FULL_PER_PACKAGE + 2  # five chromium in full, one "and more", libssl3
    assert "…and 35 more in chromium 1.0, fixed in 131.0: CVE-105, CVE-106" in desc
    assert "CVE-139" in desc and f"{c.FINDINGS_LINE} CVE-1, CVE-100" in desc  # every id is still covered

    rule = f.Ignore(package="chromium*", image="louislam/uptime-kuma", reason="no browser monitors")
    sf = f.build(doc, [rule], 0.1).services["kuma"]
    assert [o.id for o in sf.open] == ["CVE-1"] and len(sf.ignored) == 40
    desc = c.card_description("kuma", c.Context("Uptime Kuma"), sf)
    assert ("Ignored in cve-scanner/ignore.yaml: package chromium* (louislam/uptime-kuma), 40 findings "
            "(no browser monitors)") in desc
    assert "CVE-120" not in desc


def test_load_ignores(tmp_path: Path):
    p = tmp_path / "ignore.yaml"
    p.write_text("ignore:\n  - id: CVE-1\n    image: caddy\n    reason: static Go\n  - nope\n"
                 "  - package: chromium*\n    image: louislam/uptime-kuma\n    reason: no browser monitors\n"
                 "  - image: caddy\n")
    assert f.load_ignores(p) == [f.Ignore("CVE-1", "caddy", "static Go"),
                                 f.Ignore("", "louislam/uptime-kuma", "no browser monitors", "chromium*")]
    assert f.load_ignores(tmp_path / "missing.yaml") == []


def test_load_missing_or_garbage(tmp_path: Path):
    assert f.load(tmp_path / "none.json", None, 0.1) is None
    (tmp_path / "bad.json").write_text("{")
    assert f.load(tmp_path / "bad.json", None, 0.1) is None


# ── cards ────────────────────────────────────────────────────────────────────


# The images each service runs in DOC, as a card records them.
IMAGES = {"caddy": ["caddy-edge:1", "caddy:1"], "immich": ["immich:v3"], "redis": ["redis:8"],
          "vikunja": ["vikunja:1"]}


def sec_card(id, sid, covers, done=False, labels=(), raw_title=None, images=None, version=""):
    """A card for ``sid``. ``images`` defaults to what it runs now; ``[]`` is a
    card filed before cards recorded the image."""
    images = IMAGES.get(sid, []) if images is None else images
    desc = f"<p>{c.SERVICE_LINE} {sid}</p><p>{c.FINDINGS_LINE} {', '.join(covers)}</p>"
    if version:
        desc += f"<p>{version}</p>"
    if images:
        desc += f"<p>{c.IMAGES_LINE} {', '.join(images)}</p>"
    return c.SecurityCard.parse(Card.from_api({"id": id, "title": raw_title or f"{sid} card", "done": done,
                                               "description": desc,
                                               "labels": [{"title": t} for t in labels]}))


def test_parse_card_markers():
    sc = sec_card(1, "caddy", ["CVE-1", "CVE-3"])
    assert sc.service == "caddy" and sc.covers == {"CVE-1", "CVE-3"}


def test_plan_files_adds_closes():
    s = scan()
    cards_ = [
        sec_card(1, "caddy", ["CVE-1"]),               # open, CVE-3 and CVE-5 are new
        sec_card(2, "immich", ["GHSA-x"], done=True),  # closed by hand: don't refile
        sec_card(3, "redis", ["CVE-7"]),               # redis is clean now: close
        sec_card(4, "vikunja", ["CVE-8"]),             # vikunja failed to scan: leave it
    ]
    p = c.plan(s.services, cards_)
    assert p.create == []
    assert [(sc.card.id, sid, new) for sc, sid, new in p.add] == [(1, "caddy", ["CVE-3", "CVE-5"])]
    assert [(sc.card.id, sid) for sc, sid in p.close] == [(3, "redis")]


def test_plan_prunes_findings_that_are_gone():
    s = scan()
    cards_ = [
        sec_card(1, "caddy", ["CVE-1", "CVE-3", "CVE-5", "CVE-9"]),  # CVE-9 fixed, rest still open
        sec_card(2, "immich", ["GHSA-x"]),                           # unchanged: nothing to do
        sec_card(4, "vikunja", ["CVE-8"]),                           # failed scan: don't trust it
    ]
    p = c.plan(s.services, cards_)
    assert p.add == [] and p.close == []
    assert [(sc.card.id, sid, gone) for sc, sid, gone in p.prune] == [(1, "caddy", ["CVE-9"])]


def test_plan_reassesses_when_the_running_image_changed():
    s = scan()
    cards_ = [
        sec_card(1, "caddy", ["CVE-1", "CVE-3", "CVE-5", "CVE-9"], images=["caddy:0", "caddy-edge:1"]),
        sec_card(2, "immich", ["GHSA-x"], images=[]),                 # from before images were recorded
        sec_card(3, "immich", ["GHSA-x"], done=True, images=["immich:v2"]),  # closed by hand: leave it
        sec_card(4, "vikunja", ["CVE-8"], images=["vikunja:0"]),     # failed scan: don't trust it
    ]
    p = c.plan(s.services, cards_)
    assert p.add == [] and p.close == [] and p.prune == []
    assert [(sc.card.id, sid, gone) for sc, sid, gone in p.reassess] == [
        (1, "caddy", ["CVE-9"]), (2, "immich", [])]


def test_sync_asks_again_for_a_new_image_whatever_the_verdict():
    api = FakeVikunja([sec_card(2, "immich", ["GHSA-x"], labels=["Verdict: Not affected"], images=["immich:v2"])])
    asyncio.run(c.sync(scan().services, {}, api))
    assert ("update", 2, ["description", "title"]) in api.calls
    text = next(x for x in api.calls if x[0] == "comment" and x[1] == 2)[2]
    assert text.startswith(f"@claude {c.IMAGE_CHANGED_MARK}.")
    # The verdict on the label is about the old image until Claude answers.
    assert not v.is_current([comment("Verdict: Not affected. Fine."), comment(text)])
    assert v.is_current([comment("Verdict: Not affected. Fine."), comment(text), comment("Verdict: Not affected. Still.")])


def test_reassess_rewrites_the_card_and_asks():
    api = FakeVikunja([])
    card = sec_card(1, "caddy", ["CVE-1"], labels=["Verdict: Next upgrade"])
    asyncio.run(c.reassess(card, "caddy", c.Context("Caddy", current="2.10.2", tracked=True),
                           scan().services["caddy"], api))
    assert api.calls[0] == ("update", 1, ["description", "title"])
    text = api.calls[1][2]
    assert text.startswith(f"@claude {c.REASSESS_MARK}.")
    assert not v.is_current([comment("Verdict: Next upgrade. Meh."), comment(text)])


def _reassess_world(monkeypatch, tmp_path, group, timeout=5):
    """Settings, a scan request, and stubs recording what Reassess did."""
    s = security.Settings(findings_path=tmp_path / "findings.json", ignore_path=tmp_path / "ignore.yaml",
                          rescan_timeout=timeout)
    did = []

    async def sync_once():
        did.append("sync")

    async def by_service():
        return {"caddy": v.Verdict("caddy", "Caddy: 1 open", group)} if group else {}

    async def reassess(sid=None):
        did.append(f"reassess {sid}")
        return 1

    monkeypatch.setattr(security, "sync_once", sync_once)
    monkeypatch.setattr(security, "verdicts_by_service", by_service)
    monkeypatch.setattr(security, "reassess", reassess)
    monkeypatch.setattr(security, "RESCAN_POLL_SECONDS", 0.01)
    request = security.request_scan(s, "caddy")
    assert request == tmp_path / "requests" / "caddy.json" and json.loads(request.read_text())["service"] == "caddy"
    return s, request, did


def test_reassess_waits_for_the_scanner_then_asks(monkeypatch, tmp_path: Path):
    s, request, did = _reassess_world(monkeypatch, tmp_path, v.NEXT_UPGRADE)

    async def go():
        task = asyncio.create_task(security.rescan_then_reassess(s, "caddy", request))
        await asyncio.sleep(0.05)
        assert did == []           # still waiting: the scanner hasn't taken the request
        request.unlink()           # ...now it has
        return await task

    # Same image as the card was written for, so the sync had nothing to ask about.
    assert asyncio.run(go()) == "asked"
    assert did == ["sync", "reassess caddy"]


def test_reassess_leaves_it_to_the_sync_when_the_image_changed(monkeypatch, tmp_path: Path):
    # The sync saw a new image and asked Claude itself: the verdict is waiting again.
    s, request, did = _reassess_world(monkeypatch, tmp_path, v.WAITING)
    request.unlink()
    assert asyncio.run(security.rescan_then_reassess(s, "caddy", request)) == "asked by sync"
    assert did == ["sync"]
    # The new image had nothing open, so the sync closed the card.
    s, request, did = _reassess_world(monkeypatch, tmp_path, None)
    request.unlink()
    assert asyncio.run(security.rescan_then_reassess(s, "caddy", request)) == "closed"
    assert did == ["sync"]


def test_reassess_carries_on_when_the_scanner_never_answers(monkeypatch, tmp_path: Path):
    s, request, did = _reassess_world(monkeypatch, tmp_path, v.NOT_AFFECTED, timeout=0)
    assert asyncio.run(security.rescan_then_reassess(s, "caddy", request)) == "asked without a rescan"
    assert did == ["sync", "reassess caddy"]
    assert not request.exists()  # not left behind to fire later


def test_version_line_says_whether_there_is_anything_to_upgrade_to():
    sf = scan().services["caddy"]
    latest = c.version_line(c.Context("Caddy", current="2.10.2", tracked=True), sf)
    assert latest == "Version: running 2.10.2, the latest release. There is no newer release to upgrade to."
    behind = c.version_line(c.Context("Caddy", current="2.10.2", tracked=True, pending="to 2.11.0"), sf)
    assert behind == "Version: running 2.10.2; a newer release is out (upgrade to 2.11.0)."
    assert "isn't known whether a newer" in c.version_line(c.Context("Caddy"), sf)
    sf.images[0].local_build = True
    assert "rebuilding it with --pull" in c.version_line(c.Context("Caddy", current="2.10.2", tracked=True), sf)
    assert "Version: running 2.10.2, the latest release." in c.card_description(
        "caddy", c.Context("Caddy", current="2.10.2", tracked=True), sf)


def test_plan_creates_when_no_card():
    p = c.plan(scan().services, [])
    assert p.create == ["caddy", "immich"]


def test_card_description_round_trips():
    s = scan()
    desc = c.card_description("caddy", c.Context("Caddy", "public", "https://x"), s.services["caddy"])
    sc = c.SecurityCard.parse(Card.from_api({"id": 9, "title": "t", "description": desc}))
    assert sc.service == "caddy" and sc.covers == {"CVE-1", "CVE-3", "CVE-5"}
    assert "known-exploited" in desc and "Public" in desc and "not reachable" in desc


class FakeVikunja:
    def __init__(self, cards_):
        self._cards = cards_
        self.calls = []

    async def cards(self):
        return [sc.card for sc in self._cards]

    async def create(self, title, description):
        self.calls.append(("create", title))

    async def update(self, card, **changes):
        self.calls.append(("update", card.id, sorted(changes)))

    async def comment(self, card, text):
        self.calls.append(("comment", card.id, text))


def test_sync_calls():
    api = FakeVikunja([sec_card(1, "caddy", ["CVE-1"]), sec_card(3, "redis", ["CVE-7"])])
    asyncio.run(c.sync(scan().services, {}, api))
    assert ("create", "immich: 1 open security finding") in api.calls
    comment = next(x for x in api.calls if x[0] == "comment" and x[1] == 1)
    assert comment[2].startswith("@claude " + c.NEW_FINDINGS_MARK)
    closing = next(x for x in api.calls if x[0] == "comment" and x[1] == 3)
    assert not closing[2].startswith("@claude")
    assert ("update", 3, ["done"]) in api.calls


def test_sync_prune_reasks_only_act_now():
    api = FakeVikunja([sec_card(1, "caddy", ["CVE-1", "CVE-3", "CVE-5", "CVE-9"], labels=["Verdict: Act now"]),
                       sec_card(2, "immich", ["GHSA-x", "GHSA-y"], labels=["Verdict: Next upgrade"])])
    asyncio.run(c.sync(scan().services, {}, api))
    assert ("update", 1, ["description", "title"]) in api.calls
    assert ("update", 2, ["description", "title"]) in api.calls
    act = next(x for x in api.calls if x[0] == "comment" and x[1] == 1)
    assert act[2] == f"@claude {c.GONE_FINDINGS_MARK}: CVE-9. The description lists what's still open. Please assess again."
    mild = next(x for x in api.calls if x[0] == "comment" and x[1] == 2)
    assert mild[2].startswith(c.GONE_FINDINGS_MARK + ": GHSA-y.") and "@claude" not in mild[2]


def test_sync_add_mentions_gone_findings():
    api = FakeVikunja([sec_card(1, "caddy", ["CVE-1", "CVE-9"])])
    asyncio.run(c.sync(scan().services, {}, api))
    text = next(x for x in api.calls if x[0] == "comment" and x[1] == 1)[2]
    assert text.startswith(f"@claude {c.NEW_FINDINGS_MARK}: CVE-3, CVE-5. {c.GONE_FINDINGS_MARK}: CVE-9.")


# ── verdicts ─────────────────────────────────────────────────────────────────


def comment(text):
    return {"comment": f"<p>{text}</p>"}


def test_from_cards_reads_labels_and_staleness():
    cards_ = [
        sec_card(1, "caddy", ["CVE-1"], labels=["Verdict: Next upgrade"]),
        sec_card(2, "immich", ["GHSA-x"], labels=["Verdict: Act now"]),
        sec_card(3, "redis", ["CVE-7"], labels=["Verdict: Not affected"]),
        sec_card(4, "old", ["CVE-8"], done=True, labels=["Verdict: Act now"]),
    ]
    comments = {
        1: [comment("Verdict: Next upgrade. Only the stdlib, not reachable.")],
        2: [comment("**Verdict: Act now** Auth bypass on the public share route.")],
        # Claude answered, then new findings arrived: waiting again.
        3: [comment("Verdict: Not affected. Fine."), comment(f"@claude {c.NEW_FINDINGS_MARK}: CVE-9.")],
    }
    # An Act now card that lost findings is waiting again; a plain note doesn't count.
    assert not v.is_current([comment("Verdict: Act now. Bad."), comment(f"@claude {c.GONE_FINDINGS_MARK}: CVE-1.")])
    assert v.is_current([comment("Verdict: Next upgrade. Meh."), comment(f"{c.GONE_FINDINGS_MARK}: CVE-1.")])
    got = v.from_cards(cards_, comments, "https://board")
    assert [(x.service, x.group) for x in got] == [
        ("immich", v.ACT_NOW), ("caddy", v.NEXT_UPGRADE), ("redis", v.WAITING)]
    assert got[0].note == "Auth bypass on the public share route."
    assert got[0].name == "immich card"
    assert got[0].url == "https://board/tasks/2"


def stamped(text, created):
    return {"comment": text, "created": created}


def test_a_failed_assessment_stops_waiting():
    import datetime as dt

    now = dt.datetime(2026, 11, 28, 22, 0, tzinfo=dt.UTC)
    created = "2026-11-25T08:00:00Z"
    working = stamped("<p>Working on this (security profile).</p>", "2026-11-25T08:00:05Z")
    # What the dispatcher posts when the job dies (claude-dispatcher main.reply_text and vikunja.to_html).
    failed = stamped("<p>The job failed:</p><p>Claude didn&#x27;t return a result (exit code 255).</p>"
                     "<p>Error output:<br>exec /usr/local/bin/claude: argument list too long</p>"
                     "<p>— Claude, security profile</p>", "2026-11-25T08:00:09Z")
    assert v.failure([working, failed], created, now) == "Claude didn't return a result (exit code 255)."
    assert v.failure([working, stamped("<p>The dispatcher hit an error running this job; see its logs.</p>", "x")],
                     created, now) == "The dispatcher hit an error running this job; see its logs."
    # Asked again after the failure: waiting for that one.
    retry = stamped(f"<p>@claude {c.REASSESS_MARK}. Please assess.</p>", "2026-11-28T21:50:00Z")
    assert v.failure([working, failed, retry], created, now) is None
    assert v.failure([working, failed, retry, working | {"created": "2026-11-28T21:50:02Z"}], created, now) is None
    # Never answered: lost after a while, not straight away.
    assert v.failure([], "2026-11-28T21:00:00Z", now) is None
    assert v.failure([working], created, now).startswith("No reply from Claude after 85 hours")
    # Claude replied: not a failure, whatever the label says.
    reply = stamped("<p>Verdict: Not affected. Fine.</p><p>— Claude, security profile</p>", "2026-11-25T08:03:00Z")
    assert v.failure([working, reply], created, now) is None

    cards_ = [sec_card(1, "motioneye", ["CVE-1"]), sec_card(2, "redis", ["CVE-7"], labels=["Verdict: Not affected"])]
    cards_[0].card.raw["created"] = created
    got = v.from_cards(cards_, {1: [working, failed], 2: [reply, failed]}, None, now)
    by = {x.service: x for x in got}
    assert by["motioneye"].group == v.WAITING
    assert by["motioneye"].failed == "Claude didn't return a result (exit code 255)."
    # A failed follow-up question doesn't undo a verdict that still stands.
    assert by["redis"].group == v.NOT_AFFECTED and by["redis"].failed is None


def test_retry_asks_again_after_a_failure(monkeypatch, tmp_path: Path):
    s, request, did = _reassess_world(monkeypatch, tmp_path, v.WAITING)

    async def failed():
        return {"caddy": v.Verdict("caddy", "Caddy: 1 open", v.WAITING, failed="The job failed.")}

    monkeypatch.setattr(security, "verdicts_by_service", failed)
    request.unlink()
    assert asyncio.run(security.rescan_then_reassess(s, "caddy", request)) == "asked"
    assert did == ["sync", "reassess caddy"]


def test_latest_reply_and_payload():
    cs = [comment("Verdict: Act now. One."), comment("thanks"), comment("Verdict: Next upgrade. Two.")]
    assert v.latest_reply(cs) == "Verdict: Next upgrade. Two."
    vs = [v.Verdict("caddy", "Caddy: 2 open", v.ACT_NOW, "why", "u", 1)]
    p = v.payload(vs, {"caddy": "caddyserver/caddy"})
    assert p["accent"] == "red" and p["items"][0]["repo"] == "caddyserver/caddy"
    assert p["items"][0]["name"] == "Caddy"
    assert [g["name"] for g in p["groups"] if g.get("quiet")] == [v.UPSTREAM, v.NOT_AFFECTED, v.WAITING]
    assert v.payload([], {})["items"] == []
    stamped = [{"comment": "<p>Verdict: Waiting on upstream. Debian hasn't shipped it.</p>",
                "created": "2026-11-23T04:40:00Z"}]
    got = v.from_cards([sec_card(1, "caddy", ["CVE-1"], labels=["Verdict: Waiting on upstream"])], {1: stamped}, None)
    assert (got[0].group, got[0].assessed_at) == (v.UPSTREAM, "2026-11-23T04:40:00Z")


# ── notify ───────────────────────────────────────────────────────────────────


def test_due_pings_act_now_and_public_kev_once():
    s = scan()
    vs = [v.Verdict("immich", "t", v.ACT_NOW, "Auth bypass.", "https://board/tasks/2", 2),
          v.Verdict("caddy", "t", v.NEXT_UPGRADE, "", None, 1)]
    tiers = {"caddy": "public", "immich": "tailnet"}
    got = n.due(vs, s.services, tiers, {"caddy": "Caddy"}, "https://dash", set())
    assert [p.key for p in got] == ["act-now:2", "kev:caddy:CVE-3"]
    assert got[1].url == "https://dash/services/caddy" and "No fix released yet" in got[1].text
    assert n.due(vs, s.services, tiers, {}, None, {p.key for p in got}) == []
    # A KEV on a tailnet service waits for Claude.
    assert [p.key for p in n.due([], s.services, {"caddy": "tailnet"}, {}, None, set())] == []


def test_send_records_and_stops_on_failure(tmp_path: Path):
    state = tmp_path / "pings.json"
    hits = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(json.loads(req.content))
        return httpx.Response(204 if len(hits) == 1 else 500)

    pings = [n.Ping("a", "A", "x"), n.Ping("b", "B", "y"), n.Ping("c", "C", "z")]

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await n.send(client, "https://discord/hook", pings, "<@&1>", state)

    assert asyncio.run(go()) == 1
    assert n.load_sent(state) == {"a"}
    assert len(hits) == 2 and hits[0]["content"] == "<@&1>"


# ── views ────────────────────────────────────────────────────────────────────


def test_summary_rows_and_counts():
    s = scan()
    by = {"immich": v.Verdict("immich", "t", v.ACT_NOW, "bad", "u", 2)}
    got = security.summary(s, by, {"caddy": "Caddy", "immich": "Immich"})
    assert [r.id for r in got.services] == ["immich", "caddy"]
    assert got.counts == models.SecurityCounts(actNow=1, waiting=1)
    assert got.unscanned == ["vikunja:1"] and got.images == 5
    assert security.summary(None, {}, {}).scannedAt is None
    # What the Security page shows beside the verdict.
    ctx = {"caddy": c.Context("Caddy", tier="public", current="2.10.2", tracked=True, pending="to 2.11.0")}
    rows = {r.id: r for r in security.summary(s, by, {}, ctx, frozenset({"immich"})).services}
    assert (rows["caddy"].tier, rows["caddy"].version, rows["caddy"].latestVersion, rows["caddy"].tracked) == (
        "public", "2.10.2", "2.11.0", True)
    assert not rows["caddy"].rescanning and rows["immich"].rescanning
    assert rows["immich"].tier is None and not rows["immich"].tracked


def test_service_view():
    s = scan()
    b = security.Board(
        cards=[sec_card(1, "caddy", ["CVE-1"]), sec_card(5, "caddy", ["CVE-0"], done=True, raw_title="old")],
        comments={1: [comment("Verdict: Next upgrade. Stdlib only.")]},
        verdicts=[v.Verdict("caddy", "t", v.NEXT_UPGRADE, "Stdlib only.", "https://board/tasks/1", 1)],
    )
    got = security.service_view("caddy", s, b, "public", "https://board")
    assert [x.id for x in got.open] == ["CVE-3", "CVE-1", "CVE-5"]
    assert got.ignored[0].ignoredReason == "not reachable"
    assert got.verdict == v.NEXT_UPGRADE and got.canAsk and got.reply.startswith("Verdict")
    assert got.closed == [models.SecurityClosedCard(title="old", url="https://board/tasks/5")]
    none = security.service_view("redis", s, security.EMPTY_BOARD, "internal", None)
    assert none.verdict is None and not none.canAsk and none.open == []


def test_updates_put_flagged_rows_first():
    def entry(sid):
        return models.UpdateEntry(id=sid, name=sid, icon="x", image=sid, currentVersion="1",
                                  latestVersion="2", releasedAt=None, changelogUrl=None)

    sec = {"b": {"securityVerdict": v.NOT_AFFECTED, "securityOpen": 1},
           "c": {"securityVerdict": v.ACT_NOW, "securityOpen": 2},
           "d": {"securityVerdict": v.WAITING, "securityOpen": 1}}
    got = updates_mod._with_security([entry("a"), entry("b"), entry("c"), entry("d")], sec)
    assert [e.id for e in got] == ["c", "d", "b", "a"]
    assert got[0].securityOpen == 2


def test_running_versions_cover_services_with_no_update(monkeypatch):
    monkeypatch.setattr(updates_mod, "_image_to_dir", lambda: {"caddy": "caddy", "signoz/signoz": "signoz",
                                                               "signoz/otel": "signoz"})
    monkeypatch.setattr(updates_mod, "normalize_image", lambda image: image)
    payload = {"services": [
        {"image": "caddy", "repo": "caddy", "current_version": "2.10.2", "has_updates": False},
        {"image": "signoz/otel", "repo": "otel", "current_version": "0.9", "has_updates": True},
        {"image": "signoz/signoz", "repo": "signoz", "current_version": "1.4", "has_updates": False},
        {"image": "unknown", "repo": "x", "current_version": "1"},
    ]}
    assert updates_mod.running_versions(payload) == {"caddy": "2.10.2", "signoz": "1.4"}
    assert updates_mod.running_versions(None) == {}


def test_settings_defaults(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("SERVICES_ROOT", str(tmp_path))
    for k in ("VIKUNJA_API_TOKEN", "SECURITY_PROJECT_ID", "DISCORD_SECURITY_WEBHOOK_URL",
              "SECURITY_FINDINGS_PATH"):
        monkeypatch.delenv(k, raising=False)
    s = security.Settings.from_env()
    assert s is not None and not s.board and s.webhook is None
    assert s.findings_path.name == "findings.json" and s.findings_path.parent.parent.name == "cve-scanner"
    monkeypatch.setenv("VIKUNJA_API_TOKEN", "t")
    monkeypatch.setenv("SECURITY_PROJECT_ID", "7")
    assert security.Settings.from_env().board


def test_load_scan_rereads_on_change(monkeypatch, tmp_path: Path):
    p = tmp_path / "findings.json"
    p.write_text(json.dumps(DOC))
    s = security.Settings(findings_path=p, ignore_path=tmp_path / "ignore.yaml")
    first = security.load_scan(s)
    assert security.load_scan(s) is first
    import os
    p.write_text(json.dumps({**DOC, "images": []}))
    os.utime(p, (1, 1))
    assert security.load_scan(s).services == {}


# ── routes (mock mode) ───────────────────────────────────────────────────────


def test_routes_in_mock_mode(client):
    summary = client.get("/api/security").json()
    parsed = models.SecuritySummary.model_validate(summary)
    assert parsed.counts.waiting == 2  # one being assessed, one whose assessment failed
    assert [r.id for r in parsed.services if r.verdictFailed] == ["motioneye"]
    detail = client.get("/api/services/caddy/security").json()
    assert models.ServiceSecurity.model_validate(detail).canAsk
    csrf = {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}
    ask = "/api/services/caddy/security/ask"
    assert client.post(ask, json={"question": "Is this reachable?"}).status_code == 403  # no CSRF token
    assert client.post(ask, json={"question": "Is this reachable?"}, headers=csrf).json()["ok"]
    assert client.post(ask, json={"question": "  "}, headers=csrf).status_code == 422
    assert client.post("/api/services/caddy/security/reassess").status_code == 403  # no CSRF token
    assert client.post("/api/services/caddy/security/reassess", headers=csrf).json() == {"asked": 1, "rescanning": False}
    assert client.post("/api/security/reassess", headers=csrf).json() == {"asked": 6}
    assert client.get("/internal/security/annotations").json()["items"] == []
    ov = client.get("/api/overview").json()
    assert ov["updates"]["security"]["nextUpgrade"] == 1
    ups = client.get("/api/updates").json()["services"]
    assert any(u["securityVerdict"] for u in ups)


def test_next_upgrade_with_nothing_to_take_is_waiting_on_upstream():
    sf = scan().services["caddy"]
    latest = c.version_line(c.Context("Caddy", current="2.11.4", tracked=True), sf)
    newer = c.version_line(c.Context("Caddy", current="2.11.4", tracked=True, pending="to 2.12.0"), sf)
    assert c.nothing_to_take(latest) and not c.nothing_to_take(newer)
    assert not c.nothing_to_take(latest + " " + c.REBUILD_TEXT + ", so a rebuild helps.")
    assert not c.nothing_to_take(c.version_line(c.Context("Caddy"), sf))  # untracked: unknown

    def reply(text):
        return {1: [{"comment": f"<p>{text}</p>", "created": "2026-11-24T05:00:00Z"}]}

    def group(version, text, label="Verdict: Next upgrade"):
        card = sec_card(1, "caddy", ["CVE-1"], labels=[label], version=version)
        return v.from_cards([card], reply(text), None)[0]

    plain = "Verdict: Next upgrade. No newer release exists yet, so the fix has to come from upstream."
    got = group(latest, plain)
    assert got.group == v.UPSTREAM and "fix has to come from upstream" in got.note  # the reason is kept
    assert group(newer, plain).group == v.NEXT_UPGRADE          # there is a release to take
    mitigated = plain + "</p><p>- Mitigation: drop the 9001 listener from mosquitto.conf."
    assert group(latest, mitigated).group == v.NEXT_UPGRADE     # a step that needs no new image
    # Only Next upgrade is second-guessed.
    assert group(latest, "Verdict: Act now. Reachable.", "Verdict: Act now").group == v.ACT_NOW
