# Agents

One folder per agent. The folder name is the agent's name, which is also its
`profile` in the run table, on telemetry and in container names.

```
agents/
  defaults.yaml        limits and runtime every agent starts from
  <name>/
    agent.yaml         what it may do, what starts it, where its answer goes
    prompt.md          its instructions (appended to Claude Code's system prompt)
    image/Dockerfile   optional: extra tools, built FROM the shared job image
```

Every change here is a change to what Claude may do, so it goes through review
like any other code. The dashboard's agent editor (Agents, then Edit) is one
way in: it edits `agent.yaml` and `prompt.md` as a form, shows the permissions
a change adds and removes and its diff, and then commits it on the server or
opens a pull request (the dashboard's README, "Agent editor"). Either way the
dispatcher's own loader checks the result first. After a commit on the
server, the dashboard calls `POST /agents/reload`, which reloads this folder
in the dispatcher and its brokers without a restart (and changes nothing if
it doesn't load). After editing by hand, call it the same way or restart the
dispatcher (`sudo docker compose restart dispatcher`). Image changes need
nothing: the dispatcher builds images itself (see ../README.md).

An agent with a repo copy can change these files in its copy too. Apply to
server refuses a diff that touches `agents/`: a change to an agent's
`agent.yaml` or `prompt.md` opens in the agent editor from the Apply dialog,
with the permissions it adds; anything else here (and the rest of
`claude-dispatcher/`) goes through a pull request.

## agent.yaml

Agents default to Anthropic. To switch one agent, use the dashboard editor
or set `provider: litellm` with explicit `model`, `background_model` and
optional `models` from the virtual key's catalogue. See
[Other providers](../README.md#other-providers) before enabling it.

```yaml
description: One line, shown to Claude and in the dashboard.
tools: [WebSearch, WebFetch, Read]  # claude --allowedTools; anything else is refused
egress:                              # hosts beyond api.anthropic.com; a name allows its subdomains
  - github.com
model: sonnet                        # optional
models: [sonnet, opus, haiku]        # optional: others a person may pick per run or conversation
limits:                              # on top of defaults.yaml
  max_turns: 30
  timeout_minutes: 20
  memory: 2g
  cpus: 1
  runs_per_day: 10                   # counted from midnight UTC; unset = only the global limit
  max_concurrent: 1
runtime: runsc                       # optional, overrides defaults.yaml

triggers:
  vikunja:
    projects: [5]                    # Vikunja project ids; a card's project picks its agent
    users: [chris@acbc.house]        # who may start it; empty = anyone on the project
  manual: true                       # the dashboard's Run button (admins only); default false

output:
  vikunja:
    buckets: {working: Assessing, replied: Done}  # Kanban columns while running / once replied
    verdicts: [Easy, Needs care, Hold]            # "Verdict: X" in the reply becomes a label

inputs:
  repo:                              # a copy of a public GitHub repo in /work/repo
    name: gizmo385/alpenglow
    ref: main                        # optional: branch, tag or commit; default branch if unset
    paths: [postgres/, vikunja/]     # optional: only these folders
    auto_update: true                # optional: a conversation's copy is updated at any turn it's behind
    source: server                   # optional: the server's checkout (with pending pins), not GitHub; no ref

brokers:                             # credential brokers (../README.md#brokers); omit or [] for none
  signoz:
    allow: [services, logs, traces]  # which tools it may call; required
    services: [immich, "caddy*"]     # required; "*" = all but the sensitive ones
    # metrics: ["container.*"]       # with metric_names or metrics in allow: which metrics
    max_hours: 24                    # how far back one query may reach
  docker:
    allow: [containers, logs]        # of containers, inspect, logs, start, stop, restart; required
    containers: ["immich*"]          # required; same "*" rule
    log_lines: 300                   # the most lines one call returns
    # approve: [restart]             # tools that wait for a person on each call (Actions below);
                                     # start, stop and restart must be listed
  # uptime:                          # Uptime Kuma's monitors
  #   allow: [monitors, monitor, add_monitor, edit_monitor, pause_monitor, resume_monitor, delete_monitor]
  #   approve: [add_monitor, edit_monitor, pause_monitor, resume_monitor, delete_monitor]  # every write
  # keycloak:                        # Keycloak's clients, for new services' logins
  #   allow: [clients, client, create_client]
  #   approve: [create_client]       # a write: must be listed
  # updates:                         # the dashboard's Updates, Builds and Security pages
  #   allow: [updates, refresh, builds, security, findings, status, update, rebuild, restart]
  #   approve: [update, rebuild, restart]  # writes: must be listed
  # crowdsec:                        # alerts and bans; the reads are sensitive
  #   allow: [alerts, decisions, unban]
  #   approve: [unban]               # a write: must be listed
  # vikunja:                         # cards on the board; the reads aren't private
  #   allow: [projects, tasks, task, create_task, update_task, comment, move_task, label]
  #   projects: [7]                  # required: Vikunja project ids, no wildcard
  #   approve: [create_task, update_task, comment, move_task, label]  # writes: must be listed
  # repo:                            # ask for a newer repo copy at the next turn (sessions with inputs.repo)
  #   allow: [request_update]
  # agents:                          # start a run of another agent
  #   allow: [agents, start_agent]
  #   agents: [assistant]            # which; each needs triggers.manual
  #   approve: [start_agent]         # a write: must be listed
  # proving:                         # proving stacks; not with signoz or docker (see Brokers)
  #   allow: [up, ps, logs, restart, down]
  #   max_stacks: 3                  # how many it may have at once (1-10)
  #   ttl_days: 7                    # how long a stack lives after its last up (1-30)

sessions: true                       # dashboard runs can be replied to (needs triggers.manual)
direct_apply: true                   # Commit to server on its diff (needs sessions and inputs.repo)

routing:                             # mentions of the Discord bot may go to it (needs triggers.manual)
  when: What kind of request it's for, in a sentence or two.
  examples: ["why did immich restart?"]  # up to 20 requests it should get
```

Unknown keys are an error, so a typo can't silently drop a limit.

A manual run gets the request typed into the dashboard instead of a card, and
its answer stays on the run's page. Both kinds count towards the same limits.

The Vikunja trigger turns a card (title, description, recent comments and the
`@claude` request) into the prompt. The Vikunja output posts the reply as a
comment, moves the card between `buckets`, and labels its verdict: green, amber,
red in list order for three verdicts, or green, blue, amber, red for four.

## Routing

With a `routing` block, a question someone asks by mentioning the Discord bot
can go to this agent: the dispatcher's router (`app/dispatcher/router.py`)
picks among the agents that have one, with a small model on the server's
Ollama. `when` and `examples` are all it knows about each agent, so write
them to tell this one apart from the others ("only looks; changes nothing",
"not for upgrades"). The router only picks; the run starts like a Run button
press, as whoever asked, with every limit. `routing-eval.yaml` holds labelled
questions for scoring router models against these blocks
(`python -m dispatcher.router_eval`, ../README.md "Routing"): run it again
after changing a block.

## Brokers

`brokers:` gives an agent tools for things it can't reach itself: `signoz`,
`docker`, `uptime`, `keycloak`, `updates`, `crowdsec`, `vikunja`, `agents` and `proving`
(below). Each grant says three
things:

- **which tools** (`allow`): SigNoz has `services` (which services logged in a
  window, with counts), `logs`, `traces`, `metric_names` and `metrics` (one
  metric summarised over a window: min, avg, max and when, last, and a short
  series per group); Docker has `containers` (list),
  `inspect` (state, health, restarts, image, mounts; never the environment),
  `logs`, and `start`, `stop` and `restart`; Uptime Kuma has `monitors`,
  `monitor`, and `add_monitor`, `edit_monitor`, `pause_monitor`,
  `resume_monitor` and `delete_monitor`; Keycloak has `clients`, `client`
  and `create_client`; updates has `updates`, `refresh`, `builds`,
  `security`, `findings`, `status`, and `update`, `rebuild` and `restart`; CrowdSec has
  `alerts`, `decisions` and `unban`; vikunja has `projects`, `tasks`,
  `task`, and `create_task`, `update_task`, `comment`, `move_task` and
  `label`; agents has `agents` and `start_agent`; repo has `request_update`. Tools left out aren't listed to the agent, are refused by the
  broker, and aren't in the job's allowed tools.
- **on what** (`services` or `containers`, `projects` for Vikunja, and `metrics` for metric names:
  host, Caddy and Pi-hole metrics have no service, so they're granted by name.
  A metric series labelled with a sensitive service or container is still
  left out unless `services` names it).
- **how much**: `max_hours` caps how far back a SigNoz query reaches, and
  `log_lines` caps how many lines one Docker call returns.

The tools that change something (`docker` start, stop and restart, the
`uptime` writes, `keycloak` create_client, `updates` update, rebuild and restart,
`crowdsec` unban, the `vikunja` writes and `agents` start_agent) are always actions: every call
waits for a person (below). `agents` also says which agents it may start
(`agents: [assistant]`), and each must have `triggers.manual`.
There's no exec, create or remove in the Docker broker. `"*"` covers
everything except the sensitive services and containers in
`app/dispatcher/brokers/policy.py` (Claude Code sessions, the dispatcher,
Keycloak, the oauth2-proxies, sudo, sshd, Postgres, docker-proxy and so on),
which have to be named one by one.

An agent with brokers reads text anyone can write (access logs, SSH
usernames, another service's output), so build it as if it's always
prompt-injected. A *sensitive* tool returns something private: all of
SigNoz, Docker `inspect` and `logs`, CrowdSec `alerts` and `decisions` (`config.SENSITIVE_TOOLS`). An agent that can call one without asking may
have no way to send what it reads anywhere but its answer: no web tools, no
`egress`, no proving. The dispatcher enforces this when it loads the agent:
`tools` must be set (the default includes WebSearch) and may not include
WebFetch, WebSearch, Bash, Write or Edit, and there can't be `egress`. No
broker agent may have a Vikunja trigger, unless all its grants do is read
things that aren't private (no write, sensitive or outbound tool, no
`approve`, no proving: `Brokers.plain_reads`), since a card can then only
steer it into reading what it may read anyway. `upgrade` and `security` read
`updates` that way. `ops` is the example of the rest.

Behind a person's yes on each call (`approve`), a sensitive tool may sit with
web access and write tools: the person sees each call before it runs and
decides what the agent reads.

### Actions

A tool listed in a grant's `approve` waits for a person on every call
(`app/dispatcher/brokers/actions.py`): the run page and the Discord bot show
what it would do and its exact arguments, with **Allow this once** and
**Keep blocked**. Allowed while the agent waits (up to 75 seconds), the call
just goes through; kept blocked, the agent is told so. Unanswered, the agent
is told to stop and say what it asked for, and the action waits on the page
for a day; allowing it then runs it and continues the conversation with the
result. Write tools must be listed in `approve`. An agent with `approve` needs `sessions: true`,
since a person answers on the conversation's page.

### Adding a broker

To connect another service, write a broker (`keycloak.py` and `uptime.py`
are examples):

1. `app/dispatcher/brokers/<name>.py` with `tools(Tool, ToolError)`
   returning its tools. Each `Tool` has a name, a description, a JSON schema,
   `run(profile, args) -> str` (raise `ToolError` for a refusal), and
   optionally `describe(args) -> str`, the line a person reads on the
   approval card. `uptime.py` is a small example. Return only what an agent
   needs, never credentials; the server redacts and labels what it returns
   anyway.
2. Its `BrokerSpec` in `app/dispatcher/broker_specs.py` (`NATIVE`): name,
   title, description, what Claude is told about it, and its tools, each
   marked `write` (changes something: always asks), `sensitive` (returns
   something private: asks on an agent that can send things out) and/or
   `outbound` (makes a service send requests where the agent says). Give
   each tool an input schema that names every argument: calls with others
   are refused.
3. Its `tools` function in `MAKERS` in `app/dispatcher/brokers/server.py`.
4. If its grant needs keys beyond `allow` and `approve` (what it covers,
   limits), list them in the spec's `keys`, add a grant dataclass in
   `config.py` and parse it in `_brokers`, as `docker` does. Otherwise its
   grant is a `ToolGrant` and there's nothing to add.
5. Its credentials in `.brokers_env` and, if it needs a network path to the
   service, a network shared by only the brokers and that service
   (`claude-brokers-uptime` is the example).

Config checks, the approval card, the agents list and the agent editor's
catalogue (`GET /brokers/catalogue`) pick it up from the spec.

### Proving

`proving` lets an agent run throwaway trials of a service ("proving stacks")
at `https://<name>.proving.acbc.house` from a compose file:
`up` (start or replace one, from the files it passes), `ps`, `logs`,
`restart` and `down`. It's the one broker that changes things: it only
ever touches proving stacks, and for an agent only the ones that agent
started. Every container's settings are built by the broker, not taken from
the compose file: no host mounts, published ports, privileged mode or added
capabilities can get through. Stacks run on a rootless Docker daemon of
their own, never the main one, and the proving firewall keeps everything
that daemon does off the LAN, the Tailnet and the server itself.
[../../proving/README.md](../../proving/README.md) has the rules and the
host setup.

What the proving broker returns is only about the agent's own trials, so a
proving agent may have web tools, write tools and `egress` (`assistant` has
all three, and its site approvals still work). It can't be combined with a
sensitive tool that needs no approval: starting a stack would be a way to
send out what it read. Like any broker
agent, it can't have a Vikunja trigger.

## Sessions

With `sessions: true`, a run from the dashboard opens a session, and its
page gets a reply box. Each reply is a new run that resumes the same Claude
Code conversation (`--resume`) in the same workspace: the repo copy as the
last run left it, plus anything else it wrote under `/work`. The repo copy
is a git repo from the first run, so the run page shows the change so far as
a diff. `assistant` is the example.

Between runs the workspace is a gzipped tar in the dispatcher's
`SESSIONS_PATH` (at most 64 MB), deleted after `SESSION_KEEP_DAYS` (14)
without a reply; a reply after that starts over and says so. Each reply
counts as a run against the agent's and the global daily limits, and one
session answers one message at a time.

### Approving sites

When a session agent asks its egress proxy for a site that isn't on its
allowlist, the proxy doesn't refuse it at once: it holds the request for up to
a minute and asks. The run page (and the Discord bot) shows the site with
**Allow for this conversation** and **Keep blocked**, and a countdown. Allow
in time and the request simply goes through; the agent never knew. Keep
blocked refuses it at once and isn't asked about again in that conversation.

Nobody answering in time is a refusal, and the proxy then refuses that host
at once for the rest of the run, so a tool's retries don't each wait another
minute. The site stays on the run page; allowing it after the run has ended
(**Allow and continue**) sends a reply saying it's allowed, so the
conversation picks up from there without anyone typing "try again".

Allowing lets that exact host (not its subdomains) through for the rest of
that conversation only. Approvals and blocks live in the run table (who and
when), never in `agent.yaml`: a site every conversation needs belongs in
`egress`, as a reviewed change. The private-address check still applies to
approved sites, and nothing is looked up in DNS until a site is allowed.

While a request is held the tool just sees a slow connection. curl, git,
Python and Node wait out the minute on their own; the job gets
`PIP_DEFAULT_TIMEOUT`, `UV_HTTP_TIMEOUT` and `CLAUDE_CODE_WEBFETCH_SILENCE_MS`
so pip, uv and WebFetch do too (`HOLD_ENV` in jobs.py). The proxy holds at most
16 requests at once.

The runs API: a running run's held sites are its `holds` (`GET /runs/{id}`,
each `{kind, subject, host, state, since, until, by}`, state `waiting`,
`allowed`, `blocked` or `refused`); `POST /sessions/{id}/sites` with `{host,
approved_by, continue?}` allows one, and `POST /sessions/{id}/sites/block`
with `{host, blocked_by}` keeps one blocked.

A site is one *kind* of permission request (`dispatcher/permissions.py`).
Another is `action` (a broker call waiting for a person, Actions above, with
`subject` `"#<id> <broker>.<tool>"`; a run's are `actions` on `GET
/runs/{id}` and `GET /sessions/{id}`). The third is `link`: a proving stack asking to reach one port of a real
service ([../../proving/README.md](../../proving/README.md), Links), with
`subject` `"<stack> -> <container>:<port>"`. Link requests don't time out,
live with the brokers and end with their stack; a run that asked for any has
them as `links` on `GET /runs/{id}` and `GET /sessions/{id}`. Every kind shares the request shape above
(`kind` is `site` and `subject` the host; `host` repeats it for older
readers), one way to answer, `POST /sessions/{id}/permissions` with `{kind,
subject, answer: "allow" | "block", by?, continue?}`, and one list of a
conversation's answers, `permissions` on `GET /sessions/{id}`. The run page
and the Discord bot answer through `/permissions` and show any kind on the
same card. What a kind keeps to itself is where its answers are stored, how
long a request waits and how an answer is enforced. The two `sites`
endpoints do the same as `/permissions` with kind `site`, and stay as the
older spelling.

Approvals are only offered to agents with `sessions: true`, no sensitive
broker tools that need no approval (a site would be a way to send out what
they read; `proving` is fine) and `max_concurrent: 1`
(all of an agent's runs share its proxy, so with two at once one
conversation's approvals would reach the other).

A session agent can't have a Vikunja trigger (yet), since card comments
don't continue a session. It can have brokers (`ops` does): what they
returned stays in the saved transcript and rides along into later replies,
but a broker agent has no egress or write tools, so it can still only reach
the answer on the run page. That transcript sits in `SESSIONS_PATH`, readable
only by the dispatcher, until it expires.

## Repo inputs

With `inputs.repo`, each run gets a fresh copy of that repo in `/work/repo`.
The dispatcher downloads it from GitHub (`codeload.github.com`) when the run
starts, at the ref's current commit, and saves that commit on the run; the
dashboard links it. The job never sees the server's checkout: only committed
files are in the copy, so `.env` files and anything else gitignored aren't.

The copy goes in on the job's stdin, ahead of the prompt, and is unpacked into
`/work`, a tmpfs inside the container, so it disappears with the container and
nothing is written to the server's disk. Only plain files and folders are kept
(no links), owned by the job's user. The copy is capped at 200 MB; `paths`
narrows a big repo. Public repos only for now: a private one needs a token,
which will come with the GitHub broker.

If the download fails, the run fails with the reason rather than running
without the repo.

A session agent's conversation keeps its first turn's copy (with its own
changes) from turn to turn. It gets a newer one after its pull request is
merged, or when someone clicks **Update copy** on the run page, with its
changes merged onto it (README, "Updating a conversation's repo copy"). Each
turn is told how many commits behind its branch the copy is. With the `repo`
broker the agent can ask for a newer copy itself (`request_update`: it lands
at the next turn, and asks no one, since it only changes the agent's own
sandbox), and with `auto_update: true` every turn that starts behind gets
one.

## Egress gateway broker

The optional [egress broker](../../egress-gateway/README.md#optional-dispatcher-broker)
manages web policy for services on the main Docker daemon. This is separate
from the agent's own `egress:` destinations. Assistant uses `services: ["*"]`
through the authenticated dashboard to follow all currently managed services.
It can read service names, policies and destination history freely. Each
site or mode change requires approval. Enrollment and removal are dashboard admin actions.
For a narrower grant, specify exact names and configure the local socket
listener with those names.
