# certs/

Mounted read-only at `/etc/sqlobs/certs` in sql_exporter, Grafana, plan-bridge and Caddy by
`docker-compose.prod.yml`. **Certificate and key files here are ignored by Git.**

| File | Purpose |
| --- | --- |
| `ca.crt` | PEM bundle of the CA (internal / AD CS root, plus intermediates) that signed your SQL Server certificates. Required when a target in `targets.yml` has `trust_server_certificate: false` (the default `ca_file` is `/etc/sqlobs/certs/ca.crt`). |
| `site.crt`, `site.key` | Optional: your own HTTPS certificate for Caddy, used with `CADDY_TLS="/etc/sqlobs/certs/site.crt /etc/sqlobs/certs/site.key"`. |

Export an AD CS root CA as PEM on Windows:

```powershell
certutil -ca.cert ca.cer            # on the CA, or export it from certlm.msc > Trusted Root
certutil -encode ca.cer certs\ca.crt
```

See [docs/PRODUCTION.md](../docs/PRODUCTION.md#3-strict-sql-server-tls) for strict TLS end to end.
