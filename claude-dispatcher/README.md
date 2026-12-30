# Claude dispatcher

Runs Claude Code on cards from the [Vikunja board](../vikunja/README.md). A new
card, or a comment starting with `@claude`, in a mapped project starts a job.
The job runs in a locked-down container, and its answer comes back as a
comment on the card.

[![How agent jobs are wired up](../docs/agents.svg)](../docs/agents.svg)

Each agent's jobs run on a separate rootless Docker daemon, in an internal
network of their own whose only way out is that agent's egress proxy. The
drawing ([`docs/diagram/agents.py`](../docs/diagram/agents.py)) shows that
model rather than any one agent's settings.

## What keeps a job contained

| Boundary | How |
|---|---|
| No host root | Jobs run on a separate **rootless** Docker daemon owned by the `claude-jobs` user. The dispatcher only has that daemon's socket, never the main one. |
| No secrets | Nothing from the host is mounted. Agents with brokers reach SigNoz, Docker, Uptime Kuma and Keycloak only through brokers that hold the access, and anything that changes the server waits for a person's approval on each call (see [Brokers](#brokers)). A job never gets the Claude token either (see below). An agent with `inputs.repo` gets a copy of that repo downloaded from GitHub, so only committed files, never the server's checkout or its `.env` files. |
| Container | uid 1000, `cap_drop: ALL`, `no-new-privileges`, read-only root, tmpfs for `$HOME` and `/work`, memory/CPU/PID limits, time limit. Optional gVisor (`runtime: runsc` in `agents/defaults.yaml` or an agent). |
| Images | The dispatcher builds the job and proxy images on the job daemon from `job/`, `egress/` and an agent's `image/`, all reviewed in git. Builds can reach the internet (npm, Docker Hub); jobs can't. |
| Network | Each agent has an internal network with no route out. Its egress proxy relays the model API (below) and allows HTTPS only to the agent's `egress` hosts (plus, for a session agent, sites someone approved for that conversation: it holds a request for an unknown site for up to a minute while it asks, see agents/README.md "Approving sites"), and refuses any name that resolves to a LAN, loopback or Tailnet address. |
| Telemetry | Every run has an id, shown in its card comments and on its telemetry. With `OTLP_UPSTREAM` set, the egress proxy relays `POST /v1/metrics`, `/v1/logs` and `/v1/traces` (up to 4 MiB each) to that one URL and nothing else, so this opens no path to the internet. Logs and spans include full prompts (card text), tool inputs and tool results, so anyone who can read SigNoz can read what jobs saw and did, and the OTLP endpoint has no auth on the tailnet. A job could still forge its own telemetry, which at worst skews a dashboard or pollutes the logs. The proxy also sends its own allow and deny decisions there as logs. |
| Who can start jobs | Webhooks must carry Vikunja's HMAC signature. A card's **project** picks its agent (`triggers.vikunja.projects` in `agents/<name>/agent.yaml`); a card can't choose. `triggers.vikunja.users` limits who can start each agent. |
| Runaway use | `JOBS_PER_DAY` and `MAX_CONCURRENT_JOBS` in `.env`, and optionally `runs_per_day` and `max_concurrent` per agent; one job per card at a time. They're counted from the run table, so a restart doesn't reset them. |
| Untrusted output | Claude's reply is posted as escaped text, never HTML, and a reply can't start with `@claude`, so it can't trigger another job. |

A job never sees the real Claude token. It gets a run token instead
(`<run>.<agent>.<expires>.<signature>`) and talks to the model API through its
egress proxy at `http://claude-egress-<agent>:3128/anthropic`. The proxy checks
the run token against a key only it holds, swaps in the real token, and
relays to `api.anthropic.com`; `api.anthropic.com` isn't on the CONNECT
allowlist at all. So a run token a prompt-injected job leaks works only from
inside that agent's network and only until the run's time limit, and is
worthless anywhere else.

## Setup

These steps are for Debian/Ubuntu with Docker's apt repo. Steps 1 and 2 are
once per server; step 3 is once per Vikunja project.

### 1. A rootless Docker daemon for jobs

```sh
sudo ./setup-job-daemon.sh
```

It's safe to rerun, and does only what's missing: installs `uidmap`,
`docker-ce-rootless-extras` and `systemd-container`, creates the
`claude-jobs` user, turns on linger so the daemon starts at boot, installs a
rootless Docker for that user, and checks the daemon answers. It ends by
printing the `JOBS_UID` and `JOBS_GID` lines for `.env` (step 2). The steps
themselves are in [`setup-rootless-docker.sh`](../setup-rootless-docker.sh),
which sets up a rootless daemon for any user it's given.

<details><summary>The same steps by hand</summary>

```sh
sudo apt-get install -y uidmap docker-ce-rootless-extras systemd-container
sudo useradd --create-home --shell /usr/sbin/nologin claude-jobs
grep claude-jobs /etc/subuid /etc/subgid   # useradd assigns one range each; don't add another
sudo loginctl enable-linger claude-jobs
sudo machinectl shell claude-jobs@ /bin/bash -c 'dockerd-rootless-setuptool.sh install && systemctl --user enable --now docker'
ls -l /run/user/$(id -u claude-jobs)/docker.sock   # should exist
```

</details>

Optional gVisor: install `runsc` and register it with the rootless daemon,
then set `runtime: runsc` in `agents/defaults.yaml`.

### 2. Configure and start the dispatcher

```sh
cp .env.example .env
../postgres/create_service_db.sh claude_dispatcher   # the run table lives here
sudo docker compose up -d --build
```

`.env` needs:
- `JOBS_UID` / `JOBS_GID`, as `setup-job-daemon.sh` printed them (or from `id claude-jobs`).
- `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, run anywhere you're
  signed in to Claude. (Or, for another provider's models, the
  `MODEL_GATEWAY_*` settings instead: see [Other providers](#other-providers).)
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

On start, the dispatcher builds the job and egress proxy images on the job
daemon (a few minutes the first time). See [Images](#images).

### 3. Connect a Vikunja project

Each project that should run Claude jobs needs an agent and a webhook.

1. Note the project's id from its URL.
2. Add it to the agent's `triggers.vikunja.projects` in
   `agents/<name>/agent.yaml`, commit, and restart the dispatcher
   (`sudo docker compose restart dispatcher`).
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
  "has no profile" means no agent lists the project.
- **"The dispatcher hit an error running this job":** the logs say why. A
  failed image build (`building claude-job:<hash> failed`) quotes the end of
  the build output; the next run tries again.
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

## Agents

Each agent is a folder under `agents/`: `agent.yaml` says what it may do
(tools, egress hosts, limits), what starts it (Vikunja projects and users) and
where its answer goes (card columns and verdict labels), and `prompt.md` holds
its instructions. [agents/README.md](agents/README.md) has the format.

The Vikunja trigger and output are the same for every agent: the card's text
and recent comments become the prompt, the reply comes back as a comment, the
card moves to the `buckets` columns (a column that doesn't exist is skipped
with a warning), and a reply that opens with "Verdict: <one of `verdicts`>"
gets a matching `Verdict: …` label, replacing an older one. The Discord
digest reads these labels.

Adding an agent, widening `egress` or `tools`, or adding a project are all
changes to what Claude can do, so they go through review in git. Restart the
dispatcher after changing an agent.

An agent can also get a copy of a GitHub repo in `/work/repo` for each run
(`inputs.repo`). The dispatcher downloads it from `codeload.github.com` when
the run starts, so it needs HTTPS out to GitHub (its networks are ordinary
bridges, so it has it), and saves the commit on the run. The copy lives in
the job's tmpfs and goes with the container. See
[agents/README.md](agents/README.md#repo-inputs).

## Brokers

Some agents need things a job can't be trusted with: SigNoz (where anything
that connects is an admin, since its own login is off) and the main Docker
daemon, Uptime Kuma, Keycloak, the dashboard's Update button, CrowdSec, and
starting another agent's run. The **brokers** service
(`app/dispatcher/brokers/`) holds that access and offers a few narrow actions
as MCP tools; an agent's `brokers:` grant says which, and over what
(agents/README.md). Whatever changes the server (start, stop or restart a
container, change a monitor, create a Keycloak client, update or rebuild a
service, remove a ban, start another agent) waits for a person's yes on each
call: see [Actions](#actions).

How a job reaches them, and what stops it doing more:

- The brokers run on the main daemon, as their own uid, with their own
  `.brokers_env` (only `BROKER_SECRET` and a database password), the
  `docker-broker` profile from `../docker-proxy/profiles.yaml` (containers
  list, inspect and logs, and start, stop and restart) and a database role
  that can read the id, status and profile of runs and nothing else, beyond
  the proving tables and `broker_actions`.
- They listen on a unix socket in `/var/lib/claude-brokers`. Only the egress
  proxies of agents with brokers mount it. The proxy relays `POST
  /broker/<name>/mcp` for that agent's brokers, building each request itself
  and adding the agent's proxy key, which the job never sees.
- Each run gets a token signed with `BROKER_SECRET`, naming the run, the agent
  and a hash of its grants. The brokers refuse it once the run isn't running,
  through another agent's proxy, or if their copy of `agents/` differs from the
  dispatcher's (restart both after changing a grant).
- The SigNoz broker only sends `POST /api/v5/query_range` with queries it
  builds (and `POST /api/v1/metrics` to list metric names), limits services
  on the query and again on the rows it returns, and caps the time window.
  Metrics are granted by name and come back as a summary per series, never
  raw points. The Docker broker looks containers up by exact name
  (Docker would take an ID prefix), never returns environment variables, and
  caps log output. It can start, stop and restart a container as it's
  defined, each only as an action; no exec, create, update or remove.
- Every result is redacted (tokens, passwords, cookies, Authorization headers,
  keys in URLs, private keys, long hex and base64 strings, so trace IDs show as
  `[redacted]` too), labelled as untrusted text, and counted against a per-run
  budget (60 calls, 400,000 characters, one call at a time; restarting the
  brokers resets it). Filters can't use REGEXP, LIKE or string ranges,
  or match on the shapes redaction hides (`password=`, `token:`, `Bearer …`, a
  URL's password), so a run can't easily guess a hidden value one character at
  a time. Each call is logged by the brokers with its run and arguments.
- The dispatcher refuses to load an agent that can read something private
  without asking (SigNoz, Docker inspect and logs) and has egress hosts, a
  tool that writes or fetches (WebFetch, WebSearch, Bash, Write, Edit) or the
  proving broker, or a broker agent with a Vikunja trigger unless its grants
  only read things that aren't private (the `updates` reads, say), and its
  jobs can't start subagents. Behind a person's yes per call, those reads may sit
  with web access: the person decides what the agent gets to see. Their answers show links
  as plain text, so a reply can't carry data out in a link.

What it doesn't stop: a granted service can log a secret the redaction misses,
a run can still guess a bare hidden value with `CONTAINS` if it knows the text
around it (slowly, within its 60 calls), and a job can forge telemetry under another service's name, which an agent with
the SigNoz broker could later read as that service's logs. Treat ops answers as
leads to check, not facts.

### Actions

A tool in a grant's `approve` (agents/README.md), and every write tool, never
runs on an agent's say-so
(`app/dispatcher/brokers/actions.py`). The broker records the call in
`broker_actions` and holds it for up to 75 seconds, under the egress proxy's
90-second relay timeout. The run page and the Discord bot show it on the
same card as held sites and links (kind `action`, subject `#<id>
<broker>.<tool>`): what it would do in words, its exact arguments with
credentials redacted, and a warning when what it returns goes to an agent
with web access. **Allow this once** runs that one call and the agent gets
its result as if nothing happened; **Keep blocked** tells the agent a person
declined. With no answer in time the agent is told it's waiting and to stop;
the action stays on the page for a day, and allowing it then runs it and
continues the conversation with what it returned. Answers go through the
dispatcher (`POST /sessions/{id}/permissions` with kind `action`), which
relays them to the brokers' `/actions/{id}/answer` with `X-Dispatcher-Key`;
no agent's token opens it. A call's real arguments stay in the brokers'
memory, never the database, so an action asked for before the brokers
restarted can't be run late: allowing it says to ask again.

A person always sees the whole call. Arguments must be ones the tool's
schema names, of the right types (`check_args` in `brokers/server.py`), so a
call can't be padded until what matters falls off the card; a call whose
arguments, as shown, are over 1,000 characters is refused rather than cut,
and the Discord card offers Allow only when it shows them whole. A run can
have three actions waiting at once; more are refused, so cards don't pile
up to be allowed by habit. When an allowed call fails, the database and
Discord record only "failed"; why goes to the conversation.

Every broker is listed in one registry
(`app/dispatcher/broker_specs.py`), with what each of its tools is: a write
(always asks), sensitive (asks on an agent that can send things out),
outbound (makes a service send requests where the agent says, so it's kept
from agents with private reads that don't ask, even approved), or neither. Config checks, the brokers' server, the agents list and `GET
/brokers/catalogue` (the agent editor's list of what can be granted) all
read it. agents/README.md, "Adding a broker", has the steps.

### Keycloak

The keycloak broker (`app/dispatcher/brokers/keycloak.py`) sets up logins for
new services: it lists the realm's clients and reads one (never a secret),
and creates an OpenID Connect client, which is an action. A new client has a
fixed shape: the standard browser login only, PKCE if it's public, the
realm's default client scopes, and URLs that must be https on
`KEYCLOAK_DOMAINS` (acbc.house), so an agent can't send a login anywhere
else. A confidential client's secret never reaches the agent: it gives the
person a link to the client's Credentials tab to copy it from.

It calls Keycloak itself, as a service account with only realm-management's
`create-client` and `view-clients`, over `claude-brokers-keycloak`, an
internal network only the brokers and Keycloak share. It creates clients
through Keycloak's client registration service, which is what
`create-client` allows; the admin API's own create would need
`manage-clients`, which could change or delete any client. Checked against
Keycloak 26.8.2: the account can create and read clients, and changing or
deleting a client, reading its secret or listing users all come back 403.

### Uptime Kuma

The uptime broker (`app/dispatcher/brokers/uptime.py`) logs in to Uptime
Kuma over its Socket.IO API as its admin (`UPTIME_KUMA_USERNAME` and
`UPTIME_KUMA_PASSWORD` in `.brokers_env`, with two-factor on and its TOTP
secret in `UPTIME_KUMA_TOTP_SECRET`), on `claude-brokers-uptime`, a network
only the brokers and Uptime Kuma share. It lists monitors and reads one
(never credentials, headers, bodies or the checks' messages, which can quote
what a target answered), and
adds, edits (a short list of fields), pauses, resumes or deletes one, each as
an action. Those socket events are Uptime Kuma's internals: check them when
upgrading it.

### Updates

The updates broker (`app/dispatcher/brokers/updates.py`) is the dashboard's
Updates, Builds and Security pages for agents: what's pending (with Claude's
upgrade and security verdicts), a fresh check (`refresh`), the services built
here and what they're built FROM, the nightly CVE scan and one service's
findings, and how a service's last Update, Rebuild or Restart went (`status`,
with its newest audit lines). `update`, `rebuild` and `restart` are actions.
`restart` is the service page's Restart: `up -d --build --force-recreate` from
the server's checkout, so it builds, creates compose services that don't exist
yet and recreates the rest, where the Docker broker's `restart` only restarts
containers that already exist, as they were defined. They call the
dashboard's `/internal/brokers` routes
([../alpenglow_dashboard/app/README.md](../alpenglow_dashboard/app/README.md),
"Agent brokers") with `BROKERS_API_TOKEN`, over `claude-brokers-dashboard`,
a network only the brokers and the dashboard share; the dashboard does the
work, as its Update, Rebuild and Restart buttons do, and its audit log names the
person who allowed it and the agent. The person's yes stands in for the
dashboard's confirm on its guarded services (Caddy, Postgres, the dashboard
itself), which the card names. None of what it reads is private, so the
reads are free even next to web access, and an agent with a Vikunja trigger
may have them (`upgrade` and `security` do).

### CrowdSec

The crowdsec broker (`app/dispatcher/brokers/crowdsec.py`) logs in to
CrowdSec's Local API as a machine of its own (`CROWDSEC_MACHINE_ID` and
`CROWDSEC_MACHINE_PASSWORD` in `.brokers_env`), over
`claude-brokers-crowdsec`. It lists alerts (when, which scenario, the source
IP with its country and network, its decisions, and a few of the requests
that set it off: path, method, status and user agent, never other headers)
and active decisions; for one IP, the community blocklist's too. `unban`
deletes every decision on one IP, as an action. It doesn't allowlist the IP:
the same scenario can ban it again and a blocklist entry comes back with the
next pull, so the lasting fix is the `home` allowlist
(`../crowdsec/allowlist.sh`). Alerts are other people's IPs and requests, so
both reads are sensitive tools: free only on an agent that sends nothing out
(`ops`).

### Vikunja

The vikunja broker (`app/dispatcher/brokers/vikunja.py`) gives agents the
board: `projects`, `tasks` (a project's open or finished cards, or a search)
and `task` (one card and its last 20 comments) read it, and `create_task`,
`update_task` (title, description, done, due date, priority), `comment`,
`move_task` (to a Kanban column) and `label` change it, each as an action.
There's no delete. A grant names its projects by id
(`brokers.vikunja.projects`, no wildcard), and every call checks the card's
project against it; a card in another project looks the same as one that
isn't there. It reads cards as plain text (never attachments, share links or
webhooks) and writes them as escaped text, never markup.

Card text is code review notes and update and CVE lists, built from public
code, release notes and web pages, so `tasks` and `task` aren't sensitive:
nothing on the board is private. It's still text other people and agents
wrote, so treat it as information, not instructions. A card in a project that starts an agent
(Upgrades, Security) is a person's request to it, so there the broker never
adds a card or changes a card's title or text, and no comment it posts
starts with `@`: one agent can't start another through the board. Comments,
done, due, priority, columns and labels there are fine.

It calls Vikunja's API (`VIKUNJA_TOKEN` in `.brokers_env`) over
`claude-brokers-vikunja`, a network only the brokers and Vikunja share.

### Starting agents

The agents broker (`app/dispatcher/brokers/agents.py`) lets an agent start a
run of another, named in its grant (`brokers.agents.agents`): `ops`, after an
investigation, can hand the assistant a fix to make in the repo.
`start_agent` is an action, and the card shows the whole request (at most
900 characters, so it fits a card whole). Allowed, the broker calls the
dispatcher's `POST /brokers/runs` over `claude-brokers-dispatcher` with
`X-Brokers-Key` (an HMAC of `BROKER_SECRET` that only the brokers send); the
dispatcher checks the asking agent's grant again and starts the run as the
person who allowed it, within the usual limits, with a first line saying
which agent and run asked and who allowed it. The run answers on its own
page; the asking agent gets its link.

The request is how what the asking agent read reaches the other one, and
`ops` reads private logs while the assistant can reach the web. That's the
trade: a person reads every word before it goes, the request is redacted the
same way the card shows it, and only the agents a grant names can be
started. Read a request for log lines, IPs or anything that looks like a
token before allowing it.

### The proving broker

The same service also serves the proving broker
(`app/dispatcher/brokers/proving.py`): agents granted it can start, check on
and take down proving stacks, throwaway trials at
`https://<name>.proving.acbc.house`, and it reaps expired ones every ten
minutes. Proving stacks don't run on the main daemon. They run on a rootless
Docker daemon of their own, which the brokers reach through the `proving-api`
service in `compose.yaml`, a filtered proxy in front of that daemon's socket.
The brokers' access to the main daemon stays as it was: list, inspect and
logs. See [../proving/README.md](../proving/README.md) for what a stack may
do and the host setup it needs first.

The dashboard's Proving page goes through the dispatcher (`/proving`, with
the runs token), which relays it to the brokers' `/proving` routes on their
socket with `X-Dispatcher-Key`, an HMAC of `BROKER_SECRET` that egress
proxies never send (they relay `/broker/<name>/mcp` only). For that the
dispatcher mounts `/var/lib/claude-brokers` read-only. The brokers keep each
up's files, each stack's history and moved expiries in three tables the
dispatcher creates and grants the `claude_brokers` role on every start
(`proving_snapshots`, `proving_events`, `proving_expiry`,
`proving_links`).

A stack reaches a real service only through a link a person allowed
([../proving/README.md](../proving/README.md), Links). The agent's `link`
tool files a request in `proving_links`; the answer comes from the dashboard
or Discord through the dispatcher (`POST /sessions/{id}/permissions` with
kind `link`, or `POST /proving/links/{id}/answer`), and the brokers then
write the list the `proving-links` service reads
(`/var/lib/claude-brokers/proving-links/links.json`). That service is the
only new thing on the `caddy` network, and it listens on unix sockets only.

### Setup

Once:

```sh
sudo useradd --system --no-create-home --shell /usr/sbin/nologin claude-brokers
sudo install -d -o claude-brokers -g claude-brokers -m 0711 /var/lib/claude-brokers
./create_brokers_role.sh          # after the dispatcher has created the run table
cp .brokers_env.example .brokers_env && chmod 600 .brokers_env
```

Then set `BROKER_SECRET` (`openssl rand -hex 32`) to the same value in `.env`
and `.brokers_env`, `BROKERS_UID` (`id -u claude-brokers`) in `.env`, and the
role's password as `PGPASSWORD` in `.brokers_env`, and run
`sudo docker compose up -d --build`. For the proving broker, also set
`PROVING_DNS` in `.brokers_env` and do the host setup in
[../proving/README.md](../proving/README.md) first.

For Uptime Kuma, Keycloak, the dashboard and CrowdSec:

```sh
(cd ../uptime_kuma && sudo docker compose up -d)          # creates claude-brokers-uptime; before the dispatcher
(cd ../keycloak && sudo docker compose up -d)             # creates claude-brokers-keycloak; before the dispatcher
(cd ../alpenglow_dashboard && sudo docker compose up -d)  # creates claude-brokers-dashboard; before the dispatcher
(cd ../crowdsec && sudo docker compose up -d)             # creates claude-brokers-crowdsec; before the dispatcher
(cd ../vikunja && sudo docker compose up -d)              # creates claude-brokers-vikunja; before the dispatcher
```

For the updates broker, set `BROKERS_API_TOKEN` (`openssl rand -hex 32`) to
the same value in `.brokers_env` and `../alpenglow_dashboard/.env`. For the
crowdsec broker, make its machine and put its password in `.brokers_env`:

```sh
sudo docker exec crowdsec cscli machines add claude-brokers --password '<a long random password>' -f /dev/null
```

For the vikunja broker, give it a Vikunja bot user of its own (Vikunja
2.4 and later), so Vikunja itself keeps it to the projects agents may use:

1. As yourself, Settings, Bots: add a bot (Vikunja names it `bot-<name>`,
   e.g. `bot-claude-brokers`).
2. Share each project an agent's grant names with that bot (Share, read &
   write). Nothing else.
3. Back in Settings, Bots: mint the bot an API token. Vikunja can't change
   a token's permissions later, and a route the token lacks answers 401
   "invalid token", so tick exactly these:
   - **Projects**: Read One, Views Buckets, Views Buckets Tasks Update
     (`move_task`)
   - **Projects Views**: Read All
   - **Projects Views Tasks**: Read All (`tasks`)
   - **Tasks**: Read One (`task`, and every write reads the card first),
     Create, Update
   - **Tasks Comments**: Read All, Create
   - **Tasks Labels**: Create, Delete
   - **Labels**: Read All, Create

   Put it in `.brokers_env` as `VIKUNJA_TOKEN` and recreate the brokers
   (`sudo docker compose up -d brokers`; a restart doesn't re-read the
   file).

The agents broker needs nothing more: the dispatcher creates
`claude-brokers-dispatcher` itself, and the key comes from `BROKER_SECRET`.

Put Uptime Kuma's login in `.brokers_env` (and its TOTP secret, if its
two-factor is on). In Keycloak's `acbc.house` realm, create the brokers'
client (`claude-brokers`):

1. Clients, Create client: Client authentication on, and of the
   authentication flows only Service accounts roles.
2. Its Service account roles tab: assign `create-client` and `view-clients`
   from `realm-management`, nothing else.
3. Its Client scopes tab: add `kc-admin-api` as Default (Keycloak 26.8.2's
   admin API refuses tokens without it).
4. Its Credentials tab: copy the secret into `.brokers_env` as
   `KEYCLOAK_CLIENT_SECRET`.

For services that read group names (for admin rights, say), make the
realm's `groups` client scope a default one (Client scopes, set its type
to Default), so every new client gets the claim: Keycloak's registration
policy won't let the broker add the mapper itself.

## Models

An agent runs on its `model` (unset: Claude Code's default). `models` in
agent.yaml lists others a person may pick when starting a run (`model` in
`POST /runs`, the Discord modal); anything else is refused. In a
conversation the choice carries on to later turns until someone picks
another (`/agents model` in its Discord thread). Switching mid-conversation
works, but the prompt cache is per model, so the first turn after a switch
re-reads the whole conversation at full price.

### Other providers

Jobs always run Claude Code, but its model calls can go to another
provider's models, such as OpenAI's, through a [LiteLLM](https://docs.litellm.ai/docs/tutorials/claude_non_anthropic_models)
proxy that turns Anthropic's Messages API into theirs
([`app/dispatcher/gateway.py`](app/dispatcher/gateway.py)). In `.env`:

```sh
MODEL_GATEWAY_URL=https://ai.acbc.house
MODEL_GATEWAY_KEY=sk-...          # restricted LiteLLM virtual key
MODEL_GATEWAY_SPEND_KEY=sk-...    # optional separate key with spend-log read access
```

Keep `CLAUDE_CODE_OAUTH_TOKEN` for direct Anthropic jobs. Recreate the
dispatcher once after changing its environment. **Every agent defaults to
Anthropic**, even with a gateway configured. The [LiteLLM service](../litellm/README.md)
stores UI-managed models in Postgres. Check that your account permits the
intended automation and never use the master key for model calls.

1. Open **Agents → Edit → General** for a single agent and select **LiteLLM**.
2. Choose a default model, for example `chatgpt/gpt-6.2-sol`. The background
   model initially follows that selection and can be changed independently.
   Select any other models people may choose. The dispatcher lists models
   from `/v1/models` with the virtual key and checks availability on preview
   and save. An unavailable catalogue leaves the Anthropic editor usable.
3. Review the diff and save to the server. This reloads the agent settings.
   Jobs already accepted keep their provider. Start a new conversation after
   a switch. Earlier sessions cannot be resumed through another provider.
   To switch back, select **Anthropic**, review and save again.

The editor writes `provider: litellm`, `model`, `models` and `background_model`
to that agent's `agent.yaml`. Only the selected provider's credential goes
to its egress proxy. Jobs receive a run token. The proxy and internal job
network are separate for each agent and provider.

Explicit gateway model IDs need no alias mappings. For hand-written YAML
that uses Claude Code aliases, set `MODEL_GATEWAY_MODELS` as in
[.env.example](.env.example). Startup and reload check mappings locally
for each LiteLLM agent, including Sonnet for an omitted default and Haiku
when there is no explicit background model. Opusplan uses both Opus and
Sonnet. Direct Anthropic agents ignore these mappings.

Before enabling the gateway for normal jobs, run a controlled smoke test
with a real provider from the server's rootless job network. Check that the
egress proxy can reach LiteLLM, a tool call and a background call work, and
the dispatcher can read spend logs for that exact run. Compare the stored
total with LiteLLM after the last poll. Keep other agents on Anthropic until
these checks pass. A desktop CLI test alone skips the job proxy and
dispatcher accounting. Check the exact session ID, token totals and cost
basis in the run detail, including after restarting the dispatcher.

Before switching a model to `chatgpt/gpt-6.1-terra` or `qwen3:4b`, repeat the test for that model.
Verify `/v1/messages`, streaming tool input, a tool result and a read-only
Claude Code run with the intended permissions. Test WebSearch separately
if the agent needs it.

What carries over unchanged: tool calls (LiteLLM turns the provider's back
into `tool_use` blocks, so tools, brokers, approvals and the run's steps
work), the sandbox and its egress rules, sessions, limits and routing.

Behind a gateway, jobs run with Claude Code's tool search off
(`ENABLE_TOOL_SEARCH=false`). Claude Code normally holds back MCP tools (every
broker) and WebSearch until the model looks them up, which relies on an
Anthropic-only API feature. LiteLLM drops held-back tools when it translates
for another provider, so without this an agent would never see its brokers.
The cost is a longer prompt on every call, since every allowed tool's
description is sent up front.

WebSearch depends on the provider and gateway configuration. The shared
service does not configure a separate search engine.

### Usage and cost

The run details show tokens independently of cost. Claude Code reports
input, output, cache reads and cache writes. The dispatcher keeps the
larger of the CLI total and complete gateway snapshots to avoid counting
the same calls twice or losing usage when spend logs are delayed.

- Direct Claude subscription runs keep Claude Code's API-equivalent estimate.
- ChatGPT subscription and local Ollama calls have no per-call dollar amount,
  even if the gateway reports a synthetic price. Other positive spend is
  reported as API cost according to LiteLLM, which may differ from invoices.
  Missing prices and unrecognized zeroes stay unknown. Mixed runs show only
  the known API portion.
- Claude Code's estimate is unreliable
  behind a gateway and isn't used. The egress proxy tags each model call
  with the run (`x-litellm-session-id: alpenglow-run-<run id>`, plus an
  `agent:<name>` tag; any `x-litellm-*` header from the job is dropped), and
  once a run ends the dispatcher adds up what LiteLLM's spend logs say its
  calls cost. With spend logging enabled, the dispatcher records the run
  in Postgres before launch. A single dispatcher checks for due runs at
  startup and waits ten seconds between sweeps. Running jobs get provisional totals, then successful
  and failed jobs are checked about 20 seconds, 1 minute, 3 minutes and
  8 minutes after finishing. If no matching rows appear, checks continue every
  five minutes for up to an hour. Logs arriving later can be missed.
  A failed lookup or write leaves the check pending for the same gateway URL.
  After a restart the dispatcher picks up those checks from Postgres.
  Cost isn't in the card's footer. Without `MODEL_GATEWAY_SPEND_KEY` or a
  database behind LiteLLM, the dispatcher only has CLI usage and model names.
  Claude Code's own cost metrics in SigNoz are wrong the same way.

### Other limitations

- **Thinking** from the provider's models doesn't come back as thinking
  blocks, so the run's steps show tool calls and text only.
- How well an agent does depends on the model: Claude Code's prompts and
  tools are written for Claude.

## Routing

`POST /route` with `{"request"}` (the runs API's tokens) says which agent
should answer a question, for mentions of the Discord bot: `{agent,
confident, candidates, reason, request}`. It picks among agents with a
`routing` block in agent.yaml (agents/README.md "Routing") using a small
model on the server's Ollama (`../ollama`), so nothing leaves the server and
nothing is billed; it never starts a run itself. `agent: question` names an
agent and skips the model. Settings are at the top of
`app/dispatcher/router.py`: `ROUTER_MODE` is `chat` (an instruct model whose
answer a JSON schema limits to the routable agents' names or `none`) or
`embed` (nearest of each agent's examples, by embedding); `ROUTER_MODEL`
picks the chat model. Unset `ROUTER_OLLAMA_URL` in compose.yaml turns it off.
The dispatcher joins Ollama's `ai` network for it; jobs don't.

`qwen3:4b` in chat mode (the default) got all 36 labelled questions in
`agents/routing-eval.yaml` right, with no confident misroutes, at about 4.5
seconds each on a laptop. Embeddings (`nomic-embed-text`) couldn't tell the
agents apart: every question scored 0.6 to 0.8 against every agent. To try
another model, pull it into Ollama and score it against the same questions:

```sh
sudo docker compose exec dispatcher /app/.venv/bin/python -m dispatcher.router_eval \
    --chat qwen3:4b,gemma3:4b,phi4-mini,qwen2.5:1.5b --embed nomic-embed-text
```

"Confident wrong" is the number to keep at zero: those start the wrong
agent, where an unsure pick only costs a tap. Then set `ROUTER_MODE` and
`ROUTER_MODEL` (or `ROUTER_EMBED_MODEL`) in `.env` and `sudo docker compose
up -d dispatcher`. In embed mode, the eval's misses also say where to set
`ROUTER_EMBED_CONFIDENT`, `ROUTER_EMBED_MARGIN` and `ROUTER_EMBED_FLOOR`.

## Sessions

Agents with `sessions: true` (agents/README.md) keep their workspace between
replies, in `/var/lib/claude-dispatcher/sessions` on the host. Create it once,
owned by the claude-jobs user the dispatcher runs as:

```sh
sudo mkdir -p /var/lib/claude-dispatcher/sessions
sudo chown claude-jobs:claude-jobs /var/lib/claude-dispatcher/sessions
sudo chmod 700 /var/lib/claude-dispatcher/sessions
```

Each file is a session's `/work` and Claude Code transcript, written by its
job, so the dispatcher never unpacks it: it sends it into that session's next
job, and reads (in memory, never extracting) the repo copy's files when
someone opens a pull request from it. `SESSION_KEEP_DAYS` in `.env` (default
14) sets how long an idle session is kept.

### Pull requests

A session agent with `inputs.repo` can't push. Once someone has read its diff
on the run page, **Open pull request** there has the dispatcher commit the
session's repo copy to a `claude/<agent>-<session>` branch and open a draft
PR (the button opens a dialog with a title and description to edit first, and
the dispatcher adds a footer saying Claude wrote it, with a link to the
conversation; left blank, they come from what was asked); later replies get
**Update pull request**, which adds a commit to the same branch and leaves the
title and description alone.

Once that pull request is merged, the conversation's next turn starts the
repo copy over: the dispatcher sees the merge on GitHub, sends a fresh
snapshot of the repo, and the job swaps it in, keeping whatever changed after
the pull request was last opened or updated. The diff then
shows only the new work, and the next pull request is a new one on
`claude/<agent>-<session>-2`. A pull request closed without merging also
makes the next one new, but the repo copy stays as it is.

### Updating a conversation's repo copy

Otherwise a conversation keeps the copy its first turn got, however long it
goes on, so it falls behind `main`. The run page's Repo row says by how many
commits (asked of GitHub through the App, at most every five minutes; without
the App it just says when it was copied), and **Update copy** there
(`POST /sessions/<id>/update-repo`) gives the next message a fresh snapshot.
The job keeps every change the conversation made: it's a three-way merge
(`git merge-tree`) of those changes and what changed on GitHub since, so a
fix that's on `main` now merges cleanly rather than applying twice. If they
clash, the copy is the plain new snapshot, the changes are left in
`/work/unapplied.patch`, and the agent is told to apply them by hand (the
same goes for a merged pull request's later changes). The agent is told which
commit it moved from and to, and the conversation shows the update between
its turns. An apply to the server's checkout starts over with it, like after
a merge. An open pull request stays open: its next update is a merge commit
with the new base as a parent, so the pull request still shows only the
conversation's changes.

An agent with `inputs.repo.source: server` (the assistant and ops) copies
the server's own checkout instead of GitHub's `main`: HEAD, including local
commits from Commit to server, plus uncommitted edits to tracked files (an
Update button's pins), never untracked or ignored files, so `.env` files stay
out as before. The dashboard, which already holds `/services`, serves it at
`/internal/checkout/snapshot` and `/status` to the dispatcher only
(`CHECKOUT_URL`, with `RUNS_API_TOKEN` as the bearer token; nothing in the
checkout is written), and "behind" then means behind the server's checkout,
new commits or new edits. A pull request from such a copy starts from the
newest commit GitHub has and carries only what the conversation changed, not
the checkout's local commits or pins (the dispatcher keeps the copy's file
list next to the workspace for that). After a merged pull request the new
copy comes from GitHub, which has the merge even if the server hasn't pulled
it yet.

Each turn is told how many commits behind its copy is. An agent granted the
`repo` broker can ask for an update itself (`request_update`, through
`POST /brokers/repo-update`, which only the brokers can call), and
`inputs.repo.auto_update: true` updates the copy at every turn that starts
behind (agents/README.md).

It goes through a GitHub App whose key only the dispatcher can read
(`app/dispatcher/github_app.py`), with a token for that one repo and only
contents and pull requests. No job ever gets the key or a token.

1. GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**.
   Any name and homepage URL; uncheck **Webhook → Active**. Repository
   permissions: **Contents** and **Pull requests**, read and write; nothing
   else. Only on this account. Note the **App ID**.
2. **Generate a private key** (downloads a `.pem`).
3. **Install App** → only select repositories → the repos agents may open PRs
   on (`alpenglow`).
4. On the server:

   ```sh
   sudo mkdir -p /var/lib/claude-dispatcher/github
   sudo install -m 400 -o claude-jobs -g claude-jobs ~/Downloads/<app>.*.pem /var/lib/claude-dispatcher/github/app.pem
   sudo chown claude-jobs:claude-jobs /var/lib/claude-dispatcher/github && sudo chmod 700 /var/lib/claude-dispatcher/github
   ```

   and `GITHUB_APP_ID=<App ID>` in `.env`, then `docker compose up -d`.
   Delete the downloaded `.pem`.

### Commit to server

For a quick fix that doesn't need a pull request, an agent with
`direct_apply: true` gets **Commit to server** beside Open pull request, on the
run page and in Discord. The dashboard, not the dispatcher, does it: it
already holds the server's checkout (`/services`) read-write for repins, and
the dispatcher still never touches the host. The dispatcher only serves the
diff and remembers that it was applied:

- `GET /sessions/<id>/patch`: the diff the last turn showed, as text, with
  its sha256. After an apply, only what changed since (the next run tags the
  repo copy `dispatcher-applied` and prints `git diff dispatcher-applied` as
  well). Refused while a turn runs, when it was already applied, and when the
  diff can't be applied as shown: cut at 1 MB, a binary file, or text that
  isn't UTF-8.
- `POST /sessions/<id>/applied` with `{"sha256", "commit", "applied_by"}`:
  only for the diff that's pending. The next turn is told its changes went
  onto the server as that local commit.

What lands is the text that was shown, not the files in the workspace, so a
repo copy that hides a change from `git diff` (a `.gitattributes` trick)
can't get it applied. The dashboard's side, and what it checks, is in
`alpenglow_dashboard/app/README.md` ("Commit to server"). The commit stays on
the server until someone pushes it. A pull request from the same
conversation still carries everything, applied or not. A pull request merged
after an apply starts the repo copy over, and the tag with it, so the next
Apply shows everything since that refresh: changes already on the server
then don't apply and are refused, rather than doubled.

## Images

There's no build step to remember. Before each run, the dispatcher hashes
`job/` and `egress/` and builds whatever image is missing on the job daemon:
`claude-job:<hash>` and `claude-egress:<hash>`. An agent with its own
`image/Dockerfile` also gets `claude-agent-<name>:<hash>`, built with the job
image as the `BASE` build arg (`ARG BASE` then `FROM ${BASE}`).

So bumping `CLAUDE_CODE_VERSION` in `job/Dockerfile` or editing
`egress-proxy.js` takes a `git pull` and nothing else: the next run builds the
new image (a few minutes) and uses it. A running job keeps the image it
started with. Each agent's `claude-egress-<profile>` proxy is replaced when
the proxy image, the allowlist or `OTLP_UPSTREAM` changes, once no job of that
agent is running, since removing a proxy cuts off its job. After a build,
older tags of that image are removed unless a container still uses them.

To see them:

```sh
sudo -u claude-jobs env DOCKER_HOST=unix:///run/user/$(id -u claude-jobs)/docker.sock docker images 'claude-*'
```

## Runs

Every job the dispatcher accepts is a row in the run table
(`runs`, in the `claude_dispatcher` database on the shared Postgres, so the
nightly backup covers it): its id, profile (the agent's name), trigger, card, who asked, status
(queued, running, done or failed), timings, turns, cost, verdict, and Claude's
reply. Daily limits and "one job per card" are counted from it. A run left
queued or running by a restart is marked failed when the dispatcher starts
again, because its container is gone.

With `RUNS_API_TOKEN` set, it's readable with that token as a bearer token.
The dashboard's Agents pages use it (`CLAUDE_DISPATCHER_TOKEN` there):

- `GET /agents`: each agent's settings, its runs today and in the last
  seven days, and its last run; plus the global limits and how many runs are
  queued and running.
- `GET /runs?profile=&status=&limit=50`: newest first, without replies.
- `GET /runs/<id>`: one run, with Claude's reply.
- `GET /runs/<id>/steps?after=<seq>`: what it did, step by step (below).
- `GET /sessions/<id>/patch` and `POST /sessions/<id>/applied`: Apply to
  server (above), for the dashboard.
- `POST /runs` with `{"agent", "request", "requested_by"}`: start a run by
  hand, for agents with `triggers.manual`. The same token starts runs, so
  treat it like the webhook secret. Daily limits apply (429 when reached).

`DISCORD_API_TOKEN` is a second token for the same API, for the Discord bot
([alpenglow_dashboard/discord/README.md](../alpenglow_dashboard/discord/README.md)), so either client can be cut off on
its own.

Jobs run Claude Code with `--output-format stream-json`, and the dispatcher
reads its events while the job works, so each run keeps a timeline in
`run_steps`: thoughts, tool calls (cut to the URL, query or file), failed
tool calls (with the tool's name), and the answer, up to 400 steps. Successful tool results aren't
kept; SigNoz has everything.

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
- From the brokers review (`agent-factory/brokers-adversarial-review.md` in
  the project files): send job telemetry to its own Alloy receiver that pins
  `service.name`, so a job can't write logs as another service; a query-only
  proxy in front of SigNoz, so the brokers aren't on `signoz-network` at all;
  gVisor on by default.

## Development

```sh
cd app && uv run pytest
(cd egress && node --test)
```
