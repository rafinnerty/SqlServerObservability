# secrets/

Docker secrets for the production overlay (`docker-compose.prod.yml`). **Everything in this
folder except this README is ignored by Git** (`.gitignore`: `secrets/*`), so real secret
files cannot be committed by accident.

| File | Used by | Contents |
| --- | --- | --- |
| `sql_exporter_password.txt` | sql_exporter, Grafana (mssql datasources), plan-bridge | Password of the `sql_exporter_mon` SQL login |
| `grafana_admin_password.txt` | Grafana (`GF_SECURITY_ADMIN_PASSWORD__FILE`) | Grafana `admin` password (applied when the `grafana-data` volume is first created) |

Each file holds just the secret. A trailing newline, Windows CRLF line ending or UTF-8 BOM is
stripped, so Notepad is fine.

Create them on **Windows (PowerShell)**:

```powershell
New-Item -ItemType Directory -Force secrets | Out-Null
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText("$PWD\secrets\sql_exporter_password.txt", (Read-Host 'sql_exporter_mon password'), $utf8)
[IO.File]::WriteAllText("$PWD\secrets\grafana_admin_password.txt", (Read-Host 'Grafana admin password'), $utf8)
```

or on **Linux**:

```bash
install -d -m 0750 secrets
read -rsp 'sql_exporter_mon password: ' pw && printf '%s' "$pw" > secrets/sql_exporter_password.txt; echo
read -rsp 'Grafana admin password: ' pw && printf '%s' "$pw" > secrets/grafana_admin_password.txt; echo
unset pw
# Compose bind-mounts these files; the containers run as non-root users
# (sql_exporter 65534, Grafana 472, plan-bridge 10001), so they must be readable by them:
chmod 0444 secrets/*.txt   # keep the folder itself 0750 and owned by the deployment user
```

Once the secrets exist, remove `SQL_EXPORTER_PASSWORD` and `GF_SECURITY_ADMIN_PASSWORD` from `.env`.
If both are set, the secret file wins for sql_exporter, Grafana's datasources and plan-bridge.

Optional extra secrets for alert routing (see `grafana/provisioning/alerting/contact-points.prod.yml.example`)
can live here too, e.g. `slack_webhook_url.txt`, and be referenced with Grafana's `$__file{/run/secrets/...}`.
