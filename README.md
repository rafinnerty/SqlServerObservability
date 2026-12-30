# SQL Server Observability Stack

[![CI](https://github.com/rafinnerty/SqlServerObservability/actions/workflows/ci.yml/badge.svg)](https://github.com/rafinnerty/SqlServerObservability/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A Docker Compose monitoring stack for SQL Server built for DBAs: **sql_exporter → Prometheus → Grafana**, with 8 dashboard tabs, 11 provisioned alert rules, and **plan-bridge**. plan-bridge opens Query Store and *live* execution plans in [plan_visualizer_v4.html](https://github.com/rafinnerty/dbaStuff) with one click, includes a Deadlock Analyzer, and tracks **Always On failovers** (how long ago, with a one-click **Acknowledge**). The monitoring login is least-privilege throughout: no `sysadmin` and no `securityadmin`.

> [!IMPORTANT]
> **Security: local-only by default.** plan-bridge, which serves execution plans, deadlock graphs, alert history and Always On failover acknowledgements, has **no built-in authentication**. Anyone who can reach port 8080 can read query text and plans and acknowledge failovers.
> - All four services publish on `BIND_HOST=127.0.0.1` by default, so only the machine running Docker can reach them. That is safe for local and home-lab use.
> - If you ever expose the stack beyond localhost (for a team, say), put it behind an **authenticating reverse proxy** (SSO / OAuth2 proxy, TLS plus auth) rather than setting `BIND_HOST=0.0.0.0`. See [Bind address and ports](#bind-address-and-ports).

Built and tested against a Hyper-V SQL Server 2025 lab: **sql1** and **sql2** in Always On availability group `AG_Lab`.

**This whole project was built jointly by Richard Armstrong-Finnerty and Grok Bot.** We worked together on the architecture, collectors, dashboards, plan-bridge, Deadlock Analyzer, live testing on sql1 and sql2, and CI. See [Contributors](#contributors).

![Live Activity & Memory Grants](docs/screenshots/02-live-activity.png)

## Dashboard tabs

Every dashboard has the same top tab bar: **Overview · Live Activity · Query Store · Index & Stats · Storage · Always On · Ops & Deadlocks · Security · Alerts · Plan Visualizer · Failovers**.

| Tab | What it answers | Screenshot |
| --- | --- | --- |
| **Overview** | Is everything up? **AG Failover Status** (green `OK`, or red `Not OK` until someone acknowledges the failover) and **Last AG Failover** (green `None`, or red elapsed time when a failover is recorded), batch requests, connections, PLE, buffer cache hit ratio, top waits (benign waits filtered out), file I/O latency, AG queues | [01-overview](docs/screenshots/01-overview.png) |
| **Live Activity** | What's running right now (sp_WhoIsActive style)? Shows running requests with waits, CPU, reads, TempDB MB and memory grant requested / granted / used. Also covers the recursive **blocking chain** (head blocker → victims), workspace memory grants (pending = `RESOURCE_SEMAPHORE`) and TempDB task space. **Analyze Live Plan** on any row opens the in-flight plan | [02-live-activity](docs/screenshots/02-live-activity.png) |
| **Query Store** | Top N (3 / 5 / 10 / 20) expensive queries by CPU, duration or reads; per-query trends; multi-plan regressions; one-click **Analyze** of the stored plan | [03-query-store](docs/screenshots/03-query-store.png) |
| **Index & Stats** | Uptime banner (index usage DMVs reset on restart, so it warns you before you drop a "month-end" index), stale statistics vs the 2016+ dynamic threshold, unused write-heavy indexes, hot-page lock and latch contention, and filtered missing-index candidates with a `CREATE INDEX` preview | [04-index-statistics](docs/screenshots/04-index-statistics.png) |
| **Storage** | OS volume free % plus a 30-day "days until full" forecast (`predict_linear`), file sizes, VLFs, log reuse waits, TempDB breakdown | [05-storage](docs/screenshots/05-storage.png) |
| **Always On** | **AG Failover Status** and **Last AG Failover** KPIs (click through to acknowledge), replica roles and topology, sync state and health, failover readiness, **estimated RTO** (`redo_queue / redo_rate`) and **RPO** (`last_commit_time` lag), send / redo queues and rates | [06-always-on](docs/screenshots/06-always-on.png) |
| **Ops & Deadlocks** | Agent job failures, backup freshness, deadlocks (with the Deadlock Analyzer), live blocking cycles before a victim is killed, failed logins and critical errors from Extended Events, memory clerks, config drift, suspect pages | [07-ops-deadlocks](docs/screenshots/07-ops-deadlocks.png) |
| **Security** | `sysadmin` / `securityadmin` membership plus a trend line (drift), SQL logins with `CHECK_POLICY` / `CHECK_EXPIRATION` OFF, orphaned users, and failed-login spikes per 5 minutes | [08-security](docs/screenshots/08-security.png) |
| **Alerts** | The provisioned Grafana alert rules | [09-alert-rules](docs/screenshots/09-alert-rules.png) |
| **Plan Visualizer** | plan-bridge on port 8080: plan_visualizer_v4.html, with a plan pre-loaded when opened from a dashboard | [10-live-plan](docs/screenshots/10-live-plan.png) |
| **Failovers** | plan-bridge's [Always On failover tracker](#always-on-failover-tracking) at `/ag-failovers`: current primary, whether a failover happened and how long ago, the **Acknowledge Failover** form, and the full failover and acknowledgement history | |

<details><summary>More screenshots</summary>

| | |
| --- | --- |
| ![Overview](docs/screenshots/01-overview.png) | ![Index & Statistics Health](docs/screenshots/04-index-statistics.png) |
| ![Always On AG Deep-Dive](docs/screenshots/06-always-on.png) | ![Security & sysadmin Drift Watch](docs/screenshots/08-security.png) |
| ![Alert rules](docs/screenshots/09-alert-rules.png) | ![Live plan in plan_visualizer_v4](docs/screenshots/10-live-plan.png) |
| ![Ops & Deadlocks](docs/screenshots/07-ops-deadlocks.png) | ![Storage](docs/screenshots/05-storage.png) |

</details>

## Architecture

```
                         DMV queries every 15 s (60 s for slow-changing collectors)
 sql1 ─┐
       ├──────────────> sql_exporter:9399 <── scrape ── Prometheus:9090 <── PromQL ──┐
 sql2 ─┘                 (6 collectors)                 (30-day TSDB)                 │
   │                                                                                  │
   ├── direct SQL (Query Store, live DMVs, XE) ──────────────────────> Grafana:3000 ──┤ 8 dashboards
   │                                                                  11 alert rules │
   ├── Query Store plan XML ──┐                                                      │
   ├── live plans (DMVs) ─────┼──> plan-bridge:8080 ──> plan_visualizer_v4.html <────┘ one-click links
   ├── system_health XE ──────┤        │  /plan  /live-plan  /deadlock
   └── AlwaysOn_health XE ────┘        ├─ /ag-failovers (acknowledge)  /metrics ──> scraped by Prometheus
       + live AG roles                 └─ /alerts  <── Grafana alert webhook (default contact point)
```

| Component | Image (pinned) | Default port | Role |
| --- | --- | --- | --- |
| sql_exporter | `burningalchemist/sql_exporter:0.25.1` | 9399 | Runs the DMV queries against sql1 and sql2 and exposes Prometheus metrics |
| Prometheus | `prom/prometheus:v3.17.0` | 9090 | Scrapes sql_exporter and plan-bridge every 15 s and keeps 30 days |
| Grafana | `grafana/grafana-oss:13.0.2` | 3000 | Dashboards, datasources and alerting, all provisioned from files |
| plan-bridge | built from `plan-bridge/` (`python:3.12.16-slim` + pymssql 2.6.0) | 8080 | Plan Visualizer, Query Store and live plans, Deadlock Analyzer, alert webhook receiver, Always On failover tracker. **No built-in login**: local-only by default |

## Layout

```
docker-compose.yml                     pinned images; docker compose up -d --build
.env.example                           copy to .env (git-ignored)
scripts/create-monitoring-login.sql    least-privilege login, re-runnable, plus the dba_observability_audit XE session
sql_exporter/sql_exporter.yml          jobs mode, one target per SQL Server
sql_exporter/collectors/
  sqlserver_core.collector.yml         waits, perf counters, file I/O, AG queues
  sqlserver_storage.collector.yml      volumes, file sizes, VLFs, log reuse wait, TempDB
  sqlserver_ops.collector.yml          Agent jobs, backups, deadlocks, blocking, memory, health, failed logins
  sqlserver_ag.collector.yml           AG roles, sync state, failover readiness, RTO / RPO, send / redo rates
  sqlserver_security.collector.yml     sysadmin / securityadmin members, login policy, uptime
  sqlserver_activity.collector.yml     active requests, workspace memory grants, TempDB task space, live deadlock cycles
prometheus/prometheus.yml
grafana/provisioning/datasources/      Prometheus + "SQL Server - sql1" / "SQL Server - sql2"
grafana/provisioning/dashboards/
grafana/provisioning/alerting/         alert-rules.yml, contact-points.yml, notification-policies.yml
grafana/dashboards/                    8 dashboards (JSON)
plan-bridge/app.py                     /plan, /live-plan, /deadlock, /alerts, /ag-failovers, /metrics
plan-bridge/test_app.py                route and unit tests (no SQL Server needed)
plan-bridge/static/plan_visualizer_v4.html   from rafinnerty/dbaStuff, served unmodified
tools/ci/validate_repo.py              static checks used by CI
tools/verify_live.py                   end-to-end live verification (runs inside plan-bridge)
tools/capture-screenshots.ps1          regenerates docs/screenshots with headless Edge
.github/workflows/ci.yml
```

## Setup (Windows 11 + Docker Desktop)

1. **Install Docker Desktop** and check that `docker version` and `docker compose version` both work.
2. **Create the monitoring login** on every instance. Open `scripts/create-monitoring-login.sql`, replace `CHANGE_ME_STRONG_PASSWORD`, and run it as sysadmin. It's safe to re-run: if the login already exists, its password is kept and only the grants are refreshed. It also creates the 4 MB ring-buffer XE session `dba_observability_audit`. Mixed-mode authentication must be on.
3. **Create `.env`**:
   ```powershell
   Copy-Item .env.example .env
   notepad .env    # SQL_EXPORTER_PASSWORD + Grafana admin user/password
   ```
4. **Start it**:
   ```powershell
   docker compose up -d --build
   docker compose ps
   ```
5. **Open it**: Grafana at http://localhost:3000 (folder **SQL Server**), Prometheus at http://localhost:9090/targets, raw metrics at http://localhost:9399/metrics, plan-bridge at http://localhost:8080/health.

After changing collectors or provisioning files, run `docker compose restart sql_exporter grafana`. Both read their config at startup, and dashboards reload by themselves every 30 s.

### Bind address and ports

These five settings are optional. Add or edit them in `.env` (copied from [.env.example](.env.example)); if a setting is missing or empty, Docker Compose uses its default. Existing `.env` files keep working without any changes.

| Variable | Default | What it controls |
| --- | --- | --- |
| `BIND_HOST` | `127.0.0.1` | Host IP address on which all four services are published |
| `SQL_EXPORTER_PORT` | `9399` | Host port for sql_exporter metrics |
| `PROMETHEUS_PORT` | `9090` | Host port for the Prometheus web UI and API |
| `GRAFANA_PORT` | `3000` | Host port for Grafana |
| `PLAN_BRIDGE_PORT` | `8080` | Host port for plan-bridge (plans, Deadlock Analyzer, alerts and the failover tracker). Inside the container plan-bridge always listens on 8080 |

For example, if another application already uses Grafana's default port, set this in `.env`:

```dotenv
BIND_HOST=127.0.0.1
GRAFANA_PORT=3001
```

Then run `docker compose up -d` to apply the change and open Grafana at http://localhost:3001. Only the published host ports change; the containers still communicate with each other on their original internal ports.

> [!WARNING]
> **Keep `BIND_HOST=127.0.0.1` unless you have a specific reason to change it.** It makes the services reachable only from the machine running Docker. plan-bridge has **no built-in authentication**: anyone who can reach it can read SQL queries, execution plans and deadlock details, and can acknowledge Always On failovers (which clears the failover alert). Setting `BIND_HOST=0.0.0.0` publishes all four services on every network interface. To share the stack with a team, keep the services on localhost or a private Docker network and publish them only through an authenticating reverse proxy (for example an SSO / OAuth2 proxy with TLS).

Grafana dashboard data links, the Plan Visualizer and Failovers tabs, and the failover alert's annotation point to plan-bridge at `http://localhost:8080` by default. If you change `PLAN_BRIDGE_PORT`, or open Grafana from another machine, update the `http://localhost:8080` links in `grafana/dashboards/*.json` and `grafana/provisioning/alerting/alert-rules.yml` yourself to match. Prometheus and Grafana reach plan-bridge inside Docker at `plan-bridge:8080`, which never changes.

## Alerting

Grafana Unified Alerting is provisioned from `grafana/provisioning/alerting/` and loads with zero clicks. Every rule is a Prometheus instant query (A) plus a threshold (C), and runs every minute in the **SQL Server Alerts** folder. There are 11 rules:

| Rule | Condition | Severity |
| --- | --- | --- |
| SQL Server instance down | `up{target}` < 1 for 1 m (NoData also alerts) | critical |
| Always On send / redo queue spike | log send or redo queue > 50 MB for 5 m | warning |
| Always On database not synchronizing / suspended | sync state NOT SYNCHRONIZING or data movement suspended, 2 m | critical |
| **Always On AG Failover Unacknowledged** | `mssql_ag_unacknowledged_failover` > 0 (from plan-bridge). Fires as soon as a failover is detected and resolves when someone acknowledges it at http://localhost:8080/ag-failovers | critical |
| Disk space low | volume free < 15 % for 10 m | warning |
| Database full backup overdue | last full backup > 7 days (99999 = never) | warning |
| Suspect pages detected | `msdb.dbo.suspect_pages` rows > 0 | critical |
| SQL Agent job failed | failed job outcomes in the last 24 h > 0 | warning |
| Deadlock burst | ≥ 3 deadlocks in 10 minutes | warning |
| Long blocking | a request blocked > 60 s for 2 m | warning |
| Sysadmin / securityadmin membership drift | membership count changed in the last hour | critical |

**Contact points.** The default contact point is a webhook to plan-bridge (`http://plan-bridge:8080/alerts/webhook`), so notifications work end to end with no external service. Open http://localhost:8080/alerts to see what Grafana sent. `contact-points.yml` also has commented, ready-to-enable examples for **Slack**, **Microsoft Teams** and **Email**. Put the webhook URL or SMTP settings in `.env`, uncomment the block, and point `notification-policies.yml` at it. Critical alerts repeat hourly; everything else repeats every 4 hours.

Provisioned rules are read-only in the UI. To change a threshold, edit `alert-rules.yml` and run `docker compose restart grafana`. Note that rule templates use `.Labels` / `.Values` rather than `$labels`, because Grafana expands `$VARIABLES` from the environment inside provisioning files.

## Always On failover tracking

A failover at 3 a.m. that nobody notices until the old primary's backups or Agent jobs quietly stop running is a classic DBA blind spot. plan-bridge tracks every change of primary replica, shows how long ago it happened, and keeps the alert firing until a person acknowledges it.

**How failovers are detected** (all with `VIEW SERVER STATE`, no `sysadmin`):

1. **`AlwaysOn_health*.xel`**: plan-bridge reads the built-in `AlwaysOn_health` Extended Events files on every replica (`sys.fn_xe_file_target_read_file`) and picks out `availability_replica_state_change` events where a replica reached `PRIMARY_NORMAL`. Each replica logs its own transitions, so sql1 and sql2 each hold half of the story. After merging and sorting them per AG, a transition counts as a failover only when the primary **changed** to a different replica. Creating the AG, or restarting the primary when it comes back as primary, is not a failover. This source gives the exact UTC time, even if Docker was stopped when the failover happened.
2. **Live role polling**: every 15 s plan-bridge reads `sys.dm_hadr_availability_replica_states` / `sys.availability_groups` on both replicas. If the primary differs from the one it saw on the previous poll and `AlwaysOn_health` has no matching event (the file target can lag, or the session may not be running), it records a live-detected failover straight away. When the matching `AlwaysOn_health` event turns up later, the live event is updated with the exact timestamp. On the very first poll, plan-bridge only records the current primary as the baseline.

Standalone instances, and replicas without `AlwaysOn_health` files, return nothing and are not treated as errors.

> **Is `AlwaysOn_health` running on your replicas?** In the lab, sql1 and sql2 had the session stopped and no `AlwaysOn_health*.xel` files, which is common when an AG is created with T-SQL rather than the wizard. In that state, failovers are still caught by live role polling, timestamped to within one poll (15 s). To also get exact timestamps, including failovers that happen while Docker is stopped, run this once as sysadmin on every replica:
>
> ```sql
> ALTER EVENT SESSION [AlwaysOn_health] ON SERVER WITH (STARTUP_STATE = ON);
> ALTER EVENT SESSION [AlwaysOn_health] ON SERVER STATE = START;
> ```

**Acknowledging.** Open http://localhost:8080/ag-failovers (the **Failovers** tab, or click either failover KPI). Each AG shows its current primary, an **Unacknowledged Failover** / **Acknowledged** / **No Failover** badge, the failover time in UTC, and how long ago it happened (`2h 14m ago`, `3d 4h ago`). Click **Acknowledge Failover**, optionally with your name and a note such as *Planned patching failover*. The KPI turns green and the alert resolves on the next evaluation, and the acknowledgement is added to the **Failover & Acknowledgement History** table. If the AG fails over again, the new failover is unacknowledged, so the alert fires again.

**Persistence.** Events and acknowledgements are stored in `/data/failovers.json` on the `plan_bridge_data` Docker volume, so they survive `docker compose up -d --build` and restarts. `docker compose down -v` (or `docker volume rm sql-observability_plan_bridge_data`) resets the history.

**Metrics** on `http://plan-bridge:8080/metrics` (Prometheus job `plan_bridge`, every 15 s, served from the cached poll so a scrape never waits on SQL Server):

| Metric | Meaning |
| --- | --- |
| `mssql_ag_unacknowledged_failover{ag_name}` | 1 if the latest failover of the AG has not been acknowledged, else 0 |
| `mssql_ag_seconds_since_failover{ag_name}` | Seconds since the latest known failover (only present once a failover exists) |
| `mssql_ag_last_failover_timestamp_seconds{ag_name}` | Unix time of the latest failover |
| `mssql_ag_failover_events_total{ag_name}` | Number of failovers plan-bridge knows about |
| `mssql_ag_failover_poll_up{target}` | 1 if the last poll of sql1 / sql2 succeeded |

Acknowledging is local-only, like the rest of plan-bridge (see the security note at the top). The acknowledge form rejects cross-site posts, but it has no login of its own. For production use, put plan-bridge behind an authenticating reverse proxy so that only DBAs can acknowledge.

## plan-bridge endpoints

> **No built-in authentication.** plan-bridge is meant to be reached on `127.0.0.1` only (the default `BIND_HOST`). Put an authenticating reverse proxy in front of it before anyone else can reach it.

| Endpoint | What it does |
| --- | --- |
| `GET /` | plan_visualizer_v4.html on its own (paste or open a plan) |
| `GET /plan?target=sql1&db=<db>&plan_id=<n>` | A Query Store plan, pre-loaded |
| `GET /live-plan?target=sql1&session_id=<spid>[&plan_handle=0x…]` | The plan of a **running** request. It uses the in-flight actual plan from `sys.dm_exec_query_statistics_xml` (lightweight profiling, on by default since 2019) and falls back to the cached plan |
| `GET /live-plan?target=sql1&plan_handle=0x…` | The cached plan for a plan handle (`sys.dm_exec_query_plan`, falling back to `dm_exec_text_query_plan`) |
| `GET /deadlock?target=sql1[&ts=…]` | Deadlock Analyzer for a `system_health` deadlock graph, plus a `.xdl` download. Reads the in-memory `ring_buffer` target and `system_health*.xel`, deduplicated, so a new deadlock is available before the file target flushes |
| `POST /alerts/webhook`, `GET /alerts` | The Grafana alert webhook receiver and the last 200 notifications |
| `GET /ag-failovers` | Always On failover tracker: current primary, failover status and how long ago, **Acknowledge Failover** form, full history |
| `POST /ag-failovers/ack` | Acknowledge a failover. Takes `ag_name`, `failover_ts` and optional `ack_by`, `note`, as a form or JSON. Returns `303` back to the page, or JSON with `Accept: application/json`. Cross-site posts are refused |
| `GET /metrics` | Prometheus metrics for failover tracking (see above) |
| `GET /health` | JSON status |

The visualizer file is never modified. plan-bridge appends a small bootstrap that calls the visualizer's own `loadFile()` entry point. Inputs are validated (allow-listed targets, numeric IDs, hex plan handles) and every query uses bound parameters.

## Permissions (least privilege)

`create-monitoring-login.sql` grants the following:

- **Server:** `CONNECT SQL`, `VIEW SERVER STATE` (DMVs, XE, live plans, missing-index and index-usage DMVs), `VIEW ANY DEFINITION` (role membership, `sys.sql_logins` policy flags, metadata) and `CONNECT ANY DATABASE`.
- **Every writable user database:** `VIEW DATABASE STATE` (Query Store, `dm_db_index_operational_stats`, partition stats).
- **msdb:** `SQLAgentReaderRole`, plus `SELECT` on `dbo.sysjobs`, `dbo.sysjobhistory`, `dbo.sysjobactivity`, `dbo.syssessions`, `dbo.backupset` and `dbo.suspect_pages`.
- **Never** `sysadmin`, `securityadmin` or `xp_readerrorlog`. Failed logins and critical errors come from the `dba_observability_audit` and `system_health` XE sessions instead.

`sys.dm_db_stats_properties` needs `SELECT` on the table (or `db_owner`/`db_ddladmin`), so the Stale Statistics panel falls back to `sys.sysindexes.rowmodctr` for the modification counter, and `rows_sampled` stays empty without that extra right. If you add or restore databases, re-run the script so they get `VIEW DATABASE STATE`.

## Passwords and the connection string

sql_exporter does **not** expand `${VAR}` in `sql_exporter.yml`, so the committed config holds the placeholder `__SQL_EXPORTER_PASSWORD__`. At startup, `docker-entrypoint.sh` percent-encodes `SQL_EXPORTER_PASSWORD` from `.env` and writes a runtime copy to `/tmp`. Grafana expands `${SQL_EXPORTER_PASSWORD}` in the datasource provisioning, and plan-bridge reads it from the environment. `.env` is git-ignored and never committed.

## Verification and CI

**CI** (`.github/workflows/ci.yml`, on every push and PR) runs:

- `sql_exporter --config.check` on `sql_exporter.yml` + all collectors, using the pinned image
- `promtool check config prometheus/prometheus.yml`, using the pinned image
- `tools/ci/validate_repo.py`, which checks:
  - dashboard JSON is valid, UIDs are unique, and every dashboard has panels and queries
  - the top tab bar is identical on every dashboard, and every tab resolves to a dashboard
  - every `mssql_*` metric used by a panel or alert exists in a collector or in plan-bridge's `AG_METRICS`
  - the failover tracking wiring: the `plan_bridge` scrape job, the `plan_bridge_data` volume, the alert rule, both KPI panels, the **Failovers** tab, and this README's security note
  - alerting YAML: unique rule UIDs, conditions and refIds, severities, contact points and receivers, and no unescaped `$`
  - collector YAML and Docker Compose image pinning
- `docker compose config`
- Python syntax checks, plus plan-bridge route and unit tests (`plan-bridge/test_app.py`)

**Live verification against the lab** runs inside plan-bridge, so nothing is installed on the host:

```powershell
docker cp tools/verify_live.py plan-bridge:/tmp/verify_live.py
docker cp grafana/dashboards plan-bridge:/tmp/dashboards
docker exec plan-bridge python /tmp/verify_live.py --demo-workload 60 --wait-demo
```

It runs every dashboard query through Grafana's `/api/ds/query` on sql1 and sql2. It also checks every new Prometheus metric, the provisioned alert rules and their health, `/live-plan` and the alert webhook. `--demo-workload` creates harmless activity on sql1 as the monitoring login: hash-aggregate queries over `sys.all_objects` that take a real memory grant, and a blocking chain built from `sp_getapplock` application locks. No user data is touched.

**Screenshots** in `docs/screenshots` are regenerated with `powershell -ExecutionPolicy Bypass -File tools\capture-screenshots.ps1`. The script uses headless Microsoft Edge and briefly enables anonymous read-only Grafana access (`tools/docker-compose.screenshots.yml`), then switches it off again.

## Notes and caveats

- **Network.** The containers must reach 10.0.0.11 and 10.0.0.12 on TCP 1433 through the Windows host (`vEthernet (RAF-ClusterNet)`). If `up` is 0, test from Windows with `Test-NetConnection 10.0.0.11 -Port 1433`.
- **Failover history depth.** `AlwaysOn_health` keeps a limited number of rollover files, so very old failovers age out of the `.xel` files. Anything plan-bridge has already seen stays in `failovers.json`.
- **Always On perspective.** A primary sees every replica, but a secondary sees only itself. Dashboards aggregate with `max by (replica, db)`, and RPO is reported by the primary. Standalone instances return no AG rows, which is not an error.
- **Backups on AG secondaries.** Backup history lives in the `msdb` of the replica that took the backup, so judge AG databases on the primary.
- **Resets on restart.** Wait stats, index usage, operational and missing-index DMVs all reset when SQL Server restarts, which is why the Index & Stats tab shows the uptime banner.
- **Failed logins** come from the `dba_observability_audit` ring buffer (error 18456 / 18452 with client host and app). `system_health` only captures severity 20+.

## Contributors

- **Richard Armstrong-Finnerty** ([rafinnerty](https://github.com/rafinnerty))
- **Grok Bot**

Richard Armstrong-Finnerty and Grok Bot built this entire stack together. That includes the architecture, the sql_exporter collectors and monitoring permissions, the Grafana dashboards and alerts, plan-bridge, the Deadlock Analyzer and the acknowledgeable Always On failover tracking, live testing against sql1 and sql2 in the Hyper-V lab, and the CI checks. Richard's monitoring requirements and lab testing drove the work, and we designed, wrote, fixed and tested the stack together along the way.

The plan visualizer itself, `plan_visualizer_v4.html`, comes from Richard's earlier [dbaStuff](https://github.com/rafinnerty/dbaStuff) project.

## License

[MIT](LICENSE) © 2026 Richard Armstrong-Finnerty
