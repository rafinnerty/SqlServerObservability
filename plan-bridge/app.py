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
  GET /alerts                                   -> the most recent alert notifications received

The visualizer file itself is never modified on disk: a small bootstrap <script> is
appended just before </body> of the response. It calls the visualizer's own
loadFile(text) entry point (the same function the "Paste plan" box, the file picker
and drag-and-drop use).
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pymssql

LOG = logging.getLogger("plan-bridge")

# Only these targets can be queried, and only at these addresses.
TARGETS = {
    "sql1": os.environ.get("SQL1_HOST", "10.0.0.11"),
    "sql2": os.environ.get("SQL2_HOST", "10.0.0.12"),
}
SQL_PORT = int(os.environ.get("SQL_PORT", "1433"))
SQL_USER = os.environ.get("SQL_EXPORTER_USER", "sql_exporter_mon")
SQL_PASSWORD = os.environ.get("SQL_EXPORTER_PASSWORD", "")
LISTEN_PORT = int(os.environ.get("PLAN_BRIDGE_PORT", "8080"))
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


def connect(host: str, database: str = "master"):
    # encryption="require" encrypts the whole connection. The lab uses self-signed
    # certificates; FreeTDS does not check the certificate unless a CA file is
    # configured, which is the equivalent of TrustServerCertificate=true.
    return pymssql.connect(
        server=host,
        port=str(SQL_PORT),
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
#   GET  /alerts           -> the last notifications received (kept in memory)
# ---------------------------------------------------------------------------

import threading
from collections import deque

MAX_WEBHOOK_BYTES = 1_000_000
ALERT_LOG: deque = deque(maxlen=200)
ALERT_LOCK = threading.Lock()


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
            })
            count += 1
    LOG.info("alert webhook: %d alert(s), status %s", count, payload.get("status"))
    return count


def render_alerts_page() -> str:
    e = html.escape
    with ALERT_LOCK:
        items = list(ALERT_LOG)
    rows = []
    for it in items:
        colour = "#f85149" if it["status"] == "firing" else "#3fb950"
        extra = ", ".join(f"{k}={v}" for k, v in sorted(it["labels"].items())
                          if k not in ("alertname", "severity", "target", "grafana_folder", "__alert_rule_uid__"))
        rows.append("<tr><td>" + e(_fmt_ts(it["received"])) + "</td><td style=\"color:" + colour + "\">"
                    + e(it["status"]) + "</td><td>" + e(it["alertname"]) + "</td><td>" + e(it["severity"])
                    + "</td><td>" + e(it["target"]) + "</td><td>" + e(it["summary"]) + "</td><td class=\"muted\">"
                    + e(extra) + "</td></tr>")
    if not rows:
        rows.append("<tr><td colspan=\"7\" class=\"muted\">No alert notifications received since plan-bridge started.</td></tr>")
    body = ("<h1>Grafana alert notifications</h1>"
            "<p class=\"muted\">Received on the provisioned default contact point (webhook to "
            "<code>http://plan-bridge:8080/alerts/webhook</code>). Kept in memory, newest first, last "
            + str(ALERT_LOG.maxlen) + ". Times are UTC.</p>"
            "<table><thead><tr><th>Received</th><th>Status</th><th>Alert</th><th>Severity</th><th>Target</th>"
            "<th>Summary</th><th>Labels</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
            "<p><a href=\"http://localhost:3000/alerting/list\">Grafana alert rules</a> &middot; "
            "<a href=\"/\">Plan Visualizer</a></p>")
    return _page("Alert notifications", body)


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
                    "password_configured": bool(SQL_PASSWORD),
                    "endpoints": ["/", "/plan", "/live-plan", "/deadlock", "/deadlock/download", "/alerts",
                                  "POST /alerts/webhook"],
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
                self.send_body(200, "text/html; charset=utf-8", render_alerts_page())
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
        try:
            if path != "/alerts/webhook":
                raise BridgeError(404, "Not found", "Only POST /alerts/webhook is accepted.")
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

    def send_body(self, status: int, content_type: str, body: str, download_name: str | None = None):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if download_name:
            safe = re.sub(r"[^A-Za-z0-9._-]", "", download_name) or "download"
            self.send_header("Content-Disposition", 'attachment; filename="' + safe + '"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        LOG.info("%s %s", self.address_string(), fmt % args)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not SQL_PASSWORD:
        LOG.warning("SQL_EXPORTER_PASSWORD is not set; /plan requests will fail to log in")
    if not os.path.isfile(STATIC_FILE):
        LOG.error("missing %s", STATIC_FILE)
        return 1
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    LOG.info("plan-bridge listening on port %d; targets: %s", LISTEN_PORT, ", ".join(sorted(TARGETS)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
