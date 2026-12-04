from __future__ import annotations

import os
import textwrap
import urllib.error
from pathlib import Path

import pytest

from pin.check import check
from pin.cli import main
from pin.lock import Lock, LockError
from pin.ops import add_ref, adopt, adopt_all, fill_digests, set_plugin, set_tag
from pin.refs import parse_ref, split_variant
from pin.registry import RegistryError, split_name
from pin.sync import apply, plan

D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
D3 = "sha256:" + "3" * 64


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"))
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    write(tmp_path, "versions.yaml", f"""
        # top comment survives
        exclude:
          - "**/tests/fixtures/**"
        extra_files:
          - signoz/casting.yaml
        images:
          signoz/signoz:
            tag: v0.143.0
          vabene1111/recipes:
            tag: 2.7.1
            digest: {D1}
            compatibility: [Kitshn]   # inline comment survives
          ghcr.io/immich-app/immich-server:
            tag: v2.2.0
            group: immich
          ghcr.io/immich-app/immich-machine-learning:
            tag: v2.2.0
            group: immich
          caddy:
            tag: 2.11.7
            policy: manual
            plugins:
              github.com/lucaslorentz/caddy-docker-proxy/v2: v2.13.1
              github.com/caddy-dns/cloudflare: v0.2.4
          nextcloud:
            policy: float
            reason: not pinned yet
    """)
    write(tmp_path, "tandoor/compose.yaml", f"""
        services:
          web_recipes:
            image: vabene1111/recipes:2.7.1@{D1}  # keep me
    """)
    write(tmp_path, "immich/compose.yaml", """
        services:
          server:
            image: "ghcr.io/immich-app/immich-server:v2.2.0"
          ml:
            image: ghcr.io/immich-app/immich-machine-learning:v2.2.0
    """)
    write(tmp_path, "nextcloud/compose.yaml", """
        services:
          app:
            image: nextcloud
    """)
    write(tmp_path, "caddy/Dockerfile", """
        FROM caddy:2.11.7-builder AS builder

        RUN xcaddy build \\
            --with github.com/caddy-dns/cloudflare \\
            --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1

        FROM caddy:2.11.7

        COPY --from=builder /usr/bin/caddy /usr/bin/caddy
    """)
    write(tmp_path, "signoz/casting.yaml", """
        spec:
          signoz:
            spec:
              image: signoz/signoz:v0.143.0
    """)
    write(tmp_path, "x/tests/fixtures/compose.yaml", """
        services:
          a:
            image: ignored:latest
    """)
    return tmp_path


def lock(repo: Path) -> Lock:
    return Lock.load(repo / "versions.yaml")


# ── refs ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ref,name,tag,digest",
    [
        ("redis:alpine", "redis", "alpine", None),
        ("nextcloud", "nextcloud", None, None),
        ("host:5000/team/app:1.2", "host:5000/team/app", "1.2", None),
        ("ghcr.io/immich-app/immich-server:${IMMICH_VERSION:-release}",
         "ghcr.io/immich-app/immich-server", "${IMMICH_VERSION:-release}", None),
        (f"ekofr/pihole-exporter:v1.2.0@{D1}", "ekofr/pihole-exporter", "v1.2.0", D1),
    ],
)
def test_parse_ref(ref, name, tag, digest):
    r = parse_ref(ref)
    assert (r.name, r.tag, r.digest) == (name, tag, digest)
    assert str(r) == ref


def test_interpolated():
    assert parse_ref("twentycrm/twenty:${TAG:-latest}").interpolated
    assert not parse_ref("twentycrm/twenty:1.0").interpolated


@pytest.mark.parametrize(
    "tag,expected",
    [("2.11.7-builder", ("2.11.7", "-builder")), ("3.13-slim", ("3.13", "-slim")),
     ("17.10", ("17.10", "")), ("v1.2", ("v1.2", "")), ("alpine", ("alpine", ""))],
)
def test_split_variant(tag, expected):
    assert split_variant(tag) == expected


@pytest.mark.parametrize(
    "name,expected",
    [("redis", ("registry-1.docker.io", "library/redis")),
     ("ollama/ollama", ("registry-1.docker.io", "ollama/ollama")),
     ("ghcr.io/org/app", ("ghcr.io", "org/app")),
     ("localhost:5000/app", ("localhost:5000", "app"))],
)
def test_split_name(name, expected):
    assert split_name(name) == expected


# ── check ───────────────────────────────────────────────────────────────────


def test_check_flags_unpinned_plugin_and_missing_digest(repo):
    report = check(lock(repo))
    assert report.errors == [
        "caddy/Dockerfile:4: says github.com/caddy-dns/cloudflare, versions.yaml says "
        "github.com/caddy-dns/cloudflare@v0.2.4 (run `pin sync`)",
    ]
    assert "versions.yaml: ghcr.io/immich-app/immich-server has no digest " \
        "(`pin set ghcr.io/immich-app/immich-server v2.2.0` resolves one)" in report.warnings
    # Dockerfile-only images don't need a digest, and fixtures are excluded.
    assert not any("caddy has no digest" in w for w in report.warnings)
    assert not any("ignored" in e for e in report.errors)


def test_check_errors(repo):
    write(repo, "redis/compose.yaml", "services:\n  r:\n    image: redis:alpine\n")
    write(repo, "tandoor/compose.yaml", "services:\n  w:\n    image: vabene1111/recipes:2.6.0\n")
    write(repo, "caddy/Dockerfile", "FROM caddy:2.11.7\nRUN xcaddy build --with example.com/new\n")
    report = check(lock(repo))
    # Unlisted images aren't managed yet, so they're not an error.
    assert not any("redis" in e for e in report.errors)
    assert f"tandoor/compose.yaml:3: says vabene1111/recipes:2.6.0, versions.yaml says " \
        f"vabene1111/recipes:2.7.1@{D1} (run `pin sync`)" in report.errors
    assert "caddy/Dockerfile:2: plugin example.com/new isn't pinned; add it under plugins: of caddy in versions.yaml" \
        in report.errors


def test_check_ignores_plugins_of_unlisted_base_images(repo):
    write(repo, "proxy/Dockerfile", "FROM caddy-custom:2\nRUN xcaddy build --with example.com/other\n")
    assert not any("example.com/other" in e for e in check(lock(repo)).errors)


def test_validate(repo):
    write(repo, "versions.yaml", """
        images:
          a: {tag: latest}
          b: {policy: float}
          c: {tag: "1", policy: sometimes}
          d: {tag: "1", digest: sha256:abc}
          e: {}
    """)
    errors = lock(repo).validate()
    assert errors == [
        "versions.yaml: a: tag 'latest' is a moving channel, not a version",
        "versions.yaml: b: float entries need a reason",
        "versions.yaml: c: policy 'sometimes' is not one of auto-eligible, approve, manual, float",
        "versions.yaml: d: digest 'sha256:abc' is not sha256:<64 hex>",
        "versions.yaml: e: pinned entries need a tag",
    ]


def test_validate_auto_settings(repo):
    write(repo, "versions.yaml", """
        images:
          ok: {tag: "1", policy: auto-eligible, auto: {every: 6h, max_bump: minor, soak: 3d, verdict: any, monitor: [A, B]}}
          cron: {tag: "1", policy: auto-eligible, auto: {every: "0 4 * * 1-5"}}
          defaults: {tag: "1", policy: auto-eligible}
          follow: {policy: float, reason: built from main, auto: {follow: true, every: daily}}
          approve: {tag: "1", auto: {every: daily}}
          typo: {tag: "1", policy: auto-eligible, auto: {evry: daily}}
          bad: {tag: "1", policy: auto-eligible, auto: {every: sometimes, max_bump: huge, soak: soon, verdict: Fine}}
          fast: {tag: "1", policy: auto-eligible, auto: {every: 5m}}
          floatbump: {policy: float, reason: x, auto: {every: daily}}
          pinfollow: {tag: "1", policy: auto-eligible, auto: {follow: true}}
          tagfollow: {tag: sha-abc1234, policy: auto-eligible, auto: {follow: latest}}
          groupfollow: {tag: sha-abc1234, group: g, policy: auto-eligible, auto: {follow: latest}}
          badfollow: {tag: "1", policy: auto-eligible, auto: {follow: 3}}
    """)
    errors = lock(repo).validate()
    assert errors == [
        "versions.yaml: approve: auto: only applies with policy auto-eligible (this entry is approve)",
        "versions.yaml: typo: auto: unknown setting 'evry' (known: every, max_bump, soak, verdict, monitor, follow)",
        "versions.yaml: bad: auto: every must be hourly, daily, weekly, a duration like 6h or 2d, or a 5-field cron line",
        "versions.yaml: bad: auto: soak must be a duration like 12h or 3d",
        "versions.yaml: bad: auto: max_bump must be one of patch, minor, major",
        "versions.yaml: bad: auto: verdict must be one of Easy, Needs care, any",
        "versions.yaml: fast: auto: every must be at least 15m",
        "versions.yaml: floatbump: auto: a float entry can only have `follow: true` (it has no version to bump)",
        "versions.yaml: pinfollow: auto: a pinned entry follows a named tag (`follow: latest`); `follow: true` is for float entries",
        "versions.yaml: groupfollow: auto: `follow: TAG` can't be used in a group",
        "versions.yaml: badfollow: auto: follow must be true, false or a tag to follow such as latest",
    ]


def test_set_keeps_auto_settings(repo):
    write(repo, "versions.yaml", """
        images:
          vabene1111/recipes:
            tag: 2.7.1
            policy: auto-eligible
            auto:
              every: daily   # comment survives
    """)
    write(repo, "tandoor/compose.yaml", """
        services:
          web:
            image: vabene1111/recipes:2.7.1
    """)
    lk = lock(repo)
    set_tag(lk, "vabene1111/recipes", "2.7.2", resolve=False)
    lk.save()
    text = (repo / "versions.yaml").read_text()
    assert "tag: 2.7.2" in text
    assert "auto:\n      every: daily   # comment survives" in text
    assert "policy: auto-eligible" in text


# ── sync ────────────────────────────────────────────────────────────────────


def test_sync_rewrites_only_references(repo):
    lk = lock(repo)
    lk.set_field("vabene1111/recipes", "tag", "2.8.0")
    lk.set_field("caddy", "tag", "2.11.8")
    lk.save()
    lk = lock(repo)
    apply(repo, plan(lk))
    assert (repo / "tandoor/compose.yaml").read_text() == (
        f"services:\n  web_recipes:\n    image: vabene1111/recipes:2.8.0@{D1}  # keep me\n"
    )
    dockerfile = (repo / "caddy/Dockerfile").read_text()
    assert "FROM caddy:2.11.8-builder AS builder" in dockerfile
    assert "FROM caddy:2.11.8\n" in dockerfile
    assert "--with github.com/caddy-dns/cloudflare@v0.2.4 \\\n" in dockerfile
    assert "caddy-docker-proxy/v2@v2.13.1\n" in dockerfile
    # Quotes kept; floating images untouched.
    assert 'image: "ghcr.io/immich-app/immich-server:v2.2.0"' in (repo / "immich/compose.yaml").read_text()
    assert "image: nextcloud\n" in (repo / "nextcloud/compose.yaml").read_text()
    assert check(lock(repo)).ok
    assert plan(lock(repo)) == []


# ── set / plugin / adopt ───────────────────────────────────────────────────


def test_set_moves_group_and_resolves_digests(repo):
    calls = []

    def resolver(name, tag):
        calls.append((name, tag))
        return D2 if "server" in name else D3

    lk = lock(repo)
    names = set_tag(lk, "ghcr.io/immich-app/immich-server", "v2.3.0", resolver=resolver)
    lk.save()
    assert sorted(names) == ["ghcr.io/immich-app/immich-machine-learning", "ghcr.io/immich-app/immich-server"]
    assert sorted(calls) == [("ghcr.io/immich-app/immich-machine-learning", "v2.3.0"),
                             ("ghcr.io/immich-app/immich-server", "v2.3.0")]
    lk = lock(repo)
    apply(repo, plan(lk))
    text = (repo / "immich/compose.yaml").read_text()
    assert f'"ghcr.io/immich-app/immich-server:v2.3.0@{D2}"' in text
    assert f"ghcr.io/immich-app/immich-machine-learning:v2.3.0@{D3}" in text
    saved = (repo / "versions.yaml").read_text()
    assert "# top comment survives" in saved and "# inline comment survives" in saved


def _hub_and_agent(repo):
    write(repo, "versions.yaml", """
        images:
          henrygd/beszel:
            tag: 0.21.1
            group: beszel
          henrygd/beszel-agent:
            tag: 0.21.1-alpine
            group: beszel
    """)
    write(repo, "beszel/compose.yaml", """
        services:
          beszel:
            image: henrygd/beszel:0.21.1
          beszel-agent:
            image: henrygd/beszel-agent:0.21.1-alpine
    """)


@pytest.mark.parametrize("name, tag", [("henrygd/beszel", "0.22.0"), ("henrygd/beszel-agent", "0.22.0-alpine")])
def test_set_keeps_each_group_members_variant(repo, name, tag):
    _hub_and_agent(repo)
    calls = []

    def resolver(image, image_tag):
        calls.append((image, image_tag))
        return D2 if image == "henrygd/beszel" else D3

    lk = lock(repo)
    set_tag(lk, name, tag, resolver=resolver)
    lk.save()
    assert sorted(calls) == [("henrygd/beszel", "0.22.0"), ("henrygd/beszel-agent", "0.22.0-alpine")]
    apply(repo, plan(lock(repo)))
    text = (repo / "beszel/compose.yaml").read_text()
    assert f"henrygd/beszel:0.22.0@{D2}" in text
    assert f"henrygd/beszel-agent:0.22.0-alpine@{D3}" in text


def test_set_saves_nothing_when_a_group_member_has_no_such_tag(repo):
    _hub_and_agent(repo)
    before = (repo / "versions.yaml").read_text()

    def resolver(image, image_tag):
        if image_tag.endswith("-alpine"):
            raise RegistryError(f"{image}:{image_tag} doesn't exist")
        return D2

    with pytest.raises(RegistryError):
        set_tag(lock(repo), "henrygd/beszel", "0.22.0", resolver=resolver)
    assert (repo / "versions.yaml").read_text() == before


def _repo_with_two_services(repo):
    """Two compose files: a sync that writes ``a`` first would still reach ``b``."""
    write(repo, "versions.yaml", """
        images:
          example/a:
            tag: 1.0.0
          example/b:
            tag: 1.0.0
    """)
    write(repo, "a/compose.yaml", "services:\n  a:\n    image: example/a:1.0.0\n")
    write(repo, "b/compose.yaml", "services:\n  b:\n    image: example/b:0.9.0\n")


def _snapshot(repo):
    return {rel: (repo / rel).read_text() for rel in ("versions.yaml", "a/compose.yaml", "b/compose.yaml")}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only file")
@pytest.mark.parametrize(
    "argv",
    [
        ["set", "example/a", "2.0.0", "--no-digest"],
        ["add", "example/new:latest"],
        ["sync"],
    ],
)
def test_unwritable_file_changes_nothing(repo, capsys, argv):
    _repo_with_two_services(repo)
    (repo / "b/compose.yaml").chmod(0o444)
    before = _snapshot(repo)
    assert main(["--root", str(repo), *argv]) == 2
    assert _snapshot(repo) == before
    err = capsys.readouterr().err
    assert "b/compose.yaml" in err and "nothing was changed" in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only file")
def test_set_works_once_the_file_is_writable_again(repo):
    _repo_with_two_services(repo)
    (repo / "b/compose.yaml").chmod(0o444)
    assert main(["--root", str(repo), "set", "example/a", "2.0.0", "--no-digest"]) == 2
    (repo / "b/compose.yaml").chmod(0o644)
    assert main(["--root", str(repo), "set", "example/a", "2.0.0", "--no-digest"]) == 0
    assert "example/a:2.0.0" in (repo / "a/compose.yaml").read_text()
    assert "example/b:1.0.0" in (repo / "b/compose.yaml").read_text()
    assert main(["--root", str(repo), "check", "-q"]) == 0


def test_failed_write_restores_what_was_already_written(repo, capsys, monkeypatch):
    _repo_with_two_services(repo)
    before = _snapshot(repo)
    real_write = Path.write_text
    failed = []

    def write_text(self, text, *args, **kwargs):
        if self.name == "compose.yaml" and self.parent.name == "b" and not failed:
            failed.append(self)
            real_write(self, "")  # a full disk can leave the file truncated
            raise OSError(28, "No space left on device")
        return real_write(self, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    assert main(["--root", str(repo), "set", "example/a", "2.0.0", "--no-digest"]) == 2
    assert failed
    assert _snapshot(repo) == before
    assert "nothing was changed" in capsys.readouterr().err


def test_failed_restore_says_which_files_need_attention(repo, capsys, monkeypatch):
    _repo_with_two_services(repo)
    real_write = Path.write_text
    calls = []

    def write_text(self, text, *args, **kwargs):
        if self.parent.name == "b":
            raise OSError(5, "Input/output error")
        calls.append(self)
        return real_write(self, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    assert main(["--root", str(repo), "set", "example/a", "2.0.0", "--no-digest"]) == 2
    err = capsys.readouterr().err
    assert "nothing was changed" not in err
    assert "couldn't restore" in err and "b/compose.yaml" in err


def test_set_does_not_claim_a_pin_it_failed_to_write(repo, capsys):
    if os.geteuid() == 0:
        pytest.skip("root can write a read-only file")
    _repo_with_two_services(repo)
    (repo / "b/compose.yaml").chmod(0o444)
    main(["--root", str(repo), "set", "example/a", "2.0.0", "--no-digest"])
    assert "pinned" not in capsys.readouterr().out


def test_extra_files_get_tag_only(repo):
    lk = lock(repo)
    set_tag(lk, "signoz/signoz", "v0.144.0", resolver=lambda n, t: pytest.fail("no lookup expected"))
    lk.save()
    apply(repo, plan(lock(repo)))
    assert "image: signoz/signoz:v0.144.0\n" in (repo / "signoz/casting.yaml").read_text()
    assert not any("signoz/signoz has no digest" in w for w in check(lock(repo)).warnings)


def test_set_dockerfile_only_image_skips_digest(repo):
    lk = lock(repo)
    set_tag(lk, "caddy", "2.11.8", resolver=lambda n, t: pytest.fail("no lookup expected"))
    assert lk.entries()["caddy"].digest is None


def test_set_unpins_float_and_rejects_channels(repo):
    lk = lock(repo)
    with pytest.raises(LockError):
        set_tag(lk, "nextcloud", "latest", resolver=lambda n, t: D1)
    set_tag(lk, "nextcloud", "32.0.1", resolver=lambda n, t: D1)
    e = lk.entries()["nextcloud"]
    assert (e.tag, e.digest, e.policy, e.reason) == ("32.0.1", D1, "approve", None)


def test_set_plugin(repo):
    lk = lock(repo)
    set_plugin(lk, "caddy", "github.com/mholt/caddy-l4", "v0.1.2")
    assert lk.entries()["caddy"].plugins["github.com/mholt/caddy-l4"] == "v0.1.2"


def test_adopt_uses_label_and_running_digest(repo):
    info = {"RepoDigests": [f"nextcloud@{D2}"], "Config": {"Labels": {"org.opencontainers.image.version": "32.0.1"}}}
    lk = lock(repo)
    tag, digest, warnings = adopt(lk, "nextcloud", inspect=lambda ref: info, resolver=lambda n, t: D2)
    assert (tag, digest, warnings) == ("32.0.1", D2, [])
    lk.save()
    apply(repo, plan(lock(repo)))
    assert f"image: nextcloud:32.0.1@{D2}" in (repo / "nextcloud/compose.yaml").read_text()


def test_adopt_refuses_when_tag_moved(repo):
    info = {"RepoDigests": [f"nextcloud@{D2}"], "Config": {"Labels": {}}}
    lk = lock(repo)
    with pytest.raises(LockError, match="no version label"):
        adopt(lk, "nextcloud", inspect=lambda ref: info, resolver=lambda n, t: D2)
    with pytest.raises(LockError, match="now points at"):
        adopt(lk, "nextcloud", tag="32.0.1", inspect=lambda ref: info, resolver=lambda n, t: D3)
    tag, digest, warnings = adopt(
        lk, "nextcloud", tag="32.0.1", force=True, inspect=lambda ref: info, resolver=lambda n, t: D3
    )
    assert digest == D2 and warnings


def _image(name, label=None):
    labels = {"org.opencontainers.image.version": label} if label is not None else {}
    return {"RepoDigests": [f"{name}@{D2}"], "Config": {"Labels": labels}}


def _uses(repo, image):
    write(repo, "app/compose.yaml", f"services:\n  app:\n    image: {image}\n")


@pytest.mark.parametrize("kwargs", [{}, {"force": True}])
def test_adopt_refuses_a_moving_tag_from_the_label(repo, kwargs):
    _uses(repo, "example/app:main")
    lk = lock(repo)
    with pytest.raises(LockError, match="'main' is a moving channel"):
        adopt(lk, "example/app", inspect=lambda ref: _image("example/app", "main"), resolver=lambda n, t: D2, **kwargs)
    assert "example/app" not in lk.entries()


def test_adopt_refuses_a_moving_tag_passed_by_hand(repo):
    _uses(repo, "example/app:1.2.3")
    with pytest.raises(LockError, match="'latest' is a moving channel"):
        adopt(lock(repo), "example/app", tag="latest", inspect=lambda ref: _image("example/app"),
              resolver=lambda n, t: D2)


def test_adopt_all_skips_an_image_labelled_with_a_moving_tag(repo):
    _uses(repo, "example/app:main")
    lk = lock(repo)
    adopted, skipped = adopt_all(lk, inspect=lambda ref: _image("example/app", "main"), resolver=lambda n, t: D2)
    assert adopted == []
    assert skipped[0][0] == "example/app" and "moving channel" in skipped[0][1]
    assert "example/app" not in lk.entries()


@pytest.mark.parametrize("label", [None, "24.04"], ids=["no label", "base image's label"])
@pytest.mark.parametrize(
    "image, tag",
    [
        ("example/app:v1.21.3", "v1.21.3"),
        ("example/app:8.10.3-alpine", "8.10.3-alpine"),
        (f"example/app:v1.2.0@{D2}", "v1.2.0"),
    ],
)
def test_adopt_prefers_a_release_tag_in_compose(repo, image, tag, label):
    _uses(repo, image)
    resolved = []

    def resolver(name, t):
        resolved.append(t)
        return D2

    got, digest, warnings = adopt(lock(repo), "example/app", inspect=lambda ref: _image("example/app", label),
                                  resolver=resolver)
    assert (got, digest, warnings) == (tag, D2, [])
    assert resolved == [tag]


@pytest.mark.parametrize("image", ["example/app", "example/app:latest", "example/app:2", "example/app:12.2",
                                   "example/app:alpine", "example/app:8-alpine"])
def test_adopt_reads_the_label_when_compose_has_no_release_tag(repo, image):
    _uses(repo, image)
    tag, _, _ = adopt(lock(repo), "example/app", inspect=lambda ref: _image("example/app", "3.4.5"),
                      resolver=lambda n, t: D2)
    assert tag == "3.4.5"


def test_adopt_tag_flag_beats_compose_and_label(repo):
    _uses(repo, "example/app:1.0.0")
    tag, _, _ = adopt(lock(repo), "example/app", tag="1.0.0-slim", inspect=lambda ref: _image("example/app", "9.9.9"),
                      resolver=lambda n, t: D2)
    assert tag == "1.0.0-slim"


def test_adopt_uses_the_release_tag_in_ref(repo):
    _uses(repo, "example/app:${TAG:-latest}")
    tag, _, _ = adopt(lock(repo), "example/app", ref="example/app:1.2.3", inspect=lambda ref: _image("example/app"),
                      resolver=lambda n, t: D2)
    assert tag == "1.2.3"


def test_adopt_does_not_fall_back_to_the_label_when_the_compose_tag_moved(repo):
    _uses(repo, "example/app:1.2.3")
    with pytest.raises(LockError, match="example/app:1.2.3 now points at"):
        adopt(lock(repo), "example/app", inspect=lambda ref: _image("example/app", "4.5.6"),
              resolver=lambda n, t: D3 if t == "1.2.3" else D2)


def _registry_answers(monkeypatch, code):
    def urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "no", {}, None)

    monkeypatch.setattr("pin.registry._token", lambda *a: None)
    monkeypatch.setattr("urllib.request.urlopen", urlopen)


def test_set_exits_3_when_the_tag_does_not_exist(repo, capsys, monkeypatch):
    _registry_answers(monkeypatch, 404)
    assert main(["--root", str(repo), "set", "vabene1111/recipes", "9.9.9"]) == 3
    assert "doesn't exist" in capsys.readouterr().err


@pytest.mark.parametrize("code", [401, 429, 500])
def test_set_exits_2_when_the_registry_fails_some_other_way(repo, monkeypatch, code):
    _registry_answers(monkeypatch, code)
    assert main(["--root", str(repo), "set", "vabene1111/recipes", "9.9.9"]) == 2


def test_set_says_when_the_registry_cant_be_reached(repo, capsys, monkeypatch):
    # A sandbox with no route to the registry (or a proxy that refuses it):
    # a one-line error, not a traceback.
    def urlopen(req, timeout=None):
        raise urllib.error.URLError("Tunnel connection failed: 403 Forbidden")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert main(["--root", str(repo), "set", "vabene1111/recipes", "9.9.9"]) == 2
    err = capsys.readouterr().err
    assert "couldn't reach registry-1.docker.io for vabene1111/recipes: Tunnel connection failed" in err


def test_adopt_all_adopts_unlisted_images_and_reports_failures(repo):
    write(repo, "beszel/compose.yaml", """
        services:
          hub:
            image: henrygd/beszel:latest
          agent:
            image: henrygd/beszel-agent
          broken:
            image: example/nolabel:1.0
          gone:
            image: example/notrunning:2.0
    """)
    infos = {
        "henrygd/beszel:latest": {"RepoDigests": [f"henrygd/beszel@{D2}"],
                                  "Config": {"Labels": {"org.opencontainers.image.version": "0.21.1"}}},
        "henrygd/beszel-agent": {"RepoDigests": [f"henrygd/beszel-agent@{D3}"],
                                 "Config": {"Labels": {"org.opencontainers.image.version": "0.21.1"}}},
        "example/nolabel:1.0": {"RepoDigests": [f"example/nolabel@{D2}"], "Config": {"Labels": {}}},
    }

    def inspect(ref):
        if ref not in infos:
            raise LockError(f"docker has no image {ref}")
        return infos[ref]

    lk = lock(repo)
    before = {n: (e.tag, e.digest, e.policy) for n, e in lk.entries().items()}
    resolver = {"henrygd/beszel": D2, "henrygd/beszel-agent": D3}
    adopted, skipped = adopt_all(lk, inspect=inspect, resolver=lambda n, t: resolver[n])
    assert adopted == [("henrygd/beszel", "0.21.1"), ("henrygd/beszel-agent", "0.21.1")]
    assert [n for n, _ in skipped] == ["example/nolabel", "example/notrunning"]
    assert "no version label" in skipped[0][1] and "no image" in skipped[1][1]
    after = lk.entries()
    assert (after["henrygd/beszel"].tag, after["henrygd/beszel"].digest) == ("0.21.1", D2)
    # listed images, including the float one, are untouched
    assert all((after[n].tag, after[n].digest, after[n].policy) == v for n, v in before.items())


def test_cli_adopt_needs_name_or_all(repo, capsys):
    assert main(["--root", str(repo), "adopt"]) == 2
    assert "or pass --all" in capsys.readouterr().err
    assert main(["--root", str(repo), "adopt", "nextcloud", "--all"]) == 2
    assert "can't be combined" in capsys.readouterr().err


# ── cli ─────────────────────────────────────────────────────────────────────


def test_cli_check_and_sync(repo, capsys):
    assert main(["--root", str(repo), "check"]) == 1
    assert main(["--root", str(repo), "sync", "--dry-run"]) == 0
    assert "cloudflare -> github.com/caddy-dns/cloudflare@v0.2.4" in capsys.readouterr().out
    assert main(["--root", str(repo), "sync"]) == 0
    assert main(["--root", str(repo), "check", "-q"]) == 0


def test_fill_digests_keeps_going_after_a_failure(repo):
    def resolver(name, tag):
        if "server" in name:
            raise RuntimeError("429")
        return D3

    lk = lock(repo)
    filled, failures = fill_digests(lk, resolver=resolver)
    assert filled == ["ghcr.io/immich-app/immich-machine-learning"]
    assert failures == ["ghcr.io/immich-app/immich-server:v2.2.0: 429"]
    assert lk.entries()["ghcr.io/immich-app/immich-machine-learning"].digest == D3


def test_new_digest_goes_after_tag_not_after_trailing_comment(repo):
    write(repo, "versions.yaml", """
        images:
          vabene1111/recipes:
            tag: 2.7.1
            policy: manual

          # ── Next section ──
          fmtr/amniotic:
            tag: v1.10.1
    """)
    lk = lock(repo)
    lk.set_field("vabene1111/recipes", "digest", D1)
    lk.save()
    assert (repo / "versions.yaml").read_text() == f"""images:
  vabene1111/recipes:
    tag: 2.7.1
    digest: {D1}
    policy: manual

  # ── Next section ──
  fmtr/amniotic:
    tag: v1.10.1
"""


def test_add_ref(repo):
    write(repo, "newapp/compose.yaml", "services:\n  a:\n    image: example/newapp:1.4.0\n")
    write(repo, "other/compose.yaml", "services:\n  a:\n    image: example/other:latest\n")
    lk = lock(repo)
    assert add_ref(lk, "example/newapp:1.4.0", resolver=lambda n, t: D2) == ("pinned example/newapp to 1.4.0", [])
    assert add_ref(lk, "example/other:latest")[0] == "added example/other as float (Not pinned yet)"
    assert add_ref(lk, "example/other:2.0")[0] == "example/other already has an entry"

    def down(n, t):
        raise RuntimeError("429")

    write(repo, "third/compose.yaml", "services:\n  a:\n    image: example/third:3.1\n")
    what, warnings = add_ref(lk, "example/third:3.1", resolver=down)
    assert what == "pinned example/third to 3.1 without a digest" and warnings
    lk.save()
    apply(repo, plan(lock(repo)))
    assert f"image: example/newapp:1.4.0@{D2}" in (repo / "newapp/compose.yaml").read_text()


def test_docker_inspect_retries_under_sudo(monkeypatch):
    import subprocess
    from pin import ops

    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == "docker":
            raise subprocess.CalledProcessError(1, cmd, stderr="permission denied while trying to connect")
        return subprocess.CompletedProcess(cmd, 0, stdout='[{"Id": "x"}]')

    monkeypatch.setattr(ops.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ops, "_DOCKER_NEEDS_SUDO", False)
    assert ops.docker_inspect("freikin/dawarich:latest", run=run) == {"Id": "x"}
    assert calls[1][:2] == ["sudo", "docker"]


def test_writing_commands_wait_for_the_file_lock(repo, capsys):
    import threading

    from pin.lock import exclusive

    finished = threading.Event()

    def run():
        main(["--root", str(repo), "set", "vabene1111/recipes", "2.8.0", "--no-digest"])
        finished.set()

    with exclusive(repo / "versions.yaml"):
        t = threading.Thread(target=run)
        t.start()
        assert not finished.wait(0.5)  # blocked while someone else holds the lock
        assert "tag: 2.7.1" in (repo / "versions.yaml").read_text()
    t.join(5)
    assert finished.is_set()
    assert "tag: 2.8.0" in (repo / "versions.yaml").read_text()
    assert "waiting for another pin command" in capsys.readouterr().err


def test_read_only_commands_skip_the_lock(repo):
    from pin.lock import exclusive

    with exclusive(repo / "versions.yaml"):
        assert main(["--root", str(repo), "list"]) == 0
        assert main(["--root", str(repo), "check", "-q"]) in (0, 1)
        assert main(["--root", str(repo), "sync", "--dry-run"]) == 0


def test_docker_inspect_remembers_sudo_and_says_so_once(monkeypatch, capsys):
    import subprocess
    from pin import ops

    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == "docker":
            raise subprocess.CalledProcessError(1, cmd, stderr="permission denied while trying to connect")
        return subprocess.CompletedProcess(cmd, 0, stdout='[{"Id": "x"}]')

    monkeypatch.setattr(ops.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ops, "_DOCKER_NEEDS_SUDO", False)
    for ref in ("a:1", "b:1", "c:1"):
        ops.docker_inspect(ref, run=run)
    assert [c[0] for c in calls] == ["docker", "sudo", "sudo", "sudo"]
    assert capsys.readouterr().err.count("Docker needs root") == 1


def _git(root, *args):
    import subprocess

    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                   capture_output=True)


def test_find_files_in_a_checkout_skips_untracked_data(tmp_path: Path):
    from pin.scan import find_files

    write(tmp_path, "app/compose.yaml", "services: {}\n")
    write(tmp_path, "app/build/Dockerfile", "FROM alpine:3\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    # not committed: a new service (found) and a data dir deep in a service (never walked)
    write(tmp_path, "newsvc/compose.yaml", "services: {}\n")
    write(tmp_path, "app/data/pg/vendor/compose.yaml", "services: {}\n")
    compose, _, docker = find_files(tmp_path, [".git/**"], [])
    assert compose == [Path("app/compose.yaml"), Path("newsvc/compose.yaml")]
    assert docker == [Path("app/build/Dockerfile")]


def test_find_files_without_git_prunes_excluded_dirs(tmp_path: Path, monkeypatch):
    from pin import scan

    write(tmp_path, "app/compose.yaml", "services: {}\n")
    write(tmp_path, "app/node_modules/x/compose.yaml", "services: {}\n")
    walked = []
    real_walk = scan.os.walk

    def spy(top):
        for dirpath, dirnames, filenames in real_walk(top):
            walked.append(Path(dirpath).relative_to(top).as_posix())
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(scan.os, "walk", spy)
    compose, _, _ = scan.find_files(tmp_path, ["**/node_modules/**"], [])
    assert compose == [Path("app/compose.yaml")]
    assert not any("node_modules" in w for w in walked)


def test_adopt_all_scans_the_repo_once(repo, monkeypatch):
    from pin import ops

    real = ops.scan
    count = []
    monkeypatch.setattr(ops, "scan", lambda *a: count.append(1) or real(*a))
    lk = lock(repo)
    ops.adopt_all(lk, inspect=lambda ref: (_ for _ in ()).throw(LockError("not running")),
                  resolver=lambda n, t: D1)
    assert len(count) == 1


def test_resolve_follow(repo):
    from pin.ops import resolve_follow, tag_family
    from pin.registry import RegistryError

    write(repo, "versions.yaml", """
        images:
          ghcr.io/o/app: {tag: sha-aaa1111, digest: "sha256:old", policy: auto-eligible, auto: {follow: latest}}
    """)
    digests = {"latest": "sha256:new", "sha-aaa1111": "sha256:old", "sha-bbb2222": "sha256:new",
               "sha-ccc3333": "sha256:other", "v1": "sha256:new"}
    tags = ["latest", "v1", "sha-aaa1111", "sha-bbb2222", "sha-ccc3333"]
    looked: list[str] = []

    def resolver(name, tag):
        looked.append(tag)
        return digests[tag]

    assert tag_family("sha-aaa1111") == "sha-" and tag_family("1.2.3") == ""
    got = resolve_follow(lock(repo), "ghcr.io/o/app", resolver=resolver, lister=lambda n: tags)
    assert got == "sha-bbb2222"
    assert looked == ["latest", "sha-ccc3333", "sha-bbb2222"]  # newest first, v1 skipped

    digests["latest"] = "sha256:old"  # latest hasn't moved: stay put, no listing
    assert resolve_follow(lock(repo), "ghcr.io/o/app", resolver=resolver, lister=lambda n: []) == "sha-aaa1111"

    digests["latest"] = "sha256:unknown"
    with pytest.raises(RegistryError, match="no sha-\\* tag"):
        resolve_follow(lock(repo), "ghcr.io/o/app", resolver=resolver, lister=lambda n: tags)
