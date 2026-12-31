# Running SQL Server Observability in production

The default `docker compose up -d` is built for a single DBA workstation or home lab: every
port is published on `127.0.0.1` only, passwords live in a git-ignored `.env`, and SQL Server
certificates are trusted rather than validated. This guide turns the same stack into something
you can run for a team against a real estate. Nothing here changes the lab default.

| Concern | Lab default | Production |
| --- | --- | --- |
| Access | Ports on `127.0.0.1` | **Caddy** on 443: HTTPS + authentication; no other host ports (Prometheus on 127.0.0.1 only) |
| plan-bridge auth | None (local-only) | **basic_auth** (bcrypt) or **SSO** via oauth2-proxy `forward_auth` |
| Secrets | `.env` | **Docker secrets** from `./secrets/` (git-ignored) via `*_FILE` variables |
| SQL Server TLS | `TrustServerCertificate=true` | **Validated** against your CA (`trust_server_certificate: false` + `certs/ca.crt`) |
| Inventory | `targets.yml` (sql1, sql2) | `targets.yml`: add servers once, `render_targets.py` updates everything |
| OS metrics | Off | `windows_exporter` / `node_exporter` + the **Host OS** dashboard |
| Alert delivery | plan-bridge webhook, persisted to `alerts.json` | Slack, Teams, PagerDuty, e-mail (plus the persisted history) |
| Containers | Hardened (same in both) | no-new-privileges, `cap_drop: ALL`, memory/CPU limits, healthchecks, log rotation, 30 d / 10 GB retention |

## Architecture

```text
                    Browsers (DBAs, on-call)
                              │ HTTPS 443 (HTTP 80 redirects)
                              ▼
          ┌──────────────── Caddy (caddy:2.11.9-alpine) ────────────────┐
          │ TLS: ACME (Let's Encrypt) │ internal CA │ your own cert      │
          │  /          -> grafana:3000      (Grafana login / SSO)       │
          │  /bridge/*  -> plan-bridge:8080  (basic_auth or SSO)         │
          └───────────────────────────┬─────────────────────────────────┘
                                      │ Docker network "monitoring" (no host ports)
     ┌──────────────┬─────────────────┼──────────────────┬────────────────────┐
     ▼              ▼                 ▼                  ▼                    │
 sql_exporter   Prometheus        Grafana           plan-bridge               │
  :9399          :9090 ◄── 127.0.0.1 only (admins / SSH tunnel)                │
     │  ▲           │  scrapes sql_exporter, plan-bridge, host_os (file_sd)   │
     │  └───────────┘                 │                  │                    │
     │      /run/secrets/sql_exporter_password (Docker secret, all three)     │
     │      /etc/sqlobs/certs/ca.crt (CA bundle for strict TLS)               │
     ▼                                ▼                  ▼                    │
  SQL Server 1..N  ◄── TLS 1433, certificate validated against your CA        │
  windows_exporter :9182 / node_exporter :9100 ◄── host_os job ───────────────┘

  targets.yml ──► tools/render_targets.py ──► sql_exporter.yml, Grafana mssql datasources,
                                              prometheus/targets/host_exporters.yml,
                                              plan-bridge links in the dashboards
              └─► plan-bridge (mounted read-only at /app/targets.yml)
```

## 1. Inventory: targets.yml

Every monitored SQL Server is listed **once**, in [`targets.yml`](../targets.yml):

```yaml
sql_user: sql_exporter_mon
public_urls:
  grafana: https://sqlmon.example.com
  plan_bridge: https://sqlmon.example.com/bridge
defaults:
  port: 1433
  encrypt: true
  trust_server_certificate: false     # validate certificates (see section 3)
  host_exporter:
    enabled: true
    type: windows                       # windows_exporter :9182 (linux = node_exporter :9100)
targets:
  - name: prod-sql01                    # becomes target="prod-sql01" everywhere
    host: prod-sql01.corp.example.com   # use the name on the server certificate
  - name: prod-sql02
    host: prod-sql02.corp.example.com
    port: 14330
  - name: linux-sql01
    host: linux-sql01.corp.example.com
    host_exporter:
      type: linux
```

Then regenerate and apply:

```powershell
python tools/render_targets.py
# no Python on the Docker host? Standard library only, so a throwaway container works:
docker run --rm -v "${PWD}:/repo" -w /repo python:3.12.16-slim python tools/render_targets.py
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate
```

`render_targets.py` writes `sql_exporter/sql_exporter.yml`, `grafana/provisioning/datasources/mssql.yml`,
`prometheus/targets/host_exporters.yml` and rewrites the plan-bridge links in `grafana/dashboards/*.json`
to `public_urls.plan_bridge`. CI runs `render_targets.py --check`, so a pull request that edits
`targets.yml` without regenerating (or hand-edits a generated file) fails. plan-bridge reads the same
file at startup, so it can only ever query the servers listed there. `PLAN_BRIDGE_TARGETS=name=host[:port],...`
still overrides it for one-off testing.

Remember to run `scripts/create-monitoring-login.sql` on each new server (least privilege, no sysadmin).
For more than a few dozen instances, raise `max_connections` in the sql_exporter template
(in `render_targets.py`) and `PROMETHEUS_MEM_LIMIT` / `SQL_EXPORTER_MEM_LIMIT` in `.env`.

## 2. HTTPS, authentication and Docker secrets

1. **Secrets** (see [secrets/README.md](../secrets/README.md)):
   ```powershell
   New-Item -ItemType Directory -Force secrets | Out-Null
   $utf8 = New-Object System.Text.UTF8Encoding($false)
   [IO.File]::WriteAllText("$PWD\secrets\sql_exporter_password.txt", (Read-Host 'sql_exporter_mon password'), $utf8)
   [IO.File]::WriteAllText("$PWD\secrets\grafana_admin_password.txt", (Read-Host 'Grafana admin password'), $utf8)
   ```
   then remove `SQL_EXPORTER_PASSWORD` and `GF_SECURITY_ADMIN_PASSWORD` from `.env`. Every service
   reads the secret through a `*_FILE` variable: sql_exporter's entrypoint (`SQL_EXPORTER_PASSWORD_FILE`),
   plan-bridge (`SQL_EXPORTER_PASSWORD_FILE`), Grafana natively (`GF_SECURITY_ADMIN_PASSWORD__FILE`) and a
   tiny wrapper (`grafana/docker-entrypoint.sh`) that exports `SQL_EXPORTER_PASSWORD` for the mssql datasources.
   The file always wins over a plain variable. `secrets/*` is in `.gitignore`.
2. **Caddy settings in `.env`**:
   ```dotenv
   CADDY_SITE_ADDRESS=sqlmon.example.com
   CADDY_TLS=dba-team@example.com          # ACME / Let's Encrypt (needs inbound 80/443 from the internet)
   # CADDY_TLS=internal                    # Caddy's internal CA: trust its root on your clients
   # CADDY_TLS=/etc/sqlobs/certs/site.crt /etc/sqlobs/certs/site.key   # your own (e.g. AD CS) certificate
   BRIDGE_BASIC_AUTH_USER=dba
   BRIDGE_BASIC_AUTH_HASH='$2a$14$....'    # docker run --rm caddy:2.11.9-alpine caddy hash-password
   GRAFANA_PUBLIC_URL=https://sqlmon.example.com
   ```
   Keep the single quotes around the hash (bcrypt hashes contain `$`). If the hash is missing, Caddy refuses
   to start: the bridge fails closed, never open.
3. **Public URLs**: set `public_urls` in `targets.yml` to the same host (`https://sqlmon.example.com` and
   `https://sqlmon.example.com/bridge`) and run `render_targets.py`, so dashboard links and plan-bridge pages
   point at the proxy. plan-bridge prefixes its own links and redirects with the `/bridge` path
   (`PLAN_BRIDGE_BASE_URL` / `PLAN_BRIDGE_ROOT_PATH` override it).
4. **Validate, then start**:
   ```powershell
   docker compose -f docker-compose.yml -f docker-compose.prod.yml config -q
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
   docker compose -f docker-compose.yml -f docker-compose.prod.yml ps     # all (healthy)
   ```

The overlay removes the host ports of sql_exporter, Grafana and plan-bridge (`ports: !reset []`, Docker
Compose 2.24 or later) and pins Prometheus to `127.0.0.1`. Grafana gets secure cookies, HSTS and a correct
`root_url`; anonymous access stays off.

**Single sign-on.** For Grafana, use its built-in Entra ID / OAuth support (`GF_AUTH_AZUREAD_*` or
`GF_AUTH_GENERIC_OAUTH_*` in the grafana service). For plan-bridge, run
[oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) as another service on the `monitoring` network and
swap the `basic_auth` block in [`caddy/Caddyfile`](../caddy/Caddyfile) for the commented `forward_auth` block.

## 3. Strict SQL Server TLS

1. Give every SQL Server a certificate issued by your CA whose subject / SAN matches the name you use in
   `targets.yml` (SQL Server Configuration Manager > Protocols > Certificate, then restart the service;
   the service account, e.g. the gMSA, needs read access to the private key).
2. Put the CA chain (PEM) in `certs/ca.crt` ([certs/README.md](../certs/README.md) shows the `certutil` export).
   The overlay mounts `./certs` read-only at `/etc/sqlobs/certs` in every service.
3. Set `trust_server_certificate: false` (globally under `defaults` or per target) and run `render_targets.py`:
   - sql_exporter DSNs get `trustservercertificate=false&certificate=/etc/sqlobs/certs/ca.crt`
     (plus `hostnameincertificate=` if you set `host_name_in_certificate`)
   - Grafana datasources get `tlsSkipVerify: false` and `sslRootCertFile` (and `serverName`)
   - plan-bridge writes a FreeTDS config with `ca file` and hostname checking for pymssql
4. Check: Prometheus `up{job="sql_exporter"}` and `mssql_instance_up` stay 1, and the Query Store tab still loads.
   A certificate error shows in `docker compose logs sql_exporter` as `x509: ...`.

## 4. Authentication to SQL Server: gMSA / Kerberos notes

The containers run on Linux, so they use **SQL authentication** for the least-privilege `sql_exporter_mon`
login, with the password in a Docker secret and rotated like any service credential
(`ALTER LOGIN ... WITH PASSWORD`, update `secrets/sql_exporter_password.txt`, then
`docker compose ... up -d --force-recreate sql_exporter grafana plan-bridge`).

If policy forbids SQL logins:
- A **gMSA cannot be used from a Linux container directly**. Windows containers can use gMSA credential specs,
  but sql_exporter, Grafana and plan-bridge here are Linux images.
- **Kerberos** from Linux containers is possible: go-mssqldb (sql_exporter) supports `authenticator=krb5` with
  a keytab and `krb5.conf`, and Grafana's mssql datasource supports Kerberos (keytab or credential cache).
  Create a dedicated AD service account (not a gMSA), export a keytab, mount it as a Docker secret, and
  map the AD login to the same permissions as `scripts/create-monitoring-login.sql`. plan-bridge (FreeTDS)
  would need a Kerberos ticket cache too; keep it on SQL authentication or run it on a domain-joined host.
- The SQL Server engines themselves can keep running as a gMSA (as in the lab, `raf\gmsa_sql_engine$`);
  that is independent of how the monitoring stack logs in.

## Host OS metrics

The **Host OS** dashboard (CPU, memory, disk free / latency / busy / queue, network, uptime) works with both
exporters; its queries use `or` to combine the Windows and Linux metric names.

windows_exporter 0.30 and later (0.32 included) renamed several metrics and dropped the old `cs` collector:
for example `windows_cs_physical_memory_bytes` became `windows_memory_physical_total_bytes`, `windows_os_physical_memory_free_bytes` became
`windows_memory_physical_free_bytes`, CPU time is `windows_cpu_time_seconds_total` instead of `windows_cpu_time_total`, and uptime comes from
`windows_system_boot_time_timestamp`. The Host OS dashboard queries both the older and the newer windows_exporter names, as well as
the Linux `node_exporter` names, so the same dashboard works across all of them. Do not list `cs` in `ENABLED_COLLECTORS` for 0.30+:
the service exits at startup with `unknown collector cs`. The memory metrics now come from the `memory` collector.

**Windows** ([windows_exporter](https://github.com/prometheus-community/windows_exporter)), on each SQL Server host:
```powershell
# One shot, in an Administrator PowerShell: download the latest windows_exporter amd64 MSI and install it
$rel = Invoke-RestMethod "https://api.github.com/repos/prometheus-community/windows_exporter/releases/latest"
$asset = $rel.assets | Where-Object { $_.name -like "windows_exporter-*-amd64.msi" } | Select-Object -First 1
New-Item -ItemType Directory -Path C:\Temp -Force | Out-Null
$msi = "C:\Temp\$($asset.name)"
Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $msi
Start-Process msiexec.exe -Wait -ArgumentList @("/i", "`"$msi`"", "/qn", 'ENABLED_COLLECTORS="cpu,logical_disk,memory,net,os,system"', "LISTEN_PORT=9182")
# Or, if you already downloaded the MSI: msiexec /i windows_exporter-<version>-amd64.msi ENABLED_COLLECTORS="cpu,logical_disk,memory,net,os,system" LISTEN_PORT=9182
# Allow only the Docker host to scrape it:
New-NetFirewallRule -DisplayName "windows_exporter (Prometheus)" -Direction Inbound -Protocol TCP -LocalPort 9182 -RemoteAddress <docker-host-ip> -Action Allow
```

**Linux** ([node_exporter](https://github.com/prometheus/node_exporter)):
```bash
sudo apt-get install prometheus-node-exporter        # or the release tarball + a systemd unit
sudo ufw allow from <docker-host-ip> to any port 9100 proto tcp
```

Then set `host_exporter: enabled: true` (and `type: windows` / `linux`) for that server in
`targets.yml` and run `render_targets.py`. Prometheus re-reads `prometheus/targets/host_exporters.yml`
within a minute; no restart needed. Until then the dashboard shows how to enable it. If you have not
installed windows_exporter or node_exporter on a server yet, leave `host_exporter.enabled: false` for it in `targets.yml`;
otherwise Prometheus reports that target as down.

## Configurable alert rules (alerts.yml)

`alerts.yml` in the repository root controls which Grafana alert rules are provisioned and their thresholds, pending periods and severities. `tools/render_targets.py` renders `grafana/provisioning/alerting/alert-rules.yml` from it. In production, plan-bridge is reached under `/bridge`, so the Alert Config page is `https://<your-host>/bridge/alerts/config`, behind the Caddy login.

- `docker-compose.yml` mounts `./alerts.yml` and `./grafana/provisioning/alerting/alert-rules.yml` read-write into plan-bridge at `/config/`. Saving on the page rewrites both files in place and calls `POST /api/admin/provisioning/alerting/reload` on Grafana.
- For that reload, `docker-compose.prod.yml` gives plan-bridge the Grafana admin password secret (`GF_SECURITY_ADMIN_PASSWORD_FILE=/run/secrets/grafana_admin_password`). Anyone who can log in to the reverse proxy can therefore change alert rules, so restrict that login to DBAs.
- If the reload fails, the files are still saved and the banner says so; run `docker compose -f docker-compose.yml -f docker-compose.prod.yml restart grafana`.
- Back up `alerts.yml` with `targets.yml`. `alert-rules.yml` is generated and can be rebuilt from it.
- The optional certificate-signed checks (`scripts/enable-elevated-checks.sql`) grant sysadmin only to a certificate-mapped login that cannot log in, and only through the signed procedure. Review it with your security team before running it, and keep `elevated_checks_enabled: false` if you do not run it.

## Alert routing

By default Grafana sends every notification to plan-bridge's webhook, which now **persists** the last 200
notifications to `alerts.json` on the `plan_bridge_data` volume (atomic writes, like `failovers.json`), so
`/alerts` survives restarts and rebuilds. For real on-call delivery:

1. Copy the receivers you need from
   [`grafana/provisioning/alerting/contact-points.prod.yml.example`](../grafana/provisioning/alerting/contact-points.prod.yml.example)
   (Slack, Microsoft Teams, PagerDuty, SMTP e-mail) into `contact-points.yml`.
2. Store each webhook URL / integration key as a Docker secret (`secrets/slack_webhook_url.txt`, ...), add it to
   the grafana service's `secrets:` in `docker-compose.prod.yml`, and reference it as
   `$__file{/run/secrets/slack_webhook_url}` (Grafana reads it natively).
3. Point `notification-policies.yml` at the new contact point, e.g. critical -> PagerDuty, everything -> Teams.
   Add a route with `continue: true` to keep the plan-bridge history as well.
4. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d grafana`, then use **Test** on the
   contact point in Grafana (Alerting > Contact points).

## Container hardening

Applied in `docker-compose.yml` itself, so the lab gets it too:
- `security_opt: no-new-privileges:true` and `cap_drop: [ALL]` on every service (Caddy adds back only
  `NET_BIND_SERVICE`); every image runs as a non-root user except Caddy.
- `mem_limit` / `cpus` on every service, overridable in `.env` (`PROMETHEUS_MEM_LIMIT`, ...).
- Real healthchecks: sql_exporter `/healthz`, Prometheus `/-/ready`, Grafana `/api/health`, plan-bridge
  `/health`, Caddy admin API. `docker compose ps` shows `(healthy)`.
- json-file log rotation (3 x 10 MB per container).
- Prometheus retention: `--storage.tsdb.retention.time=30d` **and** `--storage.tsdb.retention.size=10GB`
  (`PROMETHEUS_RETENTION_TIME` / `PROMETHEUS_RETENTION_SIZE`), whichever is hit first.
- All images pinned to exact versions; CI pulls each one, runs `sql_exporter --config.check`,
  `promtool check config` and `caddy validate`, and validates both Compose files.

## Backup and restore

State lives in three named volumes (Compose prefixes them with the project name `sql-observability_`):

| Volume | Contents | If lost |
| --- | --- | --- |
| `prometheus-data` | Metric history (30 d / 10 GB) | History gap only |
| `grafana-data` | Users, preferences, UI-made changes, alert state | Provisioned dashboards/alerts come back from Git |
| `plan_bridge_data` | `failovers.json` (failover acknowledgements = audit trail), `alerts.json` | Ack history lost |

Back up (stop briefly for a consistent Prometheus copy, or use its snapshot API):

```powershell
New-Item -ItemType Directory -Force backup | Out-Null
docker compose stop prometheus grafana plan-bridge
foreach ($v in 'prometheus-data','grafana-data','plan_bridge_data') {
  docker run --rm -v "sql-observability_${v}:/data:ro" -v "${PWD}\backup:/backup" alpine:3.22 tar czf "/backup/$v.tgz" -C /data .
}
docker compose start prometheus grafana plan-bridge
```

Restore into a fresh volume:

```powershell
docker compose down
foreach ($v in 'prometheus-data','grafana-data','plan_bridge_data') {
  docker volume create "sql-observability_$v"
  docker run --rm -v "sql-observability_${v}:/data" -v "${PWD}\backup:/backup:ro" alpine:3.22 sh -c "cd /data && tar xzf /backup/$v.tgz"
}
docker compose up -d
```

Keep `targets.yml`, `.env` (without passwords), `secrets/` and `certs/` in your secret store or
configuration management; Git holds everything else.

## Production checklist

- [ ] `targets.yml` lists every server by certificate name; `render_targets.py --check` passes
- [ ] `scripts/create-monitoring-login.sql` run on every instance (least privilege, no sysadmin)
- [ ] `secrets/sql_exporter_password.txt` and `secrets/grafana_admin_password.txt` created; passwords removed from `.env`
- [ ] `certs/ca.crt` in place and `trust_server_certificate: false`
- [ ] `CADDY_SITE_ADDRESS`, `CADDY_TLS`, `BRIDGE_BASIC_AUTH_HASH` (or SSO) set; `public_urls` match
- [ ] `docker compose -f docker-compose.yml -f docker-compose.prod.yml config -q` exits 0
- [ ] All containers `(healthy)`; Prometheus targets `up`; Grafana alert rules `ok`
- [ ] A real contact point (Slack / Teams / PagerDuty / e-mail) tested from Grafana
- [ ] Host exporters installed and enabled (Host OS dashboard shows data)
- [ ] Volume backups scheduled and a restore tested
- [ ] Firewall: only 80/443 open to users; 9182 / 9100 / 1433 open from the Docker host only
