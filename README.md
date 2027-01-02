# SQL Server Observability Stack

[![CI](https://github.com/rafinnerty/SqlServerObservability/actions/workflows/ci.yml/badge.svg)](https://github.com/rafinnerty/SqlServerObservability/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A Docker Compose monitoring stack for SQL Server built for DBAs: **sql_exporter → Prometheus → Grafana**, with 9 dashboard tabs (including **Host OS** metrics), Query Store plan-regression alerts, and **plan-bridge**. plan-bridge opens Query Store and *live* execution plans in [plan_visualizer_v4.html](https://github.com/rafinnerty/dbaStuff) with one click, includes a Deadlock Analyzer, and tracks **Always On failovers** (how long ago, with a one-click **Acknowledge**). The monitoring login is least-privilege throughout: no `sysadmin` and no `securityadmin`.

> [!IMPORTANT]
> **Security: local-only by default.** plan-bridge, which serves execution plans, deadlock graphs, alert history and Always On failover acknowledgements, has **no built-in authentication**. Anyone who can reach port 8080 can read query text and plans and acknowledge failovers.
> - All four services publish on `BIND_HOST=127.0.0.1` by default, so only the machine running Docker can reach them. That is safe for local and home-lab use.
> - If you ever expose the stack beyond localhost (for a team, say), put it behind an **authenticating reverse proxy** (SSO / OAuth2 proxy, TLS plus auth) rather than setting `BIND_HOST=0.0.0.0`. See [Bind address and ports](#bind-address-and-ports).
> - The **production overlay** does exactly that: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d` adds Caddy (HTTPS + auth), Docker secrets and strict SQL Server TLS. See **[docs/PRODUCTION.md](docs/PRODUCTION.md)**.

**Production-ready, lab-simple.** One [`targets.yml`](targets.yml) inventory drives every SQL Server connection; a hardened Compose file (no-new-privileges, all capabilities dropped, resource limits, healthchecks on every container, 30-day / 10 GB retention); an optional [production overlay](docs/PRODUCTION.md) with Caddy HTTPS + authentication, Docker secrets and CA-validated SQL Server TLS; Windows and Linux **Host OS** metrics; and an alert history that survives restarts, with ready-made Slack, Teams, PagerDuty and e-mail routing.

Built and tested against a Hyper-V SQL Server 2025 lab: **sql1** and **sql2** in Always On availability group `AG_Lab`.

**This whole project was built jointly by Richard Armstrong-Finnerty and Grok Bot.** We worked together on the architecture, collectors, dashboards, plan-bridge, Deadlock Analyzer, live testing on sql1 and sql2, and CI. See [Contributors](#contributors).

![SQL Server Observability Stack showcase](docs/screenshots/showcase.gif)

## Dashboard tabs

Every dashboard has the same top tab bar: **Overview · Live Activity · Query Store · Index & Stats · DBs & Storage · Always On · Ops & Deadlocks · Security · Host OS · Alerts · Plan Visualizer · Failovers**. The top KPI cards on each dashboard are kept compact.

| Tab | What it answers | Screenshot |
| --- | --- | --- |
| **Overview** | Is everything up? **AG Failover Status** (green `OK`, or red `Not OK` until someone acknowledges the failover) and **Last AG Failover** (green `None`, red elapsed time labelled `Unacked` while the failover is unacknowledged, green labelled `Acked` once it has been acknowledged), batch requests, connections, PLE, buffer cache hit ratio, top waits (benign waits filtered out), file I/O latency, AG queues | [01-overview](docs/screenshots/01-overview.png) |
| **Live Activity** | What's running right now (sp_WhoIsActive style)? Shows running requests with waits, CPU, reads, TempDB MB and memory grant requested / granted / used. Also covers the recursive **blocking chain** (head blocker → victims), workspace memory grants (pending = `RESOURCE_SEMAPHORE`) and TempDB task space. **Analyze Live Plan** on any row opens the in-flight plan | [02-live-activity](docs/screenshots/02-live-activity.png) |
| **Query Store** | KPI strip (regressed / flipped plans, failed forced plans, forced plans, Query Store READ_ONLY / ERROR databases, max Query Store storage %, aborted / timed-out executions); **Flipped / Regressed Plans** vs the best historical plan, with Welch t-test confidence, estimated time saved (`est_gain_s`), and a ready-to-copy `sp_query_store_force_plan` statement; Top N (3 / 5 / 10 / 20) expensive queries by CPU, duration or reads; per-query trends; multi-plan regressions; forced and failed-force plans; Query Store health and capacity for every user database; wait categories; high-variance / parameter-sniffing suspects; TempDB spills and memory grants; aborted / timed-out queries; one-click **Analyze** of the stored plan | [03-query-store](docs/screenshots/03-query-store.png) |
| **Index & Stats** | Uptime banner (index usage DMVs reset on restart, so it warns you before you drop a "month-end" index), stale statistics vs the 2016+ dynamic threshold, unused write-heavy indexes, hot-page lock and latch contention, and filtered missing-index candidates with a `CREATE INDEX` preview | [04-index-statistics](docs/screenshots/04-index-statistics.png) |
| **DBs & Storage** | One **Database Health Summary** row per database: state, recovery model, data and log sizes, last full and log backups, last good DBCC CHECKDB and its age, log reuse wait, VLFs, compatibility level, owner and configuration flags. Also OS volume free % plus a 30-day "days until full" forecast (`predict_linear`), file sizes, VLFs, log reuse waits, and a **TempDB & Version Store Deep-Dive**: used %, version store, user / internal objects, allocation-contention waits, longest snapshot transaction, file layout, consuming sessions (with **Analyze Live Plan**) and live PFS/GAM/SGAM waiters | [05-storage](docs/screenshots/05-storage.png) |
| **Always On** | **AG Failover Status** and **Last AG Failover** KPIs (click through to acknowledge; same colours as Overview: green OK / None, red while a failover is unacknowledged, green labelled Acked once acknowledged), replica roles and topology, sync state and health, failover readiness, **estimated RTO** (`redo_queue / redo_rate`) and **RPO** (`last_commit_time` lag), send / redo queues and rates | [06-always-on](docs/screenshots/06-always-on.png) |
| **Ops & Deadlocks** | Agent job failures, backup freshness, deadlocks (with the Deadlock Analyzer), live blocking cycles before a victim is killed, failed logins and critical errors from Extended Events, memory clerks, config drift, suspect pages | [07-ops-deadlocks](docs/screenshots/07-ops-deadlocks.png) |
| **Security** | `sysadmin` / `securityadmin` membership plus a trend line (drift), SQL logins with `CHECK_POLICY` / `CHECK_EXPIRATION` OFF, orphaned users, and failed-login spikes per 5 minutes | [08-security](docs/screenshots/08-security.png) |
| **Host OS** | CPU, physical memory, disk free %, disk latency / busy / queue, network and uptime for each SQL Server host, from **windows_exporter** (Windows) or **node_exporter** (Linux). Shows how to enable it until a host exporter is configured in `targets.yml` ([Host OS metrics](docs/PRODUCTION.md#host-os-metrics)) | |
| **Alerts** | Active and recent alerts on plan-bridge, with **Alert Config** and a link to the provisioned Grafana alert rules | [09-alert-rules](docs/screenshots/09-alert-rules.png) |
| **Plan Visualizer** | plan-bridge on port 8080: plan_visualizer_v4.html, with a plan pre-loaded when opened from a dashboard | [10-live-plan](docs/screenshots/10-live-plan.png) |
| **Failovers** | plan-bridge's [Always On failover tracker](#always-on-failover-tracking) at `/ag-failovers`: current primary, whether a failover happened and how long ago, the **Acknowledge Failover** form, and the full failover and acknowledgement history | |

<details><summary>More screenshots</summary>

| | |
| --- | --- |
| ![Overview](docs/screenshots/01-overview.png) | ![Index & Statistics Health](docs/screenshots/04-index-statistics.png) |
| ![Always On AG Deep-Dive](docs/screenshots/06-always-on.png) | ![Security & sysadmin Drift Watch](docs/screenshots/08-security.png) |
| ![Alert rules](docs/screenshots/09-alert-rules.png) | ![Live plan in plan_visualizer_v4](docs/screenshots/10-live-plan.png) |
| ![Ops & Deadlocks](docs/screenshots/07-ops-deadlocks.png) | ![DBs & Storage](docs/screenshots/05-storage.png) |

</details>

## Architecture

```
                         DMV queries every 15 s (60 s for slow-changing collectors)
 sql1 ─┐
       ├──────────────> sql_exporter:9399 <── scrape ── Prometheus:9090 <── PromQL ──┐
 sql2 ─┘                 (9 collectors)                 (30-day TSDB)                 │
   │                                                                                  │
   ├── direct SQL (Query Store, live DMVs, XE) ──────────────────────> Grafana:3000 ──┤ 9 dashboards
   │                                                          configurable alert rules │
   ├── Query Store plan XML ──┐                                                      │
   ├── live plans (DMVs) ─────┼──> plan-bridge:8080 ──> plan_visualizer_v4.html <────┘ one-click links
   ├── system_health XE ──────┤        │  /plan  /live-plan  /deadlock
   └── AlwaysOn_health XE ────┘        ├─ /ag-failovers (acknowledge)  /metrics ──> scraped by Prometheus
       + live AG roles                 └─ /alerts  <── Grafana alert webhook (history kept in alerts.json)

 windows_exporter / node_exporter (optional) <── host_os job (file_sd from targets.yml) ── Prometheus
 targets.yml ── tools/render_targets.py ──> sql_exporter.yml, Grafana mssql datasources, host_exporters.yml
```

| Component | Image (pinned) | Default port | Role |
| --- | --- | --- | --- |
| sql_exporter | `burningalchemist/sql_exporter:0.25.1` | 9399 | Runs the DMV queries against sql1 and sql2 and exposes Prometheus metrics |
| Prometheus | `prom/prometheus:v3.17.0` | 9090 | Scrapes sql_exporter and plan-bridge every 15 s (and host exporters every 30 s); keeps 30 days, capped at 10 GB |
| Grafana | built from `grafana/` (`grafana/grafana-oss:13.0.2` + navigation styling) | 3000 | Dashboards, datasources and alerting, all provisioned from files |
| Caddy (production overlay only) | `caddy:2.11.9-alpine` | 443 / 80 | HTTPS + authentication in front of Grafana and plan-bridge ([docs/PRODUCTION.md](docs/PRODUCTION.md)) |
| plan-bridge | built from `plan-bridge/` (`python:3.12.16-slim` + pymssql 2.6.0) | 8080 | Plan Visualizer, Query Store and live plans, Deadlock Analyzer, alert webhook receiver, Always On failover tracker. **No built-in login**: local-only by default |

## Layout

```
docker-compose.yml                     pinned images, hardened; docker compose up -d --build
docker-compose.prod.yml                production overlay: Caddy HTTPS + auth, Docker secrets, CA certs, no direct ports
targets.yml                            the SQL Server inventory (single source of truth)
caddy/Caddyfile                        reverse proxy for the production overlay (basic_auth or SSO forward_auth)
secrets/, certs/                       Docker secrets and CA / site certificates (contents git-ignored)
docs/PRODUCTION.md                     production guide: TLS, auth, secrets, scaling, host metrics, alert routing, backups
.env.example                           copy to .env (git-ignored)
scripts/create-monitoring-login.sql    least-privilege login, re-runnable, plus the dba_observability_audit XE session
sql_exporter/sql_exporter.yml          jobs mode, one target per SQL Server (generated from targets.yml)
sql_exporter/collectors/
  sqlserver_core.collector.yml         waits, perf counters, file I/O, AG queues
  sqlserver_storage.collector.yml      volumes, file sizes, VLFs, log reuse wait, TempDB
  sqlserver_tempdb.collector.yml       TempDB used %, user / internal / version store / free MB, PFS/GAM/SGAM waits, longest snapshot txn
  sqlserver_ops.collector.yml          Agent jobs, backups, deadlocks, blocking, memory, health, failed logins
  sqlserver_ag.collector.yml           AG roles, sync state, failover readiness, RTO / RPO, send / redo rates
  sqlserver_security.collector.yml     sysadmin / securityadmin members, login policy, uptime
  sqlserver_activity.collector.yml     active requests, workspace memory grants, TempDB task space, live deadlock cycles
  sqlserver_query_store.collector.yml  Query Store plan regressions, failed forced plans, READ_ONLY / ERROR, storage %
prometheus/prometheus.yml              scrape jobs: sql_exporter, plan_bridge, host_os (file_sd)
prometheus/targets/host_exporters.yml  windows_exporter / node_exporter targets (generated from targets.yml)
grafana/provisioning/datasources/      Prometheus + one "SQL Server - <name>" per target (mssql.yml is generated)
grafana/provisioning/dashboards/
grafana/provisioning/alerting/         alert-rules.yml, contact-points.yml, notification-policies.yml,
                                       contact-points.prod.yml.example (Slack, Teams, PagerDuty, e-mail)
grafana/Dockerfile                     builds Grafana from the pinned official image, adding overview-nav.css
grafana/docker-entrypoint.sh           production: exports *_FILE Docker secrets for provisioning
grafana/dashboards/                    9 dashboards (JSON), including host-os-metrics.json
plan-bridge/app.py                     /plan, /live-plan, /deadlock, /alerts, /ag-failovers, /metrics
plan-bridge/targets_config.py          targets.yml loader and validator (standard library only)
plan-bridge/test_app.py                route and unit tests (no SQL Server needed)
plan-bridge/static/plan_visualizer_v4.html   from rafinnerty/dbaStuff, served unmodified
tools/render_targets.py                regenerates the per-server files from targets.yml (--check in CI)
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
5. **Open it**: Grafana at http://localhost:3000 (folder **SQL Server**), Prometheus at http://localhost:9090/targets, raw metrics at http://localhost:9399/metrics, plan-bridge at http://localhost:8080/health. `docker compose ps` shows every container as `(healthy)`.

### Adding SQL Servers: targets.yml

[`targets.yml`](targets.yml) is the single list of monitored servers: name, host, port (default 1433), `encrypt`, `trust_server_certificate` (`true` for lab self-signed certificates, `false` plus a CA bundle in production) and an optional `host_exporter`. After editing it:

```powershell
python tools/render_targets.py          # or, with no Python installed:
docker run --rm -v "${PWD}:/repo" -w /repo python:3.12.16-slim python tools/render_targets.py
docker compose up -d --force-recreate
```

It regenerates `sql_exporter/sql_exporter.yml`, the Grafana mssql datasources and `prometheus/targets/host_exporters.yml`; plan-bridge reads `targets.yml` itself (mounted read-only). CI fails if the generated files drift from `targets.yml`.

### Host OS metrics

The **Host OS** tab needs **windows_exporter** (Windows, port 9182) or **node_exporter** (Linux, port 9100) on each SQL Server host. Install it, set `host_exporter:` `enabled: true` for that server in `targets.yml` and run `render_targets.py`; Prometheus picks the target up within a minute. Install snippets are in [docs/PRODUCTION.md](docs/PRODUCTION.md#host-os-metrics). Until then the tab explains what to do, and the `host_os` job simply has no targets. Leave `host_exporter.enabled: false` for any server where the exporter is not installed yet. The dashboard queries work with windows_exporter 0.30 and later (including 0.32, which renamed several metrics), with older windows_exporter releases, and with node_exporter on Linux.

### Container hardening

Every service in `docker-compose.yml` runs with `no-new-privileges`, `cap_drop: [ALL]`, memory and CPU limits (override with `*_MEM_LIMIT` / `*_CPUS` in `.env`), a real healthcheck and rotated logs; Prometheus keeps 30 days or 10 GB, whichever comes first (`PROMETHEUS_RETENTION_TIME` / `PROMETHEUS_RETENTION_SIZE`).

### Production

For a team or a real estate, use the overlay: **[docs/PRODUCTION.md](docs/PRODUCTION.md)** covers Caddy HTTPS + authentication (basic_auth or SSO), Docker secrets (`secrets/`, git-ignored), strict CA-validated SQL Server TLS, scaling `targets.yml`, gMSA / Kerberos notes, alert routing to Slack / Teams / PagerDuty / e-mail, and backing up the three volumes.

```powershell
docker compose -f docker-compose.yml -f docker-compose.prod.yml config -q
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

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

Grafana dashboard data links, the Plan Visualizer and Failovers tabs, and the failover alert's annotation point to plan-bridge at `http://localhost:8080` by default. If you change `PLAN_BRIDGE_PORT`, or open Grafana from another machine, set `public_urls.plan_bridge` in `targets.yml` and run `tools/render_targets.py`, which rewrites the dashboard links (update the annotation in `grafana/provisioning/alerting/alert-rules.yml` yourself). Prometheus and Grafana reach plan-bridge inside Docker at `plan-bridge:8080`, which never changes.

## Alerting

Grafana Unified Alerting is provisioned from `grafana/provisioning/alerting/` and loads with zero clicks. Every rule is a Prometheus instant query (A) plus a threshold (C), and runs every minute in the **SQL Server Alerts** folder. The original 11 rules:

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
| Query Store plan regression / flip | a query's recent plan is ≥ 2.5× slower than its best plan of the last 14 days | warning |
| Query Store forced plan failed | `force_failure_count` > 0 | warning |
| Query Store READ_ONLY or ERROR | `actual_state` differs from `desired_state`, or state is READ_ONLY / ERROR | warning |
| Query Store storage high | Query Store storage > 85 % of `max_storage_size_mb` (threshold configurable) | warning |
| TempDB space high | TempDB allocated > 85 % for 5 m (threshold configurable) | warning |
| TempDB version store high | version store > 2048 MB for 10 m (threshold configurable) | warning |
| TempDB version store long transaction | oldest snapshot / RCSI transaction > 1800 s for 5 m (threshold configurable) | warning |
| TempDB allocation contention | > 5 tasks waiting on TempDB PFS/GAM/SGAM `PAGELATCH_*` for 2 m (threshold configurable) | warning |

**Contact points.** The default contact point is a webhook to plan-bridge (`http://plan-bridge:8080/alerts/webhook`), so notifications work end to end with no external service. Open http://localhost:8080/alerts to see the alerts that are firing now (plan-bridge reads Grafana's live Alertmanager API when it can, and falls back to the webhook history if Grafana is unreachable). `/alerts?all=1` is the notification history. The last 200 notifications are saved to `alerts.json` on the `plan_bridge_data` volume (atomic writes), so the history **survives restarts and rebuilds**. `contact-points.yml` also has commented, ready-to-enable examples for **Slack**, **Microsoft Teams** and **Email**. Put the webhook URL or SMTP settings in `.env`, uncomment the block, and point `notification-policies.yml` at it. For production, [`contact-points.prod.yml.example`](grafana/provisioning/alerting/contact-points.prod.yml.example) adds **PagerDuty** and reads every webhook URL / key from a Docker secret (`$__file{...}`); see [Alert routing](docs/PRODUCTION.md#alert-routing). Critical alerts repeat hourly; everything else repeats every 4 hours.

Provisioned rules are read-only in the UI. To change a threshold, edit `alert-rules.yml` and run `docker compose restart grafana`. Note that rule templates use `.Labels` / `.Values` rather than `$labels`, because Grafana expands `$VARIABLES` from the environment inside provisioning files.

### Configurable alerts and Daily Checks

Which alert rules are active, and their thresholds, pending periods and severities, live in [`alerts.yml`](alerts.yml) next to `targets.yml`. `tools/render_targets.py` renders `grafana/provisioning/alerting/alert-rules.yml` from it, and only **enabled** rules are written there.

The easiest way to change them is the **Alert Config** button on the **Alerts** page, [http://localhost:8080/alerts/config](http://localhost:8080/alerts/config). Tick the rules you want, adjust **threshold**, **for** and **severity**, then click **Save & Reload Grafana Alerts**. plan-bridge writes `alerts.yml`, regenerates `alert-rules.yml` and calls Grafana's alerting provisioning reload, and the banner reports the reload result. You can also edit `alerts.yml` by hand and run `python tools/render_targets.py`.

The catalogue has 39 rules:

- the **11 original rules** (instance down, Always On queues and synchronisation, unacknowledged failover, disk space, full backup overdue, suspect pages, failed Agent jobs, deadlock bursts, long blocking, sysadmin / securityadmin drift), all enabled by default;
- **20 Daily Checks** modelled on [`Invoke-SqlEstateChecks_v2.ps1`](https://github.com/rafinnerty/dbastuff), collected by `sql_exporter/collectors/daily_checks.collector.yml`:
  - *Backups*: differential backup overdue (26 h), log backup overdue (20 min), Type 7 / snapshot backups in the last 8 days;
  - *Integrity*: DBCC CHECKDB overdue (7 days, from `DATABASEPROPERTYEX(name, 'LastGoodCheckDbTime')`), and DBCC CHECKDB overdue on an AG secondary (7 days, cert-signed opt-in);
  - *Database health*: not ONLINE / read-only / standby (**enabled by default**, critical), AUTO_SHRINK, PAGE_VERIFY not CHECKSUM, TRUSTWORTHY, owner not sa, compatibility level below model, percent autogrowth;
  - *Security*: sa login enabled, BUILTIN logins, risky sp_configure options, startup procedures;
  - *Instance*: VISIBLE OFFLINE CPU cores, SQL Server restarted within 24 h;
  - *SQL Agent*: jobs not owned by sa, jobs running longer than usual;
- **4 Query Store rules**, collected by `sql_exporter/collectors/sqlserver_query_store.collector.yml` with the same least-privilege login (`VIEW SERVER STATE` + `VIEW DATABASE STATE`, never `sysadmin`):
  - plan regression / flip (`sqlobs-qs-plan-regression`, enabled, warning): a query's recent plan is at least 2.5× slower than its best plan of the last 14 days;
  - forced plan failed (`sqlobs-qs-force-plan-failed`, enabled, warning);
  - Query Store READ_ONLY or ERROR (`sqlobs-qs-read-only`, enabled, warning);
  - Query Store storage high (`sqlobs-qs-storage-high`, enabled, warning, default > 85 %).
- **4 TempDB & Version Store rules**, collected by `sql_exporter/collectors/sqlserver_tempdb.collector.yml` with the same least-privilege login (`VIEW SERVER STATE` + `CONNECT ANY DATABASE`, never `sysadmin`):
  - TempDB space high (`sqlobs-tempdb-space-high`, enabled, warning, default > 85 % for 5 m);
  - TempDB version store high (`sqlobs-tempdb-version-store-high`, enabled, warning, default > 2048 MB for 10 m);
  - TempDB version store long transaction (`sqlobs-tempdb-version-store-long-txn`, enabled, warning, default > 1800 s / 30 min for 5 m);
  - TempDB allocation contention (`sqlobs-tempdb-allocation-contention`, enabled, warning, default > 5 PFS/GAM/SGAM waiters for 2 m).

Apart from **Database not ONLINE / read-only / standby**, the Daily Checks are **disabled by default**, so you opt into the ones that fit your estate. The Query Store and TempDB rules are enabled by default. All of them use only the permissions `sql_exporter_mon` already has. Databases where Query Store is OFF, unreadable, or on a secondary replica that cannot serve Query Store are skipped so scrapes never error.

**Elevated checks (certificate-signed, opt-in).** [`scripts/enable-elevated-checks.sql`](scripts/enable-elevated-checks.sql) creates the certificate `cert_sqlobs_elevated_checks`, the certificate-mapped login `sqlobs_elevated_cert_login` (no password, cannot log in, sysadmin only inside signed modules), and the read-only procedure `master.dbo.usp_observability_elevated_checks`. The procedure is signed with the certificate, the private key is then removed, and `sql_exporter_mon` gets **only EXECUTE** on it. It supports `checkdb_errorlog` (CHECKDB completions in the error log, for checks run on AG secondaries) and `checkdb_dbinfo` (`DBCC DBINFO` for builds older than SQL Server 2016 SP2 / 2017 CU9). After running it, tick **Elevated checks installed** on the Alert Config page (or set `elevated_checks_enabled: true`) before enabling a rule badged **Cert-Signed Opt-In**. Until the procedure exists, the secondary CHECKDB query returns no rows.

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

**Acknowledging.** Open http://localhost:8080/ag-failovers (the **Failovers** tab, or click either failover KPI). Each AG shows its current primary, an **Unacknowledged Failover** / **Acknowledged** / **No Failover** badge, the failover time in UTC, and how long ago it happened (`2h 14m ago`, `3d 4h ago`). Click **Acknowledge Failover**, optionally with your name and a note such as *Planned patching failover*. **AG Failover Status** goes back to green `OK`, **Last AG Failover** keeps showing the elapsed time but turns green and is labelled `Acked`, the alert resolves on the next evaluation, and the acknowledgement is added to the **Failover & Acknowledgement History** table. If the AG fails over again, the new failover is unacknowledged, so the alert fires again.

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
| `GET /alerts/config`, `GET/POST /api/alerts/config` | Alert Config page and API: enable, disable and tune alert rules (writes `alerts.yml`, renders `alert-rules.yml`, reloads Grafana alerting) |
| `POST /alerts/webhook`, `GET /alerts` | The Grafana alert webhook receiver; `/alerts` lists currently firing alerts (live Grafana when reachable), `/alerts?all=1` the last 200 notifications (persisted in `alerts.json`) |
| `GET /ag-failovers` | Always On failover tracker: current primary, failover status and how long ago, **Acknowledge Failover** form, full history |
| `POST /ag-failovers/ack` | Acknowledge a failover. Takes `ag_name`, `failover_ts` and optional `ack_by`, `note`, as a form or JSON. Returns `303` back to the page, or JSON with `Accept: application/json`. Cross-site posts are refused |
| `GET /metrics` | Prometheus metrics for failover tracking (see above) |
| `GET /health` | JSON status |

The visualizer file is never modified. plan-bridge appends a small bootstrap that calls the visualizer's own `loadFile()` entry point. Inputs are validated (targets allow-listed from `targets.yml`, numeric IDs, hex plan handles) and every query uses bound parameters. Behind the production reverse proxy, plan-bridge is served under `/bridge/` and prefixes its own links and redirects accordingly (`public_urls.plan_bridge` in `targets.yml`, or `PLAN_BRIDGE_BASE_URL` / `PLAN_BRIDGE_ROOT_PATH`).

## Permissions (least privilege)

`create-monitoring-login.sql` grants the following:

- **Server:** `CONNECT SQL`, `VIEW SERVER STATE` (DMVs, XE, live plans, missing-index and index-usage DMVs), `VIEW ANY DEFINITION` (role membership, `sys.sql_logins` policy flags, metadata) and `CONNECT ANY DATABASE`.
- **Every writable user database:** `VIEW DATABASE STATE` (Query Store, `dm_db_index_operational_stats`, partition stats).
- **tempdb:** no persistent user (tempdb is recreated at restart). `CONNECT ANY DATABASE` plus `VIEW SERVER STATE` is enough for `dm_db_file_space_usage`, session / task space, snapshot transactions and PAGELATCH waits. `create-monitoring-login.sql` impersonates `sql_exporter_mon` and probes those DMVs so a fresh setup fails immediately if tempdb is unreadable.
- **msdb:** `SQLAgentReaderRole`, plus `SELECT` on `dbo.sysjobs`, `dbo.sysjobhistory`, `dbo.sysjobactivity`, `dbo.syssessions`, `dbo.backupset` and `dbo.suspect_pages`.
- **Never** `sysadmin`, `securityadmin` or `xp_readerrorlog`. Failed logins and critical errors come from the `dba_observability_audit` and `system_health` XE sessions instead.

`sys.dm_db_stats_properties` needs `SELECT` on the table (or `db_owner`/`db_ddladmin`), so the Stale Statistics panel falls back to `sys.sysindexes.rowmodctr` for the modification counter, and `rows_sampled` stays empty without that extra right. If you add or restore databases, re-run the script so they get `VIEW DATABASE STATE`.

## Passwords and the connection string

sql_exporter does **not** expand `${VAR}` in `sql_exporter.yml`, so the committed config holds the placeholder `__SQL_EXPORTER_PASSWORD__`. At startup, `docker-entrypoint.sh` percent-encodes `SQL_EXPORTER_PASSWORD` from `.env` and writes a runtime copy to `/tmp`. Grafana expands `${SQL_EXPORTER_PASSWORD}` in the datasource provisioning, and plan-bridge reads it from the environment. `.env` is git-ignored and never committed.

In production, use **Docker secrets** instead: every service accepts `SQL_EXPORTER_PASSWORD_FILE` (the file wins; trailing newlines, CRLF and a BOM are stripped), Grafana's admin password comes from `GF_SECURITY_ADMIN_PASSWORD__FILE`, and `docker-compose.prod.yml` wires both from `secrets/` (git-ignored). See [secrets/README.md](secrets/README.md).

## Verification and CI

**CI** (`.github/workflows/ci.yml`, on every push and PR) runs:

- `tools/render_targets.py --check`: the generated files match `targets.yml`
- pulls every pinned image from both Compose files (including Caddy)
- `sql_exporter --config.check` on `sql_exporter.yml` + all collectors, using the pinned image, plus the entrypoint with a `SQL_EXPORTER_PASSWORD_FILE` secret
- the Grafana entrypoint wrapper exporting `SQL_EXPORTER_PASSWORD` from its secret file
- `promtool check config prometheus/prometheus.yml` (including the `host_os` file_sd targets), using the pinned image
- `caddy validate` on `caddy/Caddyfile`
- `tools/ci/validate_repo.py`, which checks:
  - dashboard JSON is valid, UIDs are unique, and every dashboard has panels and queries
  - the top tab bar is identical on every dashboard, and every tab resolves to a dashboard
  - every `mssql_*` metric used by a panel or alert exists in a collector or in plan-bridge's `AG_METRICS`
  - the failover tracking wiring: the `plan_bridge` scrape job, the `plan_bridge_data` volume, the alert rule, both KPI panels, the **Failovers** tab, and this README's security note
  - alerting YAML: unique rule UIDs, conditions and refIds, severities, contact points and receivers, and no unescaped `$`
  - collector YAML and Docker Compose image pinning
  - container hardening (no-new-privileges, `cap_drop: ALL`, limits, healthchecks, retention), the production overlay (Caddy, secrets, no direct ports), the `host_os` job and Host OS dashboard, and **no overlapping panels** on any dashboard
- `docker compose config` for the lab default **and** `-f docker-compose.yml -f docker-compose.prod.yml`
- Python syntax checks, plus plan-bridge route and unit tests (`plan-bridge/test_app.py`), covering `targets.yml` loading, `*_FILE` secrets, persistent alerts, reverse-proxy links and `render_targets.py`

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

Richard Armstrong-Finnerty and Grok Bot built this entire stack together. That includes the architecture, the sql_exporter collectors and monitoring permissions, the Grafana dashboards and alerts, plan-bridge, the Deadlock Analyzer and the acknowledgeable Always On failover tracking, the production hardening (targets.yml inventory, Caddy HTTPS + auth, Docker secrets, strict TLS, Host OS metrics, persistent alert history), live testing against sql1 and sql2 in the Hyper-V lab, and the CI checks. Richard's monitoring requirements and lab testing drove the work, and we designed, wrote, fixed and tested the stack together along the way.

The plan visualizer itself, `plan_visualizer_v4.html`, comes from Richard's earlier [dbaStuff](https://github.com/rafinnerty/dbaStuff) project.

## License

[MIT](LICENSE) © 2026 Richard Armstrong-Finnerty
