# SigNoz

Self-hosted observability (logs, metrics, traces) at
https://monitoring.acbc.house (Tailnet only). Login is Keycloak, Admin group
only, through `signoz-oauth2-proxy` (`.proxy_env`). SigNoz itself runs with
no login: every request it receives is its root user ("impersonation", set in
compose.yaml; OIDC proper is an Enterprise feature). So SigNoz is kept off the
`caddy` network, and the proxy is the only way in from outside
`signoz-network`. To return to SigNoz's own login, see the comment on
`signoz-signoz-0` in compose.yaml.

## Layout

| Path | What |
|---|---|
| `compose.yaml` | The SigNoz stack (UI/API, ingester, ClickHouse and keeper, two one-shot setup containers) plus oauth2-proxy, the Alloy agent, OBI, host-metrics, node-exporter and docker-stats. |
| `ingester/` | SigNoz OTel Collector config (`ingester.yaml`; SigNoz replaces its pipelines over OpAMP, `opamp.yaml`). |
| `clickhouse/`, `clickhouse-keeper/` | ClickHouse server config (the whole of it, with our CPU trims), its UDF definitions, and the keeper's config. |
| `host-metrics/config.yaml` | OpenTelemetry Collector (host network): hostmetrics for Infrastructure > Hosts. |
| `docker-stats/config.yaml` | OpenTelemetry Collector: per-container stats from the Docker API (via docker-proxy). |
| `alloy/postgres-tables.yaml` | Custom query for Alloy's per-table Postgres exporter. |
| `alloy/config.alloy` | Alloy pipelines: container logs, label-based metric scraping, host/Postgres/Redis exporters, OTLP receiver, service naming. |
| `.alloy_env` | Alloy's secrets (Postgres exporter DSN); see `.alloy_env.example`. |
| `obi/config.yaml` | OpenTelemetry eBPF Instrumentation: traces for every container, no app changes. |
| `obi-network/config.yaml` | A second OBI, on the host network, for network flow metrics only: SMB traffic per device. |

Telemetry lives in Docker volumes under `/var/lib/docker` (not snapshotted;
default retention is 15d logs/traces, 30d metrics, adjustable in Settings).
Dashboards, alerts and users live in the shared Postgres (`signoz` database),
so the regular pg backups cover them.

## Changing SigNoz config or upgrading

SigNoz's images (`signoz/signoz`, `signoz/signoz-otel-collector`, ClickHouse)
are pinned in `/services/versions.yaml` like every other service, so they
show up in the dashboard's Updates and update through it (or `./pin set`).

The stack started as output from SigNoz's
[Foundry](https://github.com/SigNoz/foundry) (v0.3.0) and is maintained by
hand since 2026-11-06, so an upgrade that needs config changes (ingester
pipelines, ClickHouse settings) needs them made here: check the SigNoz
release notes before bumping. Schema migrations need nothing: the
`signoz-telemetrystore-migrator` one-shot runs them on every `up`. Keep the
service and container names as they are; renaming a service orphans its
container, and Alloy derives service.name from the container name.

Bind-mounted config edits need a manual restart: `compose up -d` doesn't
restart ClickHouse, the ingester or OBI when only their config file changed.

## CPU tuning

The stack's CPU is mostly ClickHouse inserting, merging and logging, so
the config trims that (2026-09-28):

- The ingester batches for 30s rather than the default 5s
  (`ingester/ingester.yaml`): ~6x fewer inserts and parts to merge, at the
  cost of data showing up to 30s late.
- ClickHouse's own system logs are off except `query_log`, `part_log` and
  `error_log`, and the sampling query profiler is disabled
  (`clickhouse/config-0-0.yaml`). `query_log` and `part_log` are what to look
  at to see what ClickHouse is busy with.
- OBI skips the Docker socket proxies (see `obi/config.yaml`).

## Sending data

- **Logs** from every container are collected automatically (Alloy infers
  their severity from the line and strips ANSI colours; see `log_levels` in
  `alloy/config.alloy`), plus the host's
  systemd journal (service.namespace `host`, service.name = syslog identifier:
  `sshd`, `sudo`, `kernel`, ...; tailscaled only at warning and above).
- **Metrics**: add labels to a service on the `caddy` or `otel` network, not
  both, or it's scraped twice (`otel` for exporters that don't otherwise need
  `caddy`; metric types
  come through via Alloy's experimental `honor_metadata`):
  ```yaml
  labels:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9000"
    prometheus.io/path: "/metrics"   # optional
  ```
- **Host metrics** (CPU, memory, disks, filesystems, network) come from
  `host-metrics`, an OpenTelemetry Collector running the hostmetrics receiver
  on the host network. It tags them with `host.name`, which is what SigNoz's
  Infrastructure > Hosts page needs, and pushes OTLP to Alloy's gRPC port,
  published on the docker0 address only (10.0.0.1:4317). node-exporter
  (10.0.0.1:9100, service.name `host`) adds what hostmetrics lacks: ZFS and
  hardware temperatures.
- **Writes from outside Docker** (Samba backups, Kopia, anything on the
  host) show on the host's disk panels but on no container's, so the
  Infrastructure dashboard's "Disk writes and file shares" section splits
  them two ways:
  - By dataset: node-exporter's per-dataset ZFS counters
    (`node_zfs_zpool_dataset_nwritten` / `nread`, bytes written into and
    read from each dataset's files). node-exporter reports them untyped, so
    Alloy makes them counters and adds `_total`
    (`node_zfs_zpool_dataset_nwritten_total`), and drops the datasets of
    Docker image layers (named by a 64-hex id) if Docker runs on the zfs
    storage driver.
  - SMB traffic by device: `signoz-obi-network`, a second OBI on the host
    network (see `obi-network/config.yaml`), counts the bytes of every
    connection to port 445 as `obi.network.flow.bytes`, with `direction`
    (`request` = device to server, `response` = server to device) and
    `src.name` / `dst.name` (the device's IP address; reverse DNS is off
    because OBI resolves every flow before filtering, which flooded Pi-hole).
    It pushes OTLP to Alloy's gRPC port on 10.0.0.1, like host-metrics. Its
    filter keeps it to SMB; widening it to every flow would be a series per
    internet client of Caddy.
- **Postgres and Redis metrics** come from Alloy's built-in exporters
  (service.name `postgres`, `redis`). Postgres uses the read-only
  `alloy_monitor` role (granted `pg_monitor`; DSN in `.alloy_env`).
  A second Postgres exporter (`exporter=tables`) adds per-table scan
  counters, `pg_table_*` labelled `datname`/`relname`, from every database
  it discovers (query in `alloy/postgres-tables.yaml`; busy or large
  tables only). It keeps one connection per database open, so
  `alloy_monitor` has `CONNECTION LIMIT 20`. A database that revokes
  PUBLIC's CONNECT (nextcloud does) needs
  `GRANT CONNECT ON DATABASE <db> TO alloy_monitor`, or it logs
  "permission denied" and is skipped.
- **Container metrics** (CPU, memory, network and block I/O per container,
  `container.*`) come from `docker-stats`, an OpenTelemetry Collector
  running the docker_stats receiver through docker-proxy (`docker-read-stats`
  profile). It pushes to Alloy over the `otel` network, with the same
  service.name/namespace as the container's logs.
- **Traces** for every listening container come from OBI automatically
  (request-level HTTP/gRPC/SQL/Redis spans). OBI runs `privileged` with
  `pid: host`; remove the `obi` service from compose.yaml to turn it off.
  Stopping or restarting OBI takes a minute or so while the kernel detaches
  its probes (`docker compose restart` may report a zombie; just wait).
- **Traces/OTLP** from instrumented apps: point OTEL exporters at
  `http://signoz-alloy:4318` (HTTP) or `:4317` (gRPC) from a container on the
  `caddy` or `otel` network, set `OTEL_SERVICE_NAME` to the name Alloy gives
  the container's logs, and add the container to OBI's `exclude_instrument`
  list in `obi/config.yaml` (OBI's own detection misses SDK-instrumented
  apps). The dashboard, youtube_rss_manager, updates-tracker and servo are
  instrumented this way.
- **OTLP from other machines**: `https://otlp.acbc.house` is Caddy in front of
  Alloy's OTLP/HTTP port (labels on the `alloy` service). It only answers on
  the tailnet/LAN, like every :443 site, and has no auth. Claude Code on the
  personal machines sends to it (`gizmo.ai.telemetry` in ~/workspace/dotfiles;
  service.name `claude-code`, `host.name` = the machine), shown on the
  "Claude Code Metrics" dashboard. That telemetry includes prompt and
  response text and tool commands/paths, but not tool output. Claude
  dispatcher jobs send metrics, logs and traces (with prompts and tool
  details), tagged `job.profile=<profile>`, through their egress proxy (see
  `../claude-dispatcher/README.md`).
- **OTLP from Claude's cloud sessions**: the same `otlp.acbc.house` also
  answers on the public edge (:10443), but only for `POST /v1/metrics`,
  `/v1/logs` and `/v1/traces` with an `Authorization: Bearer <hex>` header.
  Caddy forwards those to a second Alloy receiver on :4319, which checks the
  token against `OTLP_PUBLIC_TOKEN` in `.alloy_env` (lowercase hex).
  Everything else gets a 404 or 401. With no token set nothing gets through (Alloy errors on each
  request, which Caddy returns as a 502), and the rest of Alloy keeps
  running. Anyone with the token can write telemetry, not read it. In the
  project's cloud environment (claude.ai project settings, Cloud environment,
  gear icon):
  - Network access: add `otlp.acbc.house` to Allowed domains.
  - Environment variables:
    ```
    CLAUDE_CODE_ENABLE_TELEMETRY=1
    OTEL_METRICS_EXPORTER=otlp
    OTEL_LOGS_EXPORTER=otlp
    OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
    OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp.acbc.house
    OTEL_RESOURCE_ATTRIBUTES=source=claude-cloud
    OTEL_METRIC_EXPORT_INTERVAL=10000
    ```
  - Traces (beta) additionally need `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`
    and `OTEL_TRACES_EXPORTER=otlp`. Spans redact prompts, tool inputs and
    tool output unless `OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_DETAILS` and
    `OTEL_LOG_TOOL_CONTENT` are set to 1.
  - The token, as another environment variable:
    `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer <token>`. A Network
    secret doesn't work, because Claude Code's telemetry export doesn't go
    through the agent proxy that adds secrets. Claude Code doesn't pass
    `OTEL_*` variables to the commands it runs, but anyone who can use the
    environment can read the value. That's fine for a personal environment.
    The cleaner route, server-managed settings, needs a Team or Enterprise
    plan.

  Then filter on `source = claude-cloud` in SigNoz.

## Dashboards

`dashboards/dashboards.py` defines the dashboards (Infrastructure, Service
Health, Background Jobs, YouTube RSS Manager, Security, Claude Code Metrics),
plus any unmodified SigNoz library dashboards dropped into
`dashboards/library/` (none at the moment; Claude Code Metrics started as
SigNoz/dashboards@4cc626eec5 `claude-code/`).
Infrastructure is split into collapsible sections: Host, DNS (Pi-hole),
Ingress (Caddy), Databases and Logs. Dashboards named in `RETIRED` are deleted
on the next run. It runs every panel's query against live
data, then creates or updates the dashboards by name.

`dashboards/alerts.py` does the same for alert rules (CrowdSec detections,
SSH logins from outside the LAN/tailnet, unexpected or refused sudo,
privileged docker runs), notifying the "Discord Alerts" channel.

The Keycloak login blocks scripts at monitoring.acbc.house, so run them with
`dashboards/run`, which points them straight at SigNoz's container over
`signoz-network` (by its bridge IP, from the host) and runs them with the
host's `python3` (stdlib only, no key needed, no image to pull):

```sh
cd /services/signoz/dashboards
./run                      # dashboards: check + publish
./run --check              # dashboards: check only
./run alerts.py            # alert rules: check + publish
./run alerts.py --check    # alert rules: check only
```

If SigNoz's own login is turned back on, they run from the host again
(`./dashboards/dashboards.py`) with a service-account key with the Editor role
in `.api_env` (`SIGNOZ_API_KEY=...`, gitignored). Edits made in the UI are
overwritten on the next run, so make lasting changes in the scripts.

Alloy's pipeline graph and discovered targets:
https://alloy.alpenglow.acbc.house
