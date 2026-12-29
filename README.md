# SQL Server observability stack (Prometheus + sql_exporter + Grafana + plan visualizer + deadlock analyzer)

A small Docker Compose stack that monitors the Hyper-V SQL Server 2025 lab:

| Component | Image | Port | Role |
| --- | --- | --- | --- |
| sql_exporter | `burningalchemist/sql_exporter:latest` (0.25.1 at time of writing) | 9399 | Runs DMV queries against sql1 and sql2 and exposes Prometheus metrics |
| Prometheus | `prom/prometheus:latest` | 9090 | Scrapes sql_exporter every 15s and stores the time series (30 days) |
| Grafana | `grafana/grafana-oss:latest` | 3000 | Dashboards; Prometheus and two Microsoft SQL Server datasources, plus four dashboards, are provisioned automatically |
| plan-bridge | built from `plan-bridge/` (`python:3.12-slim` + pymssql) | 8080 | Fetches a plan from Query Store and opens it in `plan_visualizer_v4.html`; Deadlock Analyzer for `system_health` deadlock graphs |

Targets: **sql1** `10.0.0.11:1433` and **sql2** `10.0.0.12:1433` (availability group `AG_Lab`).

```
sql1 ─┐                                   ┌────────────┐
      ├─ DMV queries ─> sql_exporter:9399 <─ scrape ─ Prometheus:9090 <─ Grafana:3000
sql2 ─┘                                   └────────────┘
  │                                              │
  │ Query Store (direct SQL) ─────────────────────┘
  ├── Query Store plan XML ─> plan-bridge:8080 ─> plan_visualizer_v4.html
  └── system_health deadlocks ─> plan-bridge:8080/deadlock ─> Deadlock Analyzer (.xdl download)
```

## Layout

```
docker-compose.yml
.env.example                         copy to .env
prometheus/prometheus.yml
sql_exporter/sql_exporter.yml        jobs mode, one target per SQL Server
sql_exporter/docker-entrypoint.sh    injects the password from .env at startup
sql_exporter/collectors/sqlserver_core.collector.yml
sql_exporter/collectors/sqlserver_storage.collector.yml   volumes, file sizes, VLFs, log reuse wait, tempdb
sql_exporter/collectors/sqlserver_ops.collector.yml       Agent jobs, backups, deadlocks, blocking, memory, health, security
grafana/provisioning/datasources/prometheus.yml
grafana/provisioning/datasources/mssql.yml   SQL Server - sql1 and SQL Server - sql2
grafana/provisioning/dashboards/dashboards.yml
grafana/dashboards/sql-server-overview.json
grafana/dashboards/query-store-drilldown.json
grafana/dashboards/storage-capacity-trending.json
grafana/dashboards/ops-security-deadlocks.json
plan-bridge/Dockerfile
plan-bridge/app.py
plan-bridge/static/plan_visualizer_v4.html   from github.com/rafinnerty/dbaStuff
scripts/create-monitoring-login.sql
```

## Setup on the Windows 11 host

1. **Install Docker Desktop** (WSL2 backend) and check it works:
   ```powershell
   docker version
   docker compose version
   ```
2. **Create the monitoring login** on sql1 and on sql2. Open `scripts/create-monitoring-login.sql`, replace `CHANGE_ME_STRONG_PASSWORD`, and run it as sysadmin on each instance. If you already ran an earlier version, run this one again: it is safe to re-run, keeps the existing password, and adds the access the Query Store dashboard and the Ops, Security & Deadlocks dashboard need (see **Permissions**). SQL authentication (mixed mode) must be enabled; the script explains how to check.
3. **Copy this folder to Windows**, for example `C:\SQLDBA\sql-observability`, and create the secrets file:
   ```powershell
   cd C:\SQLDBA\sql-observability
   Copy-Item .env.example .env
   notepad .env    # set SQL_EXPORTER_PASSWORD and the Grafana admin password
   ```
4. **Start the stack**:
   ```powershell
   docker compose up -d --build
   docker compose ps
   docker compose logs sql_exporter
   ```
5. **Check it**:
   - sql_exporter metrics: http://localhost:9399/metrics (look for `target="sql1"` and `target="sql2"`)
   - Prometheus targets: http://localhost:9090/targets (both jobs should be UP)
   - Grafana: http://localhost:3000, folder **SQL Server**, dashboards **SQL Server Overview**, **Query Store & Plan Analyzer**, **SQL Server Storage, Disk & TempDB Trending**, **SQL Server Ops, Security & Deadlock Analysis**
   - plan-bridge: http://localhost:8080/health, http://localhost:8080 (the visualizer on its own) and http://localhost:8080/deadlock?target=sql1 (latest deadlock)

Stop with `docker compose down`. Add `-v` only if you also want to delete the stored Prometheus and Grafana data.

## Metrics

| Metric | Source | Type |
| --- | --- | --- |
| `up` (automatic, per `target`) | sql_exporter ping | gauge |
| `mssql_instance_up` | collector query | gauge |
| `mssql_user_connections` | `sys.dm_os_performance_counters` | gauge |
| `mssql_batch_requests_total` | `sys.dm_os_performance_counters` | counter |
| `mssql_page_life_expectancy_seconds` | `sys.dm_os_performance_counters` (lowest across buffer nodes) | gauge |
| `mssql_buffer_cache_hit_ratio` | `sys.dm_os_performance_counters` (ratio / base, 0-100) | gauge |
| `mssql_wait_time_ms_total`, `mssql_signal_wait_time_ms_total` | `sys.dm_os_wait_stats` (benign waits excluded), label `wait_type` | counter |
| `mssql_io_stall_read_ms_total`, `mssql_io_stall_write_ms_total`, `mssql_io_reads_total`, `mssql_io_writes_total` | `sys.dm_io_virtual_file_stats`, labels `db`, `file_type` | counter |
| `mssql_ag_log_send_queue_kb`, `mssql_ag_redo_queue_kb` | `sys.dm_hadr_database_replica_states`, labels `ag_name`, `replica`, `db` | gauge |

Every series also carries `target` (`sql1` or `sql2`) and `exported_job="sqlserver"`. Prometheus keeps its own `job="sql_exporter"` label, so the exporter's job label is renamed to `exported_job`. Use `target` to pick an instance.

Useful PromQL:

```promql
sum by (target) (rate(mssql_batch_requests_total[5m]))
topk(10, sum by (target, wait_type) (rate(mssql_wait_time_ms_total[5m])))
100 * sum by (target) (rate(mssql_signal_wait_time_ms_total[5m]))
    / sum by (target) (rate(mssql_wait_time_ms_total[5m]))
```

## Dashboards

Every dashboard has the same row of tabs across the top, in this order: **Overview**, **Query Store & Plans**, **Storage & TempDB**, **Ops, Security & Deadlocks**, and **Plan Visualizer** (opens http://localhost:8080 in a new tab). The dashboard tabs keep the current time range.

| Dashboard | Data source | What it shows |
| --- | --- | --- |
| SQL Server Overview | Prometheus | Instance status, batch requests/sec, PLE, connections, buffer cache hit ratio, signal wait %, top waits, I/O latency, AG queues |
| Query Store & Plan Analyzer | SQL Server - sql1 / sql2 (direct) | Top N expensive queries, duration and CPU trend, multi-plan queries, with links that open a plan in the plan visualizer |
| SQL Server Storage, Disk & TempDB Trending | Prometheus | Volume free %, available space trend, 30-day disk forecast, database file size trend, VLF counts, tempdb breakdown, log reuse waits |
| SQL Server Ops, Security & Deadlock Analysis | Prometheus + SQL Server - sql1 / sql2 (direct) | Agent jobs, backups, deadlocks with one-click analysis, blocking, failed logins, important errors, memory clerks, suspect pages, config drift |

### Query Store & Plan Analyzer

Variables:

- **SQL Server** (`$ds`): switches between the `SQL Server - sql1` and `SQL Server - sql2` datasources.
- **Database** (`$database`): online databases on that instance with Query Store enabled.
- **Top N** (`$top_n`): 3, 5, 10 or 20. Default 3.
- **Sort by** (`$sort_by`): `cpu`, `duration` or `reads`. Default `cpu`.
- **query_id** (`$query_id`): `All` shows the Top N queries in the trend panel; pick one query_id to follow just that query.

The panels use the dashboard time range. Query Store interval timestamps are `datetimeoffset` in UTC, and Grafana's `$__timeFrom()` / `$__timeTo()` are UTC, so the queries compare them as `datetimeoffset`.

The database name cannot be a bound parameter in a three-part name, so each panel builds dynamic SQL and wraps the name with `QUOTENAME()`. Top N and sort order are passed as `sp_executesql` parameters and checked before use.

Enable Query Store in a database you want to inspect, for example:

```sql
ALTER DATABASE [AgTest] SET QUERY_STORE = ON;
```

On an availability group secondary, Query Store data is only collected when Query Store for secondary replicas is enabled. Otherwise use sql1 (the primary) in the SQL Server dropdown.

### Opening a plan in plan_visualizer_v4

In the Top N and Multi-Plan tables, click **plan_id** or **Analyze**. Grafana opens a new tab:

```
http://localhost:8080/plan?target=sql1&db=AgTest&plan_id=42
```

`target` comes from `LOWER(@@SERVERNAME)` in the query, so it matches the plan-bridge allowlist (`sql1`, `sql2`).

plan-bridge then:

1. Checks `target` against the allowlist and `plan_id` is a positive integer.
2. Looks up `db` in `sys.databases` with a bound parameter. Only a name that exists is used, and it is quoted with `QUOTENAME`-style bracket quoting before `USE`.
3. Reads `query_plan` from `sys.query_store_plan` and the SQL text from `sys.query_store_query_text`, using the `sql_exporter_mon` login and `SQL_EXPORTER_PASSWORD`.
4. Returns the unchanged `plan_visualizer_v4.html` with a small bootstrap script added just before `</body>`. The plan XML is embedded as JSON inside a `<script type="application/json">` block, with `<`, `>` and `&` escaped so the XML cannot break out of the script.
5. On page load the bootstrap calls the visualizer's own `loadFile(text)` function, the same entry point used by **Paste plan**, **Open file** and drag-and-drop. A small bar at the bottom left shows the server, database, query_id and plan_id.

If the database or plan does not exist, Query Store is off, or the connection fails, plan-bridge returns a short error page instead.

`plan-bridge/static/plan_visualizer_v4.html` is a copy of `plan-visualizer/plan_visualizer_v4.html` from [rafinnerty/dbaStuff](https://github.com/rafinnerty/dbaStuff). To update it, replace that file; no edits to the visualizer are required.

### SQL Server Ops, Security & Deadlock Analysis

Two dropdowns at the top: **SQL Server (metrics)** (`$target`) filters the Prometheus panels, and **SQL Server (tables)** (`$ds`) chooses which instance the direct SQL Server tables read from. The panels are grouped in collapsible rows:

| Row | Panels |
| --- | --- |
| Health & Live KPIs | Failed Agent jobs (24h), deadlocks in the time range, blocked sessions, waiting memory grants, suspect pages, non-online databases |
| Deadlocks & Blocking | Deadlocks and blocking trend, recent deadlocks from `system_health` with an **Analyze Deadlock** link, live head blockers and blocking chains |
| Security & Critical Errors | Failed logins and security errors, important `error_reported` events from `system_health` |
| Agent Jobs & Backups | Backup freshness and compliance per database, failed and running SQL Agent jobs |
| Memory & Config Drift | Top 8 memory clerks (stacked), database configuration drift and health |

Times: Extended Events and ring buffer times are shown in UTC. Backup and SQL Agent history times are SQL Server local time.

Limits worth knowing:

- `system_health` keeps a limited history and records `error_reported` for severity 20 and above plus a fixed list of errors (for example 701, 802, 8645, 17803). Errors such as 823 or 824 appear only if they were captured there.
- The `RING_BUFFER_SECURITY_ERROR` ring buffer holds only recent security errors and does not store the login name. It records security errors even when failed logins are not written to the error log.
- Backup history is read from `msdb` on the instance you select. On an availability group secondary that is the secondary's own history, so check backup freshness on the primary.

### Deadlock Analyzer

In **Recent Deadlocks**, click **Analyze Deadlock** (or the victim SPID). Grafana opens:

```
http://localhost:8080/deadlock?target=sql1&ts=2026-12-29T13:05:07.123Z
```

- `target` must be `sql1` or `sql2`. `ts` is optional: omitted or `latest` shows the newest deadlock. Otherwise it must be an ISO 8601 timestamp, matched to the nearest deadlock within 2 seconds. The timestamp is only compared in Python; it is never put into SQL.
- plan-bridge reads `xml_deadlock_report` events from the `system_health` file target (`system_health*.xel`) and from its ring buffer target, and merges them.
- The page shows a summary (server, time, victim SPID, resource types, objects), root-cause hints, the victim and survivor side by side (login, host, app, database, isolation level, lock mode, wait resource, input buffer and execution stack), a resource contention table (owners and waiters), the raw XML, and **Previous** / **Next** links. **Download .xdl** saves the graph as a file that SSMS opens as a deadlock graph.
- All text from SQL Server, including the SQL in the input buffer, is HTML-escaped before it is shown.
- If there are no deadlocks yet, the page says so and includes a collapsible "Want to test it?" script that causes a harmless deadlock between two sessions in `AgTest`.

## Storage metrics

Collected by `sqlserver_storage` (at most once a minute):

| Metric | Source | Labels |
| --- | --- | --- |
| `mssql_volume_total_bytes`, `mssql_volume_available_bytes` | `sys.dm_os_volume_stats` + `sys.master_files` | `volume_mount_point`, `logical_volume_name` |
| `mssql_db_file_size_bytes` | `sys.master_files` (allocated size) | `db`, `file_name`, `file_type` |
| `mssql_db_log_vlf_count` | `sys.dm_db_log_info` | `db` |
| `mssql_db_log_reuse_wait` | `sys.databases.log_reuse_wait_desc` (value 1) | `db`, `log_reuse_wait` |
| `mssql_tempdb_space_mb` | `tempdb.sys.dm_db_file_space_usage` | `bucket` (`user_objects`, `internal_objects`, `version_store`, `unallocated`) |

## Ops and security metrics

Collected by `sqlserver_ops` (at most once a minute):

| Metric | Source | Type |
| --- | --- | --- |
| `mssql_agent_failed_jobs_24h` | `msdb.dbo.sysjobhistory` (job outcome rows, last 24 hours) | gauge |
| `mssql_agent_running_jobs` | `msdb.dbo.sysjobactivity` (current Agent session) | gauge |
| `mssql_agent_disabled_jobs` | `msdb.dbo.sysjobs` | gauge |
| `mssql_backup_age_hours` (labels `db`, `type` = `D`, `I`, `L`) | `msdb.dbo.backupset` + `sys.databases`; `99999` = never backed up | gauge |
| `mssql_deadlocks_total` | `sys.dm_os_performance_counters` (`Number of Deadlocks/sec`, `_Total`) | counter |
| `mssql_blocked_sessions`, `mssql_max_blocking_seconds` | `sys.dm_exec_requests` | gauge |
| `mssql_memory_clerk_mb` (label `clerk`) | `sys.dm_os_memory_clerks` (top 8) | gauge |
| `mssql_memory_grants_waiting` | `sys.dm_exec_query_memory_grants` | gauge |
| `mssql_suspect_pages_total` | `msdb.dbo.suspect_pages` | gauge |
| `mssql_db_not_online_count` | `sys.databases` | gauge |
| `mssql_db_config_drift_count` (label `issue`) | `sys.databases` (`auto_close`, `auto_shrink`, `page_verify_not_checksum`) | gauge |
| `mssql_security_errors_ring_buffer` | `sys.dm_os_ring_buffers` (`RING_BUFFER_SECURITY_ERROR`) | gauge |

The 30-day forecast uses `predict_linear(mssql_volume_available_bytes[6h], 30 * 86400)`. It is only meaningful once Prometheus has some history, and it assumes the last 6 hours continue in a straight line. Prometheus retention is 30 days.

## Permissions

`scripts/create-monitoring-login.sql` grants `CONNECT SQL`, `VIEW SERVER STATE`, `VIEW ANY DEFINITION` and `CONNECT ANY DATABASE`, then creates the `sql_exporter_mon` user and grants `VIEW DATABASE STATE` in each online, writable user database. In `msdb` it creates the user, adds it to `SQLAgentReaderRole`, and grants `SELECT` on `dbo.backupset` and `dbo.suspect_pages`. The login is never made a member of `sysadmin` or `securityadmin`.

- Query Store views need `VIEW DATABASE STATE` (SQL Server 2016-2019) or `VIEW DATABASE PERFORMANCE STATE` (SQL Server 2022+). `VIEW SERVER STATE` covers `VIEW SERVER PERFORMANCE STATE`.
- `CONNECT ANY DATABASE` lets the login enter every database, including databases created later, without any permission inside them beyond connecting. That also covers AG secondary replicas, where the databases are read-only and `CREATE USER` is not allowed. The per-database loop skips read-only databases; users created on the primary are copied to the secondary with the database.
- `tempdb.sys.dm_db_file_space_usage`, `sys.dm_os_volume_stats` and `sys.dm_db_log_info` are covered by `VIEW SERVER STATE`.
- SQL Agent job tables need `SQLAgentReaderRole` in `msdb`; backup history and suspect pages need `SELECT` on those two `msdb` tables.
- Deadlock graphs, failed logins and important errors are read from the built-in `system_health` Extended Events session and from `sys.dm_os_ring_buffers`, which need only `VIEW SERVER STATE`. `xp_readerrorlog` is not used because it needs `sysadmin` (or `securityadmin`).

If the login was created with an earlier version of the script, re-run the new script on sql1 and sql2. If the login already exists, leave the password placeholder as it is; the existing password is kept.

## Passwords and the connection string

sql_exporter 0.25 does **not** expand `${VAR}` inside `sql_exporter.yml`, and environment variables can only override the DSN in single-target mode, not in multi-target `jobs` mode. So the committed config contains the placeholder `__SQL_EXPORTER_PASSWORD__`. At container start, `docker-entrypoint.sh` percent-encodes `SQL_EXPORTER_PASSWORD` from `.env`, writes a runtime copy of the config to `/tmp`, and starts the exporter. `.env` is git-ignored. Grafana does expand `${SQL_EXPORTER_PASSWORD}` in provisioning files, and `docker-compose.yml` passes that variable into the Grafana container for the two Microsoft SQL Server datasources. plan-bridge reads the same variable from `.env`.

DSN form (go-mssqldb URL format, parsed through dburl):

```
sqlserver://sql_exporter_mon:<password>@10.0.0.11:1433?database=master&encrypt=true&trustservercertificate=true&app+name=sql_exporter
```

Parameter names are case-insensitive, so `TrustServerCertificate=true` is equivalent to `trustservercertificate=true`.

## Notes and caveats

- **Network reachability.** The containers must be able to reach `10.0.0.11` and `10.0.0.12` on TCP 1433. Docker Desktop routes through the Windows host, and the Windows host reaches the lab via `vEthernet (RAF-ClusterNet)`. If `up` stays 0, check from Windows with `Test-NetConnection 10.0.0.11 -Port 1433`, and check the Windows firewall and SQL Server's TCP/IP setting.
- **Always On.** With no availability group the AG query returns no rows, which is not an error. Each replica reports the queues it knows about, so the dashboard uses `max by (ag_name, replica, db)` to avoid counting the same queue twice.
- **Counter resets.** Wait stats, performance counters and file stats reset when SQL Server restarts. They are exported as counters, and `rate()` handles the reset.
- **Image tags.** `latest` is convenient for a lab. For a reproducible showcase, pin versions, for example `burningalchemist/sql_exporter:0.25.1`.
- Validate the exporter config without starting anything:
  ```powershell
  docker compose run --rm --entrypoint /bin/sql_exporter sql_exporter --config.check --config.file=/etc/sql_exporter/sql_exporter.yml
  ```
  This checks the template as written, with the placeholder still in the password position. The YAML structure is what gets validated.
