# Claude dispatcher

Runs Claude Code on cards from the [Vikunja board](../vikunja/README.md). A new
card, or a comment starting with `@claude`, in a mapped project starts a job.
The job runs in a locked-down container, and its answer comes back as a
comment on the card.

```
Vikunja ──webhook──▶ dispatcher ──job daemon (rootless)──▶ claude-job container
   ▲                     │                                        │ HTTPS only
   └──── comment ◀───────┘                         claude-egress-<profile> proxy ──▶ allowlisted hosts
```

## What keeps a job contained

| Boundary | How |
|---|---|
| No host root | Jobs run on a separate **rootless** Docker daemon owned by the `claude-jobs` user. The dispatcher only has that daemon's socket, never the main one. |
| No secrets | Nothing from the host is mounted. The only secret a job gets is the Claude token. |
| Container | uid 1000, `cap_drop: ALL`, `no-new-privileges`, read-only root, tmpfs for `$HOME` and `/work`, memory/CPU/PID limits, time limit. Optional gVisor (`runtime: runsc` in a profile). |
| Network | Each profile has an internal network with no route out. Its egress proxy allows HTTPS only to `api.anthropic.com` plus the profile's `egress` hosts, and refuses any name that resolves to a LAN, loopback or Tailnet address. |
| Telemetry | Every run has an id, shown in its card comments and on its telemetry. With `OTLP_UPSTREAM` set, the egress proxy relays `POST /v1/metrics`, `/v1/logs` and `/v1/traces` (up to 4 MiB each) to that one URL and nothing else, so this opens no path to the internet. Logs and spans include full prompts (card text), tool inputs and tool results, so anyone who can read SigNoz can read what jobs saw and did, and the OTLP endpoint has no auth on the tailnet. A job could still forge its own telemetry, which at worst skews a dashboard or pollutes the logs. The proxy also sends its own allow and deny decisions there as logs. |
| Who can start jobs | Webhooks must carry Vikunja's HMAC signature. A card's **project** picks its profile in `profiles.yaml`; a card can't choose. `allowed_users` limits who can start jobs per profile. |
| Runaway use | `JOBS_PER_DAY` and `MAX_CONCURRENT_JOBS` in `.env`, and optionally `runs_per_day` and `max_concurrent` per profile; one job per card at a time. They're counted from the run table, so a restart doesn't reset them. |
| Untrusted output | Claude's reply is posted as escaped text, never HTML, and a reply can't start with `@claude`, so it can't trigger another job. |

The job can read its own Claude token. The egress allowlist is what stops a
prompt-injected job from sending it anywhere else.

## Setup

These steps are for Debian/Ubuntu with Docker's apt repo. Steps 1 to 3 are
once per server; step 4 is once per Vikunja project.

### 1. A rootless Docker daemon for jobs

```sh
sudo apt-get install -y uidmap docker-ce-rootless-extras systemd-container
sudo useradd --create-home --shell /usr/sbin/nologin claude-jobs
grep claude-jobs /etc/subuid /etc/subgid   # useradd assigns one range each; don't add another
sudo loginctl enable-linger claude-jobs
sudo machinectl shell claude-jobs@ /bin/bash -c 'dockerd-rootless-setuptool.sh install && systemctl --user enable --now docker'
ls -l /run/user/$(id -u claude-jobs)/docker.sock   # should exist
```

Optional gVisor: install `runsc` and register it with the rootless daemon,
then set `runtime: runsc` in `profiles.yaml`.

### 2. Build the job and egress proxy images on that daemon

```sh
./rebuild-job-image.sh
```

It builds `claude-job:local` from `job/` (Claude Code, which jobs run) and
`claude-egress:local` from `egress/` (the proxy in front of them). They're
separate so that updating Claude Code never touches the proxy.

Run it again after changing either folder, for example to bump
`CLAUDE_CODE_VERSION` or edit `egress-proxy.js`. Nothing else is needed: the
next job uses the new job image, and the dispatcher replaces each profile's
`claude-egress-<profile>` proxy when the proxy image, the allowlist or
`OTLP_UPSTREAM` changes. It waits until no job of that profile is running,
since removing a proxy cuts off its job.

### 3. Configure and start the dispatcher

```sh
cp .env.example .env
../postgres/create_service_db.sh claude_dispatcher   # the run table lives here
sudo docker compose up -d --build
```

`.env` needs:
- `JOBS_UID` / `JOBS_GID` from `id claude-jobs`.
- `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, run anywhere you're
  signed in to Claude.
- `PGPASSWORD`: the password `create_service_db.sh` printed.
- `WEBHOOK_SECRET`: any random string, e.g. `openssl rand -hex 32`.
- `RUNS_API_TOKEN` (optional): turns on the read-only runs API for the
  dashboard. Any random string, e.g. `openssl rand -hex 32`.
- `VIKUNJA_API_TOKEN`: in Vikunja, **Settings → API Tokens**. Vikunja
  doesn't let you change a token's permissions later, so tick all of these
  when you create it:
  - **Tasks**: Read One, Update
  - **Tasks Comments**: Read All, Create
  - **Projects Views**: Read All
  - **Projects**: Views Buckets, Views Buckets Tasks (to move cards between
    columns)
  - **Labels**: Read All, Create
  - **Tasks Labels**: Read All, Create, Delete

The `board` network comes from `../vikunja/compose.yaml`, so recreate Vikunja
first (`sudo docker compose up -d` in `../vikunja`).

### 4. Connect a Vikunja project

Each project that should run Claude jobs needs a profile and a webhook.

1. Note the project's id from its URL.
2. Map it to a profile under `projects:` in `profiles.yaml`
   (`<id>: <profile>`), commit, and restart the dispatcher.
3. In the project's settings, open **Webhooks** and add:
   - Target URL: `http://claude-dispatcher:8080/webhooks/vikunja`
   - Secret: the same `WEBHOOK_SECRET` as `.env`
   - Events: `task.created`, `task.comment.created`

A new card in the project starts a job, and a comment starting with
`@claude` starts a follow-up. Each job posts "Working on this", then its
answer.

## Troubleshooting

- **No "Working on this" comment:** `sudo docker compose logs dispatcher`.
  "bad or missing signature" means the webhook secret doesn't match, and
  "has no profile" means the project isn't mapped.
- **The job can't reach a site:** the egress proxy logs each allow and deny.
  With `OTLP_UPSTREAM` set they're in SigNoz's Logs explorer
  (`service.name = claude-egress`, `job.profile = <profile>`). Otherwise:
  `sudo -u claude-jobs env DOCKER_HOST=unix:///run/user/$(id -u claude-jobs)/docker.sock docker logs claude-egress-<profile>`.
- **"The job failed: Claude didn't return a result":** Claude exited without
  printing its JSON result. The comment gives the exit code, says if the job
  ran out of memory, and quotes the end of Claude's stderr. The prompt goes
  in on stdin, not as an argument, because Linux won't start a program with
  an argument over 128 KiB and a card with hundreds of findings is bigger
  than that (that used to fail with no output at all).

## Profiles

`profiles.yaml` holds the profiles and the project-to-profile map.

A profile can also move cards and label verdicts:
- `buckets: {working: Assessing, replied: Done}` moves the card to
  the Kanban column with that title when a job starts and when Claude
  replies. A column that doesn't exist is skipped with a warning.
- `verdicts: [Easy, Needs care, Hold]` looks for a reply that opens with
  "Verdict: <one of these>" and gives the card a matching `Verdict: …`
  label (green, amber, red in list order), replacing an older verdict
  label. The Discord digest reads these labels. Adding a
profile, widening `egress` or `allowed_tools`, or mapping a new project are
all changes to what Claude can do, so they go through review in git. See the
comments in that file for each setting.

## Runs

Every job the dispatcher accepts is a row in the run table
(`runs`, in the `claude_dispatcher` database on the shared Postgres, so the
nightly backup covers it): its id, profile, trigger, card, who asked, status
(queued, running, done or failed), timings, turns, cost, verdict, and Claude's
reply. Daily limits and "one job per card" are counted from it. A run left
queued or running by a restart is marked failed when the dispatcher starts
again, because its container is gone.

With `RUNS_API_TOKEN` set, it's readable with that token as a bearer token:

- `GET /runs?profile=&status=&limit=50`: newest first, without replies.
- `GET /runs/<id>`: one run, with Claude's reply.

```sh
sudo docker exec -it postgres-postgres-1 psql -U claude_dispatcher claude_dispatcher -c "SELECT id, profile, status, title, verdict FROM runs ORDER BY created_at DESC LIMIT 10"
```

## Telemetry

Jobs send Claude Code's metrics to SigNoz, where they land alongside the
personal machines' on the "Claude Code Metrics" dashboard. Each one carries
`job.profile=<profile>`, `job.id=<run id>` and `job.trigger` (for example
`vikunja.task.created`), so `job.profile EXISTS` picks out dispatcher jobs and
`job.id = <id>` one run. The run id is in the card's "Working on this" comment
and in the reply's footer.
Jobs also send Claude Code's events as OTLP logs: each prompt (with its full
text), API request, tool decision and tool result (with its inputs), and API
error. In SigNoz's Logs explorer, filter on `job.profile EXISTS` to see them,
and on `job.id` to follow one run.
Each prompt also exports a trace (beta) linking it to its API calls and tool
runs: SigNoz's Traces tab, `service.name = claude-code`, `job.profile EXISTS`.
A job killed at its time limit may not get to flush its last metrics or logs.

## Not built yet

- Polling as a fallback for missed webhooks (Vikunja sends each one once).
- Approving upgrades from Discord. Cards are filed and their verdicts shown
  by the dashboard (`alpenglow_dashboard/app/backend/alpenglow_dashboard/upgrades`),
  which also applies `auto-eligible` upgrades whose verdict allows it
  (`.../autoupdate`).

## Development

```sh
cd app && uv run pytest
(cd egress && node --test)
```
