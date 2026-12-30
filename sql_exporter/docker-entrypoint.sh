#!/bin/sh
# Renders sql_exporter.yml with the password from SQL_EXPORTER_PASSWORD (or from the
# file named by SQL_EXPORTER_PASSWORD_FILE, e.g. the Docker secret
# /run/secrets/sql_exporter_password used by docker-compose.prod.yml), then starts
# sql_exporter. Runs as user "nobody" inside the BusyBox-based image.
set -eu

TEMPLATE=/etc/sql_exporter/sql_exporter.yml
RUNTIME_DIR=/tmp/sql_exporter
RUNTIME_CONFIG="$RUNTIME_DIR/sql_exporter.yml"

# Docker secrets: the file wins over the plain variable. Carriage returns, trailing newlines
# (e.g. a secret file saved by Notepad) and a UTF-8 BOM are stripped.
if [ -n "${SQL_EXPORTER_PASSWORD_FILE:-}" ]; then
  if [ ! -r "$SQL_EXPORTER_PASSWORD_FILE" ]; then
    echo "sql_exporter entrypoint: SQL_EXPORTER_PASSWORD_FILE=$SQL_EXPORTER_PASSWORD_FILE is not readable." >&2
    exit 1
  fi
  SQL_EXPORTER_PASSWORD=$(tr -d '\r' < "$SQL_EXPORTER_PASSWORD_FILE")
  BOM=$(printf '\357\273\277')
  SQL_EXPORTER_PASSWORD=${SQL_EXPORTER_PASSWORD#"$BOM"}
fi

if [ -z "${SQL_EXPORTER_PASSWORD:-}" ]; then
  echo "sql_exporter entrypoint: SQL_EXPORTER_PASSWORD is not set. Copy .env.example to .env and set it" >&2
  echo "(or set SQL_EXPORTER_PASSWORD_FILE to a Docker secret file)." >&2
  exit 1
fi

# Percent-encode the password so reserved URL characters (@ : / ? # & % etc.)
# cannot break the sqlserver:// connection URL.
ENCODED=$(printf '%s' "$SQL_EXPORTER_PASSWORD" | awk '
BEGIN { for (i = 1; i < 256; i++) ord[sprintf("%c", i)] = i }
{
  if (NR > 1) s = s "\n"
  s = s $0
}
END {
  for (i = 1; i <= length(s); i++) {
    c = substr(s, i, 1)
    if (c ~ /^[A-Za-z0-9._~-]$/) printf "%s", c
    else printf "%%%02X", ord[c]
  }
}')

mkdir -p "$RUNTIME_DIR"
awk -v pw="$ENCODED" '
{
  line = $0
  out = ""
  while ((p = index(line, "__SQL_EXPORTER_PASSWORD__")) > 0) {
    out = out substr(line, 1, p - 1) pw
    line = substr(line, p + length("__SQL_EXPORTER_PASSWORD__"))
  }
  print out line
}' "$TEMPLATE" > "$RUNTIME_CONFIG"
chmod 600 "$RUNTIME_CONFIG"

exec /bin/sql_exporter --config.file="$RUNTIME_CONFIG" "$@"
