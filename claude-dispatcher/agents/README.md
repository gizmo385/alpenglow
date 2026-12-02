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
like any other code. Restart the dispatcher after changing `agent.yaml` or
`prompt.md` (`sudo docker compose restart dispatcher`). Image changes need
nothing: the dispatcher builds images itself (see ../README.md).

## agent.yaml

```yaml
description: One line, shown to Claude and in the dashboard.
tools: [WebSearch, WebFetch, Read]  # claude --allowedTools; anything else is refused
egress:                              # hosts beyond api.anthropic.com; a name allows its subdomains
  - github.com
model: sonnet                        # optional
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

brokers: []                          # credential brokers; not built yet, must stay empty
```

Unknown keys are an error, so a typo can't silently drop a limit.

A manual run gets the request typed into the dashboard instead of a card, and
its answer stays on the run's page. Both kinds count towards the same limits.

The Vikunja trigger turns a card (title, description, recent comments and the
`@claude` request) into the prompt. The Vikunja output posts the reply as a
comment, moves the card between `buckets`, and labels its verdict: green, amber,
red in list order for three verdicts, or green, blue, amber, red for four.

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
