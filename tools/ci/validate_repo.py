#!/usr/bin/env python3
"""Static validation for the SQL Server observability stack (used by CI).

Checks Grafana dashboards, the top navigation bar, Grafana alerting provisioning,
datasource provisioning, sql_exporter collectors, Docker Compose image pinning,
and that every mssql_* metric used by a dashboard or alert rule is actually
produced by a collector or by plan-bridge (AG_METRICS in plan-bridge/app.py), plus
the Always On failover tracking wiring. Also checks the production hardening:
container hardening and healthchecks in docker-compose.yml, the docker-compose.prod.yml
overlay (Caddy, Docker secrets, no direct ports), targets.yml in sync with the generated
files (tools/render_targets.py --check), the host_os job and Host OS dashboard, and that
no dashboard panels overlap. Exit code 1 on any failure.

    pip install pyyaml && python tools/ci/validate_repo.py
"""
from __future__ import annotations

import ast
import glob
import json
import os
import re
import sys

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ERRORS: list[str] = []
METRIC_RE = re.compile(r"\bmssql_[a-z0-9_]+\b")


def err(msg: str) -> None:
    ERRORS.append(msg)


def rel(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def load_yaml(path: str):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# ------------------------------------------------------------------ collectors
def check_collectors() -> set[str]:
    metrics: set[str] = set()
    names: set[str] = set()
    for path in sorted(glob.glob(os.path.join(ROOT, "sql_exporter", "collectors", "*.collector.yml"))):
        doc = load_yaml(path)
        name = doc.get("collector_name")
        if not name:
            err(f"{rel(path)}: missing collector_name")
            continue
        if name in names:
            err(f"{rel(path)}: duplicate collector_name {name}")
        names.add(name)
        queries = {q.get("query_name"): q for q in doc.get("queries") or []}
        for q in queries.values():
            if not (q.get("query") or "").strip():
                err(f"{rel(path)}: query {q.get('query_name')} is empty")
        for m in doc.get("metrics") or []:
            mn = m.get("metric_name", "?")
            for key in ("metric_name", "type", "help", "values"):
                if not m.get(key):
                    err(f"{rel(path)}: metric {mn} missing {key}")
            if m.get("type") not in ("gauge", "counter"):
                err(f"{rel(path)}: metric {mn} has type {m.get('type')}")
            if not m.get("query") and m.get("query_ref") not in queries:
                err(f"{rel(path)}: metric {mn} has no query and an unknown query_ref {m.get('query_ref')}")
            if mn in metrics:
                err(f"{rel(path)}: duplicate metric {mn}")
            metrics.add(mn)
    cfg = load_yaml(os.path.join(ROOT, "sql_exporter", "sql_exporter.yml"))
    for job in cfg.get("jobs") or []:
        for c in job.get("collectors") or []:
            if c not in names:
                err(f"sql_exporter/sql_exporter.yml: job {job.get('job_name')} uses unknown collector {c}")
    unused = names - {c for job in cfg.get("jobs") or [] for c in job.get("collectors") or []}
    for c in sorted(unused):
        err(f"sql_exporter/sql_exporter.yml: collector {c} is defined but not used by any job")
    return metrics


# ------------------------------------------------------------------ plan-bridge metrics
def plan_bridge_metrics() -> set[str]:
    """Metric names plan-bridge serves on /metrics (the AG_METRICS dict in app.py)."""
    path = os.path.join(ROOT, "plan-bridge", "app.py")
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "AG_METRICS" for t in node.targets):
            names = set()
            for key, value in zip(node.value.keys, node.value.values):
                name = ast.literal_eval(key)
                kind = ast.literal_eval(value)[0]
                if not METRIC_RE.fullmatch(name):
                    err(f"plan-bridge/app.py: AG_METRICS name {name!r} is not an mssql_* metric name")
                if kind not in ("gauge", "counter"):
                    err(f"plan-bridge/app.py: AG_METRICS {name} has type {kind}")
                names.add(name)
            return names
    err("plan-bridge/app.py: AG_METRICS not found")
    return set()


# ------------------------------------------------------------------ dashboards
def iter_panels(panels):
    for p in panels or []:
        yield p
        yield from iter_panels(p.get("panels"))


def check_dashboards(metrics: set[str]) -> None:
    paths = sorted(glob.glob(os.path.join(ROOT, "grafana", "dashboards", "*.json")))
    if not paths:
        err("no dashboards found")
    dashes = {}
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except ValueError as exc:
            err(f"{rel(path)}: invalid JSON: {exc}")
            continue
        uid = d.get("uid")
        if not uid or not re.match(r"^[A-Za-z0-9_-]{1,40}$", uid):
            err(f"{rel(path)}: invalid uid {uid!r}")
        if uid in dashes:
            err(f"{rel(path)}: duplicate uid {uid}")
        dashes[uid] = (path, d)
    titles = [d.get("title") for _, d in dashes.values()]
    if len(titles) != len(set(titles)):
        err("dashboard titles are not unique")
    reference_links = None
    for uid, (path, d) in dashes.items():
        panels = list(iter_panels(d.get("panels")))
        real = [p for p in panels if p.get("type") != "row"]
        if not real:
            err(f"{rel(path)}: has no panels")
        ids = [p.get("id") for p in panels]
        if len(ids) != len(set(ids)):
            err(f"{rel(path)}: duplicate panel ids")
        for p in real:
            if p.get("type") == "text":
                continue
            targets = p.get("targets") or []
            if not targets:
                err(f"{rel(path)}: panel '{p.get('title')}' has no queries")
            for t in targets:
                ds = (t.get("datasource") or p.get("datasource") or {}).get("type")
                if ds == "mssql" and not (t.get("rawSql") or "").strip():
                    err(f"{rel(path)}: panel '{p.get('title')}' mssql target without rawSql")
                if ds == "prometheus":
                    expr = t.get("expr") or ""
                    if not expr.strip():
                        err(f"{rel(path)}: panel '{p.get('title')}' prometheus target without expr")
                    if expr.count("(") != expr.count(")"):
                        err(f"{rel(path)}: panel '{p.get('title')}' unbalanced parentheses in PromQL")
                    for m in METRIC_RE.findall(expr):
                        if m not in metrics:
                            err(f"{rel(path)}: panel '{p.get('title')}' uses unknown metric {m}")
        # top navigation bar: identical on every dashboard, every /d/ link resolves.
        # Slim bar: Overview, a Dashboards dropdown (dashboards tagged sql-server),
        # Alerts, Plan Visualizer and Failovers.
        links = [(l.get("title"), l.get("url")) for l in d.get("links") or []]
        if reference_links is None:
            reference_links = links
        elif links != reference_links:
            err(f"{rel(path)}: top navigation links differ from the other dashboards")
        if ("Overview", "/d/sql-server-overview") not in links:
            err(f"{rel(path)}: top navigation is missing the Overview link")
        dropdowns = [l for l in d.get("links") or []
                     if l.get("type") == "dashboards" and l.get("asDropdown") is True]
        if (len(dropdowns) != 1 or dropdowns[0].get("title") != "Dashboards"
                or "sql-server" not in (dropdowns[0].get("tags") or [])):
            err(f"{rel(path)}: top navigation needs one Dashboards dropdown listing dashboards tagged sql-server")
        if "sql-server" not in (d.get("tags") or []):
            err(f"{rel(path)}: dashboard must carry the sql-server tag so the Dashboards dropdown lists it")
        nav_titles = [title for title, _ in links]
        if nav_titles != ["Overview", "Dashboards", "Alerts", "Plan Visualizer", "Failovers"]:
            err(f"{rel(path)}: top navigation should be Overview, Dashboards, Alerts, Plan Visualizer, Failovers (got {nav_titles})")
        alerts = [url or "" for title, url in links
                  if re.sub(r"[^a-z]", "", (title or "").lower()) == "alerts"]
        if len(alerts) != 1 or not re.match(r"^https?://.+/alerts$", alerts[0]):
            err(f"{rel(path)}: top navigation needs one Alerts link to plan-bridge /alerts")
        def check_same_tab(node, where):
            if isinstance(node, dict):
                if "targetBlank" in node and node["targetBlank"] is not False:
                    err(f"{rel(path)}: {where} opens a new tab; set targetBlank to false")
                if "url" in node and "links[" in where and node.get("targetBlank") is not False:
                    err(f"{rel(path)}: link must explicitly set targetBlank to false ({where})")
                for key, value in node.items():
                    check_same_tab(value, f"{where}.{key}")
            elif isinstance(node, list):
                for i, value in enumerate(node):
                    check_same_tab(value, f"{where}[{i}]")
            elif isinstance(node, str) and re.search(r"""target\s*=\s*["']?_blank""", node, re.I):
                err(f"{rel(path)}: {where} contains an HTML link that opens a new tab")

        check_same_tab(d.get("links") or [], "links")
        check_same_tab(d.get("panels") or [], "panels")
        if any("/alerts/config" in (url or "") or
               re.sub(r"[^a-z]", "", (title or "").lower()) == "alertconfig" for title, url in links):
            err(f"{rel(path)}: Alert Config belongs on the Alerts page, not in the top navigation")
        for title, url in links:
            m = re.match(r"^/d/([A-Za-z0-9_-]+)", url or "")
            if m and m.group(1) not in dashes:
                err(f"{rel(path)}: nav link '{title}' points to unknown dashboard {m.group(1)}")
    nav_uids = {re.match(r"^/d/([A-Za-z0-9_-]+)", u).group(1) for _, u in (reference_links or []) if (u or "").startswith("/d/")}
    dropdown_tags = {tag for _, d in dashes.values() for l in d.get("links") or []
                     if l.get("type") == "dashboards" and l.get("asDropdown") is True
                     for tag in l.get("tags") or []}
    for uid, (_, d) in dashes.items():
        if uid in nav_uids or dropdown_tags.intersection(d.get("tags") or []):
            continue
        err(f"dashboard {uid} is missing from the top navigation bar")


# ------------------------------------------------------------------ alerting
def check_alerting(metrics: set[str]) -> None:
    base = os.path.join(ROOT, "grafana", "provisioning", "alerting")
    for path in glob.glob(os.path.join(base, "*.yml")):
        with open(path, encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
                if re.search(r"(?<!\$)\$(?!\$)[A-Za-z_{]", code) and not line.lstrip().startswith("#"):
                    err(f"{rel(path)}:{n}: unescaped $ (Grafana expands environment variables in provisioning files)")
    rules_doc = load_yaml(os.path.join(base, "alert-rules.yml"))
    cps_doc = load_yaml(os.path.join(base, "contact-points.yml"))
    pol_doc = load_yaml(os.path.join(base, "notification-policies.yml"))
    for doc, name in ((rules_doc, "alert-rules"), (cps_doc, "contact-points"), (pol_doc, "notification-policies")):
        if (doc or {}).get("apiVersion") != 1:
            err(f"alerting/{name}.yml: apiVersion must be 1")
    uids: set[str] = set()
    count = 0
    for g in rules_doc.get("groups") or []:
        for key in ("orgId", "name", "folder", "interval", "rules"):
            if key not in g:
                err(f"alert group {g.get('name')}: missing {key}")
        for r in g.get("rules") or []:
            count += 1
            uid = r.get("uid", "")
            if not re.match(r"^[A-Za-z0-9_-]{1,40}$", uid):
                err(f"alert rule {r.get('title')}: invalid uid {uid!r}")
            if uid in uids:
                err(f"alert rule {uid}: duplicate uid")
            uids.add(uid)
            refs = {d.get("refId"): d for d in r.get("data") or []}
            if r.get("condition") not in refs:
                err(f"alert rule {uid}: condition {r.get('condition')} is not a refId")
            for d in refs.values():
                if d.get("datasourceUid") not in ("prometheus", "__expr__"):
                    err(f"alert rule {uid}: unknown datasourceUid {d.get('datasourceUid')}")
                model = d.get("model") or {}
                if d.get("datasourceUid") == "__expr__" and model.get("expression") not in refs:
                    err(f"alert rule {uid}: expression refers to unknown refId {model.get('expression')}")
                for m in METRIC_RE.findall(model.get("expr") or ""):
                    if m not in metrics:
                        err(f"alert rule {uid}: uses unknown metric {m}")
            for key in ("title", "for", "noDataState", "execErrState"):
                if key not in r:
                    err(f"alert rule {uid}: missing {key}")
            if not (r.get("labels") or {}).get("severity"):
                err(f"alert rule {uid}: missing severity label")
            if not (r.get("annotations") or {}).get("summary"):
                err(f"alert rule {uid}: missing summary annotation")
    if count < 11:
        err(f"expected at least 11 alert rules, found {count}")
    receivers = {cp.get("name") for cp in cps_doc.get("contactPoints") or []}
    for cp in cps_doc.get("contactPoints") or []:
        for rcv in cp.get("receivers") or []:
            url = (rcv.get("settings") or {}).get("url", "")
            if rcv.get("type") in ("slack", "teams", "webhook") and not url:
                err(f"contact point {cp.get('name')}: {rcv.get('type')} receiver without url")
            if "example" in url or "XXXX" in url:
                err(f"contact point {cp.get('name')}: placeholder url {url}")

    def walk(route):
        if route.get("receiver") and route["receiver"] not in receivers:
            err(f"notification policy uses unknown receiver {route['receiver']}")
        for child in route.get("routes") or []:
            walk(child)

    for pol in pol_doc.get("policies") or []:
        walk(pol)



# ------------------------------------------------------------------ deadlock visibility
def check_deadlock_visibility(metrics: set[str]) -> None:
    if "mssql_live_deadlock_cycles" not in metrics:
        err("collector metric mssql_live_deadlock_cycles is missing")
    ops = os.path.join(ROOT, "grafana", "dashboards", "ops-security-deadlocks.json")
    live = os.path.join(ROOT, "grafana", "dashboards", "live-activity-memory-grants.json")
    for path, expect_range in ((ops, True), (live, False)):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("refresh") != "10s":
            err(f"{rel(path)}: refresh should be 10s, found {d.get('refresh')!r}")
        intervals = (d.get("timepicker") or {}).get("refresh_intervals") or []
        if "5s" not in intervals or "10s" not in intervals:
            err(f"{rel(path)}: refresh intervals should include 5s and 10s")
        if expect_range and d.get("time") != {"from": "now-1h", "to": "now"}:
            err(f"{rel(path)}: default time range should be now-1h to now, found {d.get('time')!r}")
        sqls = []
        titles = []
        for panel in iter_panels(d.get("panels")):
            titles.append(panel.get("title") or "")
            for t in panel.get("targets") or []:
                if t.get("rawSql"):
                    sqls.append(t["rawSql"])
                expr = t.get("expr") or ""
                if "mssql_live_deadlock_cycles" in expr:
                    titles.append("metric-used")
        blob = "\n".join(sqls)
        if "metric-used" not in titles:
            err(f"{rel(path)}: no panel uses mssql_live_deadlock_cycles")
        if "MAXRECURSION 50" not in blob:
            err(f"{rel(path)}: blocking queries should use OPTION (MAXRECURSION 50)")
        if "DEADLOCK CYCLE" not in blob:
            err(f"{rel(path)}: blocking queries should flag DEADLOCK CYCLE")
        if path == ops:
            recent = ""
            for panel in iter_panels(d.get("panels")):
                if (panel.get("title") or "").startswith("Recent Deadlocks"):
                    recent = (panel.get("targets") or [{}])[0].get("rawSql") or ""
            if "ring_buffer" not in recent or "system_health*.xel" not in recent:
                err(f"{rel(path)}: Recent Deadlocks should read system_health ring_buffer and system_health*.xel")
            if "ROW_NUMBER()" not in recent or "victim_id" not in recent:
                err(f"{rel(path)}: Recent Deadlocks should deduplicate ring_buffer and .xel rows")


# ------------------------------------------------------------------ Always On failover tracking
def check_failover_tracking(collector_metrics: set[str], bridge_metrics: set[str]) -> None:
    link = "http://localhost:8080/ag-failovers"
    for name in ("mssql_ag_unacknowledged_failover", "mssql_ag_seconds_since_failover",
                 "mssql_ag_last_failover_timestamp_seconds", "mssql_ag_failover_events_total"):
        if name not in bridge_metrics:
            err(f"plan-bridge/app.py: AG_METRICS is missing {name}")
    for name in bridge_metrics & collector_metrics:
        err(f"metric {name} is produced by both a collector and plan-bridge")
    prom = load_yaml(os.path.join(ROOT, "prometheus", "prometheus.yml"))
    jobs = {j.get("job_name"): j for j in prom.get("scrape_configs") or []}
    pb = jobs.get("plan_bridge")
    targets = [t for sc in (pb or {}).get("static_configs") or [] for t in sc.get("targets") or []]
    if not pb or "plan-bridge:8080" not in targets:
        err("prometheus/prometheus.yml: missing plan_bridge scrape job for plan-bridge:8080")
    compose = load_yaml(os.path.join(ROOT, "docker-compose.yml"))
    svc = (compose.get("services") or {}).get("plan-bridge") or {}
    if "plan_bridge_data:/data" not in (svc.get("volumes") or []) or "plan_bridge_data" not in (compose.get("volumes") or {}):
        err("docker-compose.yml: plan-bridge needs the plan_bridge_data:/data named volume")
    ports = " ".join(svc.get("ports") or [])
    if "BIND_HOST:-127.0.0.1" not in ports:
        err("docker-compose.yml: plan-bridge must publish on BIND_HOST (default 127.0.0.1); it has no built-in login")
    rules = load_yaml(os.path.join(ROOT, "grafana", "provisioning", "alerting", "alert-rules.yml"))
    found = [r for g in rules.get("groups") or [] for r in g.get("rules") or [] if r.get("uid") == "sqlobs-ag-failover-unacked"]
    if not found:
        err("alert-rules.yml: missing rule sqlobs-ag-failover-unacked")
    elif link not in json.dumps(found[0].get("annotations") or {}):
        err("alert-rules.yml: sqlobs-ag-failover-unacked should link to " + link)
    for uid in ("sql-server-overview", "always-on-ag-deep-dive"):
        path = os.path.join(ROOT, "grafana", "dashboards", uid + ".json")
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        titles = {p.get("title"): p for p in iter_panels(d.get("panels"))}
        expected = [("AG Failover Status", "mssql_ag_unacknowledged_failover"),
                    ("Last AG Failover", "mssql_ag_seconds_since_failover")]
        if uid == "sql-server-overview":
            # Overview's estate pulse keeps the Last AG Failover card, titled AG Failovers.
            expected = [("AG Failovers", "mssql_ag_seconds_since_failover")]
        for title, metric in expected:
            p = titles.get(title)
            if p is None:
                err(f"{rel(path)}: missing '{title}' panel")
                continue
            if metric not in json.dumps(p.get("targets")) or link not in json.dumps(p):
                err(f"{rel(path)}: '{title}' should query {metric} and link to {link}")
        if not any(l.get("url") == link for l in d.get("links") or []):
            err(f"{rel(path)}: top navigation is missing the Failovers link")
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
        head = fh.read()[:4000]
    if "no built-in authentication" not in head or "BIND_HOST=127.0.0.1" not in head:
        err("README.md: the opening blurb must state that plan-bridge has no built-in authentication and binds to BIND_HOST=127.0.0.1")


# ------------------------------------------------------------------ compose & datasources
def check_compose() -> None:
    doc = load_yaml(os.path.join(ROOT, "docker-compose.yml"))
    for name, svc in (doc.get("services") or {}).items():
        image = svc.get("image", "")
        if "build" in svc:
            ctx = svc["build"] if isinstance(svc["build"], str) else svc["build"].get("context", ".")
            dockerfile = os.path.join(ROOT, ctx, "Dockerfile")
            if not os.path.isfile(dockerfile):
                err(f"docker-compose.yml: service {name} build context has no Dockerfile")
            else:
                with open(dockerfile, encoding="utf-8") as fh:
                    for line in fh:
                        if line.upper().startswith("FROM ") and (":" not in line or line.strip().endswith(":latest")):
                            err(f"{rel(dockerfile)}: base image is not pinned: {line.strip()}")
            continue
        if not image or ":" not in image or image.endswith(":latest"):
            err(f"docker-compose.yml: service {name} image is not pinned to a version: {image!r}")
    for path in glob.glob(os.path.join(ROOT, "grafana", "provisioning", "datasources", "*.yml")):
        d = load_yaml(path)
        for ds in d.get("datasources") or []:
            if not ds.get("uid") or not ds.get("type"):
                err(f"{rel(path)}: datasource without uid/type")


# ------------------------------------------------------------------ production hardening
class ComposeLoader(yaml.SafeLoader):
    """SafeLoader that understands the Compose merge tags !reset and !override."""


def _compose_tag(loader, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


ComposeLoader.add_constructor("!reset", _compose_tag)
ComposeLoader.add_constructor("!override", _compose_tag)


def load_compose(name: str):
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        return yaml.load(fh, Loader=ComposeLoader)  # noqa: S506 - SafeLoader subclass


def _pinned(image: str) -> bool:
    return bool(image) and ":" in image and not image.endswith(":latest")


CORE_SERVICES = ("sql_exporter", "prometheus", "grafana", "plan-bridge")


def check_hardening() -> None:
    base = load_compose("docker-compose.yml")
    services = base.get("services") or {}
    for name in CORE_SERVICES:
        svc = services.get(name)
        if svc is None:
            err(f"docker-compose.yml: service {name} is missing")
            continue
        if "no-new-privileges:true" not in (svc.get("security_opt") or []):
            err(f"docker-compose.yml: {name} lacks security_opt no-new-privileges:true")
        if "ALL" not in (svc.get("cap_drop") or []):
            err(f"docker-compose.yml: {name} does not cap_drop ALL")
        if not svc.get("mem_limit") or not svc.get("cpus"):
            err(f"docker-compose.yml: {name} needs mem_limit and cpus")
        test = (svc.get("healthcheck") or {}).get("test")
        if not test or test == ["NONE"]:
            err(f"docker-compose.yml: {name} has no healthcheck")
        for port in svc.get("ports") or []:
            if not str(port).startswith("${BIND_HOST:-127.0.0.1}:"):
                err(f"docker-compose.yml: {name} publishes {port} without the BIND_HOST (127.0.0.1) default")
    cmd = " ".join((services.get("prometheus") or {}).get("command") or [])
    for flag in ("--storage.tsdb.retention.time=", "--storage.tsdb.retention.size="):
        if flag not in cmd:
            err(f"docker-compose.yml: prometheus command lacks {flag}")
    pb_vols = (services.get("plan-bridge") or {}).get("volumes") or []
    if "./targets.yml:/app/targets.yml:ro" not in pb_vols:
        err("docker-compose.yml: plan-bridge must mount ./targets.yml:/app/targets.yml:ro")
    if "./prometheus/targets:/etc/prometheus/targets:ro" not in ((services.get("prometheus") or {}).get("volumes") or []):
        err("docker-compose.yml: prometheus must mount ./prometheus/targets read-only")

    prod = load_compose("docker-compose.prod.yml")
    psvc = prod.get("services") or {}
    for name, svc in psvc.items():
        if name not in services and not _pinned(svc.get("image", "")):
            err(f"docker-compose.prod.yml: service {name} image is not pinned: {svc.get('image')!r}")
    caddy = psvc.get("caddy")
    if not caddy:
        err("docker-compose.prod.yml: caddy service missing")
    else:
        if not str(caddy.get("image", "")).startswith("caddy:"):
            err("docker-compose.prod.yml: caddy must use the official caddy image")
        if "ALL" not in (caddy.get("cap_drop") or []) or "no-new-privileges:true" not in (caddy.get("security_opt") or []):
            err("docker-compose.prod.yml: caddy must drop all capabilities and set no-new-privileges")
        if not (caddy.get("healthcheck") or {}).get("test"):
            err("docker-compose.prod.yml: caddy has no healthcheck")
    for name in ("sql_exporter", "grafana", "plan-bridge"):
        if (psvc.get(name) or {}).get("ports") != []:
            err(f"docker-compose.prod.yml: {name} must not publish host ports (ports: !reset [])")
    for port in (psvc.get("prometheus") or {}).get("ports") or []:
        if not str(port).startswith("127.0.0.1:"):
            err(f"docker-compose.prod.yml: prometheus port {port} must bind 127.0.0.1 only")
    secrets = prod.get("secrets") or {}
    for sname, sdef in secrets.items():
        if not str((sdef or {}).get("file", "")).startswith("./secrets/"):
            err(f"docker-compose.prod.yml: secret {sname} must come from ./secrets/")
    for name, svc in psvc.items():
        for s in svc.get("secrets") or []:
            if (s if isinstance(s, str) else s.get("source")) not in secrets:
                err(f"docker-compose.prod.yml: {name} uses undefined secret {s}")
    for name in ("sql_exporter", "grafana", "plan-bridge"):
        env = (psvc.get(name) or {}).get("environment") or {}
        if env.get("SQL_EXPORTER_PASSWORD_FILE") != "/run/secrets/sql_exporter_password":
            err(f"docker-compose.prod.yml: {name} must read SQL_EXPORTER_PASSWORD_FILE from the Docker secret")
    with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as fh:
        ignore = fh.read().split()
    for pattern in (".env", "secrets/*", "certs/*"):
        if pattern not in ignore:
            err(f".gitignore must contain {pattern}")
    with open(os.path.join(ROOT, "caddy", "Caddyfile"), encoding="utf-8") as fh:
        caddyfile = fh.read()
    for needle in ("basic_auth", "reverse_proxy plan-bridge:8080", "reverse_proxy grafana:3000", "handle_path /bridge/*"):
        if needle not in caddyfile:
            err(f"caddy/Caddyfile: missing {needle!r}")


def check_targets_and_host_os() -> None:
    import subprocess
    res = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "render_targets.py"), "--check"],
                         capture_output=True, text=True)
    if res.returncode != 0:
        err("tools/render_targets.py --check failed: " + (res.stderr or res.stdout).strip().replace("\n", " "))
    prom = load_yaml(os.path.join(ROOT, "prometheus", "prometheus.yml"))
    jobs = {j.get("job_name"): j for j in prom.get("scrape_configs") or []}
    host = jobs.get("host_os")
    files = [f for sd in (host or {}).get("file_sd_configs") or [] for f in sd.get("files") or []]
    if "/etc/prometheus/targets/host_exporters.yml" not in files:
        err("prometheus/prometheus.yml: host_os job must use file_sd /etc/prometheus/targets/host_exporters.yml")
    sd = load_yaml(os.path.join(ROOT, "prometheus", "targets", "host_exporters.yml"))
    if not isinstance(sd, list) or any(not isinstance(g, dict) or not g.get("targets") for g in sd):
        err("prometheus/targets/host_exporters.yml: must be a list of {targets, labels} groups ([] when none)")
    path = os.path.join(ROOT, "grafana", "dashboards", "host-os-metrics.json")
    if not os.path.isfile(path):
        err("grafana/dashboards/host-os-metrics.json is missing")
        return
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for metric in ("windows_cpu_time_total", "node_cpu_seconds_total", "windows_os_physical_memory_free_bytes",
                   "node_memory_MemAvailable_bytes", "windows_logical_disk_free_bytes", "node_filesystem_avail_bytes",
                   "windows_logical_disk_read_seconds_total", "node_disk_io_time_seconds_total",
                   "windows_net_bytes_total", "node_network_receive_bytes_total", "targets.yml"):
        if metric not in text:
            err(f"host-os-metrics.json: does not use {metric}")


def check_panel_layout() -> None:
    """No two panels overlap and every panel fits the 24-column grid."""
    for path in sorted(glob.glob(os.path.join(ROOT, "grafana", "dashboards", "*.json"))):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        boxes = []
        for p in iter_panels(d.get("panels")):
            g = p.get("gridPos") or {}
            x, y, w, h = (g.get(k) for k in ("x", "y", "w", "h"))
            if None in (x, y, w, h) or x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > 24:
                err(f"{rel(path)}: panel '{p.get('title')}' has an invalid gridPos {g}")
                continue
            for (bx, by, bw, bh, bt) in boxes:
                if x < bx + bw and bx < x + w and y < by + bh and by < y + h:
                    err(f"{rel(path)}: panel '{p.get('title')}' overlaps '{bt}'")
            boxes.append((x, y, w, h, p.get("title")))


def main() -> int:
    collector_metrics = check_collectors()
    bridge_metrics = plan_bridge_metrics()
    metrics = collector_metrics | bridge_metrics
    check_dashboards(metrics)
    check_alerting(metrics)
    check_deadlock_visibility(metrics)
    check_failover_tracking(collector_metrics, bridge_metrics)
    check_compose()
    check_hardening()
    check_targets_and_host_os()
    check_panel_layout()
    if ERRORS:
        print(f"{len(ERRORS)} problem(s):")
        for e in ERRORS:
            print("  - " + e)
        return 1
    print(f"OK: {len(metrics)} metrics, "
          f"{len(glob.glob(os.path.join(ROOT, 'grafana', 'dashboards', '*.json')))} dashboards, alerting, "
          "compose (base + prod overlay), hardening, targets.yml and panel layout valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
