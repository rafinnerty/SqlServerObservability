#!/usr/bin/env python3
"""End-to-end live verification for the SQL Server observability stack.

Runs INSIDE the plan-bridge container (it already has pymssql, the monitoring
login password from .env and network access to sql1/sql2, Prometheus and
Grafana), so nothing extra is installed on the host:

    docker cp tools/verify_live.py plan-bridge:/tmp/verify_live.py
    docker cp grafana/dashboards plan-bridge:/tmp/dashboards
    docker exec plan-bridge python /tmp/verify_live.py [--demo-workload 90 [--wait-demo] [--demo-only]]
    docker exec plan-bridge python /tmp/verify_live.py --demo-session

Checks
  * every Grafana dashboard panel query, executed through Grafana's /api/ds/query
    against sql1 and sql2 (mssql) or Prometheus, with template variables filled in
  * every new Prometheus metric has series for sql1 and sql2
  * Grafana alert rules are provisioned and evaluating without errors
  * plan-bridge /live-plan returns a live plan for a running request
  * plan-bridge /alerts webhook receiver

--demo-workload N starts harmless lab activity on sql1 for N seconds as the
monitoring login (memory-grant-heavy queries over sys.all_objects, and a
blocking chain built from application locks - sp_getapplock in master, no user
data touched), so the Live Activity dashboard and /live-plan have something to
show. Secrets are never printed.
"""
from __future__ import annotations

import base64
import glob
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

sys.path.insert(0, "/app")
import app as bridge  # noqa: E402  (plan-bridge's own module: connect(), TARGETS)

GRAFANA = os.environ.get("VERIFY_GRAFANA_URL", "http://grafana:3000")
PROM = os.environ.get("VERIFY_PROMETHEUS_URL", "http://prometheus:9090")
BRIDGE = "http://127.0.0.1:8080"
DASH_DIR = os.environ.get("VERIFY_DASHBOARD_DIR", "/tmp/dashboards")
USER = os.environ.get("GF_SECURITY_ADMIN_USER", "admin")
PASSWORD = os.environ.get("GF_SECURITY_ADMIN_PASSWORD", "")
DEMO_APP = "sqlobs-demo"

NEW_METRICS = [
    "mssql_ag_replica_role", "mssql_ag_replica_connected", "mssql_ag_replica_sync_health",
    "mssql_ag_db_sync_state", "mssql_ag_db_suspended", "mssql_ag_db_failover_ready",
    "mssql_ag_db_log_send_rate_kb", "mssql_ag_db_redo_rate_kb", "mssql_ag_db_estimated_rto_seconds",
    "mssql_ag_db_estimated_rpo_seconds", "mssql_sysadmin_members", "mssql_securityadmin_members",
    "mssql_privileged_role_member", "mssql_logins_policy_off", "mssql_logins_expiration_off",
    "mssql_uptime_seconds", "mssql_start_time_seconds", "mssql_active_requests",
    "mssql_memory_grants_requested_mb", "mssql_memory_grants_granted_mb", "mssql_memory_grants_used_mb",
    "mssql_memory_grants_pending", "mssql_tempdb_task_mb",
    "mssql_qs_regressed_plans", "mssql_qs_force_plan_failed",
    "mssql_qs_readonly_or_error", "mssql_qs_storage_used_percent",
    "mssql_tempdb_space_used_percent", "mssql_tempdb_user_objects_mb",
    "mssql_tempdb_internal_objects_mb", "mssql_tempdb_version_store_mb",
    "mssql_tempdb_unallocated_mb", "mssql_tempdb_allocation_contention_waits",
    "mssql_tempdb_longest_version_store_txn_seconds",
]

RESULTS: dict = {}


def http(method: str, url: str, body=None, auth: bool = False, timeout: int = 60):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if auth:
        token = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


# ---------------------------------------------------------------- demo workload
def _run(sql: str, seconds: float, label: str, repeat: bool):
    deadline = time.time() + seconds
    try:
        conn = bridge.pymssql.connect(server=bridge.TARGETS["sql1"], port=str(bridge.SQL_PORT), user=bridge.SQL_USER,
                                      password=bridge.SQL_PASSWORD, database="master", login_timeout=5,
                                      timeout=int(seconds) + 60, encryption="require", appname=DEMO_APP,
                                      autocommit=True)
        cur = conn.cursor()
        while True:
            cur.execute(sql)
            try:
                while True:
                    if cur.description:
                        cur.fetchall()
                    if not cur.nextset():
                        break
            except Exception:  # noqa: BLE001
                pass
            if not repeat or time.time() >= deadline:
                break
        conn.close()
    except Exception as exc:  # noqa: BLE001
        RESULTS.setdefault("demo_errors", []).append(f"{label}: {bridge.error_text(exc)[:200]}")


def start_demo(seconds: int) -> list:
    hms = time.strftime("%H:%M:%S", time.gmtime(seconds))
    grant_sql = ("SELECT COUNT(*) FROM (SELECT DISTINCT a.name + N'|' + b.name AS x "
                 "FROM sys.all_objects AS a CROSS JOIN sys.all_objects AS b) AS d OPTION (MAXDOP 1);")
    head_sql = ("BEGIN TRAN; DECLARE @rc int; EXEC @rc = sp_getapplock @Resource = N'sqlobs_demo_lock', "
                "@LockMode = N'Exclusive', @LockOwner = N'Transaction', @LockTimeout = 0; "
                "WAITFOR DELAY '" + hms + "'; COMMIT;")
    waiter_sql = ("BEGIN TRAN; DECLARE @rc int; EXEC @rc = sp_getapplock @Resource = N'sqlobs_demo_lock', "
                  "@LockMode = N'Exclusive', @LockOwner = N'Transaction', @LockTimeout = "
                  + str(seconds * 1000) + "; COMMIT;")
    head = threading.Thread(target=_run, args=(head_sql, seconds, "head blocker", False), daemon=True)
    head.start()
    time.sleep(1.5)
    threads = [head]
    for label, sql, rep in (("memory grant", grant_sql, True), ("memory grant 2", grant_sql, True),
                            ("blocked waiter", waiter_sql, False), ("blocked waiter 2", waiter_sql, False)):
        t = threading.Thread(target=_run, args=(sql, seconds, label, rep), daemon=True)
        t.start()
        threads.append(t)
    return threads


# ---------------------------------------------------------------- SQL / plan-bridge
def check_live_plan():
    out = {}
    conn = bridge.connect(bridge.TARGETS["sql1"])
    cur = conn.cursor()
    cur.execute("SELECT TOP (1) r.session_id, CONVERT(varchar(130), r.plan_handle, 1) "
                "FROM sys.dm_exec_requests AS r JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id "
                "WHERE s.program_name = %s AND r.command = 'SELECT' AND r.plan_handle IS NOT NULL "
                "ORDER BY r.total_elapsed_time DESC", (DEMO_APP,))
    row = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM sys.dm_exec_requests WHERE blocking_session_id > 0")
    out["blocked_requests_now"] = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*), CAST(ISNULL(SUM(granted_memory_kb), 0) / 1024.0 AS float) "
                "FROM sys.dm_exec_query_memory_grants")
    g = cur.fetchone()
    out["memory_grants_now"] = {"count": g[0], "granted_mb": round(g[1], 1)}
    conn.close()
    if not row:
        out["status"] = "no running demo request found"
        return out
    sid, handle = row
    out["session_id"] = sid
    for name, url in (("by_session", f"{BRIDGE}/live-plan?target=sql1&session_id={sid}"),
                      ("by_plan_handle", f"{BRIDGE}/live-plan?target=sql1&plan_handle={quote(handle)}")):
        status, body = http("GET", url)
        mode = "live in-flight" if "live in-flight plan" in body else ("cached" if "cached plan" in body else "?")
        out[name] = {"http": status, "has_showplan": "ShowPlanXML" in body,
                     "bootstrap": "loadFile(data.planXml)" in body, "mode": mode, "bytes": len(body)}
    status, _ = http("GET", f"{BRIDGE}/live-plan?target=sql1&session_id=abc")
    out["bad_param_http"] = status
    return out


# ---------------------------------------------------------------- Prometheus
def prom(q: str):
    status, body = http("GET", f"{PROM}/api/v1/query?query=" + quote(q))
    return json.loads(body)["data"]["result"]


def check_prometheus():
    out = {}
    for m in NEW_METRICS:
        try:
            out[m] = {r["metric"].get("target", "?"): int(float(r["value"][1])) for r in prom(f"count by (target) ({m})")}
        except Exception as exc:  # noqa: BLE001
            out[m] = f"error {exc}"
    try:
        out["_up"] = [{**r["metric"], "value": r["value"][1]} for r in prom("up")]
    except Exception as exc:  # noqa: BLE001
        out["_up"] = f"error {exc}"
    samples = {}
    for q in ("max by (replica, db) (mssql_ag_db_estimated_rto_seconds)",
              "max by (replica, db) (mssql_ag_db_estimated_rpo_seconds)",
              "max by (replica) (mssql_ag_replica_role)", "min by (replica, db) (mssql_ag_db_sync_state)",
              "max by (replica, db) (mssql_ag_db_failover_ready)", "max by (replica, db) (mssql_ag_db_suspended)",
              "mssql_sysadmin_members", "mssql_securityadmin_members", "mssql_logins_policy_off",
              "mssql_logins_expiration_off", "mssql_uptime_seconds", "mssql_failed_logins_24h",
              "mssql_active_requests", "max_over_time(mssql_memory_grants_granted_mb[5m])",
              "max_over_time(mssql_blocked_sessions[5m])"):
        try:
            samples[q] = {",".join(f"{k}={v}" for k, v in sorted(r["metric"].items())
                                   if k not in ("job", "instance", "__name__")): round(float(r["value"][1]), 2)
                          for r in prom(q)}
        except Exception as exc:  # noqa: BLE001
            samples[q] = f"error {exc}"
    out["_samples"] = samples
    return out


# ---------------------------------------------------------------- Grafana
def fill_vars(text: str, ds_uid: str) -> str:
    db = "StackOverflow2013" if ds_uid == "mssql-sql1" else "master"
    reps = {
        "${database:sqlstring}": "'" + db + "'", "${database}": db, "$database": db,
        "${min_impact}": "10", "$min_impact": "10", "${top_n}": "3", "$top_n": "3",
        "${top_n:sqlstring}": "'3'", "${sort_by:sqlstring}": "'cpu'",
        "${sort_by}": "cpu", "$sort_by": "cpu", "${query_id}": "$__all", "$query_id": "$__all",
        "${query_id:sqlstring}": "'$__all'", "${target}": ".*", "$target": ".*",
        "${baseline_days:sqlstring}": "'14'", "${baseline_days}": "14", "$baseline_days": "14",
    }
    for k in sorted(reps, key=len, reverse=True):
        text = text.replace(k, reps[k])
    return text


def run_panel_query(target: dict, ds_uid: str, ds_type: str):
    q = {"refId": target.get("refId", "A"), "datasource": {"uid": ds_uid, "type": ds_type}, "intervalMs": 15000,
         "maxDataPoints": 500}
    if ds_type == "mssql":
        q.update(rawSql=fill_vars(target["rawSql"], ds_uid), format=target.get("format", "table"), rawQuery=True)
    else:
        q.update(expr=fill_vars(target.get("expr", ""), ds_uid), instant=bool(target.get("instant")),
                 range=not bool(target.get("instant")))
    status, body = http("POST", f"{GRAFANA}/api/ds/query", {"from": "now-6h", "to": "now", "queries": [q]},
                        auth=True, timeout=90)
    try:
        res = json.loads(body)["results"][q["refId"]]
    except Exception:  # noqa: BLE001
        return {"error": f"http {status}: {body[:200]}"}
    if res.get("error"):
        return {"error": res["error"][:300]}
    rows = 0
    for fr in res.get("frames", []):
        vals = fr.get("data", {}).get("values", [])
        rows += len(vals[0]) if vals else 0
    return {"rows": rows, "frames": len(res.get("frames", []))}


def check_grafana():
    out = {}
    status, body = http("GET", f"{GRAFANA}/api/health")
    out["health"] = json.loads(body) if status == 200 else f"http {status}"
    status, body = http("GET", f"{GRAFANA}/api/v1/provisioning/alert-rules", auth=True)
    try:
        out["provisioned_rules"] = sorted(r["title"] for r in json.loads(body))
    except Exception:  # noqa: BLE001
        out["provisioned_rules"] = f"http {status}: {body[:200]}"
    status, body = http("GET", f"{GRAFANA}/api/prometheus/grafana/api/v1/rules", auth=True)
    try:
        states = []
        for grp in json.loads(body)["data"]["groups"]:
            for r in grp["rules"]:
                states.append({"rule": r["name"], "state": r.get("state"), "health": r.get("health"),
                               "lastError": (r.get("lastError") or "")[:160],
                               "instances": len(r.get("alerts") or [])})
        out["rule_states"] = states
    except Exception:  # noqa: BLE001
        out["rule_states"] = f"http {status}: {body[:200]}"
    for path in ("/api/v1/provisioning/contact-points", "/api/v1/provisioning/policies"):
        status, body = http("GET", GRAFANA + path, auth=True)
        try:
            data = json.loads(body)
            out[path] = ([f"{c['name']}:{c['type']}" for c in data] if isinstance(data, list)
                         else {"receiver": data.get("receiver"), "routes": len(data.get("routes") or [])})
        except Exception:  # noqa: BLE001
            out[path] = f"http {status}"
    status, body = http("GET", f"{GRAFANA}/api/search?type=dash-db&limit=100", auth=True)
    try:
        out["dashboards"] = sorted(d["uid"] for d in json.loads(body))
    except Exception:  # noqa: BLE001
        out["dashboards"] = f"http {status}"
    panel_results = {}
    for path in sorted(glob.glob(os.path.join(DASH_DIR, "*.json"))):
        with open(path, encoding="utf-8") as fh:
            dash = json.load(fh)
        res = {"ok": 0, "errors": [], "empty": []}
        panels = []
        for p in dash.get("panels", []):
            panels.append(p)
            panels.extend(p.get("panels") or [])
        for p in panels:
            for t in p.get("targets") or []:
                ds = t.get("datasource") or p.get("datasource") or {}
                ds_type = ds.get("type", "prometheus")
                for uid in (["mssql-sql1", "mssql-sql2"] if ds_type == "mssql" else ["prometheus"]):
                    r = run_panel_query(t, uid, ds_type)
                    tag = f"{p.get('title')} [{uid}]"
                    if "error" in r:
                        res["errors"].append(f"{tag}: {r['error']}")
                    else:
                        res["ok"] += 1
                        if r["rows"] == 0:
                            res["empty"].append(tag)
        for v in dash.get("templating", {}).get("list", []):
            if v.get("type") == "query" and (v.get("datasource") or {}).get("type") == "mssql":
                for uid in ("mssql-sql1", "mssql-sql2"):
                    r = run_panel_query({"rawSql": v["query"], "refId": "V"}, uid, "mssql")
                    if "error" in r:
                        res["errors"].append(f"variable {v['name']} [{uid}]: {r['error']}")
                    else:
                        res["ok"] += 1
        panel_results[dash["uid"]] = res
    out["panel_queries"] = panel_results
    return out


def check_webhook():
    starts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    labels = {"alertname": "verify_live self-test", "severity": "info", "target": "sql1"}
    annotations = {"summary": "verify_live.py webhook self-test"}
    sample = {"status": "firing", "alerts": [{"status": "firing", "labels": labels,
              "annotations": annotations, "startsAt": starts}]}
    resolved = {"status": "resolved", "alerts": [{"status": "resolved", "labels": labels,
                "annotations": annotations, "startsAt": starts,
                "endsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}]}
    s1, b1, s2, b2 = 0, "", 0, ""
    try:
        s1, b1 = http("POST", f"{BRIDGE}/alerts/webhook", sample)
        # Default /alerts lists Grafana's live firing alerts when Grafana is reachable,
        # so confirm the webhook was stored on the history view.
        s2, b2 = http("GET", f"{BRIDGE}/alerts?all=1")
        firing_status, firing_body = http("GET", f"{BRIDGE}/alerts")
        return {"post_http": s1, "post_body": b1[:80], "alerts_page_http": firing_status,
                "history_page_http": s2,
                "self_test_listed": "verify_live self-test" in b2,
                "rows_listed": b2.count("<tr>") - 1,
                "firing_page_ok": firing_status == 200 and "Active firing alerts" in firing_body}
    finally:
        http("POST", f"{BRIDGE}/alerts/webhook", resolved)


def print_demo_session() -> int:
    """Print the session_id of a running demo SELECT on sql1 (used by capture-screenshots.ps1)."""
    conn = bridge.connect(bridge.TARGETS["sql1"])
    cur = conn.cursor()
    cur.execute("SELECT TOP (1) r.session_id FROM sys.dm_exec_requests AS r "
                "JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id "
                "WHERE s.program_name = %s AND r.command = 'SELECT' ORDER BY r.total_elapsed_time DESC", (DEMO_APP,))
    row = cur.fetchone()
    conn.close()
    print(row[0] if row else "")
    return 0


def main() -> int:
    if "--demo-session" in sys.argv:
        return print_demo_session()
    demo = 0
    if "--demo-workload" in sys.argv:
        demo = int(sys.argv[sys.argv.index("--demo-workload") + 1])
    threads = []
    if demo:
        threads = start_demo(demo)
        time.sleep(12)
        RESULTS["live_plan"] = check_live_plan()
    if "--demo-only" not in sys.argv:
        RESULTS["prometheus"] = check_prometheus()
        RESULTS["grafana"] = check_grafana()
        RESULTS["webhook"] = check_webhook()
    if "--wait-demo" in sys.argv:
        for t in threads:
            t.join(timeout=demo + 60)
    print(json.dumps(RESULTS, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
