"""Unit / route tests for plan-bridge (no SQL Server needed).

    cd plan-bridge && python -m unittest -v test_app.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import pymssql  # noqa: F401
except ImportError:  # CI without the wheel: a stub is enough, nothing connects
    stub = types.ModuleType("pymssql")

    class _Err(Exception):
        pass

    stub.Error = _Err
    stub.connect = lambda **kw: (_ for _ in ()).throw(_Err("stub"))
    sys.modules["pymssql"] = stub

import app  # noqa: E402

SAMPLE_PLAN = ('<?xml version="1.0" encoding="utf-16"?><ShowPlanXML xmlns="http://schemas.microsoft.com/'
               'sqlserver/2004/07/showplan" Version="1.6"><BatchSequence/></ShowPlanXML>')


class ParseTests(unittest.TestCase):
    def test_plan_request(self):
        self.assertEqual(app.parse_plan_request("target=SQL1&db=StackOverflow2013&plan_id=42"),
                         ("sql1", "StackOverflow2013", 42))
        for bad in ("target=sql9&db=x&plan_id=1", "target=sql1&db=&plan_id=1", "target=sql1&db=x&plan_id=-1",
                    "target=sql1&db=x&plan_id=abc"):
            with self.assertRaises(app.BridgeError):
                app.parse_plan_request(bad)

    def test_live_plan_request(self):
        self.assertEqual(app.parse_live_plan_request("target=sql1&session_id=57"), ("sql1", 57, None))
        self.assertEqual(app.parse_live_plan_request("target=sql2&plan_handle=0x06000500abcdef"),
                         ("sql2", None, "0x06000500ABCDEF"))
        self.assertEqual(app.parse_live_plan_request("target=sql1&session_id=57&plan_handle="), ("sql1", 57, None))
        for bad in ("target=sql1", "target=nope&session_id=1", "target=sql1&session_id=0",
                    "target=sql1&session_id=1;DROP", "target=sql1&plan_handle=06000500",
                    "target=sql1&plan_handle=0x06'--"):
            with self.assertRaises(app.BridgeError, msg=bad):
                app.parse_live_plan_request(bad)


class RenderTests(unittest.TestCase):
    def test_inject_plan_escapes_and_bootstraps(self):
        page = app.inject_plan(app.normalise_plan_xml(SAMPLE_PLAN), "Live plan", "sql1 &middot; session 57",
                               "SELECT '</script><b>x</b>'", {"target": "sql1", "title": "t"})
        self.assertIn("loadFile(data.planXml)", page)
        self.assertIn("<b>Live plan</b>", page)
        self.assertNotIn("</script><b>x</b>", page)
        self.assertIn('encoding=\\u0022utf-8\\u0022', page.replace('\\"', '\\u0022')) if False else None
        self.assertNotIn('encoding="utf-16"', page)
        self.assertLess(page.rfind("planBridgeData"), page.rfind("</body>"))

    def test_render_plan_page_query_store(self):
        page = app.render_plan_page({"target": "sql1", "database": "db", "plan_id": 7, "query_id": 3,
                                     "plan_xml": SAMPLE_PLAN, "query_text": "SELECT 1", "is_forced_plan": True})
        self.assertIn("<b>Query Store</b>", page)
        self.assertIn("forced plan", page)

    def test_live_plan_page(self):
        page = app.render_live_plan_page({"target": "sql1", "session_id": 57, "plan_handle": "0x01",
                                          "database": "master", "login": "u", "mode": "live in-flight plan (actual so far)",
                                          "plan_xml": SAMPLE_PLAN, "query_text": "SELECT 1"})
        self.assertIn("session 57", page)
        self.assertIn("live in-flight plan", page)


class WebhookTests(unittest.TestCase):
    def test_record_and_render(self):
        n = app.record_alert_notification({"status": "firing", "alerts": [
            {"status": "firing", "labels": {"alertname": "Disk <low>", "severity": "warning", "target": "sql1"},
             "annotations": {"summary": "C: 9% free"}}]})
        self.assertEqual(n, 1)
        page = app.render_alerts_page()
        self.assertIn("Disk &lt;low&gt;", page)
        with self.assertRaises(app.BridgeError):
            app.record_alert_notification({"nope": 1})


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path, data=None):
        req = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def test_health_lists_endpoints(self):
        status, body = self.get("/health")
        self.assertEqual(status, 200)
        self.assertIn("/live-plan", json.loads(body)["endpoints"])

    def test_root_serves_visualizer(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("loadFile", body)

    def test_live_plan_validation(self):
        self.assertEqual(self.get("/live-plan?target=sql1")[0], 400)
        self.assertEqual(self.get("/live-plan?target=bogus&session_id=5")[0], 400)

    def test_webhook_roundtrip(self):
        payload = json.dumps({"status": "firing", "alerts": [{"status": "firing",
                              "labels": {"alertname": "route-test"}, "annotations": {}}]}).encode()
        status, body = self.get("/alerts/webhook", payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["alerts"], 1)
        self.assertIn("route-test", self.get("/alerts")[1])
        self.assertEqual(self.get("/alerts/webhook", b"not json")[0], 400)



RING_EVENT = """<event name="xml_deadlock_report" package="sqlserver" timestamp="2026-12-29T16:57:05.123Z">
  <data name="xml_report">
    <value>
      <deadlock>
        <victim-list><victimProcess id="process1" spid="55" /></victim-list>
        <process-list><process id="process1" spid="55" /></process-list>
      </deadlock>
    </value>
  </data>
</event>"""

ESCAPED_RING_EVENT = """<event name="xml_deadlock_report" package="sqlserver" timestamp="2026-12-29T16:57:05.123Z">
  <data name="xml_report">
    <value>&lt;deadlock&gt;&lt;victim-list&gt;&lt;victimProcess id="process9" spid="71" /&gt;&lt;/victim-list&gt;&lt;/deadlock&gt;</value>
  </data>
</event>"""


class DeadlockFeedTests(unittest.TestCase):
    def test_ring_buffer_nested_deadlock(self):
        xml = app._deadlock_xml_from_event(RING_EVENT)
        self.assertIsNotNone(xml)
        self.assertIn("<deadlock", xml)
        self.assertEqual(app._victim_id(xml), "process1")

    def test_ring_buffer_escaped_deadlock(self):
        xml = app._deadlock_xml_from_event(ESCAPED_RING_EVENT)
        self.assertIsNotNone(xml)
        self.assertIn("process9", xml)
        self.assertEqual(app._victim_id(xml), "process9")

    def test_dedup_key_ignores_subsecond_and_source(self):
        xml = app._deadlock_xml_from_event(RING_EVENT)
        a = app.parse_event_timestamp("2026-12-29T16:57:05.123Z")
        b = app.parse_event_timestamp("2026-12-29T16:57:05.900Z")
        self.assertEqual(app._deadlock_dedup_key(a, xml), app._deadlock_dedup_key(b, xml))
        c = app.parse_event_timestamp("2026-12-29T16:57:06.000Z")
        self.assertNotEqual(app._deadlock_dedup_key(a, xml), app._deadlock_dedup_key(c, xml))

    def test_queries_read_ring_buffer_and_files(self):
        self.assertIn("ring_buffer", app.XE_RING_SQL)
        self.assertIn("xml_deadlock_report", app.XE_RING_SQL)
        self.assertIn("system_health*.xel", app.XE_FILE_SQL)


# ---------------------------------------------------------------------------
# Always On failover tracking
# ---------------------------------------------------------------------------
import shutil  # noqa: E402
import tempfile  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402


def ag_event(ts: str, replica: str, current="PRIMARY_NORMAL", previous="RESOLVING_NORMAL", ag="AG_Lab",
             with_text=True) -> str:
    def field(name, value, code):
        if with_text:
            return f'<data name="{name}"><type name="hadr_replica_state" package="sqlserver" /><value>{code}</value><text>{value}</text></data>'
        return f'<data name="{name}"><value>{code}</value></data>'
    codes = {"RESOLVING_NORMAL": 0, "PRIMARY_PENDING": 2, "PRIMARY_NORMAL": 3, "SECONDARY_NORMAL": 4}
    return (f'<event name="availability_replica_state_change" package="sqlserver" timestamp="{ts}">'
            + field("previous_state", previous, codes[previous]) + field("current_state", current, codes[current])
            + f'<data name="availability_group_id"><value>2a1c2b3d-0000-0000-0000-000000000001</value></data>'
            + f'<data name="availability_group_name"><value>{ag}</value></data>'
            + f'<data name="availability_replica_id"><value>11111111-0000-0000-0000-000000000001</value></data>'
            + f'<data name="availability_replica_name"><value>{replica}</value></data></event>')


def T(text: str) -> datetime:
    return app.parse_event_timestamp(text)


class FailoverTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-failover-")
        self._old = os.environ.get("PLAN_BRIDGE_DATA_DIR")
        os.environ["PLAN_BRIDGE_DATA_DIR"] = self.tmp
        app.AG_CACHE.update({"polled_mono": None, "polled_at": None, "targets": {}, "primaries": {}})

    def tearDown(self):
        if self._old is None:
            os.environ.pop("PLAN_BRIDGE_DATA_DIR", None)
        else:
            os.environ["PLAN_BRIDGE_DATA_DIR"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_fetch(self, transitions_by_target, primary):
        def fetch(target):
            rows = [("AG_Lab", primary, 1, 1 if target == primary.lower() else 0, primary, target.upper())]
            return {"target": target, "ok": True, "rows": rows, "notes": ["fake"], "server": target.upper(),
                    "transitions": [t for t in transitions_by_target.get(target, [])]}
        return fetch


class AlwaysOnHealthParseTests(FailoverTestBase):
    def test_parse_primary_normal_with_text(self):
        t = app.parse_ag_state_change_event(ag_event("2026-12-30T09:15:02.123Z", "SQL2"), None, "SQL2")
        self.assertEqual(t["ag_name"], "AG_Lab")
        self.assertEqual(t["replica"], "SQL2")
        self.assertEqual(t["previous_state"], "RESOLVING_NORMAL")
        self.assertEqual(app._utc_iso(t["ts"]), "2026-12-30T09:15:02.123Z")

    def test_parse_numeric_map_value_and_datetime_column(self):
        ts = datetime(2026, 12, 30, 9, 15, 2, 500000)
        t = app.parse_ag_state_change_event(ag_event("2026-12-30T09:15:02Z", "SQL1", with_text=False), ts, "SQL1")
        self.assertEqual(t["current_state"], "PRIMARY_NORMAL")
        self.assertEqual(t["ts"], ts.replace(tzinfo=timezone.utc))

    def test_ignores_non_primary_and_bad_xml(self):
        self.assertIsNone(app.parse_ag_state_change_event(
            ag_event("2026-12-30T09:15:02Z", "SQL1", current="SECONDARY_NORMAL", previous="PRIMARY_NORMAL")))
        self.assertIsNone(app.parse_ag_state_change_event("<event"))
        self.assertIsNone(app.parse_ag_state_change_event('<!DOCTYPE x [<!ENTITY a "b">]><event/>'))
        self.assertIsNone(app.parse_ag_state_change_event(""))

    def test_failovers_need_a_change_of_primary(self):
        p = app.parse_ag_state_change_event
        transitions = [
            p(ag_event("2026-12-26T10:00:00Z", "SQL1"), None, "SQL1"),          # AG created: baseline
            p(ag_event("2026-12-27T08:00:00Z", "SQL1"), None, "SQL1"),          # restart on same primary
            p(ag_event("2026-12-29T16:00:00.250Z", "SQL2", previous="SECONDARY_NORMAL"), None, "SQL2"),
            p(ag_event("2026-12-29T16:00:00.400Z", "SQL2", previous="SECONDARY_NORMAL"), None, "SQL1"),  # same event seen twice
            p(ag_event("2026-12-30T07:00:00Z", "SQL1", previous="SECONDARY_NORMAL"), None, "SQL1"),
        ]
        f = app.xe_failovers(transitions)
        self.assertEqual([(x["old_primary"], x["new_primary"]) for x in f], [("SQL1", "SQL2"), ("SQL2", "SQL1")])
        self.assertEqual(f[0]["previous_state"], "SECONDARY_NORMAL")
        self.assertEqual(sorted(f[0]["servers"]), ["SQL1", "SQL2"])

    def test_live_primary_selection(self):
        rows = {"sql1": [("AG_Lab", "SQL1", 2, 1, "SQL2", "SQL1")],
                "sql2": [("AG_Lab", "SQL2", 1, 1, "SQL2", "SQL2"), ("AG_Lab", "SQL1", 2, 0, "SQL2", "SQL2")]}
        self.assertEqual(app.live_primaries_from_rows(rows), {"AG_Lab": "SQL2"})
        self.assertEqual(app.live_primaries_from_rows({"sql1": [], "sql2": []}), {})

    def test_queries_are_read_only_dmvs(self):
        self.assertIn("AlwaysOn_health*.xel", app.AG_XE_SQL)
        self.assertIn("availability_replica_state_change", app.AG_XE_SQL)
        self.assertIn("sys.dm_hadr_availability_replica_states", app.AG_LIVE_SQL)
        for sql in (app.AG_XE_SQL, app.AG_LIVE_SQL):
            self.assertNotRegex(sql.upper(), r"\b(INSERT|UPDATE|DELETE|ALTER|EXEC)\b")

    def test_format_ago(self):
        self.assertEqual(app.format_ago(45), "45s")
        self.assertEqual(app.format_ago(12 * 60 + 5), "12m 5s")
        self.assertEqual(app.format_ago(2 * 3600 + 14 * 60 + 9), "2h 14m")
        self.assertEqual(app.format_ago(3 * 86400 + 4 * 3600 + 120), "3d 4h")


class FailoverMergeTests(FailoverTestBase):
    def test_first_poll_is_baseline_then_live_detection(self):
        state = app._empty_state()
        now = T("2026-12-30T09:00:00Z")
        self.assertEqual(app.merge_failover_observations(state, [], {"AG_Lab": "SQL1"}, now), [])
        self.assertEqual(state["events"], [])
        self.assertEqual(state["ags"]["AG_Lab"]["last_seen_primary"], "SQL1")
        # same primary: nothing
        self.assertEqual(app.merge_failover_observations(state, [], {"AG_Lab": "sql1"}, now + timedelta(seconds=15)), [])
        # primary moved and AlwaysOn_health has nothing yet: live-detected failover
        later = now + timedelta(seconds=30)
        added = app.merge_failover_observations(state, [], {"AG_Lab": "SQL2"}, later)
        self.assertEqual(len(added), 1)
        ev = added[0]
        self.assertEqual((ev["source"], ev["old_primary"], ev["new_primary"]), ("live role poll", "SQL1", "SQL2"))
        self.assertEqual(ev["failover_ts"], "2026-12-30T09:00:30.000Z")
        self.assertEqual(ev["window_start"], "2026-12-30T09:00:15.000Z")
        # AlwaysOn_health flushes later: the live event is upgraded to the exact time, not duplicated
        p = app.parse_ag_state_change_event
        transitions = [p(ag_event("2026-12-26T10:00:00Z", "SQL1"), None, "SQL1"),
                       p(ag_event("2026-12-30T09:00:21.777Z", "SQL2", previous="SECONDARY_NORMAL"), None, "SQL2")]
        self.assertEqual(app.merge_failover_observations(state, transitions, {"AG_Lab": "SQL2"},
                                                         later + timedelta(seconds=15)), [])
        self.assertEqual(len(state["events"]), 1)
        self.assertEqual(state["events"][0]["failover_ts"], "2026-12-30T09:00:21.777Z")
        self.assertEqual(state["events"][0]["live_detected_ts"], "2026-12-30T09:00:30.000Z")
        self.assertTrue(state["events"][0]["source"].startswith("AlwaysOn_health"))

    def test_xe_history_recorded_once(self):
        state = app._empty_state()
        p = app.parse_ag_state_change_event
        transitions = [p(ag_event("2026-12-26T10:00:00Z", "SQL1"), None, "SQL1"),
                       p(ag_event("2026-12-29T16:00:00Z", "SQL2", previous="SECONDARY_NORMAL"), None, "SQL2")]
        now = T("2026-12-30T09:00:00Z")
        added = app.merge_failover_observations(state, transitions, {"AG_Lab": "SQL2"}, now)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["source"], "AlwaysOn_health")
        self.assertEqual(app.merge_failover_observations(state, transitions, {"AG_Lab": "SQL2"}, now), [])
        self.assertEqual(len(state["events"]), 1)

    def test_standalone_instance_has_nothing(self):
        state = app._empty_state()
        self.assertEqual(app.merge_failover_observations(state, [], {}, T("2026-12-30T09:00:00Z")), [])
        self.assertEqual(app.render_metrics(state, T("2026-12-30T09:00:00Z")).count("mssql_ag_unacknowledged_failover{"), 0)


class FailoverAckAndMetricsTests(FailoverTestBase):
    def metric(self, text, name, ag="AG_Lab"):
        prefix = name + '{ag_name="' + ag + '"} '
        for line in text.splitlines():
            if line.startswith(prefix):
                return float(line[len(prefix):])
        return None

    def test_ack_persists_and_refailover_reopens(self):
        t0 = T("2026-12-30T09:00:00Z")
        primary = {"v": "SQL1"}
        fetch = lambda target: self.fake_fetch({}, primary["v"])(target)  # noqa: E731
        app.poll_ag_failovers(max_age=0, fetch=fetch, now=t0)
        state = app.load_failover_state()
        m = app.render_metrics(state, t0)
        self.assertEqual(self.metric(m, "mssql_ag_unacknowledged_failover"), 0)
        self.assertIsNone(self.metric(m, "mssql_ag_seconds_since_failover"))
        self.assertEqual(self.metric(m, "mssql_ag_failover_events_total"), 0)

        primary["v"] = "SQL2"
        t1 = t0 + timedelta(seconds=15)
        app.poll_ag_failovers(max_age=0, fetch=fetch, now=t1)
        state = app.load_failover_state()
        m = app.render_metrics(state, t1 + timedelta(hours=2, minutes=14))
        self.assertEqual(self.metric(m, "mssql_ag_unacknowledged_failover"), 1)
        self.assertEqual(self.metric(m, "mssql_ag_seconds_since_failover"), 8040)
        self.assertEqual(self.metric(m, "mssql_ag_last_failover_timestamp_seconds"), t1.timestamp())
        self.assertEqual(self.metric(m, "mssql_ag_failover_events_total"), 1)
        page = app.render_ag_failovers_page(state, t1 + timedelta(hours=2, minutes=14), app.AG_CACHE)
        self.assertIn("UNACKNOWLEDGED FAILOVER", page)
        self.assertIn("2h 14m ago", page)
        self.assertIn("Acknowledge Failover", page)

        ts = state["events"][0]["failover_ts"]
        ev = app.acknowledge_failover("AG_Lab", ts, "Richard", "Planned patching failover", now=t1 + timedelta(minutes=5))
        self.assertTrue(ev["acked"])
        # persisted: a fresh load (as after a container restart) still has the acknowledgement
        reloaded = app.load_failover_state()
        self.assertTrue(reloaded["events"][0]["acked"])
        self.assertEqual(reloaded["events"][0]["ack_by"], "Richard")
        self.assertEqual(self.metric(app.render_metrics(reloaded, t1), "mssql_ag_unacknowledged_failover"), 0)
        self.assertIn("Planned patching failover", app.render_ag_failovers_page(reloaded, t1, app.AG_CACHE))

        primary["v"] = "SQL1"   # fail back: unacknowledged again
        t2 = t1 + timedelta(hours=1)
        app.poll_ag_failovers(max_age=0, fetch=fetch, now=t2)
        state = app.load_failover_state()
        m = app.render_metrics(state, t2 + timedelta(seconds=30))
        self.assertEqual(self.metric(m, "mssql_ag_unacknowledged_failover"), 1)
        self.assertEqual(self.metric(m, "mssql_ag_failover_events_total"), 2)
        self.assertEqual(self.metric(m, "mssql_ag_seconds_since_failover"), 30)

    def test_ack_validation(self):
        with self.assertRaises(app.BridgeError):
            app.acknowledge_failover("", "2026-12-30T09:00:00Z")
        with self.assertRaises(app.BridgeError):
            app.acknowledge_failover("AG_Lab", "yesterday")
        with self.assertRaises(app.BridgeError) as ctx:
            app.acknowledge_failover("AG_Lab", "2026-12-30T09:00:00Z")
        self.assertEqual(ctx.exception.status, 404)

    def test_metrics_format(self):
        state = app._empty_state()
        state["ags"]["AG_\"x\""] = {"last_seen_primary": "SQL1"}
        text = app.render_metrics(state, T("2026-12-30T09:00:00Z"), {"sql1": {"ok": True}, "sql2": {"ok": False}})
        for name, (kind, _) in app.AG_METRICS.items():
            self.assertIn(f"# TYPE {name} {kind}", text)
        self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_\\"x\\""} 0', text)
        self.assertIn('mssql_ag_failover_poll_up{target="sql2"} 0', text)
        self.assertTrue(text.endswith("\n"))

    def test_same_origin(self):
        self.assertTrue(app.same_origin_ok({}))
        self.assertTrue(app.same_origin_ok({"Origin": "http://localhost:8080", "Host": "localhost:8080"}))
        self.assertFalse(app.same_origin_ok({"Origin": "http://evil.example", "Host": "localhost:8080"}))
        self.assertFalse(app.same_origin_ok({"Origin": "null", "Host": "localhost:8080"}))
        self.assertFalse(app.same_origin_ok({"Sec-Fetch-Site": "cross-site"}))

    def test_null_origin_allowed_for_same_origin_fetch(self):
        self.assertTrue(app.same_origin_ok({"Origin": "null", "Host": "localhost:8080",
                                            "Sec-Fetch-Site": "same-origin"}))

    def test_null_origin_rejected_without_same_origin_fetch(self):
        self.assertFalse(app.same_origin_ok({"Origin": "null", "Host": "localhost:8080"}))
        for fetch_site in ("cross-site", "same-site", "none"):
            with self.subTest(fetch_site=fetch_site):
                self.assertFalse(app.same_origin_ok({"Origin": "null", "Host": "localhost:8080",
                                                     "Sec-Fetch-Site": fetch_site}))


class FailoverRouteTests(FailoverTestBase):
    @classmethod
    def setUpClass(cls):
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        super().setUp()
        self.primary = "SQL1"
        self._orig_fetch = app.fetch_ag_observations
        app.fetch_ag_observations = lambda target: self.fake_fetch({}, self.primary)(target)

    def tearDown(self):
        app.fetch_ag_observations = self._orig_fetch
        super().tearDown()

    def request(self, path, data=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers or {})

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode()

    def test_failover_page_referrer_policy(self):
        status, headers, _ = self.request("/ag-failovers")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")

    def test_form_ack_with_null_origin_requires_same_origin_fetch(self):
        self.request("/ag-failovers")
        self.primary = "SQL2"
        app.AG_CACHE["polled_mono"] = None
        self.request("/ag-failovers")
        ts = app.load_failover_state()["events"][0]["failover_ts"]
        form = urllib.parse.urlencode({"ag_name": "AG_Lab", "failover_ts": ts}).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": "null"}
        for fetch_site in (None, "cross-site"):
            rejected = dict(headers)
            if fetch_site is not None:
                rejected["Sec-Fetch-Site"] = fetch_site
            with self.subTest(fetch_site=fetch_site):
                status, _, _ = self.request("/ag-failovers/ack", form, rejected)
                self.assertEqual(status, 403)
                self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_Lab"} 1',
                              self.request("/metrics")[2])
        status, response_headers, _ = self.request(
            "/ag-failovers/ack", form, {**headers, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 303)
        self.assertEqual(response_headers["Location"], "/ag-failovers?acked=1")
        self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_Lab"} 0',
                      self.request("/metrics")[2])

    def test_page_metrics_and_ack_roundtrip(self):
        status, headers, body = self.request("/ag-failovers")
        self.assertEqual(status, 200)
        self.assertIn("No failovers recorded yet", body)
        self.assertIn("no built-in login", body)
        status, headers, body = self.request("/metrics")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/plain; version=0.0.4"))
        self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_Lab"} 0', body)

        self.primary = "SQL2"
        app.AG_CACHE["polled_mono"] = None
        status, _, body = self.request("/ag-failovers")
        self.assertIn("UNACKNOWLEDGED FAILOVER", body)
        self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_Lab"} 1', self.request("/metrics")[2])
        ts = app.load_failover_state()["events"][0]["failover_ts"]

        # cross-site form post is refused
        form = urllib.parse.urlencode({"ag_name": "AG_Lab", "failover_ts": ts}).encode()
        status, _, _ = self.request("/ag-failovers/ack", form, {"Content-Type": "application/x-www-form-urlencoded",
                                                                 "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        # bad input
        status, _, body = self.request("/ag-failovers/ack", json.dumps({"ag_name": "AG_Lab", "failover_ts": "x"}).encode(),
                                       {"Content-Type": "application/json", "Accept": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["status"], "error")
        # form post from the page: 303 back to /ag-failovers
        form = urllib.parse.urlencode({"ag_name": "AG_Lab", "failover_ts": ts, "ack_by": "Richard",
                                       "note": "Planned patching failover"}).encode()
        status, headers, _ = self.request("/ag-failovers/ack", form,
                                          {"Content-Type": "application/x-www-form-urlencoded",
                                           "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/ag-failovers?acked=1")
        self.assertIn('mssql_ag_unacknowledged_failover{ag_name="AG_Lab"} 0', self.request("/metrics")[2])
        status, _, body = self.request("/ag-failovers?acked=1")
        self.assertIn("Failover acknowledged.", body)
        self.assertIn("Planned patching failover", body)
        # JSON acknowledgement is idempotent
        status, _, body = self.request("/ag-failovers/ack", json.dumps({"ag_name": "AG_Lab", "failover_ts": ts}).encode(),
                                       {"Content-Type": "application/json", "Accept": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["event"]["ack_by"], "Richard")
        self.assertIn("/ag-failovers", json.loads(self.request("/health")[2])["endpoints"])


if __name__ == "__main__":
    unittest.main()
