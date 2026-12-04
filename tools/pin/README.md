# pin

Keeps image versions in `versions.yaml` at the repo root and writes them into
compose files and Dockerfiles. YAML anchors can't reach across files, so
instead of referencing the lock file from compose, `pin sync` rewrites the
`image:` and `FROM` lines from it, and `pin check` fails when they disagree.
Compose files stay plain, so `docker compose up -d` needs no extra flags.

Only images listed in `versions.yaml` are managed. Anything else is left
alone, so services can move onto the lock one at a time.

In a git checkout, pin looks for compose files and Dockerfiles among the files
git tracks, plus any at the top of a service directory that isn't committed
yet, so it never walks service data directories. Outside git it walks the tree
and skips the `exclude` directories.

Run it from anywhere in the repo with the `./pin` wrapper. It uses
[uv](https://docs.astral.sh/uv/) from `PATH`, or downloads the version it pins
into `~/.cache/pin` if there isn't one. Each user's environment lives there too.
With `PIN_PYTHON` set to a Python that has pin's dependencies, it runs pin's
code from the checkout with that instead and fetches nothing; the agent job
image (`claude-dispatcher/job/Dockerfile`) sets it, so agents can run `./pin`
on their repo copy.

## Commands

| Command | What it does |
|---|---|
| `./pin check` | Compare the repo with `versions.yaml`. Exits 1 when a listed image doesn't match, or a listed base image has an unpinned Caddy plugin. CI runs this. |
| `./pin sync [--dry-run]` | Write `versions.yaml` into compose files and Dockerfiles. |
| `./pin set NAME TAG` | Pin an image to `TAG`, and move every image in its `group` to the same version, each keeping its own variant suffix. Looks up each digest, which also proves the tag exists; if any is missing, nothing is written. Then syncs. |
| `./pin add IMAGE[:TAG]` | Give a new service's image an entry: a release tag is pinned (with its digest), no tag or `latest` becomes a `float` entry. `create_service.sh --image` runs this. |
| `./pin plugin NAME MODULE VERSION` | Pin an `xcaddy build --with` plugin of a base image (e.g. `caddy`). |
| `./pin digests` | Look up digests for pinned images that don't have one yet. |
| `./pin adopt NAME [--tag T]` | On the server: pin exactly what's running now, so moving off `latest` changes nothing. The tag is `--tag`, else a full release tag already in the compose file (`v1.21.3`, not `2` or `alpine`), else the image's version label. Refuses a moving tag such as `main`, and refuses if the tag now points at a different digest (`--force` pins the running digest anyway). |
| `./pin adopt --all` | On the server: `adopt` every compose image that has no entry in `versions.yaml` yet. Listed images (pinned or float) are left alone. Images it can't adopt (not running here, no usable tag, moving tag, tag moved, env-var tag) are listed with the reason and skipped; retry those one at a time with `--tag`. |
| `./pin list` | Show every entry. |
| `./pin resolve NAME [TAG]` | Print the tag shaped like NAME's pin (`sha-5c5381c`) that TAG points at now; TAG defaults to the entry's `auto: {follow: TAG}`. Read-only. The dashboard's automatic updates use it to follow `latest` on images that publish only `latest` and `sha-*` tags. |

Commands that write (`sync`, `set`, `add`, `plugin`, `digests`, `adopt`) hold
an exclusive `flock` on `versions.yaml` until they finish, so two at once (the
dashboard's Update button and a shell, say) never lose an edit; the second
prints a note and waits. `check`, `list` and `sync --dry-run` don't lock.

Those commands also write `versions.yaml` and the compose files together: if
any file can't be written, the command says which and changes nothing. A write
that fails partway (a full disk) puts back what it already wrote.

A command that fails exits 2, except that `set` exits 3 when the registry has no
such tag, which is how the dashboard's Update knows to try another spelling.

## versions.yaml

```yaml
exclude:                 # paths never scanned (globs, relative to the repo root)
  - "**/tests/fixtures/**"
extra_files:             # other YAML files with image: lines
  - signoz/casting.yaml
images:
  vabene1111/recipes:    # image name exactly as compose writes it, without tag
    tag: 2.7.1
    digest: sha256:...   # filled by `pin set` / `pin digests`; never typed
    policy: approve      # auto-eligible | approve | manual | float
    group: tandoor       # images that always move together
    compatibility:       # apps and plugins an upgrade assessment must check
      - Kitshn
  caddy:                 # used only in caddy/Dockerfile
    tag: 2.11.7
    plugins:
      github.com/mholt/caddy-l4: v0.1.2
  nextcloud:
    policy: float        # not managed: sync leaves it alone, check accepts any tag
    reason: Not pinned yet; run `./pin adopt nextcloud` on the server
```

- A pinned entry pins **every** use of that image name. If two services need
  different versions of one image, it stays `float` until they agree.
- Compose files get `name:tag@digest`. Dockerfile `FROM` lines get the tag
  only and keep any variant suffix: with `tag: 2.11.7`, `caddy:2.11.7-builder`
  stays a builder image.
- `FROM` lines naming an earlier build stage, `scratch` or an `${ARG}` are
  skipped. Compose tags that read an env var (`${TAG:-latest}`) need a `float`
  entry until they are pinned, at which point `sync` replaces them with the
  literal version.
- `policy` doesn't change what `pin` does. It's for the upgrade pipeline:
  `manual` images are never upgraded automatically, and `auto-eligible` ones
  update themselves from the dashboard on the rules in their optional `auto:`
  block (see `alpenglow_dashboard/app/README.md`, "Automatic updates"). pin
  only checks that block, so `pin check` catches a typo in it, and `pin set`
  keeps it.

## Development

```sh
cd tools/pin
uv run pytest
```
