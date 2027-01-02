#!/usr/bin/env python3
"""plan-bridge: serve Richard's plan_visualizer_v4.html with a plan fetched from Query Store.

Endpoints
  GET /health                                   -> JSON status
  GET /                                         -> plan_visualizer_v4.html, standalone
  GET /plan?target=sql1&db=<db>&plan_id=<int>    -> plan_visualizer_v4.html with the Query Store
                                                   plan pre-loaded
  GET /deadlock?target=sql1[&ts=<iso>|latest]    -> Deadlock Analyzer page for a system_health deadlock
  GET /deadlock/download?target=sql1[&ts=...]    -> the same deadlock graph as a .xdl download
  GET /live-plan?target=sql1&session_id=<int>[&plan_handle=0x...]
                                                -> plan_visualizer_v4.html with the plan of a running
                                                   request (live in-flight plan from
                                                   sys.dm_exec_query_statistics_xml, else the cached plan)
  GET /live-plan?target=sql1&plan_handle=0x...   -> the cached plan for a plan_handle
  POST /alerts/webhook                          -> Grafana alerting webhook receiver (default contact point)
  GET /alerts                                   -> currently firing alerts (live Grafana when reachable)
  GET /ag-failovers                             -> Always On failover tracker: current primary, status,
                                                   how long ago, acknowledgement form and history
  POST /ag-failovers/ack                        -> acknowledge an AG failover (form or JSON)
  GET /metrics                                  -> Prometheus metrics (mssql_ag_*failover*)
  GET /alerts/config                            -> Alert Config page: enable/disable and tune alert rules
  GET /api/alerts/config                        -> alert catalogue and current alerts.yml settings (JSON)
  POST /api/alerts/config                       -> save alerts.yml, render alert-rules.yml, reload Grafana alerts

plan-bridge has no built-in authentication. It binds to 127.0.0.1 on the host by
default (BIND_HOST); put an authenticating reverse proxy in front of it before
exposing it to anyone else.

The visualizer file itself is never modified on disk: a small bootstrap <script> is
appended just before </body> of the response. It calls the visualizer's own
loadFile(text) entry point (the same function the "Paste plan" box, the file picker
and drag-and-drop use).
"""
from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pymssql

import targets_config
import alerts_config

LOG = logging.getLogger("plan-bridge")

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SQL_PORT = int(os.environ.get("SQL_PORT", "1433"))


def read_secret(name: str) -> str:
    """NAME from the environment, or the contents of the file named by NAME_FILE (Docker
    secrets, /run/secrets/...). The file wins when both are set; a trailing newline (LF or
    CRLF) and a UTF-8 BOM are stripped."""
    path = os.environ.get(name + "_FILE", "").strip()
    if path:
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                return fh.read().rstrip("\r\n")
        except OSError as exc:
            LOG.error("cannot read %s_FILE (%s): %s", name, path, exc.strerror or exc)
            return ""
    return os.environ.get(name, "")


def targets_file() -> str | None:
    """targets.yml: $TARGETS_FILE, else /app/targets.yml (mounted read-only by
    docker-compose.yml), else the repository copy when run from a checkout."""
    explicit = os.environ.get("TARGETS_FILE", "").strip()
    if explicit:
        return explicit
    for candidate in ("/app/targets.yml", os.path.join(APP_DIR, "targets.yml"),
                      os.path.join(APP_DIR, "..", "targets.yml")):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return None


def load_target_specs() -> tuple[dict, str, dict, str | None]:
    """Return ({name: spec}, source, public_urls, sql_user) for the servers plan-bridge may query.

    Precedence: PLAN_BRIDGE_TARGETS ("sql1=10.0.0.11:1433,sql2=sql2.raf.com") > targets.yml >
    the built-in lab defaults (SQL1_HOST / SQL2_HOST, port SQL_PORT). An invalid targets.yml
    is fatal rather than silently falling back to the lab addresses."""
    public_urls = {"grafana": "http://localhost:3000", "plan_bridge": "http://localhost:8080"}
    sql_user = None
    path = targets_file()
    if path and os.path.isfile(path):
        try:
            inv = targets_config.load_inventory(path)
        except (OSError, targets_config.TargetsError) as exc:
            raise RuntimeError(f"invalid targets file {path}: {exc}") from exc
        specs = {t["name"]: {"host": t["host"], "port": t["port"],
                             "trust_server_certificate": t["trust_server_certificate"],
                             "ca_file": t["ca_file"]} for t in inv["targets"]}
        source, public_urls, sql_user = path, inv["public_urls"], inv["sql_user"]
    else:
        if path:
            LOG.warning("TARGETS_FILE %s not found; using the built-in sql1/sql2 lab targets", path)
        specs = {
            "sql1": {"host": os.environ.get("SQL1_HOST", "10.0.0.11"), "port": SQL_PORT,
                     "trust_server_certificate": True, "ca_file": None},
            "sql2": {"host": os.environ.get("SQL2_HOST", "10.0.0.12"), "port": SQL_PORT,
                     "trust_server_certificate": True, "ca_file": None},
        }
        source = "built-in defaults"
    override = os.environ.get("PLAN_BRIDGE_TARGETS", "").strip()
    if override:
        specs = {name: {"host": host, "port": port, "trust_server_certificate": True, "ca_file": None}
                 for name, (host, port) in targets_config.parse_targets_override(override).items()}
        source = "PLAN_BRIDGE_TARGETS"
    return specs, source, public_urls, sql_user


# Only these targets can be queried, and only at these addresses.
TARGET_SPECS, TARGETS_SOURCE, PUBLIC_URLS, _INVENTORY_SQL_USER = load_target_specs()
TARGETS = {name: spec["host"] for name, spec in TARGET_SPECS.items()}
SQL_USER = os.environ.get("SQL_EXPORTER_USER") or _INVENTORY_SQL_USER or "sql_exporter_mon"
SQL_PASSWORD = read_secret("SQL_EXPORTER_PASSWORD")


def _clean_url(value: str) -> str:
    return (value or "").strip().rstrip("/")


def _root_path(value: str) -> str:
    value = "/" + (value or "").strip().strip("/")
    return "" if value == "/" else value


# Public URLs used in links on plan-bridge pages. Defaults come from targets.yml public_urls;
# PLAN_BRIDGE_BASE_URL / GRAFANA_PUBLIC_URL override them, and PLAN_BRIDGE_ROOT_PATH (or
# ROOT_PATH) sets the path prefix when a reverse proxy serves plan-bridge under a sub-path
# such as /bridge (otherwise it is taken from the path of PLAN_BRIDGE_BASE_URL).
LAB_GRAFANA_URL = "http://localhost:3000"
LAB_BRIDGE_URL = "http://localhost:8080"
GRAFANA_PUBLIC_URL = _clean_url(os.environ.get("GRAFANA_PUBLIC_URL") or PUBLIC_URLS["grafana"])
PLAN_BRIDGE_BASE_URL = _clean_url(os.environ.get("PLAN_BRIDGE_BASE_URL") or PUBLIC_URLS["plan_bridge"])
ROOT_PATH = _root_path(os.environ.get("PLAN_BRIDGE_ROOT_PATH") or os.environ.get("ROOT_PATH")
                       or urlsplit(PLAN_BRIDGE_BASE_URL).path)


def public_html(body: str) -> str:
    """Rewrite the lab links in a page for the configured public URLs and path prefix."""
    if GRAFANA_PUBLIC_URL and GRAFANA_PUBLIC_URL != LAB_GRAFANA_URL:
        body = body.replace(LAB_GRAFANA_URL, GRAFANA_PUBLIC_URL)
    if PLAN_BRIDGE_BASE_URL and PLAN_BRIDGE_BASE_URL != LAB_BRIDGE_URL:
        body = body.replace(LAB_BRIDGE_URL, PLAN_BRIDGE_BASE_URL)
    if ROOT_PATH:
        for attr in ('href="/', 'action="/', 'src="/'):
            body = body.replace(attr, attr[:-1] + ROOT_PATH + "/")
    return body


def grafana_browser_url(host_header: str | None = None) -> str:
    """Browser-facing Grafana base URL: explicit public URL, else request host + GRAFANA_PORT."""
    explicit = _clean_url(os.environ.get("GRAFANA_PUBLIC_URL", ""))
    if explicit:
        return explicit
    if GRAFANA_PUBLIC_URL and GRAFANA_PUBLIC_URL != LAB_GRAFANA_URL:
        return GRAFANA_PUBLIC_URL
    host = "127.0.0.1"
    header = (host_header or "").strip()
    if header:
        try:
            parsed = urlsplit("//" + header)
            hostname = parsed.hostname or ""
            parsed.port  # reject invalid ports
            if (not parsed.username and not parsed.password and not parsed.path
                    and not parsed.query and not parsed.fragment and "@" not in header):
                if ":" in hostname:
                    host = "[" + str(ipaddress.IPv6Address(hostname)) + "]"
                elif re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", hostname):
                    host = hostname
        except ValueError:
            host = "127.0.0.1"
    port = 3000
    configured = os.environ.get("GRAFANA_PORT", "").strip()
    if configured.isascii() and configured.isdigit() and 1 <= int(configured) <= 65535:
        port = int(configured)
    return f"http://{host}:{port}"


def add_navigation(body: str, path: str, host_header: str | None = None) -> str:
    """Add the shared navigation bar to every HTML response, including the plan visualizer."""
    if 'id="bridge-main-nav"' in body:
        return body
    grafana = grafana_browser_url(host_header)
    # Keep the pages' other Grafana links consistent with a custom published Grafana port.
    if (not os.environ.get("GRAFANA_PUBLIC_URL", "").strip()
            and (GRAFANA_PUBLIC_URL or LAB_GRAFANA_URL) == LAB_GRAFANA_URL):
        body = body.replace('href="' + LAB_GRAFANA_URL + "/",
                            'href="' + html.escape(grafana, quote=True) + "/")

    def link(url: str, label: str, primary: bool = False, overview: bool = False) -> str:
        bg = "#1f6feb" if primary else "#21262d"
        border = "#388bfd" if primary else "#484f58"
        color = "#ffffff" if primary else "#e6edf3"
        shadow = ""
        display = "inline-block"
        if overview:
            bg = "rgba(56,139,253,0.12)"
            border = "rgba(56,139,253,0.7)"
            color = "#e6edf3"
            shadow = "box-shadow:0 0 0 1px rgba(56,139,253,0.18);"
            display = "inline-flex;align-items:center;gap:6px"
        return (f'<a href="{html.escape(url, quote=True)}" style="display:{display};background:{bg};'
                f'color:{color};border:1px solid {border};{shadow}border-radius:6px;padding:6px 14px;'
                f'font-weight:600;text-decoration:none;line-height:1.3;white-space:nowrap">{label}</a>')

    # Inline home mark for the Overview pill. currentColor keeps the stroke on the
    # same #e6edf3 as the label; 14px / 1.5 stroke matches the 14px nav type.
    overview_home = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 16 16" '
        'fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.4 7.3 8 2.6l5.6 4.7"/>'
        '<path d="M4.1 6.9V13.4h7.8V6.9"/>'
        "</svg>"
    )
    links = [link(grafana + "/d/sql-server-overview", overview_home + "Overview", overview=True)]
    path = path.rstrip("/") or "/"
    if path == "/alerts":
        links.append(link(public_path("/alerts/config"), "&#9881; Alert Config", True))
    elif path == "/alerts/config":
        links.append(link(public_path("/alerts"), "&#8592; Alerts"))
    if path == "/alerts":
        links.append(link(grafana + "/alerting/list", "Grafana alert rules"))
    nav = ('<nav id="bridge-main-nav" aria-label="Main navigation" style="box-sizing:border-box;'
           'display:flex;align-items:center;gap:10px;flex-wrap:wrap;flex:0 0 auto;width:100%;'
           'padding:8px 16px;margin:0;background:#161b22;border-bottom:1px solid #30363d;'
           'font:14px/1.3 -apple-system,Segoe UI,Roboto,sans-serif;position:relative;z-index:100">'
           + "".join(links) + "</nav>")
    # Error pages centre their card with flexbox; put the bar inside that card.
    error = '<body><div class="card">'
    if body.find(error) != -1 and "<h1>" in body and "plan-bridge &middot;" in body:
        return body.replace(error, error + nav, 1)
    m = re.search(r"<body(?:\s[^>]*)?>", body, re.IGNORECASE)
    if not m:
        return nav + body
    return body[:m.end()] + nav + body[m.end():]


def public_path(path: str) -> str:
    return ROOT_PATH + path if path.startswith("/") else path


FREETDS_CONF = "/tmp/plan-bridge-freetds.conf"


def configure_strict_tls() -> str | None:
    """Strict SQL Server certificate validation for pymssql (FreeTDS): when a target has
    trust_server_certificate: false, point FreeTDS at the CA bundle via a generated
    freetds.conf. Returns the CA file in use, or None (TrustServerCertificate behaviour)."""
    strict = [s for s in TARGET_SPECS.values() if not s.get("trust_server_certificate", True)]
    if not strict:
        return None
    ca_file = strict[0].get("ca_file") or targets_config.DEFAULT_CA_FILE
    if not os.path.isfile(ca_file):
        LOG.error("strict TLS requested but CA file %s is missing; connections will fail verification", ca_file)
    with open(FREETDS_CONF, "w", encoding="utf-8") as fh:
        fh.write("[global]\n\tca file = " + ca_file + "\n\tcheck certificate hostname = yes\n")
    os.environ["FREETDSCONF"] = FREETDS_CONF
    return ca_file
# Port inside the container. Deliberately not PLAN_BRIDGE_PORT: that .env setting is the
# published host port, and .env is also loaded into this container.
LISTEN_PORT = int(os.environ.get("PLAN_BRIDGE_LISTEN_PORT", "8080"))
STATIC_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "plan_visualizer_v4.html")

MAX_DB_NAME_LEN = 128
PLAN_ID_RE = re.compile(r"^[0-9]{1,18}$")
XML_DECL_UTF16_RE = re.compile(r"(<\?xml[^>]*?encoding\s*=\s*)([\x22\x27])utf-16\2", re.IGNORECASE)


class BridgeError(Exception):
    """An error that is safe to show to the user."""

    def __init__(self, status: int, title: str, detail: str):
        super().__init__(title)
        self.status = status
        self.title = title
        self.detail = detail


def load_visualizer() -> str:
    with open(STATIC_FILE, "r", encoding="utf-8") as fh:
        return fh.read()


def target_port(host: str) -> int:
    for spec in TARGET_SPECS.values():
        if spec["host"] == host:
            return int(spec["port"])
    return SQL_PORT


def connect(host: str, database: str = "master"):
    # encryption="require" encrypts the whole connection. The lab uses self-signed
    # certificates; FreeTDS does not check the certificate unless a CA file is
    # configured (configure_strict_tls, trust_server_certificate: false in targets.yml),
    # which is the equivalent of TrustServerCertificate=true.
    return pymssql.connect(
        server=host,
        port=str(target_port(host)),
        user=SQL_USER,
        password=SQL_PASSWORD,
        database=database,
        login_timeout=5,
        timeout=20,
        encryption="require",
        appname="plan-bridge",
        autocommit=True,
    )


def resolve_database(conn, db: str) -> tuple[str, bool]:
    """Return the exact database name and whether Query Store is on.

    The name is looked up with a bound parameter, so only names that exist in
    sys.databases are ever used afterwards.
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT name, CAST(is_query_store_on AS int), state_desc "
        "FROM sys.databases WHERE name = %s",
        (db,),
    )
    row = cur.fetchone()
    if row is None:
        raise BridgeError(404, "Database not found", f"There is no database named '{db}' on this instance.")
    name, qs_on, state_desc = row
    if state_desc != "ONLINE":
        raise BridgeError(409, "Database not online", f"Database '{name}' is {state_desc}.")
    return name, bool(qs_on)


def fetch_plan(target: str, db: str, plan_id: int) -> dict:
    host = TARGETS[target]
    try:
        conn = connect(host)
    except pymssql.Error as exc:
        LOG.warning("connect to %s failed: %s", target, exc)
        raise BridgeError(502, "Cannot connect to SQL Server",
                          f"plan-bridge could not connect to {target} ({host}:{SQL_PORT}) as {SQL_USER}. "
                          "Check that the instance is reachable from Docker and that the password in .env matches.")
    try:
        db_name, qs_on = resolve_database(conn, db)
        if not qs_on:
            raise BridgeError(409, "Query Store is not enabled",
                              f"Query Store is OFF in database '{db_name}' on {target}. "
                              f"Enable it with: ALTER DATABASE {quote_ident(db_name)} SET QUERY_STORE = ON;")
        # Switch database with a quoted identifier built from the validated name.
        cur = conn.cursor()
        cur.execute("USE " + quote_ident(db_name))
        try:
            cur.execute(
                "SELECT p.plan_id, p.query_id, "
                "       CAST(p.query_plan AS nvarchar(max)) AS query_plan, "
                "       CAST(qt.query_sql_text AS nvarchar(max)) AS query_sql_text, "
                "       p.is_forced_plan, p.count_compiles "
                "FROM sys.query_store_plan AS p "
                "JOIN sys.query_store_query AS q ON q.query_id = p.query_id "
                "JOIN sys.query_store_query_text AS qt ON qt.query_text_id = q.query_text_id "
                "WHERE p.plan_id = %s",
                (plan_id,),
            )
            row = cur.fetchone()
        except pymssql.Error as exc:
            LOG.warning("query store read failed on %s/%s: %s", target, db_name, exc)
            raise BridgeError(502, "Could not read Query Store",
                              f"Reading Query Store in '{db_name}' on {target} failed. The monitoring login may "
                              "lack permission; re-run scripts/create-monitoring-login.sql on this instance. "
                              f"SQL Server said: {error_text(exc)}")
        if row is None or row[2] is None:
            raise BridgeError(404, "Plan not found",
                              f"Query Store in '{db_name}' on {target} has no plan with plan_id {plan_id}. "
                              "It may have been removed by Query Store cleanup or by a database restore.")
        return {
            "target": target,
            "database": db_name,
            "plan_id": int(row[0]),
            "query_id": int(row[1]),
            "plan_xml": normalise_plan_xml(row[2]),
            "query_text": row[3] or "",
            "is_forced_plan": bool(row[4]),
        }
    finally:
        conn.close()


def quote_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def error_text(exc: Exception) -> str:
    parts = []
    for arg in getattr(exc, "args", ()):
        if isinstance(arg, bytes):
            arg = arg.decode("utf-8", "replace")
        parts.append(str(arg))
    return " ".join(parts)[:400] or exc.__class__.__name__


def normalise_plan_xml(xml: str) -> str:
    xml = xml.lstrip("\ufeff").strip()
    # The XML is delivered as a UTF-8 HTML document, so an encoding="utf-16"
    # declaration would be a lie to the browser's XML parser.
    return XML_DECL_UTF16_RE.sub(lambda m: m.group(1) + m.group(2) + "utf-8" + m.group(2), xml)


def json_for_script(value) -> str:
    """JSON that is safe to embed inside a <script> element."""
    return (json.dumps(value, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


BOOTSTRAP = """
<!-- plan-bridge bootstrap: loads a Query Store or live plan into plan_visualizer_v4.html -->
<style>
  #planBridgeBar{position:fixed;left:12px;bottom:12px;z-index:9999;max-width:min(720px,calc(100vw - 24px));
    background:#161b22;color:#e6edf3;border:1px solid #2a323c;border-radius:8px;padding:8px 12px;
    font:12px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;box-shadow:0 4px 16px rgba(0,0,0,.45)}
  #planBridgeBar b{color:#58a6ff}
  #planBridgeBar .pbq{color:#8b949e;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:680px}
  #planBridgeBar button{float:right;margin-left:10px;background:transparent;color:#8b949e;border:0;cursor:pointer;font-size:14px}
</style>
<div id="planBridgeBar">
  <button type="button" title="Hide" onclick="document.getElementById('planBridgeBar').remove()">x</button>
  <div><b>__SOURCE__</b> &middot; __SUMMARY__</div>
  <div class="pbq" title="__QUERY_TITLE__">__QUERY__</div>
</div>
<script type="application/json" id="planBridgeData">__DATA__</script>
<script>
(function () {
  var data = JSON.parse(document.getElementById('planBridgeData').textContent);
  function show() {
    try {
      // loadFile() is the visualizer's own entry point for plan text
      // (raw ShowPlanXML or a sqlplan-insights JSON bundle).
      loadFile(data.planXml);
      document.title = data.title || ('Plan ' + data.planId + ' - ' + data.database + ' @ ' + data.target + ' - Plan Visualizer');
    } catch (err) {
      var overlay = document.getElementById('overlay');
      if (overlay) overlay.classList.remove('hidden');
      var box = document.getElementById('err');
      if (box) box.textContent = 'plan-bridge: could not load the plan: ' + err.message;
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', show);
  else show();
})();
</script>
"""


def render_plan_page(plan: dict) -> str:
    summary = (f"{html.escape(plan['target'])} &middot; {html.escape(plan['database'])} &middot; "
               f"query_id {plan['query_id']} &middot; plan_id {plan['plan_id']}"
               + (" &middot; forced plan" if plan["is_forced_plan"] else ""))
    return inject_plan(plan["plan_xml"], "Query Store", summary, plan["query_text"], {
        "target": plan["target"],
        "database": plan["database"],
        "planId": plan["plan_id"],
        "queryId": plan["query_id"],
        "title": f"Plan {plan['plan_id']} - {plan['database']} @ {plan['target']} - Plan Visualizer",
    })


def inject_plan(plan_xml: str, source: str, summary_html: str, query_text: str, extra: dict) -> str:
    """Return plan_visualizer_v4.html with a bootstrap that loads plan_xml.

    summary_html must already be HTML-escaped; everything else is escaped here.
    """
    page = load_visualizer()
    query = " ".join((query_text or "").split())
    snippet = query if len(query) <= 220 else query[:219] + "\u2026"
    payload = dict(extra)
    payload["planXml"] = plan_xml
    data = json_for_script(payload)
    boot = (BOOTSTRAP
            .replace("__SOURCE__", html.escape(source))
            .replace("__SUMMARY__", summary_html)
            .replace("__QUERY_TITLE__", html.escape(query[:2000], quote=True))
            .replace("__QUERY__", html.escape(snippet))
            .replace("__DATA__", data))
    idx = page.rfind("</body>")
    if idx == -1:
        return page + boot
    return page[:idx] + boot + page[idx:]


ERROR_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>__TITLE__ - plan-bridge</title>
<style>
 body{background:#0d1117;color:#e6edf3;font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;
      display:flex;align-items:center;justify-content:center;min-height:100vh}
 .card{background:#161b22;border:1px solid #2a323c;border-radius:10px;padding:28px 32px;max-width:680px}
 h1{font-size:20px;margin:0 0 10px;color:#f85149} p{margin:8px 0;color:#c9d1d9}
 code{background:#1c232c;padding:1px 5px;border-radius:4px}
 a{color:#58a6ff} .muted{color:#8b949e;font-size:13px}
</style></head>
<body><div class="card">
 <h1>__TITLE__</h1>
 <p>__DETAIL__</p>
 <p class="muted">plan-bridge &middot; <a href="/">open the Plan Visualizer without a plan</a></p>
</div></body></html>
"""


def render_error(title: str, detail: str) -> str:
    return ERROR_PAGE.replace("__TITLE__", html.escape(title)).replace("__DETAIL__", html.escape(detail))


def parse_plan_request(query: str) -> tuple[str, str, int]:
    params = parse_qs(query, keep_blank_values=True)
    target = (params.get("target") or [""])[0].strip().lower()
    db = (params.get("db") or [""])[0]
    plan_id = (params.get("plan_id") or [""])[0].strip()

    if target not in TARGETS:
        raise BridgeError(400, "Unknown target",
                          "Parameter 'target' must be one of: " + ", ".join(sorted(TARGETS)) + ".")
    if not db or len(db) > MAX_DB_NAME_LEN or any(ord(ch) < 32 for ch in db):
        raise BridgeError(400, "Invalid database", "Parameter 'db' must be a database name (1-128 characters).")
    if not PLAN_ID_RE.match(plan_id) or int(plan_id) <= 0:
        raise BridgeError(400, "Invalid plan_id", "Parameter 'plan_id' must be a positive whole number.")
    return target, db, int(plan_id)


# ---------------------------------------------------------------------------
# Deadlock Analyzer
#   GET /deadlock?target=sql1[&ts=<iso timestamp>|latest]
#   GET /deadlock/download?target=sql1[&ts=...]   -> the .xdl file
#
# Deadlock graphs are read from the built-in system_health Extended Events
# session: the in-memory ring_buffer target (available immediately) unioned
# with the event_file target (system_health*.xel). The two sources are
# deduplicated by UTC second and victim process id, so a deadlock that is in
# both is returned once. Both need only VIEW SERVER STATE.
# ---------------------------------------------------------------------------

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d{1,7})?(Z|[+-]\d{2}:?\d{2})?$"
)
MAX_TS_LEN = 40
DEADLOCK_MATCH_TOLERANCE = timedelta(seconds=2)
MAX_DEADLOCK_XML_CHARS = 8_000_000


def parse_deadlock_request(query: str) -> tuple[str, datetime | None, str]:
    """Validate target and ts. Returns (target, wanted_utc_or_None, ts_text)."""
    params = parse_qs(query, keep_blank_values=True)
    target = (params.get("target") or [""])[0].strip().lower()
    ts = (params.get("ts") or [""])[0].strip()
    if target not in TARGETS:
        raise BridgeError(400, "Unknown target",
                          "Parameter 'target' must be one of: " + ", ".join(sorted(TARGETS)) + ".")
    if ts == "" or ts.lower() == "latest":
        return target, None, "latest"
    if len(ts) > MAX_TS_LEN:
        raise BridgeError(400, "Invalid timestamp", "Parameter 'ts' is too long.")
    m = TS_RE.match(ts)
    if not m:
        raise BridgeError(400, "Invalid timestamp",
                          "Parameter 'ts' must be 'latest' or an ISO 8601 timestamp such as "
                          "2026-12-29T13:05:07.123Z.")
    frac = (m.group(3) or "")[:7]
    if frac:
        frac = "." + frac[1:7].ljust(6, "0")
    tz = m.group(4) or "Z"
    if tz == "Z":
        tz = "+00:00"
    elif len(tz) == 5:
        tz = tz[:3] + ":" + tz[3:]
    try:
        wanted = datetime.fromisoformat(m.group(1) + "T" + m.group(2) + frac + tz)
    except ValueError:
        raise BridgeError(400, "Invalid timestamp", "Parameter 'ts' is not a valid date and time.")
    return target, wanted.astimezone(timezone.utc), ts


def parse_event_timestamp(text: str) -> datetime | None:
    text = (text or "").strip()
    m = TS_RE.match(text)
    if not m:
        return None
    frac = (m.group(3) or "")[:7]
    frac = ("." + frac[1:7].ljust(6, "0")) if frac else ""
    tz = m.group(4) or "Z"
    if tz == "Z":
        tz = "+00:00"
    elif len(tz) == 5:
        tz = tz[:3] + ":" + tz[3:]
    try:
        return datetime.fromisoformat(m.group(1) + "T" + m.group(2) + frac + tz).astimezone(timezone.utc)
    except ValueError:
        return None


XE_FILE_SQL = """
SELECT CAST(x.timestamp_utc AS datetime2(3)) AS ts_utc,
       CAST(x.event_data AS nvarchar(max))   AS event_data
FROM sys.fn_xe_file_target_read_file(N'system_health*.xel', NULL, NULL, NULL) AS x
WHERE x.object_name = N'xml_deadlock_report'
"""

XE_RING_SQL = """
SELECT CAST(e.value('@timestamp', 'datetime2(3)') AS datetime2(3)) AS ts_utc,
       CAST(e.query('.') AS nvarchar(max))                        AS event_data
FROM (
    SELECT CAST(t.target_data AS xml) AS td
    FROM sys.dm_xe_session_targets AS t
    INNER JOIN sys.dm_xe_sessions AS s
        ON s.address = t.event_session_address
    WHERE s.name = N'system_health'
      AND t.target_name = N'ring_buffer'
) AS rb
CROSS APPLY rb.td.nodes('/RingBufferTarget/event[@name="xml_deadlock_report"]') AS n(e)
"""


def _deadlock_xml_from_event(event_data: str) -> str | None:
    """Pull the <deadlock> element out of an xml_deadlock_report event."""
    if not event_data or len(event_data) > MAX_DEADLOCK_XML_CHARS:
        return None
    if "<!DOCTYPE" in event_data.upper() or "<!ENTITY" in event_data.upper():
        return None
    try:
        ev = ET.fromstring(event_data)
    except ET.ParseError:
        return None
    for data in ev.iter("data"):
        if data.get("name") == "xml_report":
            value = data.find("value")
            if value is None:
                continue
            dl = value.find("deadlock")
            if dl is not None:
                return ET.tostring(dl, encoding="unicode")
            if value.text and "<deadlock" in value.text:
                return value.text
    dl = ev.find(".//deadlock")
    if dl is not None:
        return ET.tostring(dl, encoding="unicode")
    return None


def _victim_id(xml: str) -> str:
    """Victim process id from a <deadlock> graph, used to deduplicate sources."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ""
    victim = root.find("./victim-list/victimProcess")
    if victim is None:
        victim = root.find(".//victimProcess")
    if victim is None:
        return ""
    return victim.get("id") or ""


def _deadlock_dedup_key(ts: datetime, xml: str) -> tuple[str, str]:
    """Same deadlock in the ring buffer and the .xel file: same UTC second + victim."""
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), _victim_id(xml)


def fetch_deadlocks(target: str) -> tuple[list[dict], list[str]]:
    """Return deadlock events [{ts, xml}] sorted oldest first, and notes about sources."""
    host = TARGETS[target]
    try:
        conn = connect(host)
    except pymssql.Error as exc:
        LOG.warning("connect to %s failed: %s", target, exc)
        raise BridgeError(502, "Cannot connect to SQL Server",
                          f"plan-bridge could not connect to {target} ({host}:{SQL_PORT}) as {SQL_USER}. "
                          "Check that the instance is reachable from Docker and that the password in .env matches.")
    found: dict[tuple[str, str], dict] = {}
    notes: list[str] = []
    errors: list[str] = []
    try:
        # Ring buffer first so a deadlock that has not flushed to system_health*.xel
        # yet is still returned. The file target then fills history. Duplicates
        # (same UTC second and victim process id) keep the first source seen,
        # which is the ring buffer when both contain the event.
        for source, sql in (("system_health ring buffer", XE_RING_SQL),
                            ("system_health file target", XE_FILE_SQL)):
            try:
                cur = conn.cursor()
                cur.execute(sql)
                rows = cur.fetchall()
            except pymssql.Error as exc:
                LOG.warning("%s read failed on %s: %s", source, target, exc)
                errors.append(f"{source}: {error_text(exc)}")
                continue
            count = 0
            for ts_utc, event_data in rows:
                xml = _deadlock_xml_from_event(event_data if isinstance(event_data, str)
                                               else (event_data or b"").decode("utf-8", "replace"))
                if xml is None:
                    continue
                if isinstance(ts_utc, datetime):
                    ts = ts_utc.replace(tzinfo=timezone.utc) if ts_utc.tzinfo is None else ts_utc.astimezone(timezone.utc)
                else:
                    ts = parse_event_timestamp(str(ts_utc))
                if ts is None:
                    try:
                        ts = parse_event_timestamp(ET.fromstring(event_data).get("timestamp", ""))
                    except ET.ParseError:
                        ts = None
                if ts is None:
                    continue
                key = _deadlock_dedup_key(ts, xml)
                if key not in found:
                    found[key] = {"ts": ts, "xml": xml, "source": source}
                    count += 1
            notes.append(f"{source}: {count} deadlock event(s)")
    finally:
        conn.close()
    if len(errors) == 2:
        raise BridgeError(502, "Could not read system_health",
                          f"Reading the system_health Extended Events session on {target} failed. "
                          "The monitoring login needs VIEW SERVER STATE. " + " | ".join(errors))
    events = sorted(found.values(), key=lambda e: e["ts"])
    return events, notes


def choose_deadlock(events: list[dict], wanted: datetime | None) -> dict | None:
    if not events:
        return None
    if wanted is None:
        return events[-1]
    best = min(events, key=lambda e: abs(e["ts"] - wanted))
    if abs(best["ts"] - wanted) <= DEADLOCK_MATCH_TOLERANCE:
        return best
    return None


def _text(el) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


RESOURCE_LABELS = {
    "keylock": "Key lock",
    "pagelock": "Page lock",
    "ridlock": "RID lock",
    "objectlock": "Object lock",
    "hobtlock": "HoBT lock",
    "exchangeevent": "Parallel exchange event",
    "metadatalock": "Metadata lock",
    "databaselock": "Database lock",
    "applicationlock": "Application lock",
    "extentlock": "Extent lock",
    "filelock": "File lock",
    "allocunitlock": "Allocation unit lock",
    "xactlock": "Transaction lock",
}


def parse_deadlock_xml(xml: str) -> dict:
    """Parse a <deadlock> graph into plain dictionaries."""
    if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
        raise BridgeError(502, "Unexpected deadlock XML", "The deadlock XML contains a DTD, which is not allowed.")
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as exc:
        raise BridgeError(502, "Could not parse deadlock XML", f"The deadlock graph is not well-formed XML: {exc}")
    if root.tag != "deadlock":
        inner = root.find(".//deadlock")
        if inner is None:
            raise BridgeError(502, "Not a deadlock graph", "The XML does not contain a <deadlock> element.")
        root = inner

    victims = {v.get("id") for v in root.findall("./victim-list/victimProcess")}

    processes = []
    by_id = {}
    for p in root.findall("./process-list/process"):
        frames = []
        for f in p.findall("./executionStack/frame"):
            frames.append({
                "procname": f.get("procname", ""),
                "line": f.get("line", ""),
                "sql": _text(f),
            })
        proc = {
            "id": p.get("id", ""),
            "spid": p.get("spid", ""),
            "ecid": p.get("ecid", "0"),
            "victim": p.get("id") in victims,
            "loginname": p.get("loginname", ""),
            "hostname": p.get("hostname", ""),
            "clientapp": p.get("clientapp", ""),
            "databasename": p.get("currentdbname", ""),
            "isolationlevel": p.get("isolationlevel", ""),
            "lockMode": p.get("lockMode", ""),
            "waitresource": p.get("waitresource", ""),
            "waittime_ms": p.get("waittime", ""),
            "transactionname": p.get("transactionname", ""),
            "status": p.get("status", ""),
            "logused": p.get("logused", ""),
            "inputbuf": _text(p.find("inputbuf")),
            "frames": frames,
        }
        processes.append(proc)
        by_id[proc["id"]] = proc

    def who(pid: str) -> str:
        p = by_id.get(pid)
        if not p:
            return pid or ""
        label = "SPID " + p["spid"]
        if p["ecid"] not in ("", "0"):
            label += "/" + p["ecid"]
        return label

    resources = []
    rlist = root.find("./resource-list")
    for r in (list(rlist) if rlist is not None else []):
        owners = [{"id": o.get("id", ""), "who": who(o.get("id", "")), "mode": o.get("mode", "")}
                  for o in r.findall("./owner-list/owner")]
        waiters = [{"id": w.get("id", ""), "who": who(w.get("id", "")), "mode": w.get("mode", ""),
                    "requestType": w.get("requestType", "")}
                   for w in r.findall("./waiter-list/waiter")]
        resources.append({
            "type": r.tag,
            "label": RESOURCE_LABELS.get(r.tag.lower(), r.tag),
            "objectname": r.get("objectname", ""),
            "indexname": r.get("indexname", ""),
            "mode": r.get("mode", ""),
            "dbid": r.get("dbid", ""),
            "hobtid": r.get("hobtid", ""),
            "associatedObjectId": r.get("associatedObjectId", ""),
            "owners": owners,
            "waiters": waiters,
        })

    victim_procs = [p for p in processes if p["victim"]]
    return {
        "processes": processes,
        "resources": resources,
        "victims": victim_procs,
        "victim_spids": [p["spid"] for p in victim_procs],
        "resource_types": sorted({r["label"] for r in resources}),
    }


def deadlock_hints(dl: dict) -> list[tuple[str, str]]:
    """Simple DBA heuristics. Each hint is (title, explanation)."""
    hints: list[tuple[str, str]] = []
    resources = dl["resources"]
    processes = dl["processes"]
    types = {r["type"].lower() for r in resources}

    lock_types = [RESOURCE_LABELS[t].lower() for t in ("keylock", "pagelock", "ridlock", "objectlock") if t in types]
    if lock_types:
        hints.append(("Lock contention on " + ", ".join(lock_types) + "s",
                      "The processes blocked each other on ordinary row, page or table locks. Look at the order in "
                      "which each statement touches tables and indexes, and keep transactions short."))

    # Bookmark / key lookup: key locks on two different indexes of the same object.
    by_object: dict[str, set] = {}
    for r in resources:
        if r["type"].lower() == "keylock" and r["objectname"]:
            by_object.setdefault(r["objectname"].lower(), set()).add(r["indexname"].lower())
    lookup_objects = [obj for obj, idx in by_object.items() if len(idx) >= 2]
    if lookup_objects:
        names = ", ".join(sorted({r["objectname"] for r in resources
                                  if r["objectname"].lower() in lookup_objects}))
        hints.append(("Possible key lookup (bookmark) deadlock",
                      f"Key locks were taken on more than one index of {names}. A SELECT that looks up columns "
                      "through a nonclustered index and then the clustered index takes locks in the opposite order "
                      "to an UPDATE that changes the clustered row first and then the nonclustered index. A covering "
                      "index (INCLUDE the looked-up columns) often removes the lookup."))

    modes = set()
    for r in resources:
        modes.add(r["mode"].upper())
        for o in r["owners"] + r["waiters"]:
            modes.add(o["mode"].upper())
    for p in processes:
        modes.add(p["lockMode"].upper())
    iso = " ".join(p["isolationlevel"].lower() for p in processes)
    range_modes = sorted(m for m in modes if m.startswith("RANGE"))
    if range_modes or "serializable" in iso or "repeatable" in iso:
        detail = ("Range locks (" + ", ".join(range_modes) + ") were involved. ") if range_modes else ""
        hints.append(("Serializable / Repeatable Read range locking",
                      detail + "At least one process ran under Repeatable Read or Serializable, which holds locks "
                      "until the end of the transaction and uses range locks to stop phantom rows. Check whether "
                      "that isolation level is really needed, or whether RCSI would do."))

    if "exchangeevent" in types or any(p["ecid"] not in ("", "0") for p in processes):
        hints.append(("Parallel query (intra-query) deadlock",
                      "Parallel worker threads (exchange events or ecid > 0) are involved. This is an intra-query "
                      "parallelism deadlock; lowering MAXDOP for the query, fixing the plan (spills, bad estimates) "
                      "or a plan guide are the usual remedies."))

    objects = {r["objectname"].lower() for r in resources if r["objectname"]}
    if len(objects) >= 2 and types & {"keylock", "pagelock", "ridlock", "objectlock"}:
        hints.append(("Several tables involved: check access order and foreign keys",
                      "The deadlock spans " + str(len(objects)) + " objects. If the statements touch the same tables "
                      "in a different order, make them consistent. Deletes or updates on a parent table check child "
                      "tables through foreign keys, and a missing index on the child foreign key column turns that "
                      "check into a scan that locks many rows."))

    if "objectlock" in types and len(resources) > 1:
        hints.append(("Possible lock escalation",
                      "An object (table) lock is part of the cycle. A statement that locked thousands of rows may "
                      "have escalated to a table lock and collided with another session."))

    if not hints:
        hints.append(("No specific pattern recognised",
                      "Review the process cards and the resource table below to see which locks each session held "
                      "and waited for."))
    return hints


def _fmt_ts(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d} UTC"


def _iso_ts(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def xdl_text(xml: str) -> str:
    body = xml.strip()
    if body.startswith("<?xml"):
        return body
    return '<?xml version="1.0" encoding="utf-8"?>\n' + body + "\n"


def xdl_filename(target: str, ts: datetime) -> str:
    safe_target = re.sub(r"[^a-z0-9_-]", "", target.lower()) or "sql"
    return "deadlock-" + safe_target + "-" + ts.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S") + ".xdl"


DEADLOCK_TEST_SQL = """-- Harmless deadlock demo for the lab. Run in SSMS on sql1.
-- Open two query windows, both in the same database (AgTest here).
USE [AgTest];
GO
IF OBJECT_ID(N'dbo.DeadlockDemoA', N'U') IS NULL
    CREATE TABLE dbo.DeadlockDemoA (id int NOT NULL PRIMARY KEY, val int NOT NULL);
IF OBJECT_ID(N'dbo.DeadlockDemoB', N'U') IS NULL
    CREATE TABLE dbo.DeadlockDemoB (id int NOT NULL PRIMARY KEY, val int NOT NULL);
MERGE dbo.DeadlockDemoA AS t USING (VALUES (1, 0)) AS s(id, val) ON t.id = s.id
WHEN NOT MATCHED THEN INSERT (id, val) VALUES (s.id, s.val);
MERGE dbo.DeadlockDemoB AS t USING (VALUES (1, 0)) AS s(id, val) ON t.id = s.id
WHEN NOT MATCHED THEN INSERT (id, val) VALUES (s.id, s.val);
GO

-- Window 1                                   -- Window 2 (start within 5 seconds)
BEGIN TRAN;                                   BEGIN TRAN;
UPDATE dbo.DeadlockDemoA SET val += 1         UPDATE dbo.DeadlockDemoB SET val += 1
 WHERE id = 1;                                  WHERE id = 1;
WAITFOR DELAY '00:00:05';                     WAITFOR DELAY '00:00:05';
UPDATE dbo.DeadlockDemoB SET val += 1         UPDATE dbo.DeadlockDemoA SET val += 1
 WHERE id = 1;                                  WHERE id = 1;
COMMIT;                                       COMMIT;

-- One window fails with error 1205. SQL Server writes the graph to
-- system_health within a few seconds. Then open:
--   http://localhost:8080/deadlock?target=sql1
-- Clean up afterwards:
--   DROP TABLE IF EXISTS dbo.DeadlockDemoA, dbo.DeadlockDemoB;
"""

DEADLOCK_CSS = """
 body{background:#0d1117;color:#e6edf3;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:0}
 a{color:#58a6ff}
 .wrap{max-width:1280px;margin:0 auto;padding:20px 24px 48px}
 header{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:16px}
 h1{font-size:22px;margin:0} h2{font-size:16px;margin:26px 0 10px;color:#c9d1d9}
 .btn{display:inline-block;background:#1f6feb;color:#fff;padding:7px 14px;border-radius:6px;text-decoration:none;font-weight:600}
 .btn.secondary{background:#21262d;border:1px solid #30363d;color:#c9d1d9}
 .banner{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;background:#161b22;border:1px solid #2a323c;border-radius:10px;padding:14px 16px}
 .banner .k{color:#8b949e;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 .banner .v{font-size:16px;font-weight:600;margin-top:2px;word-break:break-word}
 .victim{color:#f85149} .ok{color:#3fb950}
 .hints{list-style:none;padding:0;margin:0;display:grid;gap:8px}
 .hints li{background:#161b22;border:1px solid #2a323c;border-left:4px solid #d29922;border-radius:8px;padding:10px 14px}
 .hints b{color:#e3b341}
 .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:14px}
 .card{background:#161b22;border:1px solid #2a323c;border-radius:10px;padding:14px 16px;min-width:0}
 .card.isvictim{border-color:#f85149}
 .card h3{margin:0 0 8px;font-size:16px;display:flex;gap:8px;align-items:center}
 .badge{font-size:11px;padding:2px 8px;border-radius:10px;font-weight:700}
 .badge.v{background:#f8514922;color:#f85149;border:1px solid #f85149}
 .badge.s{background:#3fb95022;color:#3fb950;border:1px solid #3fb950}
 dl{display:grid;grid-template-columns:140px 1fr;gap:3px 10px;margin:0 0 10px}
 dt{color:#8b949e} dd{margin:0;word-break:break-word}
 pre{background:#0d1117;border:1px solid #2a323c;border-radius:6px;padding:10px;overflow:auto;white-space:pre-wrap;word-break:break-word;font:12.5px/1.45 ui-monospace,Consolas,monospace;margin:6px 0}
 .frame{color:#8b949e;font-size:12px;margin-top:8px}
 table{width:100%;border-collapse:collapse;background:#161b22;border:1px solid #2a323c;border-radius:8px;overflow:hidden}
 th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #2a323c;vertical-align:top}
 th{color:#8b949e;font-weight:600;background:#1c232c}
 details{margin-top:14px;background:#161b22;border:1px solid #2a323c;border-radius:8px;padding:10px 14px}
 summary{cursor:pointer;color:#58a6ff;font-weight:600}
 .muted{color:#8b949e;font-size:13px}
 .nav a{margin-right:12px}
"""


def _page(title: str, body: str) -> str:
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"UTF-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>" + html.escape(title) + "</title><style>" + DEADLOCK_CSS + "</style></head>"
            "<body><div class=\"wrap\">" + body + "</div></body></html>\n")


def _test_snippet_html() -> str:
    return ("<details><summary>Want to test it? Trigger a harmless deadlock in the lab</summary>"
            "<pre>" + html.escape(DEADLOCK_TEST_SQL) + "</pre></details>")


def _nav(target: str) -> str:
    t = quote(target)
    return ("<div class=\"nav muted\"><a href=\"/deadlock?target=" + t + "\">Latest deadlock on "
            + html.escape(target) + "</a><a href=\"http://localhost:3000/d/ops-security-deadlocks\">"
            "Ops, Security &amp; Deadlocks dashboard</a><a href=\"/\">Plan Visualizer</a></div>")


def render_no_deadlock(target: str, ts_text: str, events: list[dict], notes: list[str]) -> str:
    if not events:
        msg = ("No deadlock graphs were found in the system_health Extended Events session on "
               + html.escape(target) + ". system_health only keeps a limited history, and it starts empty "
               "after the session is restarted.")
    else:
        msg = ("No deadlock on " + html.escape(target) + " matched <code>" + html.escape(ts_text)
               + "</code>. It may have aged out of system_health. The deadlocks still available are listed below.")
    items = "".join(
        "<li><a href=\"/deadlock?" + html.escape(urlencode({"target": target, "ts": _iso_ts(e["ts"])}), quote=True)
        + "\">" + html.escape(_fmt_ts(e["ts"])) + "</a></li>"
        for e in reversed(events[-20:]))
    body = ("<header><h1>Deadlock Analyzer</h1></header>"
            "<div class=\"card\"><p>" + msg + "</p>"
            + ("<ul>" + items + "</ul>" if items else "")
            + "<p class=\"muted\">" + html.escape("; ".join(notes)) + "</p></div>"
            + _test_snippet_html() + "<p>" + _nav(target) + "</p>")
    return _page("No deadlock found - Deadlock Analyzer", body)


def _proc_card(p: dict) -> str:
    e = html.escape
    badge = "<span class=\"badge v\">VICTIM</span>" if p["victim"] else "<span class=\"badge s\">SURVIVOR</span>"
    spid = e(p["spid"]) + (" (ecid " + e(p["ecid"]) + ")" if p["ecid"] not in ("", "0") else "")
    rows = [
        ("SPID", spid),
        ("Login", e(p["loginname"])),
        ("Host", e(p["hostname"])),
        ("Client app", e(p["clientapp"])),
        ("Database", e(p["databasename"])),
        ("Isolation level", e(p["isolationlevel"])),
        ("Lock mode", e(p["lockMode"])),
        ("Wait resource", e(p["waitresource"])),
        ("Wait time (ms)", e(p["waittime_ms"])),
        ("Transaction", e(p["transactionname"])),
        ("Status", e(p["status"])),
    ]
    out = ["<div class=\"card" + (" isvictim" if p["victim"] else "") + "\">",
           "<h3>SPID " + spid + " " + badge + "</h3><dl>"]
    for k, v in rows:
        out.append("<dt>" + k + "</dt><dd>" + (v or "<span class=\"muted\">-</span>") + "</dd>")
    out.append("</dl>")
    out.append("<div class=\"muted\">Input buffer</div><pre>" + (e(p["inputbuf"]) or "-") + "</pre>")
    if p["frames"]:
        out.append("<div class=\"muted\">Execution stack</div>")
        for f in p["frames"]:
            label = e(f["procname"] or "adhoc") + (" line " + e(f["line"]) if f["line"] else "")
            out.append("<div class=\"frame\">" + label + "</div><pre>" + (e(f["sql"]) or "-") + "</pre>")
    out.append("</div>")
    return "".join(out)


def render_deadlock_page(target: str, event: dict, events: list[dict]) -> str:
    e = html.escape
    dl = parse_deadlock_xml(event["xml"])
    ts = event["ts"]
    dl_url = "/deadlock/download?" + urlencode({"target": target, "ts": _iso_ts(ts)})
    victims = ", ".join(dl["victim_spids"]) or "unknown"
    rtypes = ", ".join(dl["resource_types"]) or "unknown"
    objects = sorted({r["objectname"] for r in dl["resources"] if r["objectname"]})

    idx = events.index(event) if event in events else -1
    nav_links = []
    if idx > 0:
        nav_links.append("<a class=\"btn secondary\" href=\"/deadlock?"
                         + e(urlencode({"target": target, "ts": _iso_ts(events[idx - 1]["ts"])}), quote=True)
                         + "\">&larr; Previous</a>")
    if 0 <= idx < len(events) - 1:
        nav_links.append("<a class=\"btn secondary\" href=\"/deadlock?"
                         + e(urlencode({"target": target, "ts": _iso_ts(events[idx + 1]["ts"])}), quote=True)
                         + "\">Next &rarr;</a>")

    body = ["<header><h1>Deadlock Analyzer</h1><div>" + " ".join(nav_links)
            + " <a class=\"btn\" href=\"" + e(dl_url, quote=True) + "\">Download .xdl</a></div></header>"]
    body.append("<div class=\"banner\">"
                "<div><div class=\"k\">Server</div><div class=\"v\">" + e(target) + "</div></div>"
                "<div><div class=\"k\">Timestamp</div><div class=\"v\">" + e(_fmt_ts(ts)) + "</div></div>"
                "<div><div class=\"k\">Victim SPID</div><div class=\"v victim\">" + e(victims) + "</div></div>"
                "<div><div class=\"k\">Resource type</div><div class=\"v\">" + e(rtypes) + "</div></div>"
                "<div><div class=\"k\">Objects</div><div class=\"v\">" + (e(", ".join(objects)) or "-") + "</div></div>"
                "<div><div class=\"k\">Processes</div><div class=\"v\">" + str(len(dl["processes"])) + "</div></div>"
                "</div>")

    body.append("<h2>Root-cause analysis hints</h2><ul class=\"hints\">")
    for title, text in deadlock_hints(dl):
        body.append("<li><b>" + e(title) + "</b><br>" + e(text) + "</li>")
    body.append("</ul>")

    body.append("<h2>Victim vs survivor</h2><div class=\"cards\">")
    ordered = sorted(dl["processes"], key=lambda p: (not p["victim"], p["spid"]))
    for p in ordered:
        body.append(_proc_card(p))
    body.append("</div>")

    body.append("<h2>Resource contention</h2><table><thead><tr><th>Resource</th><th>Object</th><th>Index</th>"
                "<th>Owner(s)</th><th>Waiter(s)</th></tr></thead><tbody>")
    for r in dl["resources"]:
        owners = "<br>".join(e(o["who"]) + " <span class=\"ok\">(" + e(o["mode"]) + ")</span>" for o in r["owners"]) or "-"
        waiters = "<br>".join(e(w["who"]) + " <span class=\"victim\">(" + e(w["mode"]) + ")</span>" for w in r["waiters"]) or "-"
        body.append("<tr><td>" + e(r["label"]) + "</td><td>" + (e(r["objectname"]) or "-") + "</td><td>"
                    + (e(r["indexname"]) or "-") + "</td><td>" + owners + "</td><td>" + waiters + "</td></tr>")
    if not dl["resources"]:
        body.append("<tr><td colspan=\"5\" class=\"muted\">No resources listed.</td></tr>")
    body.append("</tbody></table>")

    body.append("<details><summary>Raw deadlock XML (.xdl)</summary><pre>" + e(event["xml"]) + "</pre></details>")
    body.append(_test_snippet_html())
    body.append("<p class=\"muted\">Source: " + e(event.get("source", "system_health"))
                + " &middot; " + str(len(events)) + " deadlock(s) available on " + e(target) + "</p>")
    body.append("<p>" + _nav(target) + "</p>")
    return _page("Deadlock " + _fmt_ts(ts) + " - " + target, "".join(body))


# ---------------------------------------------------------------------------
# Live plans
#   GET /live-plan?target=sql1&session_id=<int>[&plan_handle=0x...]
#   GET /live-plan?target=sql1&plan_handle=0x...
#
# For a running request the in-flight "live" plan (actual plan with the
# runtime counters so far) comes from sys.dm_exec_query_statistics_xml, which
# relies on lightweight query profiling (on by default since SQL Server 2019).
# If that is not available the cached plan comes from sys.dm_exec_query_plan,
# falling back to sys.dm_exec_text_query_plan for plans too deeply nested for
# the xml type. All of these need only VIEW SERVER STATE.
# ---------------------------------------------------------------------------

PLAN_HANDLE_RE = re.compile(r"^0x[0-9A-Fa-f]{2,128}$")
SESSION_ID_RE = re.compile(r"^[0-9]{1,6}$")

LIVE_REQUEST_SQL = (
    "SELECT r.session_id, "
    "       CONVERT(varchar(130), r.plan_handle, 1) AS plan_handle, "
    "       DB_NAME(r.database_id) AS database_name, s.login_name, r.status, r.command, "
    "       CASE WHEN st.text IS NULL THEN NULL "
    "            ELSE SUBSTRING(st.text, r.statement_start_offset / 2 + 1, "
    "                 (CASE WHEN r.statement_end_offset = -1 THEN DATALENGTH(st.text) "
    "                       ELSE r.statement_end_offset END - r.statement_start_offset) / 2 + 1) END AS stmt "
    "FROM sys.dm_exec_requests AS r "
    "JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id "
    "OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) AS st "
    "WHERE r.session_id = %s"
)
LIVE_STATS_SQL = (
    "SELECT CAST(qsx.query_plan AS nvarchar(max)) "
    "FROM sys.dm_exec_query_statistics_xml(%s) AS qsx"
)
CACHED_PLAN_SQL = (
    "SELECT CAST(qp.query_plan AS nvarchar(max)), DB_NAME(qp.dbid) "
    "FROM sys.dm_exec_query_plan(CONVERT(varbinary(64), %s, 1)) AS qp"
)
CACHED_TEXT_PLAN_SQL = (
    "SELECT CAST(tqp.query_plan AS nvarchar(max)), DB_NAME(tqp.dbid) "
    "FROM sys.dm_exec_text_query_plan(CONVERT(varbinary(64), %s, 1), 0, -1) AS tqp"
)


def parse_live_plan_request(query: str) -> tuple[str, int | None, str | None]:
    params = parse_qs(query, keep_blank_values=True)
    target = (params.get("target") or [""])[0].strip().lower()
    session_id = (params.get("session_id") or [""])[0].strip()
    plan_handle = (params.get("plan_handle") or [""])[0].strip()
    if target not in TARGETS:
        raise BridgeError(400, "Unknown target",
                          "Parameter 'target' must be one of: " + ", ".join(sorted(TARGETS)) + ".")
    sid = None
    if session_id:
        if not SESSION_ID_RE.match(session_id) or int(session_id) <= 0:
            raise BridgeError(400, "Invalid session_id", "Parameter 'session_id' must be a positive whole number.")
        sid = int(session_id)
    handle = None
    if plan_handle:
        if not PLAN_HANDLE_RE.match(plan_handle):
            raise BridgeError(400, "Invalid plan_handle",
                              "Parameter 'plan_handle' must be a hexadecimal plan handle such as 0x0600...")
        handle = "0x" + plan_handle[2:].upper()
    if sid is None and handle is None:
        raise BridgeError(400, "Missing parameter", "Pass session_id=<spid> and/or plan_handle=0x... .")
    return target, sid, handle


def fetch_live_plan(target: str, session_id: int | None, plan_handle: str | None) -> dict:
    host = TARGETS[target]
    try:
        conn = connect(host)
    except pymssql.Error as exc:
        LOG.warning("connect to %s failed: %s", target, exc)
        raise BridgeError(502, "Cannot connect to SQL Server",
                          f"plan-bridge could not connect to {target} ({host}:{SQL_PORT}) as {SQL_USER}. "
                          "Check that the instance is reachable from Docker and that the password in .env matches.")
    info = {"target": target, "session_id": session_id, "plan_handle": plan_handle,
            "database": "", "login": "", "status": "", "command": "", "query_text": "", "mode": ""}
    try:
        cur = conn.cursor()
        notes = []
        if session_id is not None:
            cur.execute(LIVE_REQUEST_SQL, (session_id,))
            row = cur.fetchone()
            if row is None:
                notes.append(f"session {session_id} is no longer running a request")
            else:
                info.update(plan_handle=(row[1] or plan_handle), database=row[2] or "", login=row[3] or "",
                            status=row[4] or "", command=row[5] or "", query_text=row[6] or "")
                try:
                    cur.execute(LIVE_STATS_SQL, (session_id,))
                    live = cur.fetchone()
                except pymssql.Error as exc:
                    live = None
                    notes.append("live statistics unavailable: " + error_text(exc))
                if live and live[0]:
                    info["mode"] = "live in-flight plan (actual so far)"
                    info["plan_xml"] = normalise_plan_xml(live[0])
                    return info
        handle = info["plan_handle"]
        if handle:
            for sql in (CACHED_PLAN_SQL, CACHED_TEXT_PLAN_SQL):
                cur.execute(sql, (handle,))
                row = cur.fetchone()
                if row and row[0]:
                    info["mode"] = "cached plan (estimated)"
                    info["plan_xml"] = normalise_plan_xml(row[0])
                    info["database"] = info["database"] or (row[1] or "")
                    return info
            notes.append(f"plan_handle {handle} is no longer in the plan cache")
        raise BridgeError(404, "Live plan not found",
                          f"No plan is available on {target}: " + "; ".join(notes or ["nothing to look up"])
                          + ". The query may have finished; refresh the Live Activity dashboard and try again.")
    except pymssql.Error as exc:
        LOG.warning("live plan read failed on %s: %s", target, exc)
        raise BridgeError(502, "Could not read the live plan",
                          f"Reading the plan on {target} failed. The monitoring login needs VIEW SERVER STATE. "
                          f"SQL Server said: {error_text(exc)}")
    finally:
        conn.close()


def render_live_plan_page(info: dict) -> str:
    bits = [html.escape(info["target"])]
    if info.get("session_id"):
        bits.append(f"session {int(info['session_id'])}")
    if info.get("database"):
        bits.append(html.escape(info["database"]))
    if info.get("login"):
        bits.append(html.escape(info["login"]))
    bits.append(html.escape(info["mode"]))
    title = ("Live plan - session " + str(info["session_id"]) if info.get("session_id") else "Cached plan") \
        + " @ " + info["target"] + " - Plan Visualizer"
    return inject_plan(info["plan_xml"], "Live plan", " &middot; ".join(bits), info.get("query_text", ""), {
        "target": info["target"],
        "database": info.get("database", ""),
        "sessionId": info.get("session_id"),
        "planHandle": info.get("plan_handle"),
        "title": title,
    })


# ---------------------------------------------------------------------------
# Grafana alerting webhook (the provisioned default contact point)
#   POST /alerts/webhook   <- Grafana webhook JSON
#   GET  /alerts           -> currently firing alerts, reconciled against Grafana's
#                             live Alertmanager API when Grafana is reachable;
#                             /alerts?all=1 is the webhook history persisted to
#                             $PLAN_BRIDGE_DATA_DIR/alerts.json so it survives restarts
# ---------------------------------------------------------------------------

import tempfile
import threading
from collections import deque

MAX_WEBHOOK_BYTES = 1_000_000
ALERT_FILE_NAME = "alerts.json"
ALERT_LOG: deque = deque(maxlen=200)
ALERT_LOCK = threading.Lock()


def alert_log_path() -> str:
    return os.path.join(data_dir(), ALERT_FILE_NAME)


def _alert_from_json(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    received = _parse_iso(item.get("received"))
    if received is None:
        return None
    labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
    return {
        "received": received,
        "status": str(item.get("status", "")),
        "alertname": str(item.get("alertname", "")),
        "severity": str(item.get("severity", "")),
        "target": str(item.get("target", "")),
        "labels": {str(k): str(v) for k, v in labels.items()},
        "summary": str(item.get("summary", "")),
        "startsAt": str(item.get("startsAt", "")),
        "fingerprint": str(item.get("fingerprint", "") or ""),
    }


def load_alert_log() -> int:
    """Reload ALERT_LOG from alerts.json (newest first). Returns the number loaded."""
    path = alert_log_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        LOG.warning("could not read %s (%s); starting with an empty alert history", path, exc)
        return 0
    items = doc.get("notifications") if isinstance(doc, dict) else None
    loaded = [a for a in (_alert_from_json(i) for i in (items or [])[:ALERT_LOG.maxlen]) if a]
    with ALERT_LOCK:
        ALERT_LOG.clear()
        ALERT_LOG.extend(loaded)
    return len(loaded)


def _save_alert_log_locked() -> None:
    """Write alerts.json atomically (temp file + rename). Caller holds ALERT_LOCK."""
    directory = data_dir()
    items = [{**a, "received": _utc_iso(a["received"])} for a in ALERT_LOG]
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".alerts-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "notifications": items}, fh, indent=1, sort_keys=True)
            os.replace(tmp, alert_log_path())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        LOG.warning("could not save %s: %s (alert history kept in memory only)", alert_log_path(), exc)


def record_alert_notification(payload: dict) -> int:
    received = datetime.now(timezone.utc)
    alerts = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(alerts, list):
        raise BridgeError(400, "Invalid webhook payload", "Expected a Grafana webhook JSON body with an 'alerts' list.")
    count = 0
    with ALERT_LOCK:
        for a in alerts[:100]:
            if not isinstance(a, dict):
                continue
            labels = a.get("labels") if isinstance(a.get("labels"), dict) else {}
            ann = a.get("annotations") if isinstance(a.get("annotations"), dict) else {}
            ALERT_LOG.appendleft({
                "received": received,
                "status": str(a.get("status", "")),
                "alertname": str(labels.get("alertname", "")),
                "severity": str(labels.get("severity", "")),
                "target": str(labels.get("target", "")),
                "labels": {str(k): str(v) for k, v in labels.items()},
                "summary": str(ann.get("summary", "")),
                "startsAt": str(a.get("startsAt", "")),
                "fingerprint": str(a.get("fingerprint", "") or ""),
            })
            count += 1
        if count:
            _save_alert_log_locked()
    LOG.info("alert webhook: %d alert(s), status %s", count, payload.get("status"))
    return count


def _alert_rows(items: list[dict]) -> list[str]:
    e = html.escape
    rows = []
    for it in items:
        colour = "#f85149" if it["status"] == "firing" else "#3fb950"
        extra = ", ".join(f"{k}={v}" for k, v in sorted(it["labels"].items())
                          if k not in ("alertname", "severity", "target", "grafana_folder", "__alert_rule_uid__"))
        rows.append("<tr><td>" + e(_fmt_ts(it["received"])) + "</td><td style=\"color:" + colour + "\">"
                    + e(it["status"]) + "</td><td>" + e(it["alertname"]) + "</td><td>" + e(it["severity"])
                    + "</td><td>" + e(it["target"]) + "</td><td>" + e(it["summary"]) + "</td><td class=\"muted\">"
                    + e(extra) + "</td></tr>")
    return rows


ALERTS_TABLE_HEAD = ("<table><thead><tr><th>Received</th><th>Status</th><th>Alert</th><th>Severity</th><th>Target</th>"
                     "<th>Summary</th><th>Labels</th></tr></thead><tbody>")


def render_alerts_page(show_all: bool = False) -> str:
    """Default: only the alert instances that are firing now (the same set counted by
    mssql_active_alerts). show_all=True (/alerts?all=1): the full notification history."""
    if show_all:
        with ALERT_LOCK:
            items = list(ALERT_LOG)
        rows = _alert_rows(items) or ["<tr><td colspan=\"7\" class=\"muted\">No alert notifications received yet.</td></tr>"]
        body = ("<h1>Grafana alert notification history</h1>"
                "<p class=\"muted\">Every notification received on the provisioned default contact point (webhook to "
                "<code>http://plan-bridge:8080/alerts/webhook</code>), firing and resolved. Saved to <code>alerts.json</code> "
                "on the <code>plan_bridge_data</code> volume, so the history survives restarts and rebuilds. Newest first, last "
                + str(ALERT_LOG.maxlen) + ". Times are UTC. <a href=\"/alerts\">Show only firing alerts</a>.</p>"
                + ALERTS_TABLE_HEAD + "".join(rows) + "</tbody></table>")
        return _page("Alert notification history", body)
    active = active_alert_instances()
    if active:
        table = ALERTS_TABLE_HEAD + "".join(_alert_rows(active)) + "</tbody></table>"
    else:
        table = "<div class=\"flash\">No active firing alerts.</div>"
    body = ("<h1>Active firing alerts</h1>"
            "<p class=\"muted\">Only alerts that are firing now. When Grafana is reachable, this page lists Grafana's "
            "live Alertmanager alerts so the rows, summaries and the <b>Active Alerts</b> card on the Overview dashboard "
            "match Grafana. If Grafana cannot be queried, it falls back to one row per alert instance whose latest "
            "webhook notification is <b>firing</b>. Currently firing: <b>" + str(len(active)) + "</b>. Times are UTC. "
            "<a href=\"/alerts?all=1\">Show full notification history (including resolved)</a>.</p>"
            + table)
    return _page("Active firing alerts", body)


# ---------------------------------------------------------------------------
# Always On failover tracking with acknowledgement
#   GET  /ag-failovers        -> current primary, failover status, how long ago, history
#   POST /ag-failovers/ack    -> acknowledge the latest failover of an AG (form or JSON)
#   GET  /metrics             -> Prometheus metrics (scraped by the plan_bridge job)
#
# Two sources, both readable with VIEW SERVER STATE only:
#   1. AlwaysOn_health*.xel: availability_replica_state_change events where the
#      replica reached PRIMARY_NORMAL, read from every target (a replica logs its
#      own transitions, so sql1 and sql2 each hold half the story). Sorted per AG,
#      a PRIMARY_NORMAL transition counts as a failover when the replica differs
#      from the previous primary. The first transition (AG creation) and restarts
#      that come back on the same primary are not failovers.
#   2. Live role polling (sys.dm_hadr_availability_replica_states): if the primary
#      replica differs from the one plan-bridge saw on its previous poll and no
#      AlwaysOn_health event covers it, a live-detected failover is recorded at
#      once. A later AlwaysOn_health event inside the poll window upgrades it to
#      the exact timestamp. The very first poll only records a baseline.
# State (events and acknowledgements) is kept in $PLAN_BRIDGE_DATA_DIR/failovers.json
# on the plan_bridge_data Docker volume, so it survives container rebuilds.
# ---------------------------------------------------------------------------

import tempfile
from concurrent.futures import ThreadPoolExecutor

FAILOVER_FILE_NAME = "failovers.json"
AG_POLL_SECONDS = max(5.0, float(os.environ.get("AG_POLL_SECONDS", "15") or 15))
AG_METRICS_MAX_AGE = 60.0
MAX_ACK_BODY_BYTES = 16_384
MAX_ACK_BY_LEN = 100
MAX_ACK_NOTE_LEN = 500
MAX_AG_NAME_LEN = 128
MAX_FAILOVER_EVENTS = 500
XE_MATCH_TOLERANCE = timedelta(seconds=2)
LIVE_WINDOW_SLACK = timedelta(seconds=5)

# Prometheus metrics served on /metrics. tools/ci/validate_repo.py reads this
# dictionary so dashboards and alert rules may use these names.
AG_METRICS = {
    "mssql_ag_unacknowledged_failover": (
        "gauge", "1 if the latest failover of the availability group has not been acknowledged in plan-bridge, else 0."),
    "mssql_ag_seconds_since_failover": (
        "gauge", "Seconds since the latest known failover of the availability group."),
    "mssql_ag_last_failover_timestamp_seconds": (
        "gauge", "Unix timestamp (UTC) of the latest known failover of the availability group."),
    "mssql_ag_failover_events_total": (
        "counter", "Number of failover events plan-bridge knows about for the availability group."),
    "mssql_ag_failover_poll_up": (
        "gauge", "1 if plan-bridge's last Always On poll of the target succeeded, else 0."),
    "mssql_active_alerts": (
        "gauge", "Grafana alert instances that are firing now: live Alertmanager alerts when Grafana is reachable, otherwise the deduplicated webhook history."),
    "mssql_alert_rules_enabled": (
        "gauge", "Number of Grafana alert rules enabled in alerts.yml."),
    "mssql_agent_long_running_threshold_minutes": (
        "gauge", "Long-running SQL Agent job threshold in minutes: the threshold of sqlobs-agent-job-long-running in alerts.yml."),
}

# Map values of the hadr replica state, used only when an event has no <text>.
HADR_REPLICA_STATES = {
    "0": "RESOLVING_NORMAL", "1": "RESOLVING_PENDING_FAILOVER", "2": "PRIMARY_PENDING",
    "3": "PRIMARY_NORMAL", "4": "SECONDARY_NORMAL", "5": "NOT_AVAILABLE",
}

AG_XE_SQL = """
SELECT CAST(x.timestamp_utc AS datetime2(3)) AS ts_utc,
       CAST(x.event_data AS nvarchar(max))   AS event_data
FROM sys.fn_xe_file_target_read_file(N'AlwaysOn_health*.xel', NULL, NULL, NULL) AS x
WHERE x.object_name = N'availability_replica_state_change'
"""

AG_LIVE_SQL = """
SELECT ag.name                              AS ag_name,
       ar.replica_server_name               AS replica,
       CAST(ISNULL(ars.role, 0) AS int)     AS role,
       CAST(ISNULL(ars.is_local, 0) AS int) AS is_local,
       ags.primary_replica                  AS primary_replica,
       CAST(@@SERVERNAME AS nvarchar(256))  AS server_name
FROM sys.availability_groups AS ag
INNER JOIN sys.availability_replicas AS ar ON ar.group_id = ag.group_id
LEFT JOIN sys.dm_hadr_availability_replica_states AS ars ON ars.replica_id = ar.replica_id
LEFT JOIN sys.dm_hadr_availability_group_states AS ags ON ags.group_id = ag.group_id
"""

STATE_LOCK = threading.RLock()
POLL_LOCK = threading.Lock()
AG_CACHE: dict = {"polled_mono": None, "polled_at": None, "targets": {}}


def data_dir() -> str:
    return os.environ.get("PLAN_BRIDGE_DATA_DIR", "/data") or "/data"


def failover_state_path() -> str:
    return os.path.join(data_dir(), FAILOVER_FILE_NAME)


def _empty_state() -> dict:
    return {"version": 1, "ags": {}, "events": []}


def load_failover_state() -> dict:
    path = failover_state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return _empty_state()
    except (OSError, ValueError) as exc:
        LOG.warning("could not read %s (%s); starting with empty failover state", path, exc)
        return _empty_state()
    if not isinstance(state, dict):
        return _empty_state()
    if not isinstance(state.get("ags"), dict):
        state["ags"] = {}
    if not isinstance(state.get("events"), list):
        state["events"] = []
    state["events"] = [e for e in state["events"] if isinstance(e, dict) and e.get("ag_name") and e.get("failover_ts")]
    state["version"] = 1
    return state


def save_failover_state(state: dict) -> None:
    """Write failovers.json atomically (temp file + rename in the same folder)."""
    directory = data_dir()
    os.makedirs(directory, exist_ok=True)
    state["events"] = sorted(state["events"], key=lambda e: e["failover_ts"])[-MAX_FAILOVER_EVENTS:]
    fd, tmp = tempfile.mkstemp(prefix=".failovers-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.replace(tmp, failover_state_path())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _utc_iso(ts: datetime) -> str:
    ts = ts.astimezone(timezone.utc)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def _parse_iso(text) -> datetime | None:
    if not isinstance(text, str) or len(text) > MAX_TS_LEN:
        return None
    return parse_event_timestamp(text)


def _same_replica(a, b) -> bool:
    return bool(a) and bool(b) and str(a).strip().upper() == str(b).strip().upper()


def format_ago(seconds: float) -> str:
    """Human-readable age: 45s, 12m 5s, 2h 14m, 3d 4h."""
    s = max(0, int(seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _xe_field(ev, name: str) -> str:
    """Text of an XE <data name=...> field: the map <text> if present, else <value>."""
    for data in ev.iter("data"):
        if data.get("name") == name:
            text = data.find("text")
            if text is not None and (text.text or "").strip():
                return text.text.strip()
            value = data.find("value")
            if value is not None and value.text is not None:
                return value.text.strip()
            return ""
    return ""


def _state_name(raw: str) -> str:
    raw = (raw or "").strip()
    return HADR_REPLICA_STATES.get(raw, raw.upper())


def parse_ag_state_change_event(event_data, ts_utc=None, server: str = "") -> dict | None:
    """Return {ag_name, ts, replica, previous_state, current_state, server} for a
    transition to PRIMARY_NORMAL, else None."""
    if isinstance(event_data, bytes):
        event_data = event_data.decode("utf-8", "replace")
    if not event_data or len(event_data) > 1_000_000:
        return None
    upper = event_data.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return None
    try:
        ev = ET.fromstring(event_data)
    except ET.ParseError:
        return None
    if ev.get("name") not in (None, "availability_replica_state_change"):
        return None
    current = _state_name(_xe_field(ev, "current_state"))
    if current != "PRIMARY_NORMAL":
        return None
    previous = _state_name(_xe_field(ev, "previous_state"))
    ag_name = _xe_field(ev, "availability_group_name")
    if not ag_name:
        return None
    replica = _xe_field(ev, "availability_replica_name") or server
    if isinstance(ts_utc, datetime):
        ts = ts_utc.replace(tzinfo=timezone.utc) if ts_utc.tzinfo is None else ts_utc.astimezone(timezone.utc)
    else:
        ts = parse_event_timestamp(str(ts_utc or "")) or parse_event_timestamp(ev.get("timestamp", ""))
    if ts is None:
        return None
    return {"ag_name": ag_name[:MAX_AG_NAME_LEN], "ts": ts, "replica": replica, "previous_state": previous,
            "current_state": current, "server": server}


def xe_failovers(transitions: list[dict]) -> list[dict]:
    """Turn PRIMARY_NORMAL transitions (from every replica) into failovers: a transition
    is a failover when its replica differs from the previous PRIMARY_NORMAL replica."""
    seen: dict[tuple, dict] = {}
    for t in transitions:
        key = (t["ag_name"], t["ts"].strftime("%Y-%m-%dT%H:%M:%S"), str(t["replica"]).upper())
        if key not in seen:
            seen[key] = dict(t, servers=[t.get("server", "")])
        elif t.get("server") and t["server"] not in seen[key]["servers"]:
            seen[key]["servers"].append(t["server"])
    by_ag: dict[str, list[dict]] = {}
    for t in seen.values():
        by_ag.setdefault(t["ag_name"], []).append(t)
    out = []
    for ag_name, items in by_ag.items():
        items.sort(key=lambda t: t["ts"])
        prev = None
        for t in items:
            if prev is not None and not _same_replica(prev["replica"], t["replica"]):
                out.append({"ag_name": ag_name, "ts": t["ts"], "new_primary": t["replica"],
                            "old_primary": prev["replica"], "previous_state": t["previous_state"],
                            "servers": [s for s in t["servers"] if s]})
            prev = t
    return sorted(out, key=lambda f: f["ts"])


def latest_xe_primaries(transitions: list[dict]) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for t in transitions:
        cur = latest.get(t["ag_name"])
        if cur is None or t["ts"] > cur["ts"]:
            latest[t["ag_name"]] = t
    return latest


def _new_event(ag_name: str, ts: datetime, new_primary: str, old_primary: str, previous_state: str,
               source: str, now: datetime, **extra) -> dict:
    ev = {"id": ag_name + "|" + _utc_iso(ts), "ag_name": ag_name, "failover_ts": _utc_iso(ts),
          "new_primary": new_primary or "", "old_primary": old_primary or "",
          "previous_state": previous_state or "", "source": source, "detected_at": _utc_iso(now),
          "acked": False, "ack_by": "", "ack_at": "", "note": ""}
    ev.update(extra)
    return ev


def merge_failover_observations(state: dict, transitions: list[dict], live_primaries: dict[str, str],
                                now: datetime) -> list[dict]:
    """Merge AlwaysOn_health transitions and live primaries into state. Returns new events."""
    events = state.setdefault("events", [])
    ags = state.setdefault("ags", {})
    added: list[dict] = []

    # 1. AlwaysOn_health failovers (exact timestamps).
    for f in xe_failovers(transitions):
        ag_events = [e for e in events if e["ag_name"] == f["ag_name"]]
        if any(e.get("source", "").startswith("AlwaysOn_health")
               and (ts := _parse_iso(e["failover_ts"])) is not None
               and abs(ts - f["ts"]) <= XE_MATCH_TOLERANCE for e in ag_events):
            continue
        upgraded = False
        for e in ag_events:
            if e.get("source") != "live role poll" or not _same_replica(e.get("new_primary"), f["new_primary"]):
                continue
            start = _parse_iso(e.get("window_start", "")) or _parse_iso(e["failover_ts"])
            end = _parse_iso(e.get("detected_at", "")) or _parse_iso(e["failover_ts"])
            if start is None or end is None:
                continue
            if start - LIVE_WINDOW_SLACK <= f["ts"] <= end + LIVE_WINDOW_SLACK:
                e["live_detected_ts"] = e["failover_ts"]
                e["failover_ts"] = _utc_iso(f["ts"])
                e["source"] = "AlwaysOn_health (first seen by live role poll)"
                e["previous_state"] = f["previous_state"]
                e["old_primary"] = e.get("old_primary") or f["old_primary"]
                upgraded = True
                break
        if upgraded:
            continue
        ev = _new_event(f["ag_name"], f["ts"], f["new_primary"], f["old_primary"], f["previous_state"],
                        "AlwaysOn_health", now, reported_by=f["servers"])
        events.append(ev)
        added.append(ev)

    # 2. Live role polling (immediate detection, and the baseline on first sight).
    xe_latest = latest_xe_primaries(transitions)
    for ag_name, primary in sorted(live_primaries.items()):
        if not primary:
            continue
        info = ags.get(ag_name)
        if info is None:
            ags[ag_name] = {"first_seen": _utc_iso(now), "last_seen_primary": primary, "last_seen_at": _utc_iso(now)}
            continue
        last = info.get("last_seen_primary")
        if last and not _same_replica(last, primary):
            last_seen = _parse_iso(info.get("last_seen_at", "")) or now
            covered = any(e["ag_name"] == ag_name and _same_replica(e.get("new_primary"), primary)
                          and (ts := _parse_iso(e["failover_ts"])) is not None
                          and ts >= last_seen - LIVE_WINDOW_SLACK for e in events)
            if not covered:
                ev = _new_event(ag_name, now, primary, last, "", "live role poll", now,
                                window_start=_utc_iso(last_seen))
                events.append(ev)
                added.append(ev)
        if not _same_replica(last, primary):
            info["last_seen_primary"] = primary
        info["last_seen_at"] = _utc_iso(now)

    # AGs known only from AlwaysOn_health (e.g. every target unreachable for the live query).
    for ag_name, t in xe_latest.items():
        ags.setdefault(ag_name, {"first_seen": _utc_iso(now), "last_seen_primary": "", "last_seen_at": ""})
        ags[ag_name]["xe_last_primary"] = t["replica"]
        ags[ag_name]["xe_last_primary_ts"] = _utc_iso(t["ts"])
    events.sort(key=lambda e: e["failover_ts"])
    return added


def live_primaries_from_rows(rows_by_target: dict[str, list]) -> dict[str, str]:
    """Pick each AG's primary replica from AG_LIVE_SQL rows of every target.
    A local replica reporting role 1 wins; then role 1 seen from another replica;
    then sys.dm_hadr_availability_group_states.primary_replica."""
    best: dict[str, tuple[int, str]] = {}
    for rows in rows_by_target.values():
        for ag_name, replica, role, is_local, primary_replica, _server in rows:
            if not ag_name:
                continue
            cands = []
            if role == 1 and replica:
                cands.append((3 if is_local else 2, replica))
            if primary_replica:
                cands.append((1, primary_replica))
            for rank, name in cands:
                if ag_name not in best or rank > best[ag_name][0]:
                    best[ag_name] = (rank, str(name))
    return {ag: name for ag, (_, name) in best.items()}


def fetch_ag_observations(target: str) -> dict:
    """Read AlwaysOn_health transitions and live AG roles from one target."""
    host = TARGETS[target]
    out = {"target": target, "ok": False, "transitions": [], "rows": [], "notes": []}
    try:
        conn = connect(host)
    except pymssql.Error as exc:
        LOG.warning("AG poll: connect to %s failed: %s", target, exc)
        out["notes"].append(f"cannot connect: {error_text(exc)}")
        return out
    try:
        server = target
        live_ok = xe_ok = False
        try:
            cur = conn.cursor()
            cur.execute(AG_LIVE_SQL)
            out["rows"] = [tuple(r) for r in cur.fetchall()]
            live_ok = True
            if out["rows"]:
                server = out["rows"][0][5] or target
            else:
                cur.execute("SELECT CAST(@@SERVERNAME AS nvarchar(256))")
                row = cur.fetchone()
                server = (row[0] if row else None) or target
            out["notes"].append(f"live roles: {len({r[0] for r in out['rows']})} AG(s)")
        except pymssql.Error as exc:
            LOG.warning("AG poll: live role query failed on %s: %s", target, exc)
            out["notes"].append(f"live roles failed: {error_text(exc)}")
        try:
            cur = conn.cursor()
            cur.execute(AG_XE_SQL)
            count = 0
            for ts_utc, event_data in cur.fetchall():
                t = parse_ag_state_change_event(event_data, ts_utc, server)
                if t is not None:
                    out["transitions"].append(t)
                    count += 1
            xe_ok = True
            out["notes"].append(f"AlwaysOn_health: {count} PRIMARY_NORMAL transition(s)")
        except pymssql.Error as exc:
            # No AlwaysOn_health files (standalone instance, session never started) is not an error.
            LOG.info("AG poll: AlwaysOn_health read failed on %s: %s", target, exc)
            out["notes"].append("AlwaysOn_health not readable (no files?)")
        out["ok"] = live_ok or xe_ok
        out["server"] = server
    finally:
        conn.close()
    return out


def poll_ag_failovers(max_age: float | None = None, fetch=None, now: datetime | None = None) -> dict:
    """Refresh failover state from every target if the cache is older than max_age seconds."""
    max_age = AG_POLL_SECONDS if max_age is None else max_age
    fetch = fetch or fetch_ag_observations
    with POLL_LOCK:
        last = AG_CACHE.get("polled_mono")
        if last is not None and max_age > 0 and time.monotonic() - last < max_age:
            return AG_CACHE
        with ThreadPoolExecutor(max_workers=max(1, len(TARGETS))) as pool:
            results = list(pool.map(fetch, sorted(TARGETS)))
        now = now or datetime.now(timezone.utc)
        transitions = [t for r in results for t in r["transitions"]]
        primaries = live_primaries_from_rows({r["target"]: r["rows"] for r in results})
        with STATE_LOCK:
            state = load_failover_state()
            before = json.dumps(state, sort_keys=True)
            added = merge_failover_observations(state, transitions, primaries, now)
            state["last_poll"] = _utc_iso(now)
            if json.dumps({k: v for k, v in state.items() if k != "last_poll"}, sort_keys=True) != \
                    json.dumps({k: v for k, v in json.loads(before).items() if k != "last_poll"}, sort_keys=True) \
                    or not os.path.exists(failover_state_path()):
                try:
                    save_failover_state(state)
                except OSError as exc:
                    LOG.error("could not write %s: %s", failover_state_path(), exc)
        for ev in added:
            LOG.warning("Always On failover detected: AG %s now primary on %s at %s (%s)",
                        ev["ag_name"], ev["new_primary"], ev["failover_ts"], ev["source"])
        AG_CACHE["polled_mono"] = time.monotonic()
        AG_CACHE["polled_at"] = now
        AG_CACHE["primaries"] = primaries
        AG_CACHE["targets"] = {r["target"]: {"ok": r["ok"], "notes": r["notes"], "server": r.get("server", "")}
                               for r in results}
        return AG_CACHE


def ag_summaries(state: dict, now: datetime, primaries: dict | None = None) -> list[dict]:
    primaries = primaries or {}
    names = set(state.get("ags", {})) | {e["ag_name"] for e in state.get("events", [])} | set(primaries)
    out = []
    for ag_name in sorted(names):
        info = state.get("ags", {}).get(ag_name, {})
        evs = sorted((e for e in state.get("events", []) if e["ag_name"] == ag_name), key=lambda e: e["failover_ts"])
        latest = evs[-1] if evs else None
        ts = _parse_iso(latest["failover_ts"]) if latest else None
        out.append({
            "ag_name": ag_name,
            "current_primary": primaries.get(ag_name) or info.get("last_seen_primary") or info.get("xe_last_primary") or "",
            "latest": latest,
            "latest_ts": ts,
            "seconds_since": (now - ts).total_seconds() if ts else None,
            "unacknowledged": bool(latest and not latest.get("acked")),
            "events": len(evs),
        })
    return out


def acknowledge_failover(ag_name: str, failover_ts: str, ack_by: str = "", note: str = "",
                         now: datetime | None = None) -> dict:
    """Acknowledge a failover (normally the latest). Earlier unacknowledged failovers of the
    same AG are acknowledged with it. Returns the acknowledged event."""
    now = now or datetime.now(timezone.utc)
    ag_name = (ag_name or "").strip()
    if not ag_name or len(ag_name) > MAX_AG_NAME_LEN:
        raise BridgeError(400, "Invalid ag_name", "ag_name is required (max 128 characters).")
    wanted = _parse_iso((failover_ts or "").strip())
    if wanted is None:
        raise BridgeError(400, "Invalid failover_ts", "failover_ts must be an ISO 8601 UTC timestamp such as 2026-12-30T09:15:02.123Z.")
    ack_by = re.sub(r"[\x00-\x1f\x7f]", " ", (ack_by or "").strip())[:MAX_ACK_BY_LEN]
    note = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", (note or "").strip())[:MAX_ACK_NOTE_LEN]
    with STATE_LOCK:
        state = load_failover_state()
        evs = [e for e in state["events"] if e["ag_name"] == ag_name]
        if not evs:
            raise BridgeError(404, "Unknown availability group", f"No failover is recorded for AG {ag_name!r}.")
        target = None
        for e in evs:
            for key in ("failover_ts", "live_detected_ts"):
                ts = _parse_iso(e.get(key, ""))
                if ts is not None and abs(ts - wanted) < timedelta(milliseconds=1000):
                    target = e
                    break
            if target:
                break
        if target is None:
            raise BridgeError(404, "Unknown failover", f"No failover of {ag_name} at {_utc_iso(wanted)} is recorded.")
        target_ts = target["failover_ts"]
        ack_at = _utc_iso(now)
        if not target.get("acked"):
            target.update(acked=True, ack_at=ack_at, ack_by=ack_by, note=note)
        for e in evs:
            if e is not target and not e.get("acked") and e["failover_ts"] < target_ts:
                e.update(acked=True, ack_at=ack_at, ack_by=ack_by,
                         note="Acknowledged together with the failover at " + target_ts + (": " + note if note else ""))
        save_failover_state(state)
        LOG.info("failover of AG %s at %s acknowledged by %s", ag_name, target_ts, ack_by or "(not given)")
        return dict(target)


def _normalized_alert_labels(item: dict) -> list[tuple[str, str]]:
    """Label set used as the alert identity, independent of fingerprint.

    Legacy webhook rows and later fingerprinted rows for the same instance must
    produce the same key: stringify labels, copy alertname / severity / target / db
    from the stored top-level fields when labels omitted them, and treat Grafana's
    rule_uid and __alert_rule_uid__ as the same label.
    """
    raw = item.get("labels") if isinstance(item.get("labels"), dict) else {}
    labels: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if name:
            labels[name] = str(value)
    rule_uid = labels.get("__alert_rule_uid__") or labels.get("rule_uid") or ""
    if rule_uid:
        labels["__alert_rule_uid__"] = rule_uid
        labels.pop("rule_uid", None)
    for field in ("alertname", "severity", "target", "db"):
        if not labels.get(field) and item.get(field):
            labels[field] = str(item.get(field))
    return sorted(labels.items())


def _alert_identity(item: dict) -> str:
    """Stable identity of one alert instance from its normalized labels.

    Fingerprint is ignored so a legacy row with fingerprint "" and a newer
    fingerprinted resolved webhook for the same labels collapse to one instance.
    """
    return "lbl:" + json.dumps(_normalized_alert_labels(item), separators=(",", ":"))


GRAFANA_ALERTS_CACHE_SECONDS = 8.0
GRAFANA_ALERTS_TIMEOUT_SECONDS = 3.0
GRAFANA_ALERTS_CACHE_LOCK = threading.Lock()
GRAFANA_ALERTS_CACHE: dict = {"until": 0.0, "ok": False, "items": None}


def invalidate_grafana_alerts_cache() -> None:
    with GRAFANA_ALERTS_CACHE_LOCK:
        GRAFANA_ALERTS_CACHE["until"] = 0.0
        GRAFANA_ALERTS_CACHE["ok"] = False
        GRAFANA_ALERTS_CACHE["items"] = None


def grafana_admin_credentials() -> tuple[str, str]:
    """Grafana admin user and password, matching reload_grafana_alerting()."""
    user = os.environ.get("GF_SECURITY_ADMIN_USER", "").strip() or "admin"
    password = read_secret("GF_SECURITY_ADMIN_PASSWORD")
    return user, password


def _grafana_alert_is_firing(alert: dict) -> bool:
    status = alert.get("status")
    if isinstance(status, dict):
        state = str(status.get("state") or "").strip().lower()
        return state in ("", "active", "suppressed")
    if isinstance(status, str) and status.strip():
        return status.strip().lower() in ("active", "firing", "suppressed")
    return True


def _alert_from_grafana(alert: dict) -> dict | None:
    if not isinstance(alert, dict) or not _grafana_alert_is_firing(alert):
        return None
    labels_in = alert.get("labels") if isinstance(alert.get("labels"), dict) else {}
    labels = {str(k): str(v) for k, v in labels_in.items()}
    annotations = alert.get("annotations") if isinstance(alert.get("annotations"), dict) else {}
    received = (_parse_iso(str(alert.get("startsAt") or ""))
                or _parse_iso(str(alert.get("updatedAt") or ""))
                or datetime.now(timezone.utc))
    return {
        "received": received,
        "status": "firing",
        "alertname": str(labels.get("alertname", "")),
        "severity": str(labels.get("severity", "")),
        "target": str(labels.get("target", "")),
        "db": str(labels.get("db", "")),
        "labels": labels,
        "summary": str(annotations.get("summary", "")),
        "startsAt": str(alert.get("startsAt", "")),
        "fingerprint": str(alert.get("fingerprint", "") or ""),
    }


def live_grafana_alert_instances() -> list[dict] | None:
    """Currently firing alerts from Grafana's Alertmanager API, or None to fall back.

    None means Grafana was not queried successfully (no credentials, timeout, HTTP
    error, or an unexpected payload). An empty list is a successful answer: nothing
    is firing. Results are cached briefly so Prometheus scrapes stay fast.
    """
    import base64
    import urllib.request

    now = time.monotonic()
    with GRAFANA_ALERTS_CACHE_LOCK:
        if now < GRAFANA_ALERTS_CACHE["until"]:
            cached = GRAFANA_ALERTS_CACHE["items"]
            return list(cached) if GRAFANA_ALERTS_CACHE["ok"] and cached is not None else None

    user, password = grafana_admin_credentials()
    if not password:
        return None

    url = grafana_internal_url() + "/api/alertmanager/grafana/api/v2/alerts?active=true"
    req = urllib.request.Request(url, method="GET")
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    req.add_header("Authorization", "Basic " + token)
    req.add_header("Accept", "application/json")
    items: list[dict] | None
    try:
        with urllib.request.urlopen(req, timeout=GRAFANA_ALERTS_TIMEOUT_SECONDS) as resp:
            status = resp.status
            body = resp.read()
        if not (200 <= status < 300):
            raise RuntimeError(f"HTTP {status}")
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, list):
            raise RuntimeError("Alertmanager API did not return a JSON list")
        converted = [item for item in (_alert_from_grafana(a) for a in payload) if item]
        converted.sort(key=lambda it: it["received"], reverse=True)
        items = converted
        ok = True
    except Exception as exc:  # network, auth, JSON: keep the webhook view
        LOG.warning("could not read live Grafana alerts from %s (%s); falling back to webhook history", url, exc)
        items = None
        ok = False

    with GRAFANA_ALERTS_CACHE_LOCK:
        GRAFANA_ALERTS_CACHE["until"] = time.monotonic() + GRAFANA_ALERTS_CACHE_SECONDS
        GRAFANA_ALERTS_CACHE["ok"] = ok
        GRAFANA_ALERTS_CACHE["items"] = list(items) if items is not None else None
    return list(items) if items is not None else None


def webhook_active_alert_instances() -> list[dict]:
    """Alert instances whose most recent notification (in the saved webhook history)
    has status "firing". Newest first in ALERT_LOG, so the first notification seen
    for an identity is its latest status."""
    with ALERT_LOCK:
        items = list(ALERT_LOG)
    latest: dict[str, dict] = {}
    for item in items:
        key = _alert_identity(item)
        if key not in latest:
            latest[key] = item
    return [item for item in latest.values() if item.get("status") == "firing"]


def active_alert_instances() -> list[dict]:
    """Currently firing alerts: Grafana's live Alertmanager list when that query
    succeeds, otherwise the deduplicated webhook history. Never clears alerts just
    because Grafana was unreachable."""
    live = live_grafana_alert_instances()
    if live is not None:
        return live
    return webhook_active_alert_instances()


def enabled_alert_rules_count() -> int:
    """Number of alert rules enabled in alerts.yml (elevated rules only count when
    elevated_checks_enabled is true)."""
    try:
        cfg = alerts_config.load_alerts_config(alerts_config_path())
    except Exception:
        return 0
    n = 0
    for uid, vals in cfg["alerts"].items():
        if not vals.get("enabled"):
            continue
        if alerts_config.CATALOG_BY_UID[uid]["requires_elevated"] and not cfg["elevated_checks_enabled"]:
            continue
        n += 1
    return n


LONG_RUNNING_RULE_UID = "sqlobs-agent-job-long-running"
LONG_RUNNING_DEFAULT_MINUTES = 60


def long_running_threshold_minutes() -> float:
    """Threshold (minutes) of sqlobs-agent-job-long-running in alerts.yml, read on every
    scrape so a Save on the Alert Config page is picked up within one scrape."""
    try:
        cfg = alerts_config.load_alerts_config(alerts_config_path())
        value = float(cfg["alerts"][LONG_RUNNING_RULE_UID]["threshold"])
        if value != value or value < 0:
            return LONG_RUNNING_DEFAULT_MINUTES
        return value
    except Exception:
        return LONG_RUNNING_DEFAULT_MINUTES


def _prom_label(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _prom_num(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return repr(round(float(value), 3))


def render_metrics(state: dict, now: datetime, targets: dict | None = None, primaries: dict | None = None) -> str:
    lines: list[str] = []
    summaries = ag_summaries(state, now, primaries)
    samples: dict[str, list[str]] = {name: [] for name in AG_METRICS}
    for s in summaries:
        lbl = '{ag_name="' + _prom_label(s["ag_name"]) + '"}'
        samples["mssql_ag_unacknowledged_failover"].append(lbl + " " + ("1" if s["unacknowledged"] else "0"))
        samples["mssql_ag_failover_events_total"].append(lbl + " " + str(s["events"]))
        if s["latest_ts"] is not None:
            samples["mssql_ag_seconds_since_failover"].append(lbl + " " + _prom_num(max(0.0, s["seconds_since"])))
            samples["mssql_ag_last_failover_timestamp_seconds"].append(lbl + " " + _prom_num(s["latest_ts"].timestamp()))
    for target, info in sorted((targets or {}).items()):
        samples["mssql_ag_failover_poll_up"].append('{target="' + _prom_label(target) + '"} '
                                                     + ("1" if info.get("ok") else "0"))
    samples["mssql_active_alerts"] = [" " + str(len(active_alert_instances()))]
    samples["mssql_alert_rules_enabled"] = [" " + str(enabled_alert_rules_count())]
    samples["mssql_agent_long_running_threshold_minutes"] = [" " + _prom_num(long_running_threshold_minutes())]
    for name, (kind, help_text) in AG_METRICS.items():
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        lines.extend(name + s for s in samples[name])
    return "\n".join(lines) + "\n"


def _badge(summary: dict) -> str:
    if summary["unacknowledged"]:
        return "<span class=\"badge v\">UNACKNOWLEDGED FAILOVER</span>"
    if summary["latest"]:
        return "<span class=\"badge s\">ACKNOWLEDGED</span>"
    return "<span class=\"badge s\">NO FAILOVER</span>"


SECURITY_NOTE_HTML = ("<p class=\"secnote\"><b>Local-only by default.</b> plan-bridge has no built-in login: anyone "
                      "who can reach it can read plans and deadlock graphs and acknowledge failovers. Keep "
                      "<code>BIND_HOST=127.0.0.1</code>; to share it with a team, put it behind an authenticating "
                      "reverse proxy (SSO / OAuth2 proxy with TLS) rather than binding <code>0.0.0.0</code>.</p>")

AG_TEST_SQL = """-- Planned failover test for the lab (run as sysadmin, connected to the SECONDARY you want to promote).
-- AG_Lab is synchronous-commit, so check it is SYNCHRONIZED first:
SELECT ag.name, ar.replica_server_name, ars.role_desc, ars.synchronization_health_desc
FROM sys.dm_hadr_availability_replica_states AS ars
JOIN sys.availability_replicas AS ar ON ar.replica_id = ars.replica_id
JOIN sys.availability_groups AS ag ON ag.group_id = ars.group_id;

ALTER AVAILABILITY GROUP [AG_Lab] FAILOVER;   -- on sql2 to move the primary to sql2, on sql1 to fail back
"""


def render_ag_failovers_page(state: dict, now: datetime, cache: dict, flash: str = "") -> str:
    e = html.escape
    summaries = ag_summaries(state, now, cache.get("primaries"))
    cards = []
    for s in summaries:
        latest = s["latest"]
        if latest:
            when = (e(_fmt_ts(s["latest_ts"])) + " <span class=\"muted\">(" + e(format_ago(s["seconds_since"]))
                    + " ago)</span>")
            moved = e(latest.get("old_primary") or "?") + " &rarr; " + e(latest.get("new_primary") or "?")
            source = e(latest.get("source", ""))
        else:
            when, moved, source = "No failover recorded", "&ndash;", "&ndash;"
        rows = [("Current primary", e(s["current_primary"] or "unknown")), ("Status", _badge(s)),
                ("Last failover", when), ("Primary moved", moved), ("Source", source),
                ("Known failovers", str(s["events"]))]
        if latest and latest.get("acked"):
            rows.append(("Acknowledged", e(latest.get("ack_at", "")) + " by " + e(latest.get("ack_by") or "(not given)")
                         + ((" &middot; " + e(latest["note"])) if latest.get("note") else "")))
        body = "<dl>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"
        if s["unacknowledged"]:
            body += ("<form class=\"ack\" method=\"post\" action=\"/ag-failovers/ack\">"
                     "<input type=\"hidden\" name=\"ag_name\" value=\"" + e(s["ag_name"], quote=True) + "\">"
                     "<input type=\"hidden\" name=\"failover_ts\" value=\"" + e(latest["failover_ts"], quote=True) + "\">"
                     "<label>DBA name <input name=\"ack_by\" maxlength=\"" + str(MAX_ACK_BY_LEN) + "\" placeholder=\"e.g. Richard\"></label>"
                     "<label>Note <input name=\"note\" maxlength=\"" + str(MAX_ACK_NOTE_LEN) + "\" placeholder=\"e.g. Planned patching failover\"></label>"
                     "<button class=\"btn danger\" type=\"submit\">Acknowledge Failover</button></form>")
        cls = "card isvictim" if s["unacknowledged"] else "card"
        cards.append(f"<div class=\"{cls}\"><h3>{e(s['ag_name'])} {_badge(s)}</h3>{body}</div>")
    if not cards:
        cards.append("<div class=\"card\"><p>No availability groups found on " + e(", ".join(sorted(TARGETS)))
                     + ". Standalone instances have nothing to track.</p></div>")
    hist = []
    for ev in sorted(state.get("events", []), key=lambda x: x["failover_ts"], reverse=True):
        ts = _parse_iso(ev["failover_ts"])
        status = ("<span class=\"ok\">acked</span>" if ev.get("acked") else "<span class=\"victim\">unacknowledged</span>")
        hist.append("<tr><td>" + (e(_fmt_ts(ts)) if ts else e(ev["failover_ts"])) + "<br><span class=\"muted\">"
                    + (e(format_ago((now - ts).total_seconds())) + " ago" if ts else "") + "</span></td><td>"
                    + e(ev["ag_name"]) + "</td><td>" + e(ev.get("old_primary") or "?") + " &rarr; "
                    + e(ev.get("new_primary", "")) + "</td><td>" + e(ev.get("previous_state") or "") + "</td><td>"
                    + e(ev.get("source", "")) + "</td><td>" + status + "</td><td>" + e(ev.get("ack_by", "")) + "</td><td>"
                    + e(ev.get("ack_at", "")) + "</td><td>" + e(ev.get("note", "")) + "</td></tr>")
    if not hist:
        hist.append("<tr><td colspan=\"9\" class=\"muted\">No failovers recorded yet. The current primary of each AG "
                    "is the baseline; the next change of primary shows up here.</td></tr>")
    polled = cache.get("polled_at")
    tgt = "; ".join(f"{t}: {'ok' if i.get('ok') else 'FAILED'} ({', '.join(i.get('notes') or [])})"
                    for t, i in sorted((cache.get("targets") or {}).items()))
    flash_html = f"<div class=\"flash\">{e(flash)}</div>" if flash else ""
    body = ("<header><h1>Always On Failover Tracker</h1><div class=\"nav muted\">"
            "<a href=\"http://localhost:3000/d/always-on-ag-deep-dive\">Always On dashboard</a>"
            "<a href=\"/metrics\">/metrics</a><a href=\"/alerts\">Alert notifications</a><a href=\"/\">Plan Visualizer</a>"
            "</div></header>" + flash_html
            + "<div class=\"cards\">" + "".join(cards) + "</div>"
            "<h2>Failover &amp; Acknowledgement History</h2>"
            "<table><thead><tr><th>Failover (UTC)</th><th>AG</th><th>Primary moved</th><th>Previous state</th>"
            "<th>Source</th><th>Status</th><th>Acked by</th><th>Acked at (UTC)</th><th>Note</th></tr></thead><tbody>"
            + "".join(hist) + "</tbody></table>"
            "<p class=\"muted\">Last poll: " + (e(_fmt_ts(polled)) if polled else "never") + " &middot; "
            + e(tgt or "no targets polled") + ". Sources: <code>AlwaysOn_health*.xel</code> "
            "(<code>availability_replica_state_change</code> to PRIMARY_NORMAL, read from every replica) plus live "
            "role polling of <code>sys.dm_hadr_availability_replica_states</code> every "
            + str(int(AG_POLL_SECONDS)) + " s. State is kept in <code>" + e(failover_state_path()) + "</code>.</p>"
            "<details><summary>Want to test it? Planned failover of AG_Lab</summary><pre>" + e(AG_TEST_SQL)
            + "</pre></details>" + SECURITY_NOTE_HTML)
    return _page("Always On Failover Tracker", body)


AG_CSS = """
 .badge{white-space:nowrap}
 form.ack{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;background:#2d1b1b;border:1px solid #f85149;border-radius:8px;padding:12px;margin-top:10px}
 form.ack label{display:flex;flex-direction:column;font-size:12px;color:#8b949e;gap:3px}
 form.ack input{background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:6px 8px;min-width:200px}
 .btn.danger{background:#da3633;border:0;cursor:pointer;font-size:14px}
 .flash{background:#12261e;border:1px solid #3fb950;color:#3fb950;border-radius:8px;padding:10px 14px;margin-bottom:14px}
 .secnote{margin-top:24px;color:#8b949e;font-size:12.5px;border-top:1px solid #2a323c;padding-top:12px}
"""
DEADLOCK_CSS += AG_CSS


def ag_failover_worker() -> None:  # pragma: no cover - background thread
    while True:
        try:
            poll_ag_failovers(max_age=0)
        except Exception:
            LOG.exception("Always On failover poll failed")
        time.sleep(AG_POLL_SECONDS)



# ---------------------------------------------------------------------------
# Alert Config: choose which Grafana alert rules are enabled and tune them
#   GET  /alerts/config       -> HTML form (grouped by category)
#   GET  /api/alerts/config   -> JSON catalogue + current settings from alerts.yml
#   POST /api/alerts/config   -> validate, write alerts.yml, render alert-rules.yml,
#                               reload Grafana alerting provisioning
# ---------------------------------------------------------------------------
ALERT_CONFIG_LOCK = threading.Lock()
MAX_ALERT_CONFIG_BYTES = 256 * 1024


def alerts_config_path() -> str:
    explicit = os.environ.get("ALERTS_CONFIG_FILE", "").strip()
    if explicit:
        return explicit
    for candidate in ("/config/alerts.yml", os.path.join(APP_DIR, "..", "alerts.yml")):
        if os.path.exists(candidate):
            return os.path.abspath(candidate)
    return "/config/alerts.yml"


def alert_rules_path() -> str:
    explicit = os.environ.get("ALERT_RULES_FILE", "").strip()
    if explicit:
        return explicit
    for candidate in ("/config/alert-rules.yml",
                      os.path.join(APP_DIR, "..", "grafana", "provisioning", "alerting", "alert-rules.yml")):
        if os.path.exists(candidate):
            return os.path.abspath(candidate)
    return "/config/alert-rules.yml"


def grafana_internal_url() -> str:
    return (os.environ.get("GRAFANA_INTERNAL_URL", "").strip() or "http://grafana:3000").rstrip("/")


def reload_grafana_alerting() -> dict:
    """POST Grafana's alerting provisioning reload with the Grafana admin credentials."""
    import base64
    import urllib.error
    import urllib.request

    user, password = grafana_admin_credentials()
    url = grafana_internal_url() + "/api/admin/provisioning/alerting/reload"
    if not password:
        return {"ok": False, "status": None,
                "message": "Grafana admin password is not available to plan-bridge (GF_SECURITY_ADMIN_PASSWORD). "
                           "Files were saved; run: docker compose restart grafana"}
    req = urllib.request.Request(url, data=b"", method="POST")
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    req.add_header("Authorization", "Basic " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            body = resp.read(2000).decode("utf-8", "replace").strip()
        return {"ok": 200 <= status < 300, "status": status,
                "message": f"Grafana alerting reload returned HTTP {status}" + (f": {body}" if body else "")}
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace").strip()
        return {"ok": False, "status": exc.code,
                "message": f"Grafana alerting reload returned HTTP {exc.code}" + (f": {detail}" if detail else "")
                           + ". Files were saved; run: docker compose restart grafana"}
    except Exception as exc:  # network errors
        return {"ok": False, "status": None,
                "message": f"Could not reach Grafana at {url}: {exc}. Files were saved; run: docker compose restart grafana"}


def save_alerts_config(doc: dict, reload: bool = True) -> dict:
    with ALERT_CONFIG_LOCK:
        current = alerts_config.load_alerts_config(alerts_config_path())
        cfg = alerts_config.normalise_config(doc, base=current)
        alerts_text = alerts_config.dump_alerts_yaml(cfg)
        rules_text = alerts_config.render_alert_rules_yml(cfg)
        apath, rpath = alerts_config_path(), alert_rules_path()
        for p in (apath, rpath):
            if not os.path.exists(p):
                raise BridgeError(500, "Alert configuration file missing",
                                  f"{p} is not mounted into plan-bridge. Check the volumes in docker-compose.yml.")
            if not os.access(p, os.W_OK):
                raise BridgeError(500, "Alert configuration file not writable",
                                  f"{p} is not writable by plan-bridge.")
        alerts_config.atomic_write(apath, alerts_text)
        alerts_config.atomic_write(rpath, rules_text)
    enabled = sum(1 for v in cfg["alerts"].values() if v["enabled"])
    result = {"status": "ok", "enabled_rules": enabled, "total_rules": len(cfg["alerts"]),
              "config": alerts_config.public_catalog(cfg)}
    result["grafana_reload"] = reload_grafana_alerting() if reload else {"ok": None, "status": None, "message": "reload skipped"}
    LOG.info("alert config saved: %d/%d rules enabled; %s", enabled, len(cfg["alerts"]),
             result["grafana_reload"]["message"])
    return result


ALERT_CONFIG_CSS = """
 .ac-toolbar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:12px 0 6px}
 .ac-toolbar button{cursor:pointer;border:0;font-size:14px}
 table.ac input[type=number], table.ac input[type=text], table.ac select{background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:4px 6px}
 table.ac input[type=number]{width:90px} table.ac input.dur{width:64px}
 table.ac input[type=checkbox]{width:18px;height:18px;accent-color:#1f6feb}
 table.ac td.uid{font:12px ui-monospace,Consolas,monospace;color:#8b949e}
 .badge.lp{background:#3fb95022;color:#3fb950;border:1px solid #3fb950}
 .badge.cert{background:#d2992222;color:#e3b341;border:1px solid #d29922}
 .badge.off{background:#21262d;color:#8b949e;border:1px solid #30363d}
 .flash.err{background:#2d1b1b;border-color:#f85149;color:#f85149}
 .elev{background:#161b22;border:1px solid #2a323c;border-radius:8px;padding:10px 14px;margin:10px 0}
 .desc{color:#8b949e;font-size:12px;margin-top:2px;max-width:520px}
"""


def render_alert_config_page() -> str:
    e = html.escape
    error = ""
    try:
        cfg = alerts_config.load_alerts_config(alerts_config_path())
        data = alerts_config.public_catalog(cfg)
    except alerts_config.AlertsConfigError as exc:
        data = alerts_config.public_catalog(alerts_config.default_config())
        error = str(exc)
    sections = []
    for cat in data["categories"]:
        rules = [r for r in data["rules"] if r["category"] == cat]
        if not rules:
            continue
        rows = []
        for r in rules:
            uid = e(r["uid"], quote=True)
            if r["requires_elevated"]:
                badge = "<span class=\"badge cert\">Cert-Signed Opt-In</span>"
            else:
                badge = "<span class=\"badge lp\">Least-Privilege</span>"
            op = {"gt": "&gt;", "lt": "&lt;", "gte": "&ge;", "lte": "&le;"}[r["operator"]]
            unit = (" " + e(r["threshold_unit"])) if r["threshold_unit"] else ""
            dis = " disabled" if (r["requires_elevated"] and not data["elevated_checks_enabled"]) else ""
            rows.append(
                "<tr data-uid=\"" + uid + "\" data-elevated=\"" + ("1" if r["requires_elevated"] else "0") + "\">"
                "<td><input type=\"checkbox\" class=\"en\"" + (" checked" if r["enabled"] else "") + dis + "></td>"
                "<td><b>" + e(r["title"]) + "</b> " + badge + "<div class=\"uid\">" + e(r["uid"]) + "</div>"
                "<div class=\"desc\">" + e(r["description"].replace("{{ .Labels.target }}", "target")) + "</div>"
                + ("<div class=\"desc\">" + e(r["elevated_note"]) + "</div>" if r["requires_elevated"] else "")
                + "</td>"
                "<td>" + op + " <input type=\"number\" class=\"thr\" min=\"0\" step=\"any\" value=\""
                + e(alerts_config.fmt_num(r["threshold"]), quote=True) + "\">" + unit + "</td>"
                "<td><input type=\"text\" class=\"dur forv\" maxlength=\"8\" value=\"" + e(r["for"], quote=True) + "\"></td>"
                "<td><select class=\"sev\">" + "".join(
                    "<option value=\"" + s + "\"" + (" selected" if s == r["severity"] else "") + ">" + s + "</option>"
                    for s in data["severities"]) + "</select></td>"
                "</tr>")
        sections.append("<h2>" + e(cat) + "</h2><table class=\"ac\"><thead><tr><th>Enabled</th><th>Rule</th>"
                        "<th>Threshold</th><th>For</th><th>Severity</th></tr></thead><tbody>"
                        + "".join(rows) + "</tbody></table>")
    enabled = sum(1 for r in data["rules"] if r["enabled"])
    flash = ("<div class=\"flash err\">alerts.yml could not be read, showing defaults: " + e(error) + "</div>") if error else ""
    script = """
<script>
(function(){
  var banner = document.getElementById('ac-banner');
  var elev = document.getElementById('elevated');
  function show(msg, ok){ banner.style.display='block'; banner.className = ok ? 'flash' : 'flash err'; banner.textContent = msg; }
  function syncElevated(){
    document.querySelectorAll('tr[data-elevated="1"] input.en').forEach(function(cb){
      cb.disabled = !elev.checked; if (!elev.checked) cb.checked = false;
    });
  }
  elev.addEventListener('change', syncElevated); syncElevated();
  document.getElementById('ac-save').addEventListener('click', function(){
    var payload = {elevated_checks_enabled: elev.checked, alerts: {}};
    var bad = null;
    document.querySelectorAll('tr[data-uid]').forEach(function(tr){
      var thr = tr.querySelector('input.thr').value.trim();
      payload.alerts[tr.getAttribute('data-uid')] = {
        enabled: tr.querySelector('input.en').checked,
        threshold: thr === '' ? null : Number(thr),
        'for': tr.querySelector('input.forv').value.trim(),
        severity: tr.querySelector('select.sev').value
      };
      if (thr === '' || isNaN(Number(thr))) bad = tr.getAttribute('data-uid') + ': threshold must be a number';
    });
    if (bad) { show(bad, false); return; }
    var btn = document.getElementById('ac-save'); btn.disabled = true;
    fetch(new URL('../api/alerts/config', location.href).pathname, {method:'POST', headers:{'Content-Type':'application/json','Accept':'application/json'}, body: JSON.stringify(payload)})
      .then(function(r){ return r.json().then(function(j){ return {status:r.status, body:j}; }); })
      .then(function(res){
        btn.disabled = false;
        if (res.status !== 200) { show('Not saved (' + res.status + '): ' + (res.body.detail || res.body.error || 'error'), false); return; }
        var g = res.body.grafana_reload || {};
        show('Saved alerts.yml and rendered alert-rules.yml (' + res.body.enabled_rules + ' of ' + res.body.total_rules + ' rules enabled). ' + (g.message || ''), !!g.ok);
      })
      .catch(function(err){ btn.disabled = false; show('Save failed: ' + err, false); });
  });
})();
</script>
"""
    body = ("<header><h1>Alert Config</h1><div class=\"nav muted\">"
            "<a href=\"http://localhost:3000/alerting/list\">Grafana alert rules</a>"
            "<a href=\"/ag-failovers\">Failovers</a>"
            "<a href=\"/\">Plan Visualizer</a></div></header>"
            "<div id=\"ac-banner\" class=\"flash\" style=\"display:none\"></div>" + flash
            + "<p class=\"muted\">Choose which alert rules Grafana evaluates and tune their threshold, pending period "
            "(<code>for</code>: <code>0s</code>, <code>30s</code>, <code>5m</code>, <code>1h</code>) and severity. "
            "<b>Save &amp; Reload Grafana Alerts</b> writes <code>alerts.yml</code>, regenerates "
            "<code>grafana/provisioning/alerting/alert-rules.yml</code> with only the enabled rules, and asks Grafana "
            "to reload its alerting provisioning. Currently <b>" + str(enabled) + " of " + str(len(data["rules"]))
            + "</b> rules are enabled. Daily Checks come from <code>Invoke-SqlEstateChecks_v2.ps1</code>; most are off "
            "until you opt in.</p>"
            "<div class=\"elev\"><label><input type=\"checkbox\" id=\"elevated\""
            + (" checked" if data["elevated_checks_enabled"] else "") + "> <b>Elevated checks installed</b></label> "
            "<span class=\"muted\">Tick only after running <code>scripts/enable-elevated-checks.sql</code> "
            "(certificate-signed <code>master.dbo.usp_observability_elevated_checks</code>). Rules badged "
            "<span class=\"badge cert\">Cert-Signed Opt-In</span> can only be enabled while this is ticked; everything "
            "badged <span class=\"badge lp\">Least-Privilege</span> works with the standard "
            "<code>sql_exporter_mon</code> login.</span></div>"
            "<div class=\"ac-toolbar\"><button class=\"btn\" id=\"ac-save\" type=\"button\">Save &amp; Reload Grafana Alerts</button></div>"
            + "".join(sections) + SECURITY_NOTE_HTML + script)
    return _page("Alert Config", body).replace("</style>", ALERT_CONFIG_CSS + "</style>", 1)

def same_origin_ok(headers) -> bool:
    """Reject cross-site form posts (CSRF): a browser always sends Origin and/or
    Sec-Fetch-Site on POST; curl and scripts send neither."""
    fetch_site = (headers.get("Sec-Fetch-Site") or "").lower()
    if fetch_site == "cross-site":
        return False
    origin = headers.get("Origin")
    if origin is None:
        return True
    if origin == "null":
        return fetch_site == "same-origin"
    return urlsplit(origin).netloc.lower() == (headers.get("Host") or "").lower()


def parse_ack_body(content_type: str, raw: bytes) -> dict:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BridgeError(400, "Invalid body", "The body must be UTF-8.")
    if ctype == "application/json":
        try:
            data = json.loads(text)
        except ValueError:
            raise BridgeError(400, "Invalid JSON", "The body is not valid JSON.")
        if not isinstance(data, dict):
            raise BridgeError(400, "Invalid JSON", "Expected a JSON object.")
        return {k: str(data.get(k) or "") for k in ("ag_name", "failover_ts", "ack_by", "note")}
    if ctype in ("application/x-www-form-urlencoded", ""):
        form = parse_qs(text, keep_blank_values=True)
        return {k: (form.get(k) or [""])[0] for k in ("ag_name", "failover_ts", "ack_by", "note")}
    raise BridgeError(415, "Unsupported content type", "Send application/x-www-form-urlencoded or application/json.")



class Handler(BaseHTTPRequestHandler):
    server_version = "plan-bridge/1.0"

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        try:
            if path == "/health":
                self.send_body(200, "application/json", json.dumps({
                    "status": "ok",
                    "targets": sorted(TARGETS),
                    "targets_source": TARGETS_SOURCE,
                    "password_configured": bool(SQL_PASSWORD),
                    "alerts_file": alert_log_path(),
                    "endpoints": ["/", "/plan", "/live-plan", "/deadlock", "/deadlock/download", "/alerts",
                                  "POST /alerts/webhook", "/ag-failovers", "POST /ag-failovers/ack", "/metrics",
                                  "/alerts/config", "GET|POST /api/alerts/config"],
                    "data_dir": data_dir(),
                }))
            elif path == "/":
                self.send_body(200, "text/html; charset=utf-8", load_visualizer())
            elif path == "/plan":
                target, db, plan_id = parse_plan_request(url.query)
                plan = fetch_plan(target, db, plan_id)
                self.send_body(200, "text/html; charset=utf-8", render_plan_page(plan))
            elif path == "/live-plan":
                target, sid, handle = parse_live_plan_request(url.query)
                info = fetch_live_plan(target, sid, handle)
                self.send_body(200, "text/html; charset=utf-8", render_live_plan_page(info))
            elif path == "/alerts":
                show_all = (parse_qs(url.query).get("all") or ["0"])[0].lower() in ("1", "true", "yes")
                self.send_body(200, "text/html; charset=utf-8", render_alerts_page(show_all))
            elif path == "/alerts/config":
                self.send_body(200, "text/html; charset=utf-8", render_alert_config_page())
            elif path == "/api/alerts/config":
                try:
                    cfg = alerts_config.load_alerts_config(alerts_config_path())
                except alerts_config.AlertsConfigError as exc:
                    raise BridgeError(500, "alerts.yml is invalid", str(exc))
                self.send_body(200, "application/json", json.dumps(alerts_config.public_catalog(cfg)))
            elif path == "/ag-failovers":
                cache = poll_ag_failovers(max_age=AG_POLL_SECONDS)
                flash = "Failover acknowledged." if "acked=1" in (url.query or "") else ""
                with STATE_LOCK:
                    state = load_failover_state()
                self.send_body(200, "text/html; charset=utf-8",
                               render_ag_failovers_page(state, datetime.now(timezone.utc), cache, flash))
            elif path == "/metrics":
                cache = poll_ag_failovers(max_age=AG_METRICS_MAX_AGE)
                with STATE_LOCK:
                    state = load_failover_state()
                self.send_body(200, "text/plain; version=0.0.4; charset=utf-8",
                               render_metrics(state, datetime.now(timezone.utc), cache.get("targets"),
                                              cache.get("primaries")))
            elif path in ("/deadlock", "/deadlock/download"):
                target, wanted, ts_text = parse_deadlock_request(url.query)
                events, notes = fetch_deadlocks(target)
                event = choose_deadlock(events, wanted)
                if event is None:
                    self.send_body(404, "text/html; charset=utf-8",
                                   render_no_deadlock(target, ts_text, events, notes))
                elif path == "/deadlock/download":
                    self.send_body(200, "application/xml; charset=utf-8", xdl_text(event["xml"]),
                                   download_name=xdl_filename(target, event["ts"]))
                else:
                    self.send_body(200, "text/html; charset=utf-8", render_deadlock_page(target, event, events))
            elif path == "/favicon.ico":
                self.send_body(404, "text/plain; charset=utf-8", "")
            else:
                raise BridgeError(404, "Page not found", "Try /, /plan?target=sql1&db=<database>&plan_id=<id>, /deadlock?target=sql1 or /health.")
        except BridgeError as err:
            self.send_body(err.status, "text/html; charset=utf-8", render_error(err.title, err.detail))
        except Exception:  # pragma: no cover - last resort
            LOG.exception("unexpected error")
            self.send_body(500, "text/html; charset=utf-8",
                           render_error("Unexpected error", "plan-bridge hit an unexpected error. See: docker compose logs plan-bridge"))

    def do_POST(self):  # noqa: N802
        url = urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        if path == "/ag-failovers/ack":
            self.handle_ack()
            return
        if path == "/api/alerts/config":
            self.handle_alert_config()
            return
        try:
            if path != "/alerts/webhook":
                raise BridgeError(404, "Not found", "Only POST /alerts/webhook and POST /ag-failovers/ack are accepted.")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_WEBHOOK_BYTES:
                raise BridgeError(413 if length > 0 else 400, "Invalid body size",
                                  f"Webhook body must be 1..{MAX_WEBHOOK_BYTES} bytes.")
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BridgeError(400, "Invalid JSON", "The webhook body is not valid JSON.")
            count = record_alert_notification(payload)
            self.send_body(200, "application/json", json.dumps({"status": "ok", "alerts": count}))
        except BridgeError as err:
            self.send_body(err.status, "application/json", json.dumps({"status": "error", "error": err.title,
                                                                         "detail": err.detail}))

    def handle_alert_config(self):
        try:
            if not same_origin_ok(self.headers):
                raise BridgeError(403, "Cross-site request refused",
                                  "Change alert settings from the Alert Config page itself.")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_ALERT_CONFIG_BYTES:
                raise BridgeError(413 if length > 0 else 400, "Invalid body size",
                                  f"Body must be 1..{MAX_ALERT_CONFIG_BYTES} bytes.")
            try:
                doc = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BridgeError(400, "Invalid JSON", "The body is not valid JSON.")
            if not isinstance(doc, dict):
                raise BridgeError(400, "Invalid JSON", "Expected a JSON object.")
            result = save_alerts_config(doc)
            self.send_body(200, "application/json", json.dumps(result))
        except alerts_config.AlertsConfigError as err:
            self.send_body(400, "application/json", json.dumps({"status": "error", "error": "Invalid alert configuration",
                                                                 "detail": str(err)}))
        except (BridgeError, ValueError) as err:
            if not isinstance(err, BridgeError):
                err = BridgeError(400, "Invalid request", "Content-Length must be a number.")
            self.send_body(err.status, "application/json", json.dumps({"status": "error", "error": err.title,
                                                                         "detail": err.detail}))

    def handle_ack(self):
        wants_json = ("application/json" in (self.headers.get("Accept") or "")
                      or (self.headers.get("Content-Type") or "").lower().startswith("application/json"))
        try:
            if not same_origin_ok(self.headers):
                raise BridgeError(403, "Cross-site request refused",
                                  "Acknowledge failovers from the plan-bridge page itself.")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_ACK_BODY_BYTES:
                raise BridgeError(413 if length > 0 else 400, "Invalid body size",
                                  f"Body must be 1..{MAX_ACK_BODY_BYTES} bytes.")
            fields = parse_ack_body(self.headers.get("Content-Type") or "", self.rfile.read(length))
            event = acknowledge_failover(fields["ag_name"], fields["failover_ts"], fields["ack_by"], fields["note"])
            if wants_json:
                self.send_body(200, "application/json", json.dumps({"status": "ok", "event": event}))
            else:
                self.send_body(303, "text/plain; charset=utf-8", "See /ag-failovers\n",
                               extra_headers={"Location": "/ag-failovers?acked=1"})
        except (BridgeError, ValueError) as err:
            if not isinstance(err, BridgeError):
                err = BridgeError(400, "Invalid request", "Content-Length must be a number.")
            if wants_json:
                self.send_body(err.status, "application/json", json.dumps({"status": "error", "error": err.title,
                                                                             "detail": err.detail}))
            else:
                self.send_body(err.status, "text/html; charset=utf-8", render_error(err.title, err.detail))

    def send_body(self, status: int, content_type: str, body: str, download_name: str | None = None,
                  extra_headers: dict | None = None):
        if content_type.startswith("text/html"):
            body = public_html(body)
            if not download_name:
                headers = getattr(self, "headers", None)
                body = add_navigation(body, urlsplit(self.path).path,
                                      headers.get("Host") if headers is not None else None)
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for key, value in (extra_headers or {}).items():
            if key == "Location":
                value = public_path(value)
            self.send_header(key, value)
        if download_name:
            safe = re.sub(r"[^A-Za-z0-9._-]", "", download_name) or "download"
            self.send_header("Content-Disposition", 'attachment; filename="' + safe + '"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        LOG.info("%s %s", self.address_string(), fmt % args)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not SQL_PASSWORD:
        LOG.warning("SQL_EXPORTER_PASSWORD (or SQL_EXPORTER_PASSWORD_FILE) is not set; SQL Server logins will fail")
    if not os.path.isfile(STATIC_FILE):
        LOG.error("missing %s", STATIC_FILE)
        return 1
    try:
        os.makedirs(data_dir(), exist_ok=True)
        if not os.access(data_dir(), os.W_OK):
            LOG.error("%s is not writable; failover acknowledgements cannot be saved", data_dir())
    except OSError as exc:
        LOG.error("cannot create %s: %s", data_dir(), exc)
    LOG.info("loaded %d alert notification(s) from %s", load_alert_log(), alert_log_path())
    ca_file = configure_strict_tls()
    if ca_file:
        LOG.info("strict SQL Server TLS: verifying server certificates against %s", ca_file)
    threading.Thread(target=ag_failover_worker, name="ag-failover-poll", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    LOG.info("plan-bridge listening on port %d; targets (%s): %s; public URL %s", LISTEN_PORT, TARGETS_SOURCE,
             ", ".join(sorted(TARGETS)), PLAN_BRIDGE_BASE_URL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
