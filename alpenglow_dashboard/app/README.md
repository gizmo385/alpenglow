# Alpenglow Dashboard — app

FastAPI backend + Vite/React/TS frontend, shipped as one container. See
`../PLAN.md` for the full architecture and work-package breakdown; the API
contract lives in `backend/alpenglow_dashboard/models.py` (mirrored by hand in
`frontend/src/api/types.ts` — keep them in lockstep).

## Local development

Two processes, hot reload on both sides:

```sh
# terminal 1 — backend on :8000, mock data, auth bypassed
cd app/backend
MOCK_DATA=1 DEV_NO_AUTH=1 COOKIE_SECURE=0 uv run fastapi dev alpenglow_dashboard/main.py

# terminal 2 — frontend on :5173, /api proxied to :8000 (vite.config.ts)
cd app/frontend
npm install
npm run dev
```

Open http://localhost:5173.

- `MOCK_DATA=1` serves every route from `mock.py` fixtures (ids mirror the real
  `/services/*` directories).
- `DEV_NO_AUTH=1` synthesizes an admin identity instead of requiring
  `X-Forwarded-User` / `X-Forwarded-Groups` from oauth2-proxy. Never set it in
  production.
- `PROXY_AUTH_SECRET` must match oauth2-proxy's
  `OAUTH2_PROXY_BASIC_AUTH_PASSWORD`. The forwarded headers are only trusted
  on requests carrying it as the Basic auth password, since any container on
  the `caddy` network can reach the backend directly. Unset, every `/api`
  request is rejected.
- `COOKIE_SECURE=0` lets the CSRF cookie work over plain http in dev.

### Tests

```sh
cd app/backend
uv run pytest
```

## Containerized

From the service directory (`/services/alpenglow_dashboard`), with `.env` and
`.proxy_env` populated from the `.example` files:

```sh
sudo docker compose up --build
```

The multi-stage `Dockerfile` builds the frontend with node:24-slim, then runs
the backend on python:3.13-slim (via uv) with `docker-ce-cli` +
`docker-compose-plugin` installed; FastAPI serves the built SPA from
`/app/static` and everything listens on :8080. oauth2-proxy fronts it and
carries the Caddy labels (staging: `dashboard.alpenglow.acbc.house`).

Ad-hoc smoke test without the compose stack:

```sh
sudo docker build -t alpenglow-dashboard ./app
sudo docker run --rm -e MOCK_DATA=1 -e DEV_NO_AUTH=1 \
  -p 127.0.0.1:18080:8080 alpenglow-dashboard
curl http://127.0.0.1:18080/api/health
```

## Upgrades board

With `VIKUNJA_API_TOKEN` and `VIKUNJA_PROJECT_ID` set (see `../compose.yaml`),
the backend keeps Vikunja's Upgrades project in step with the update tracker
every 30 minutes (`UPGRADES_SYNC_INTERVAL`):

- a new release of an image listed in `versions.yaml` (never `policy: float`)
  gets a card, which the claude-dispatcher assesses and labels with a verdict;
- an open card is retargeted, with an `@claude` comment, when a newer release
  comes out, and closed once the server runs the release;
- a card you closed isn't refiled for the same version.

The verdicts show in the Updates view's Assessment column and lead the
[daily digest](#daily-digest). `POST /api/upgrades/sync` (admin) syncs straight away.

The token needs the **Tasks** preset (tasks, comments and labels). Code is in
`backend/alpenglow_dashboard/upgrades/`.

## Security

The cve-scanner (`/services/cve-scanner`) scans every running image once a
night and writes `cve-scanner/data/findings.json`. The dashboard reads it
(the `/services` mount) and keeps only findings worth a look: on CISA's
known-exploited list, an advisory on the app's own GitHub repo, Critical or
High with a fixed version, or an EPSS of at least `SECURITY_EPSS_THRESHOLD`
(10%). `cve-scanner/ignore.yaml` silences the rest, with a reason.

Every 30 minutes (`SECURITY_SYNC_INTERVAL`), with `VIKUNJA_API_TOKEN` and
`SECURITY_PROJECT_ID` set, it keeps Vikunja's Security project in step:

- a service with open findings gets one card listing them, its exposure
  (public, tailnet, none), the version it runs and whether a newer release
  is out (from the update tracker), and a link to its compose file. The
  claude-dispatcher's `security` profile assesses it and labels it by what
  there is to do:
  - **Act now**: there's evidence it's exploitable as we run it;
  - **Next upgrade**: real, and an upgrade or rebuild that exists today
    fixes it;
  - **Waiting on upstream**: real, but nothing we can pull or rebuild fixes
    it yet (typically we run the latest release and its image hasn't been
    rebuilt with the fixed packages);
  - **Not affected**: not reachable as we run it;
- when the running image changes (an upgrade, a rebuild) and findings are
  still open, the card is rewritten for the new image and Claude assesses
  again, whatever it said before. Until it answers, the service shows as
  waiting for assessment rather than with the old image's verdict. Cards
  filed before this was recorded are reassessed once;
- new findings on an open card update it and leave an `@claude` comment, so
  Claude assesses the whole list again;
- when some of a card's findings go away but others remain (an upgrade, a
  rebuilt image), the card's list is rewritten. An **Act now** card also gets
  an `@claude` comment so Claude assesses again, since the urgent finding may
  be the one that went; other verdicts only get a note, because losing
  findings can't make them worse;
- an open card closes once a clean scan no longer shows its findings, and a
  card you closed isn't refiled for the same findings.

Where it shows up:

- **Security page** (`/security`, in the sidebar): every service with open
  findings, grouped by verdict, with its exposure, the version it runs and
  whether a newer one is out, Claude's one-line reason and when it was
  reviewed. Filters for verdict and exposure, **Reassess** per service, and
  **Reassess all**. This is the place to find a service that has findings but
  no pending update, which the Updates page doesn't list. The sidebar badge
  counts Act now.
- **Overview:** a Security tile leads with how many services need a step
  (Act now and Next upgrade) and opens the Security page, and affected service
  cards get a shield (not for Not affected or Waiting on upstream).
- **Updates:** a Security column after Assessment; flagged services sort
  first.
- **Service → Security tab:** the findings, Claude's latest reply, a box to
  ask Claude a follow-up (an `@claude` comment on the card), and earlier
  cards.
- **Discord:** `DISCORD_SECURITY_WEBHOOK_URL` gets an immediate ping, once,
  for an Act now verdict or for a known-exploited CVE on a public service
  (the latter without waiting for Claude). Sent pings are kept in
  `data/security-pings.json`. Everything else goes in the 9 AM digest's
  Security section (see [Daily digest](#daily-digest)). Nothing
  open means no section and no ping.

Setup:

1. Create a **Security** project in Vikunja, add its id to
   `triggers.vikunja.projects` in `claude-dispatcher/agents/security/agent.yaml`, and add the dispatcher webhook to it
   (claude-dispatcher/README.md, step 4).
2. Set `SECURITY_PROJECT_ID` (and optionally the Discord settings) in `.env`;
   see `.env.example`.

To get a fresh verdict without waiting for something to change, use
**Reassess** on a service's Security tab (`POST
/api/services/{id}/security/reassess`). It first asks the cve-scanner to look
at the service's running images again (a file in `cve-scanner/data/requests/`,
which the scanner removes when it's done), so an upgrade since last night's
scan is what gets assessed: seconds when the image is the same, minutes when
it's new. Then the card is rewritten with today's version and findings and
Claude is asked. If the scanner doesn't answer within
`SECURITY_RESCAN_TIMEOUT` (900 s), Claude is asked about the findings we have.

`POST /api/security/reassess` asks again on every open card at once, e.g.
after changing the reviewer's instructions in
`claude-dispatcher/agents/security/prompt.md`. It doesn't rescan.

`POST /api/security/sync` (admin) syncs straight away. Code is in
`backend/alpenglow_dashboard/security/`.

## Status endpoint

`GET https://acbc.house/status` is a read-only summary of the server for
things that aren't these pages: a Home Screen widget, Home Assistant, a
script. It answers from the tailnet with no sign-in, and returns:

- `health`: services up and down, Uptime Kuma monitors, the last Postgres and
  Kopia backups, and each ZFS pool's state;
- `security`: the last scan's time, the counts by verdict, and every service
  with open findings, most urgent first, with Claude's one-line reason, its
  exposure and the version it runs;
- `updates`: when the tracker last checked, and each pending image with
  Claude's verdict and reason from its Upgrades card.

Each service has a `url` to its page here. The shape is versioned (`version:
1`, in `models.Status`); change fields only with a new version, since other
things read it.

It's built from the same functions and caches as `/api/overview`,
`/api/updates` and `/api/security`, and the whole answer is cached for
`STATUS_CACHE_SECONDS` (60) on top. Calling it never runs Claude or a scan: a
reason is the sentence Claude wrote when it last assessed the card. It leaves
out individual CVEs, card text, agent runs, logs and anything that changes
something; those stay behind Keycloak.

**Who can reach it.** The route is outside `/api`, so the backend asks for no
identity or CSRF token. Caddy is the gate: the dashboard's labels in
`../compose.yaml` send `/status` straight to this container only when the
connection comes from a tailnet address (`remote_ip 100.64.0.0/10`), and only
on the :443 site. From anywhere else it falls through to oauth2-proxy like
every other path, and the public :10443 sites don't serve it at all. Like any
route here, containers on the `caddy` network can also reach it directly.

Code: `backend/alpenglow_dashboard/status.py`, tests in `tests/test_status.py`.

## Agents

The **Agents** page shows the claude-dispatcher's agents
(`claude-dispatcher/agents/`) and every run it has accepted. Each agent card
says what it can reach and do, what starts it, where its answer goes, its last
run and its week (runs, share that succeeded, reported API spend and Claude estimates). Below that
is the runs table, filterable by agent and status. A row opens the run's page,
with Claude's answer and verdict, a timeline of what it did (each thought,
tool call and failed call, read from Claude Code's `stream-json` output as the
run goes), what the agent was allowed to do, and links to the Vikunja card and
to the run's logs in SigNoz (`job.id = <run id>`). Both pages poll, so a
running run's timeline fills in as it works.

Agents whose `agent.yaml` sets `triggers.manual` have a **Run** button: type a
one-off request and it starts a run (admins only, like every other button
here, and within the dispatcher's daily limits), with you as who asked. It has
no card, so its answer stays on the run's page. Agents themselves are changed
in git. Setup: set `CLAUDE_DISPATCHER_TOKEN` in `.env` to the dispatcher's
`RUNS_API_TOKEN`, then `sudo docker compose up -d`. The dashboard reaches the
dispatcher on the `board` network it already joins. Runs hold card text and
Claude's replies, so the pages are for signed-in users only, like the rest of
the dashboard.

Code: `backend/alpenglow_dashboard/agents.py` (passes the dispatcher's
`GET /agents`, `/runs`, `/runs/{id}` and its steps through, and `POST /runs`
for the Run button) and
`frontend/src/views/Agents.tsx`, `AgentRun.tsx`.

### Commit to server

An agent with `direct_apply: true` (claude-dispatcher's README, "Apply to
server") has **Commit to server** under its conversation's diff, beside Open
pull request, for a quick fix you've reviewed with it. The dialog loads what
would be applied (the same diff, or only what changed since the last apply),
the files and services it touches, and anything that stops it, and asks for
a commit message. **Commit** applies it to `/services`, commits
just the agent's change there as `AGENT_APPLY_GIT_AUTHOR` (default "Claude
(<agent> agent)") with an `Applied-by:` line naming you and a link to the
conversation, and offers **Restart** for each service whose files changed.
Restart (here and on a service's page) runs `docker compose up -d --build
--force-recreate` in the service's folder: it builds what's built there from
the cache, creates compose services that don't exist yet (a service just
added), and recreates the rest, so compose and Dockerfile changes take
effect. It doesn't pull newer images for tags already here; that's Update.
**Start** is the same without `--force-recreate`. Nothing is pushed and nothing restarts by itself, but files a service reads
live (a Caddyfile, Home Assistant's config) change at once. The page then
says "Applied to the server's checkout as …". The agent is told in its next
turn.

Apart from what decides what agents may do, your review of the diff is the
gate, the same as merging a pull request. The diff comes from an agent
that reads untrusted text (web pages, issues, release notes), so read it,
above all a change to this dashboard or a compose file's mounts and
privileges. What it does check:

- **Not the agent sandbox.** A change to an agent's `agent.yaml` or
  `prompt.md` goes through the agent editor (below). Anything else under
  `claude-dispatcher/` (`agents/defaults.yaml`, `agents/mcp-servers.yaml`, an
  agent's image, the brokers, the egress proxy, its compose file) or
  `docker-proxy/` only lands through a pull request.

- **Exactly what you read.** The dialog sends back the sha256 of the diff it
  showed; if the pending diff is any other (a newer turn), nothing happens.
- **Plain files in the repo.** Paths must stay inside the checkout and out of
  `.git`; links, submodules and binary changes go through a pull request
  (`backend/alpenglow_dashboard/agent_apply.py`).
- **The checkout as it stands.** Files it changes or deletes must be tracked;
  files it adds must not exist or be gitignored; none may have staged
  changes. It must apply both to the last commit and to the files on disk.
- **Uncommitted edits are kept.** An Update button's pins left uncommitted
  don't stop it: the commit is built from the last commit in a staging area
  of its own (`git apply --cached` with a scratch `GIT_INDEX_FILE`), so it
  holds only the agent's change, and then `git apply` puts it on the files on
  disk, around the pins, which stay uncommitted. It refuses, changing
  nothing, only when the diff touches the same lines as those edits (or
  lines within git's 3 lines of context).
- **All or nothing.** `main` moves only if it hasn't since the check. If
  `versions.yaml` changed it must still parse with no key twice, and `pin
  check` must pass if it passed before. If any step fails, the branch and
  the files go back as they were. git apply never writes conflict markers.
- **Admins only**, like every button here. From Discord, the bot passes the
  clicker's Discord id with its own `DISCORD_APPLY_TOKEN`
  (`/internal/agents/sessions/<id>/apply`), and the dashboard checks that
  the id is linked to an admin itself.
- Each apply goes in the audit log (`agent-apply`, with the commit).

### Agent editor

**Edit** on an agent card (or **New agent**) opens
`/agents/<name>/edit`: the agent's `agent.yaml` and `prompt.md` as tabs
(General, Prompt, Tools, Limits & triggers, Routing, History). Tools has each
server tool as Off, Allowed or Ask each time; options the dispatcher would
refuse are greyed out with the reason (for example, a free sensitive read
beside web access). **Review changes** shows a table of the permissions added
and removed, the prompt's line count change and the diff, and saves one of
two ways:

- **Commit to the server** commits just those files on `/services` as you,
  under the same lock as Apply, then calls the dispatcher's
  `POST /agents/reload`. A run of that agent already in progress can't use
  server tools until its next reply (the brokers check a digest of its
  grants).
- **Open a pull request** sends the files to the dispatcher, which opens a
  `claude/agent-<name>-…` branch and pull request against the default branch.

Checks: admins only; the review sends back the version it was opened on and
the sha256 of the diff it showed (409 if either moved); only `agent.yaml` and
`prompt.md` can change (a custom `image/Dockerfile` goes through a pull
request); and the dispatcher loads the whole folder with the change
(`POST /agents/validate`) before anything is written. The YAML is edited in
place with ruamel, so comments survive. History lists the commits that
touched the folder, with their diffs. Each save goes in the audit log
(`agent-edit` or `agent-edit-pr`).

Apply to server refuses a diff that changes an agent's `agent.yaml` or
`prompt.md` and links to the editor with that conversation's change loaded
(`?session=<id>`), so an agent can't widen its own permissions without that
review. The rest of `claude-dispatcher/` and `docker-proxy/` it refuses
outright (Commit to server, above).

Code: `backend/alpenglow_dashboard/agent_edit.py`,
`frontend/src/views/AgentEdit.tsx`, and `dispatcher/editing.py` in
claude-dispatcher.

### Pull from GitHub

**Pull from GitHub** on the Updates page does what `git pull` on the server
did by hand, for the checkout in `/services`, without a merge commit and
without ever leaving it half-changed (`backend/alpenglow_dashboard/repo_pull.py`).
The dialog fetches `REPO_PULL_BRANCH` (default `main`) from `REPO_PULL_URL`
(default this repo on GitHub, read anonymously: no key or token) and shows
the commits coming in, the server's own commits, the files and services that
change, and the diff. Nothing in the checkout changes until you click.

- **Fast-forward** when the server has no commits of its own: `git merge
  --ff-only`, which moves `main` forward or refuses.
- **Rebase** when it does (Commit to server, `AUTO_UPDATE_COMMIT`): they're
  replayed onto GitHub's `main` in a scratch worktree, so the real checkout
  never holds a half-done rebase. Commits GitHub already has as the same
  change are dropped. If any commit conflicts, the scratch copy is thrown
  away, nothing changes, and the dialog names the commit; rebase it by hand.
  Otherwise `main` moves to the result with `git reset --keep`. The rebased
  commits get new ids: the audit log has a `repo-pull-rebased` line for
  each, old -> new.
- **Uncommitted edits** (an Update button's pins) are left alone. If GitHub
  changed the same file, or adds a file that exists untracked, it refuses
  instead; git's own `--ff-only` and `reset --keep` refuse too if anything
  slips past the check.
- It refuses off `main`, or with a merge, rebase or cherry-pick in progress.
- **Exactly what you read.** Pull sends back the HEAD and GitHub commit the
  dialog showed; if either moved, nothing happens.
- Hooks are off for every git command, nothing is pushed, and nothing
  restarts: afterwards the dialog offers **Recreate** (`up -d`) or, for a
  service built here, **Rebuild** for each service whose files changed. The
  dashboard's own Rebuild runs in its helper container.
- **Admins only**; each pull goes in the audit log (`repo-pull`, old..new).

Whoever can push to `main` decides what lands here, as with a pull by hand:
protect the branch on GitHub.

### Discord links

The agents bot (`alpenglow_dashboard/discord/`) only answers people whose
Discord account is linked to a login here. **Agents → Discord**
(`/settings/discord`) has **Connect Discord**: Discord's consent screen
(scope `identify`) confirms which Discord account you are, and the dashboard
links it to whoever oauth2-proxy says is signed in. A random `state` in a
short-lived cookie is checked on the way back, so nobody can send you a link
that ties their Discord account to your login. The token Discord returns is
used once to read your Discord id and then dropped.

The bot asks `GET /internal/discord/identity/<discord id>` (bearer
`DISCORD_IDENTITY_TOKEN`) on every command and button press, and gets your
login and groups, or 404. Groups are copied on every page load here, so
leaving the admin group in Keycloak reaches the bot the next time you open the
dashboard; a link not refreshed for `DISCORD_LINK_DAYS` (30) stops working,
and **Unlink** is immediate. Links are in `/data-store/discord_links.json`.

Setup: `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and
`DISCORD_IDENTITY_TOKEN` in `.env` (see `.env.example`), and
`https://acbc.house/api/discord/callback` under **OAuth2 → Redirects** in the
Discord Developer Portal.

Code: `backend/alpenglow_dashboard/discord.py`, `frontend/src/views/DiscordSettings.tsx`.

## Daily digest

Once a day (`DIGEST_AT`, local time, default `09:00`) the dashboard posts what's
waiting for a person to Discord, in up to three messages:

1. **Security**: the services with an **Act now** or **Next upgrade** verdict,
   each with Claude's one-line reason. Services with nothing to do (waiting on
   upstream, not affected, being assessed) are only named, one line per
   verdict, and when no service needs a step the message is left out.
2. **Upgrades**: the open Upgrades cards, grouped by verdict.
3. **Other updates**: pending updates with no card, from the tracker.

Everything in it is something you can act on. A release the tracker is holding
back because its image isn't published yet is left out until it can be pulled.

A message with nothing in it is left out, and on a day with none nothing is
posted. The tracker rescans first, so the digest matches what's running.

It goes to `DIGEST_WEBHOOK_URL`, or to `UPDATE_SUMMARY_WEBHOOK_URL` when that's
unset; with neither, or with `DIGEST_AT=off`, there is no digest.
`GET /api/digest` shows what it would say now, and `POST /api/digest/send`
sends it now.

The tracker's Discord bot used to send this, fetching the verdicts from the
dashboard. It isn't run any more: the tracker reports what exists upstream, and
the dashboard decides what to say about it. `GET /internal/upgrades/annotations`
and `GET /internal/security/annotations` are what that bot read, and nothing
uses them now.

## Updating services

The Updates view lists one row per pending image. A service with several
(`signoz`: `signoz/signoz` and `signoz/signoz-otel-collector`) gets a row for
each, and its rows select and update together: Update works on the whole
service.

Rows come from image-updates-tracker, which only knows GitHub releases. An
image pinned with `auto: {follow: latest}` (see "Your own images" below) has
none, so the dashboard asks the registry where `latest` points itself, using the same
`./pin resolve` as the auto-updater, cached for 10 minutes and redone on
**Check for updates**. When that's a newer build than the pin, it gets a row
too (`sha-5c5381c` → `sha-fdfa579`, the build's age, a GitHub compare link for
`ghcr.io/OWNER/REPO` images), whether or not automatic updates are on. Its
Update repins to exactly that tag.

Publishers sometimes push a new image to a tag we already run (Keycloak
re-pushing `26.6.4` with a CVE fix, official images rebuilt on a new base).
Every 6 hours the dashboard asks each pinned image's registry where its tag
points (a manifest lookup: nothing is pulled, and Docker Hub doesn't count it
against the pull limit). When that's not the digest in `versions.yaml`, the
image gets a **rebuilt** row (`2.1.2-alpine` → `2.1.2-alpine`, rebuilt) whose
Update repins the same tag to the new digest. A new release of the same image
replaces its rebuilt row. **Check for updates** looks again straight away.

Tick services and press **Update selected**, or press a row's **Update**.
Either posts `POST /api/updates/apply` (admin, CSRF), which:

1. repins every image among them that `versions.yaml` lists (not
   `policy: float`), one at a time (pin locks `versions.yaml` while it
   writes, so a `./pin` at a shell waits its turn too): `/services/pin set IMAGE TAG` with the
   tracker's new release, spelled like the current tag (`v` prefix and a
   suffix such as `-alpine` kept; the next spelling is tried if the registry
   has no such tag, and any other failure stops that service's update with the
   reason, leaving that image's files as they were; any of the service's
   other images already repinned stay so, and the reason says which);
2. then runs `docker compose pull` and `up -d` for each, two at a time. The
   dashboard's own service goes last.

**Images built here.** A row marked *base image · rebuilds* is a FROM image
in a service's Dockerfile (`anchore/syft` in cve-scanner's). Update repins
it there, then rebuilds the containers built FROM it with `build --pull`
before the pull and `up -d`: `--pull` fetches the new base rather than
building on a copy already here, which a rebuilt tag (re-pushed under the
same name, so the FROM line doesn't change) would otherwise keep. A row
marked *built here · needs a pin* is one Update can't move: a Dockerfile
base that versions.yaml doesn't pin, or the service's own built image
(`caddy-caddy`, which the tracker follows through an override). Pulling
would change nothing, so Update fails with the reason (hover the row for
it) instead of reporting success: pin the base (`./pin set caddy 2.11.10`)
so Update can, or edit the Dockerfile and use the service's Rebuild.

**The dashboard updating or rebuilding itself.** `up -d` replaces the
dashboard's container, which would stop the process running compose partway
through. So for its own service the dashboard hands the whole sequence (pull
or build, then `up -d`) to a detached one-off container of its own image
(`docker compose run --rm dashboard`), which `up` leaves alone. That helper
writes compose's output to `/data-store/self-deploy/<job>.log` and its exit
code to `<job>.result`. If the pull or build fails, the old dashboard is still
running and reports it; when it succeeds, the new dashboard picks up the
result as it starts and writes the audit line. The last 10 logs are kept,
which is the place to look when a self-rebuild seems stuck
(`SELF_DEPLOY_DIR` moves them). Code is in `selfdeploy.py`.

The repin is **not committed**: `versions.yaml` and the compose files are left
modified in `/services` for you to review and commit. A failed pull or
recreate is **not rolled back** either (going back to an older version isn't
always safe once a release has migrated its data); the audit log records the
error and the pin it left. pin runs as the owner of `/services/versions.yaml`
so it never leaves root-owned files in the checkout, with its virtualenv and
cache under `/tmp/alpenglow-repin`. This is why `/services` is mounted
read-write. Code is in `backend/alpenglow_dashboard/repin.py` and
`actions.py`.

While a row waits it shows **Updated**, or why its update failed. When the last
update in flight has finished, the tracker rescans once, which clears the updated
rows, and a summary of the results goes to Discord if
`UPDATE_SUMMARY_WEBHOOK_URL` is set in `.env` (a channel webhook, which can only post to its one
channel: the dashboard is root-equivalent and shouldn't hold a bot token). The dashboard's own successful
update ends the process first, so it isn't in a summary, and its row clears at the
tracker's next scan. Failure reasons are posted, so mind who can read the channel.

## Agent brokers

The Claude agents' updates broker
(`claude-dispatcher/app/dispatcher/brokers/updates.py`) reads and acts
through `/internal/brokers` (`backend/alpenglow_dashboard/broker_api.py`),
behind `BROKERS_API_TOKEN` as a bearer token (off, 404, without it), on
`claude-brokers-dashboard`, a network only the dashboard and the brokers
share. The routes are the same code as the pages:

| Route | Is |
|---|---|
| `GET /internal/brokers/updates`, `POST .../updates/refresh` | The Updates view, and Check for updates |
| `GET /internal/brokers/builds` | The services built here |
| `GET /internal/brokers/security`, `GET .../services/{id}/security` | The Security view, and one service's findings |
| `GET .../services/{id}/status` | Whether an Update, Rebuild or Restart is running, how the last went, its newest audit lines |
| `POST .../services/{id}/update` | Update, as the button does |
| `POST .../services/{id}/rebuild` | Rebuild (`noCache` for fresh base images) |
| `POST .../services/{id}/restart` | Restart, as the button does: build, create what's missing, recreate |

Update, Rebuild and Restart take `{by, agent}`: the person who allowed the agent's
call on its card, and the agent. The audit log records `chris (allowed for
the ops agent)`. The broker only sends them once a person has allowed that
one call, so they skip the `confirm` that guarded services need from the
buttons.

## Automatic updates

Images can update themselves, one by one, on rules set beside their pin in
`versions.yaml`. An image opts in with `policy: auto-eligible`, and an
optional `auto:` block changes the defaults:

```yaml
freshrss/freshrss:
  tag: 1.30.4
  digest: sha256:...
  policy: auto-eligible
  auto:
    every: daily        # hourly | daily | weekly | 6h | 2d | a cron line ("0 4 * * *", in TZ)
    max_bump: minor     # patch (default) | minor | major
    soak: 3d            # how long a release must be out first (default 2d)
    verdict: Easy       # Claude's verdict needed (default Easy) | Needs care | any
    monitor: FreshRSS   # Uptime Kuma monitor(s) that must be up afterwards (optional)
```

`./pin check` (and so CI) rejects an `auto:` block it doesn't understand.

**What qualifies.** When an image's `every` comes round, the dashboard reads
the tracker and the Upgrades board. The newest release goes out only if:

- it is no bigger than `max_bump`. Before 1.0 a minor release counts as major
  (0.21 → 0.22), since semver lets those break things;
- it has been out for `soak`;
- Claude's verdict on its card, for that exact release, is good enough.
  `verdict: any` skips this, for your own images or anything you'd update
  regardless. A card moved to a newer release counts as unassessed until
  Claude answers again;
- nobody is updating that service already, and it isn't paused.

In the Updates view, a pending row that will go out by itself says when
("Auto · in 19h"), or just "Auto" while it waits for Claude's assessment;
hover it for the reason. Rows that stay manual get no note. Below the table, **Automatic updates** lists only what needs a look:
services paused after a failed update, with **Resume**, and what updated
automatically in the last week (Resume clears the failure from it). **Check
now** rescans the tracker first, so a rollback or repin made by hand counts.
**Show rules** lists every opted-in service and its settings. A service's first check is one full
interval after it opts in (or after the dashboard first sees it).

**Several images.** Each image is its own unit, so in a service with several
images only the ones that opt in update. Images that share a `group` are one
unit: it updates only if every member is auto-eligible, with the most cautious
of their settings (and the first member's `every` that sets one). Units in the
same service directory that are due together go out together.

**Your own images.** A `policy: float` entry on a moving tag such as `main`
can set `auto: {follow: true, every: 6h}`. It's pulled on schedule and, when
the tag points at a new image, health-checked and reported like any other.
An image that publishes only `latest` plus per-build tags (`sha-<commit>`) is
pinned to a per-build tag with `auto: {follow: latest}` instead. Each check asks
the registry which `sha-*` tag `latest` points at (`./pin resolve`) and, when
it has moved, repins to it like any other update, so the build that runs is
recorded in versions.yaml and `./pin set` puts an older one back. Neither kind
has a version to judge, so `max_bump`, `soak` and `verdict` don't apply.

**What an update does.** The same repin as the Update button (`./pin set`),
then `docker compose pull` and `up -d` for just the compose services that use
the updated images, so a sidecar on `latest` isn't swept along. Then the
health check: over `AUTO_UPDATE_HEALTH_WAIT` seconds (180 by default) each
recreated container has to keep running without a restart, a container with
its own healthcheck has to end up `healthy`, and every `monitor` has to be up
in Uptime Kuma. The Discord summary (`UPDATE_SUMMARY_WEBHOOK_URL`) lists what
went out.

**When it fails, nothing is rolled back.** A release may already have
migrated its data in the shared Postgres. The unit is paused with the reason,
its Upgrades card gets a comment, the summary says what failed, and nothing
more is tried for it until you press **Resume** under Automatic updates. The new
pin stays, as with the Update button, so to try it again after rolling the
container back, roll the pin back too (`./pin set NAME OLD_TAG`); otherwise
the service already counts as on the new release.

**Settings** (`../compose.yaml`):

| Variable | Default | |
|---|---|---|
| `AUTO_UPDATE` | `dry-run` | `off`, `dry-run` (announce on Discord once what would go out, change nothing) or `on` |
| `AUTO_UPDATE_EVERY` | `daily` | Schedule for entries that don't set `every` |
| `AUTO_UPDATE_COMMIT` | off | `1` commits `versions.yaml` and the compose files pin rewrote, in `/services`, after each successful update. Never pushed. Off, they're left uncommitted like the Update button's |
| `AUTO_UPDATE_GIT_AUTHOR` | `Alpenglow auto-update <auto-update@alpenglow.local>` | Author of those commits |
| `AUTO_UPDATE_HEALTH_WAIT` | `180` | Seconds a recreated container must stay healthy |
| `AUTO_UPDATE_STATE` | `/data-store/autoupdate.json` | Schedules, pauses and last results |

`GET /api/autoupdate` lists each unit, where its pending release stands
(`hold`, `eta`) and why it last waited, `POST
/api/autoupdate/run` checks every unit now regardless of schedule (**Check
now**), and `POST /api/autoupdate/resume` un-pauses one. Code is in
`backend/alpenglow_dashboard/autoupdate/`.

## Layout

```
app/
├── Dockerfile            node build → python runtime (uv + docker CLI)
├── backend/
│   ├── pyproject.toml    uv project; `uv run pytest`
│   ├── alpenglow_dashboard/
│   │   ├── main.py       app factory, routers, SPA static mount
│   │   ├── models.py     ALL pydantic response models (the API contract)
│   │   ├── auth.py       forwarded-header identity, CSRF, admin gate
│   │   ├── mock.py       MOCK_DATA=1 fixtures (real /services dirs)
│   │   ├── inventory.py  (B1) tags.py (B1) actions.py (B2) audit.py (B2)
│   │   ├── streams.py    (B3) sso.py (B5)
│   │   └── integrations/ glances kuma updates zfs overview (B4)
│   └── tests/            contract + auth smoke tests
└── frontend/
    └── src/
        ├── theme/tokens.css   Nocturne design tokens
        ├── api/               types.ts + client.ts (typed, CSRF-aware)
        ├── components/        (C1) shared primitives
        └── views/             (C1–C4) Shell, Overview, Updates, Detail
```


## Service egress

Administrators can manage individual Compose services on the Egress tab.
The dashboard uses the host checkout's gateway CLI as the policy owner.
See [setup and Assistant approvals](../../egress-gateway/README.md#dashboard-and-assistant).
