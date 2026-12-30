#!/bin/sh
# Grafana entrypoint wrapper used by docker-compose.prod.yml.
#
# Grafana reads GF_*__FILE natively (e.g. GF_SECURITY_ADMIN_PASSWORD__FILE), but the
# provisioning files expand plain environment variables such as ${SQL_EXPORTER_PASSWORD}
# (grafana/provisioning/datasources/mssql.yml). For each NAME below, if NAME_FILE is set
# (a Docker secret under /run/secrets), export NAME from that file, then hand over to the
# image's own /run.sh. Carriage returns, trailing newlines and a UTF-8 BOM are stripped.
set -eu

bom=$(printf '\357\273\277')
for name in SQL_EXPORTER_PASSWORD SLACK_WEBHOOK_URL TEAMS_WEBHOOK_URL PAGERDUTY_INTEGRATION_KEY; do
  eval "file=\${${name}_FILE:-}"
  if [ -n "$file" ]; then
    if [ ! -r "$file" ]; then
      echo "grafana entrypoint: ${name}_FILE=$file is not readable" >&2
      exit 1
    fi
    value=$(tr -d '\r' < "$file")
    value=${value#"$bom"}
    export "$name=$value"
  fi
done

exec /run.sh "$@"
