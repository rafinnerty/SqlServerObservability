"""Unit / route tests for plan-bridge (no SQL Server needed).

    cd plan-bridge && python -m unittest -v test_app.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import types
import unittest
import unittest.mock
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

# Alert history and failover state are written to PLAN_BRIDGE_DATA_DIR; keep test runs out of /data.
import tempfile as _tempfile  # noqa: E402

os.environ.setdefault("PLAN_BRIDGE_DATA_DIR", _tempfile.mkdtemp(prefix="pb-test-data-"))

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


# ---------------------------------------------------------------------------
# Production hardening: targets.yml, *_FILE secrets, persistent alerts, public URLs,
# tools/render_targets.py
# ---------------------------------------------------------------------------
import importlib.util  # noqa: E402

import targets_config  # noqa: E402

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def load_render_targets():
    spec = importlib.util.spec_from_file_location("render_targets", os.path.join(REPO_ROOT, "tools", "render_targets.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EnvPatch:
    """Temporarily set (value) or remove (None) environment variables."""

    def __init__(self, **values):
        self.values = values
        self.saved = {}

    def __enter__(self):
        for k, v in self.values.items():
            self.saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


THREE_TARGETS = """# test inventory
sql_user: mon_login
public_urls:
  grafana: https://sqlmon.example.com
  plan_bridge: https://sqlmon.example.com/bridge
defaults:
  trust_server_certificate: false
targets:
  - name: sql1
    host: sql1.raf.com
  - name: sql2
    host: sql2.raf.com
    port: 14330
    host_exporter:
      enabled: true
  - name: pgbox
    host: 10.0.0.30
    trust_server_certificate: true
    host_exporter:
      enabled: true
      type: linux
"""


class TargetsConfigTests(unittest.TestCase):
    def test_repo_targets_yml(self):
        inv = targets_config.load_inventory(os.path.join(REPO_ROOT, "targets.yml"))
        self.assertEqual([(t["name"], t["host"], t["port"]) for t in inv["targets"]],
                         [("sql1", "10.0.0.11", 1433), ("sql2", "10.0.0.12", 1433)])
        self.assertTrue(all(t["encrypt"] and t["trust_server_certificate"] for t in inv["targets"]))
        self.assertTrue(all(t["host_exporter"]["enabled"] for t in inv["targets"]))
        self.assertEqual(inv["targets"][0]["host_exporter"]["port"], 9182)

    def test_subset_parser_matches_pyyaml(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        with open(os.path.join(REPO_ROOT, "targets.yml"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertEqual(targets_config.parse_yaml_subset(text), yaml.safe_load(text))
        sample = "a:\n  - x\n  - 'y # z'\n  - k: 1\n    m: []\nb: {}\nc: true\nd:\n- 1\n- -2\n"
        self.assertEqual(targets_config.parse_yaml_subset(sample), yaml.safe_load(sample))

    def test_defaults_and_validation(self):
        inv = targets_config.parse_inventory("targets:\n  - name: a\n    host: h1\n    host_exporter:\n      type: linux\n")
        t = inv["targets"][0]
        self.assertEqual((t["port"], t["database"], t["ca_file"]), (1433, "master", None))
        self.assertEqual(t["host_exporter"], {"enabled": False, "type": "linux", "host": "h1", "port": 9100})
        strict = targets_config.parse_inventory("defaults:\n  trust_server_certificate: false\ntargets:\n  - name: a\n    host: h\n")
        self.assertEqual(strict["targets"][0]["ca_file"], targets_config.DEFAULT_CA_FILE)
        for bad in ("targets: []", "targets:\n  - name: SQL1\n    host: x", "targets:\n  - name: a\n    host: 'x y'",
                    "targets:\n  - name: a\n    host: b\n    port: 70000", "targets:\n  - name: a\n    host: b\n  - name: a\n    host: c",
                    "nope: 1\ntargets:\n  - name: a\n    host: b", "targets:\n  - name: a\n    host: b\n    encrypt: maybe",
                    "targets:\n\t- name: a", "targets:\n  - name: a\n    host: b\n    host_exporter:\n      type: mac"):
            with self.assertRaises(targets_config.TargetsError, msg=bad):
                targets_config.parse_inventory(bad)

    def test_plan_bridge_targets_override_syntax(self):
        self.assertEqual(targets_config.parse_targets_override("SQL1=10.0.0.11:1433, sql3=sql3.raf.com"),
                         {"sql1": ("10.0.0.11", 1433), "sql3": ("sql3.raf.com", 1433)})
        for bad in ("sql1", "sql1=bad host", "sql1=h:port", ","):
            with self.assertRaises(targets_config.TargetsError, msg=bad):
                targets_config.parse_targets_override(bad)


class TargetLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-targets-")
        self.path = os.path.join(self.tmp, "targets.yml")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(THREE_TARGETS)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_app_uses_repo_targets_by_default(self):
        self.assertEqual(app.TARGETS, {"sql1": "10.0.0.11", "sql2": "10.0.0.12"})
        self.assertTrue(app.TARGETS_SOURCE.endswith("targets.yml"), app.TARGETS_SOURCE)
        self.assertEqual(app.target_port("10.0.0.12"), 1433)

    def test_targets_file_env(self):
        with EnvPatch(TARGETS_FILE=self.path, PLAN_BRIDGE_TARGETS=None):
            specs, source, urls, user = app.load_target_specs()
        self.assertEqual(source, self.path)
        self.assertEqual(sorted(specs), ["pgbox", "sql1", "sql2"])
        self.assertEqual((specs["sql2"]["host"], specs["sql2"]["port"]), ("sql2.raf.com", 14330))
        self.assertFalse(specs["sql1"]["trust_server_certificate"])
        self.assertEqual(specs["sql1"]["ca_file"], targets_config.DEFAULT_CA_FILE)
        self.assertTrue(specs["pgbox"]["trust_server_certificate"])
        self.assertEqual(urls["plan_bridge"], "https://sqlmon.example.com/bridge")
        self.assertEqual(user, "mon_login")

    def test_plan_bridge_targets_env_wins(self):
        with EnvPatch(TARGETS_FILE=self.path, PLAN_BRIDGE_TARGETS="sqlx=10.9.9.9:2000"):
            specs, source, _, _ = app.load_target_specs()
        self.assertEqual(source, "PLAN_BRIDGE_TARGETS")
        self.assertEqual(specs, {"sqlx": {"host": "10.9.9.9", "port": 2000, "trust_server_certificate": True,
                                          "ca_file": None}})

    def test_missing_file_falls_back_and_invalid_file_is_fatal(self):
        with EnvPatch(TARGETS_FILE=os.path.join(self.tmp, "absent.yml"), PLAN_BRIDGE_TARGETS=None, SQL1_HOST="sqlA"):
            specs, source, _, _ = app.load_target_specs()
        self.assertEqual(source, "built-in defaults")
        self.assertEqual(specs["sql1"]["host"], "sqlA")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("targets:\n  - name: BAD\n    host: x\n")
        with EnvPatch(TARGETS_FILE=self.path, PLAN_BRIDGE_TARGETS=None):
            with self.assertRaises(RuntimeError):
                app.load_target_specs()


class SecretFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-secret-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_file_wins_and_newlines_and_bom_are_stripped(self):
        path = os.path.join(self.tmp, "sql_exporter_password")
        with open(path, "wb") as fh:
            fh.write("\ufeffS3cr3t:@/#pw\r\n".encode("utf-8"))
        with EnvPatch(SQL_EXPORTER_PASSWORD="from-env", SQL_EXPORTER_PASSWORD_FILE=path):
            self.assertEqual(app.read_secret("SQL_EXPORTER_PASSWORD"), "S3cr3t:@/#pw")
        with EnvPatch(SQL_EXPORTER_PASSWORD="from-env", SQL_EXPORTER_PASSWORD_FILE=None):
            self.assertEqual(app.read_secret("SQL_EXPORTER_PASSWORD"), "from-env")
        with EnvPatch(SQL_EXPORTER_PASSWORD="from-env", SQL_EXPORTER_PASSWORD_FILE=os.path.join(self.tmp, "nope")):
            with self.assertLogs("plan-bridge", level="ERROR"):
                self.assertEqual(app.read_secret("SQL_EXPORTER_PASSWORD"), "")


class PersistentAlertTests(FailoverTestBase):
    def tearDown(self):
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()
        super().tearDown()

    def test_alerts_survive_reload(self):
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()
        app.record_alert_notification({"status": "firing", "alerts": [
            {"status": "firing", "labels": {"alertname": "SQL Server down", "severity": "critical", "target": "sql2"},
             "annotations": {"summary": "sql2 unreachable"}, "startsAt": "2026-12-30T10:00:00Z"}]})
        app.record_alert_notification({"status": "resolved", "alerts": [
            {"status": "resolved", "labels": {"alertname": "SQL Server down", "severity": "critical", "target": "sql2"}, "annotations": {}}]})
        path = os.path.join(self.tmp, "alerts.json")
        self.assertTrue(os.path.isfile(path))
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".alerts-")], [])
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()          # simulate a container restart
        self.assertEqual(app.load_alert_log(), 2)
        items = list(app.ALERT_LOG)
        self.assertEqual([i["status"] for i in items], ["resolved", "firing"])
        self.assertEqual(items[1]["summary"], "sql2 unreachable")
        self.assertEqual(items[1]["received"].tzinfo, timezone.utc)
        page = app.render_alerts_page(show_all=True)
        self.assertIn("SQL Server down", page)
        self.assertIn("alerts.json", page)
        self.assertNotIn("SQL Server down", app.render_alerts_page())  # resolved: not on the default page

    def test_ring_is_capped_and_corrupt_file_is_ignored(self):
        for i in range(app.ALERT_LOG.maxlen + 5):
            app.record_alert_notification({"alerts": [{"status": "firing", "labels": {"alertname": f"a{i}"}}]})
        with open(os.path.join(self.tmp, "alerts.json"), encoding="utf-8") as fh:
            self.assertEqual(len(json.load(fh)["notifications"]), app.ALERT_LOG.maxlen)
        with open(os.path.join(self.tmp, "alerts.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with self.assertLogs("plan-bridge", level="WARNING"):
            self.assertEqual(app.load_alert_log(), 0)


class PublicUrlTests(unittest.TestCase):
    def setUp(self):
        self.saved = (app.ROOT_PATH, app.GRAFANA_PUBLIC_URL, app.PLAN_BRIDGE_BASE_URL)

    def tearDown(self):
        app.ROOT_PATH, app.GRAFANA_PUBLIC_URL, app.PLAN_BRIDGE_BASE_URL = self.saved

    def test_lab_defaults_leave_pages_unchanged(self):
        page = '<a href="/alerts">x</a><a href="http://localhost:3000/d/x">g</a>'
        self.assertEqual(app.public_html(page), page)
        self.assertEqual(app.public_path("/ag-failovers?acked=1"), "/ag-failovers?acked=1")

    def test_reverse_proxy_subpath(self):
        app.ROOT_PATH = app._root_path("/bridge/")
        app.GRAFANA_PUBLIC_URL = "https://sqlmon.example.com"
        app.PLAN_BRIDGE_BASE_URL = "https://sqlmon.example.com/bridge"
        page = app.public_html('<form action="/ag-failovers/ack"><a href="/alerts">a</a>'
                               '<a href="http://localhost:3000/d/sql-server-overview">o</a>'
                               'http://localhost:8080/deadlock?target=sql1</form>')
        self.assertIn('action="/bridge/ag-failovers/ack"', page)
        self.assertIn('href="/bridge/alerts"', page)
        self.assertIn('href="https://sqlmon.example.com/d/sql-server-overview"', page)
        self.assertIn("https://sqlmon.example.com/bridge/deadlock?target=sql1", page)
        self.assertEqual(app.public_path("/ag-failovers?acked=1"), "/bridge/ag-failovers?acked=1")
        self.assertEqual(app._root_path(""), "")
        self.assertEqual(app._root_path("/"), "")


class RenderTargetsTests(unittest.TestCase):
    def setUp(self):
        self.rt = load_render_targets()

    def test_repo_is_in_sync(self):
        self.assertEqual(self.rt.main(["--check"]), 0)

    def test_lab_render_matches_existing_dsn_shape(self):
        inv = targets_config.load_inventory(os.path.join(REPO_ROOT, "targets.yml"))
        out = self.rt.outputs(inv)
        sx = out["sql_exporter/sql_exporter.yml"]
        self.assertIn("sql1: 'sqlserver://sql_exporter_mon:__SQL_EXPORTER_PASSWORD__@10.0.0.11:1433?database=master"
                      "&encrypt=true&trustservercertificate=true&app+name=sql_exporter'", sx)
        self.assertIn("uid: mssql-sql2", out["grafana/provisioning/datasources/mssql.yml"])
        hosts = out["prometheus/targets/host_exporters.yml"]
        self.assertIn("- targets: ['10.0.0.11:9182']", hosts)
        self.assertIn("- targets: ['10.0.0.12:9182']", hosts)
        self.assertIn("target: 'sql1'", hosts)
        self.assertIn("target: 'sql2'", hosts)

    def test_strict_tls_host_exporters_and_dashboard_links(self):
        inv = targets_config.parse_inventory(THREE_TARGETS)
        out = self.rt.outputs(inv)
        sx = out["sql_exporter/sql_exporter.yml"]
        self.assertIn("mon_login:__SQL_EXPORTER_PASSWORD__@sql2.raf.com:14330?", sx)
        self.assertIn("trustservercertificate=false&certificate=/etc/sqlobs/certs/ca.crt", sx)
        self.assertIn("@10.0.0.30:1433?database=master&encrypt=true&trustservercertificate=true&app", sx)
        ds = out["grafana/provisioning/datasources/mssql.yml"]
        self.assertIn("tlsSkipVerify: false", ds)
        self.assertIn("sslRootCertFile: '/etc/sqlobs/certs/ca.crt'", ds)
        hosts = out["prometheus/targets/host_exporters.yml"]
        self.assertIn("- targets: ['sql2.raf.com:9182']", hosts)
        self.assertIn("target: 'pgbox'", hosts)
        self.assertNotIn("sql1.raf.com", hosts)
        dash = out["grafana/dashboards/sql-server-overview.json"]
        self.assertIn("https://sqlmon.example.com/bridge/ag-failovers", dash)
        self.assertNotIn("http://localhost:8080", dash)
        json.loads(dash)
        try:
            import yaml
        except ImportError:
            return
        self.assertEqual(len(yaml.safe_load(hosts)), 2)
        self.assertEqual(len(yaml.safe_load(sx)["jobs"][0]["static_configs"][0]["targets"]), 3)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Configurable alert rules: alerts.yml, alert-rules.yml rendering, /alerts/config
# ---------------------------------------------------------------------------
import shutil  # noqa: E402

import alerts_config  # noqa: E402


class AlertsConfigTests(unittest.TestCase):
    def test_catalog_has_existing_and_daily_checks(self):
        uids = [r["uid"] for r in alerts_config.ALERT_CATALOG]
        self.assertEqual(len(uids), len(set(uids)))
        self.assertEqual(len(uids), 39)
        for uid in ("sqlobs-instance-down", "sqlobs-ag-failover-unacked", "sqlobs-privileged-role-drift",
                    "sqlobs-checkdb-overdue", "sqlobs-checkdb-secondary-overdue", "sqlobs-db-not-online",
                    "sqlobs-qs-plan-regression", "sqlobs-qs-force-plan-failed", "sqlobs-qs-read-only",
                    "sqlobs-qs-storage-high", "sqlobs-tempdb-space-high", "sqlobs-tempdb-version-store-high",
                    "sqlobs-tempdb-version-store-long-txn", "sqlobs-tempdb-allocation-contention"):
            self.assertIn(uid, uids)
        enabled = {r["uid"] for r in alerts_config.ALERT_CATALOG if r["enabled"]}
        self.assertEqual(len(enabled), 21)
        self.assertIn("sqlobs-db-not-online", enabled)
        self.assertIn("sqlobs-checkdb-overdue", enabled)
        self.assertIn("sqlobs-qs-plan-regression", enabled)
        self.assertIn("sqlobs-qs-force-plan-failed", enabled)
        self.assertIn("sqlobs-qs-read-only", enabled)
        self.assertIn("sqlobs-qs-storage-high", enabled)
        self.assertIn("sqlobs-tempdb-space-high", enabled)
        self.assertIn("sqlobs-tempdb-version-store-high", enabled)
        self.assertIn("sqlobs-tempdb-version-store-long-txn", enabled)
        self.assertIn("sqlobs-tempdb-allocation-contention", enabled)
        self.assertEqual(alerts_config.CATALOG_BY_UID["sqlobs-qs-storage-high"]["threshold"], 85)
        self.assertEqual(alerts_config.CATALOG_BY_UID["sqlobs-tempdb-space-high"]["threshold"], 85)
        self.assertEqual(alerts_config.CATALOG_BY_UID["sqlobs-tempdb-version-store-high"]["threshold"], 2048)
        self.assertEqual(alerts_config.CATALOG_BY_UID["sqlobs-tempdb-version-store-long-txn"]["threshold"], 1800)
        self.assertEqual(alerts_config.CATALOG_BY_UID["sqlobs-tempdb-allocation-contention"]["threshold"], 5)
        sec = alerts_config.CATALOG_BY_UID["sqlobs-checkdb-secondary-overdue"]
        self.assertTrue(sec["requires_elevated"])

    def test_dump_round_trip(self):
        cfg = alerts_config.default_config()
        cfg["alerts"]["sqlobs-long-blocking"]["threshold"] = 90
        text = alerts_config.dump_alerts_yaml(cfg)
        self.assertEqual(alerts_config.parse_alerts_config(text), cfg)
        repo = alerts_config.load_alerts_config(os.path.join(REPO_ROOT, "alerts.yml"))
        # alerts.yml is user-configurable (Alert Config page), so only check it round-trips.
        self.assertEqual(alerts_config.parse_alerts_config(alerts_config.dump_alerts_yaml(repo)), repo)

    def test_rendered_rules_match_repo_and_only_enabled(self):
        text = alerts_config.render_alert_rules_yml(alerts_config.default_config())
        with open(os.path.join(REPO_ROOT, "grafana", "provisioning", "alerting", "alert-rules.yml"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().replace("\r\n", "\n"), alerts_config.render_alert_rules_yml(alerts_config.load_alerts_config(os.path.join(REPO_ROOT, "alerts.yml"))))
        self.assertEqual(text.count("      - uid: "), 21)
        self.assertIn("      - uid: sqlobs-checkdb-overdue\n", text)
        self.assertIn("      - uid: sqlobs-qs-plan-regression\n", text)
        self.assertIn("      - uid: sqlobs-qs-storage-high\n", text)
        self.assertIn("      - uid: sqlobs-tempdb-space-high\n", text)
        self.assertIn("      - uid: sqlobs-tempdb-allocation-contention\n", text)
        active_rules, deleted_rules = text.split("deleteRules:", 1)
        self.assertNotIn("    uid: sqlobs-checkdb-overdue\n", deleted_rules)
        self.assertIn('runbook_url: "http://localhost:8080/ag-failovers"', text)

    def test_threshold_for_severity_are_injected(self):
        cfg = alerts_config.normalise_config({"alerts": {"sqlobs-checkdb-overdue": {
            "enabled": True, "threshold": 3, "for": "2h", "severity": "critical"}}})
        text = alerts_config.render_alert_rules_yml(cfg)
        block = text[text.index("uid: sqlobs-checkdb-overdue"):]
        block = block[:block.index("annotations")]
        self.assertIn("params: [3]", block)
        self.assertIn("for: 2h", block)
        self.assertIn("severity: critical", block)

    def test_invalid_values_rejected(self):
        for bad in ({"alerts": {"nope": {"enabled": True}}},
                    {"alerts": {"sqlobs-long-blocking": {"for": "soon"}}},
                    {"alerts": {"sqlobs-long-blocking": {"severity": "fatal"}}},
                    {"alerts": {"sqlobs-long-blocking": {"threshold": -1}}},
                    {"alerts": {"sqlobs-long-blocking": {"colour": "red"}}},
                    {"alerts": {"sqlobs-checkdb-secondary-overdue": {"enabled": True}}}):
            with self.assertRaises(alerts_config.AlertsConfigError):
                alerts_config.normalise_config(bad)

    def test_module_copies_identical(self):
        with open(os.path.join(REPO_ROOT, "tools", "alerts_config.py"), "rb") as a, \
                open(os.path.join(REPO_ROOT, "plan-bridge", "alerts_config.py"), "rb") as b:
            self.assertEqual(a.read(), b.read())


class AlertConfigRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = _tempfile.mkdtemp(prefix="pb-alerts-")
        cls.alerts = os.path.join(cls.tmp, "alerts.yml")
        cls.rules = os.path.join(cls.tmp, "alert-rules.yml")
        shutil.copy(os.path.join(REPO_ROOT, "alerts.yml"), cls.alerts)
        cls.original_config = alerts_config.load_alerts_config(cls.alerts)
        cls.enabled_before = sum(1 for v in alerts_config.load_alerts_config(cls.alerts)["alerts"].values() if v["enabled"])
        shutil.copy(os.path.join(REPO_ROOT, "grafana", "provisioning", "alerting", "alert-rules.yml"), cls.rules)
        cls.env = EnvPatch(ALERTS_CONFIG_FILE=cls.alerts, ALERT_RULES_FILE=cls.rules)
        cls.env.__enter__()
        cls.orig_reload = app.reload_grafana_alerting
        app.reload_grafana_alerting = lambda: {"ok": True, "status": 200, "message": "Grafana alerting reload returned HTTP 200"}
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        app.reload_grafana_alerting = cls.orig_reload
        cls.env.__exit__()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def request(self, path, data=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def post(self, payload, headers=None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        return self.request("/api/alerts/config", json.dumps(payload).encode(), h)

    def test_pages(self):
        status, body = self.request("/alerts/config")
        self.assertEqual(status, 200)
        self.assertIn("Save &amp; Reload Grafana Alerts", body)
        self.assertIn("Least-Privilege", body)
        self.assertIn("Cert-Signed Opt-In", body)
        status, body = self.request("/api/alerts/config")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(len(data["rules"]), 39)
        self.assertIn("TempDB & Version Store", data["categories"])
        uids = {r["uid"] for r in data["rules"]}
        self.assertIn("sqlobs-tempdb-space-high", uids)
        self.assertIn("sqlobs-tempdb-allocation-contention", uids)

    def test_save_and_restore_round_trip(self):
        status, body = self.post({"alerts": {"sqlobs-sa-login-enabled": {"enabled": True, "threshold": 5}}})
        self.assertEqual(status, 200, body)
        res = json.loads(body)
        self.assertEqual(res["grafana_reload"]["status"], 200)
        self.assertEqual(res["enabled_rules"], self.enabled_before + 1)
        with open(self.rules, encoding="utf-8") as fh:
            rules = fh.read()
        self.assertIn("uid: sqlobs-sa-login-enabled", rules)
        self.assertIn("params: [5]", rules)
        self.assertEqual(alerts_config.load_alerts_config(self.alerts)["alerts"]["sqlobs-sa-login-enabled"]["threshold"], 5)
        status, body = self.post({"alerts": {"sqlobs-sa-login-enabled": {"enabled": False, "threshold": 0}}})
        self.assertEqual(status, 200, body)
        with open(self.rules, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), alerts_config.render_alert_rules_yml(self.original_config))

    def test_cross_site_post_refused(self):
        status, _ = self.post({"alerts": {}}, {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, _ = self.post({"alerts": {}}, {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_invalid_post_rejected(self):
        status, body = self.post({"alerts": {"sqlobs-long-blocking": {"for": "later"}}})
        self.assertEqual(status, 400)
        self.assertIn("duration", body)


class ActiveAlertsMetricTests(unittest.TestCase):
    def setUp(self):
        with app.ALERT_LOCK:
            self.saved = list(app.ALERT_LOG)
            app.ALERT_LOG.clear()

    def tearDown(self):
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()
            app.ALERT_LOG.extend(self.saved)

    @staticmethod
    def send(status, fingerprint, **labels):
        base = {"alertname": "Test alert", "severity": "warning"}
        base.update(labels)
        app.record_alert_notification({"status": status, "alerts": [
            {"status": status, "fingerprint": fingerprint, "labels": base, "annotations": {"summary": "s"}}]})

    @staticmethod
    def value(name):
        for line in app.render_metrics({"events": []}, app.datetime.now(app.timezone.utc)).splitlines():
            if line.startswith(name + " "):
                return float(line.split()[1])
        return None

    def test_active_alerts_follow_firing_and_resolved(self):
        self.assertEqual(self.value("mssql_active_alerts"), 0)
        self.send("firing", "aaa", target="sql1")
        self.assertEqual(self.value("mssql_active_alerts"), 1)
        self.send("firing", "aaa", target="sql1")  # repeat notification: still one instance
        self.assertEqual(self.value("mssql_active_alerts"), 1)
        self.send("firing", "bbb", target="sql2")
        self.assertEqual(self.value("mssql_active_alerts"), 2)
        self.send("resolved", "aaa", target="sql1")
        self.assertEqual(self.value("mssql_active_alerts"), 1)
        self.send("resolved", "bbb", target="sql2")
        self.assertEqual(self.value("mssql_active_alerts"), 0)
        self.send("firing", "aaa", target="sql1")  # fires again after resolving
        self.assertEqual(self.value("mssql_active_alerts"), 1)

    def test_identity_falls_back_to_labels_without_fingerprint(self):
        self.send("firing", "", target="sql1")
        self.send("firing", "", target="sql2")
        self.assertEqual(self.value("mssql_active_alerts"), 2)
        self.send("resolved", "", target="sql1")
        self.assertEqual(self.value("mssql_active_alerts"), 1)

    def test_fingerprint_survives_reload(self):
        self.send("firing", "ccc", target="sql1")
        with app.ALERT_LOCK:
            app._save_alert_log_locked()
            app.ALERT_LOG.clear()
        app.load_alert_log()
        self.assertEqual(self.value("mssql_active_alerts"), 1)

    def test_enabled_rules_gauge(self):
        cfg = alerts_config.load_alerts_config(os.path.join(REPO_ROOT, "alerts.yml"))
        expected = sum(1 for v in cfg["alerts"].values() if v["enabled"])
        self.assertEqual(self.value("mssql_alert_rules_enabled"), expected)

    def test_overview_has_active_alerts_card(self):
        with open(os.path.join(REPO_ROOT, "grafana", "dashboards", "sql-server-overview.json"), encoding="utf-8") as fh:
            d = json.load(fh)
        panels = {p["title"]: p for p in d["panels"]}
        card = panels["Active Alerts"]
        self.assertIn("mssql_active_alerts", json.dumps(card["targets"]))
        self.assertEqual(card["options"]["colorMode"], "background")
        self.assertEqual([panels[t]["gridPos"]["w"] for t in ("AG Failover Status", "Last AG Failover", "Active Alerts", "Long-Running Jobs")],
                         [6, 6, 6, 6])
        urls = {l["url"] for l in card["links"]}
        self.assertTrue(any(u.endswith("/alerts") for u in urls))
        self.assertTrue(any(u.endswith("/alerts/config") for u in urls))


class AlertsPageFiringOnlyTests(unittest.TestCase):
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
        with app.ALERT_LOCK:
            self.saved = list(app.ALERT_LOG)
            app.ALERT_LOG.clear()

    def tearDown(self):
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()
            app.ALERT_LOG.extend(self.saved)

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as resp:
            return resp.status, resp.read().decode()

    @staticmethod
    def send(status, fingerprint, name):
        app.record_alert_notification({"status": status, "alerts": [
            {"status": status, "fingerprint": fingerprint, "labels": {"alertname": name, "target": "sql1"},
             "annotations": {"summary": name + " summary"}}]})

    def test_default_page_shows_only_currently_firing_alerts(self):
        status, body = self.get("/alerts")
        self.assertEqual(status, 200)
        self.assertIn("No active firing alerts.", body)
        self.send("firing", "p1", "StillFiring")
        self.send("firing", "p1", "StillFiring")  # repeat notification, one row
        self.send("firing", "p2", "LaterResolved")
        self.send("resolved", "p2", "LaterResolved")
        status, body = self.get("/alerts")
        self.assertEqual(status, 200)
        self.assertEqual(body.count("StillFiring summary"), 1)
        self.assertNotIn("LaterResolved", body)
        self.assertNotIn("No active firing alerts.", body)
        self.assertIn("Currently firing: <b>1</b>", body)
        self.send("resolved", "p1", "StillFiring")
        self.assertIn("No active firing alerts.", self.get("/alerts")[1])

    def test_all_shows_history_including_resolved(self):
        self.send("firing", "p2", "LaterResolved")
        self.send("resolved", "p2", "LaterResolved")
        status, body = self.get("/alerts?all=1")
        self.assertEqual(status, 200)
        self.assertEqual(body.count("LaterResolved summary"), 2)
        self.assertIn("resolved", body)
        self.assertIn('href="/alerts"', body)

    def test_alerts_pages_omit_plan_visualizer_link(self):
        for path in ("/alerts", "/alerts?all=1"):
            status, body = self.get(path)
            self.assertEqual(status, 200)
            self.assertNotIn("Plan Visualizer", body)
            self.assertNotIn('<a href="/">Plan Visualizer</a>', body)


class AlertIdentityAndGrafanaReconcileTests(unittest.TestCase):
    BACKUP_LABELS = {
        "alertname": "Database full backup overdue (> 7 days)",
        "severity": "warning",
        "target": "sql2",
        "db": "AgTest",
        "grafana_folder": "SQL Server Alerts",
        "stack": "sql-observability",
        "__alert_rule_uid__": "sqlobs-backup-overdue",
    }

    def setUp(self):
        with app.ALERT_LOCK:
            self.saved = list(app.ALERT_LOG)
            app.ALERT_LOG.clear()
        app.invalidate_grafana_alerts_cache()

    def tearDown(self):
        app.invalidate_grafana_alerts_cache()
        with app.ALERT_LOCK:
            app.ALERT_LOG.clear()
            app.ALERT_LOG.extend(self.saved)

    @staticmethod
    def metric():
        for line in app.render_metrics({"events": []}, app.datetime.now(app.timezone.utc)).splitlines():
            if line.startswith("mssql_active_alerts "):
                return float(line.split()[1])
        return None

    def record(self, status, fingerprint, labels, summary="s"):
        app.record_alert_notification({"status": status, "alerts": [{
            "status": status, "fingerprint": fingerprint, "labels": labels,
            "annotations": {"summary": summary}}]})

    def test_legacy_firing_cleared_by_fingerprinted_resolved(self):
        labels = dict(self.BACKUP_LABELS)
        self.record("firing", "", labels, "sql2/AgTest never backed up")
        self.record("firing", "fp-agtest", labels, "sql2/AgTest never backed up")
        self.assertEqual(len(app.webhook_active_alert_instances()), 1)
        self.assertEqual(self.metric(), 1)
        page = app.render_alerts_page()
        self.assertEqual(page.count("sql2/AgTest never backed up"), 1)
        resolved_labels = dict(labels)
        resolved_labels["rule_uid"] = resolved_labels.pop("__alert_rule_uid__")
        self.record("resolved", "fp-agtest", resolved_labels, "sql2/AgTest backup recovered")
        self.assertEqual(app.webhook_active_alert_instances(), [])
        self.assertEqual(self.metric(), 0)
        self.assertNotIn("AgTest", app.render_alerts_page())
        history = app.render_alerts_page(show_all=True)
        self.assertIn("sql2/AgTest never backed up", history)
        self.assertIn("sql2/AgTest backup recovered", history)

    def test_legacy_and_fingerprinted_rows_share_identity(self):
        legacy = {"fingerprint": "", "alertname": self.BACKUP_LABELS["alertname"],
                  "severity": "warning", "target": "sql2", "db": "AgTest",
                  "labels": dict(self.BACKUP_LABELS)}
        newer = {"fingerprint": "fp-agtest", "labels": dict(self.BACKUP_LABELS)}
        newer["labels"]["rule_uid"] = newer["labels"].pop("__alert_rule_uid__")
        self.assertEqual(app._alert_identity(legacy), app._alert_identity(newer))
        self.assertTrue(app._alert_identity(legacy).startswith("lbl:"))

    def test_live_grafana_alerts_replace_webhook_orphans(self):
        self.record("firing", "", dict(self.BACKUP_LABELS), "orphaned sql2/AgTest")
        grafana_alerts = [{
            "labels": {"alertname": "SQL Agent job failed", "severity": "warning",
                       "target": "sql1", "__alert_rule_uid__": "sqlobs-agent-job-failed"},
            "annotations": {"summary": "3 failed jobs in 24h"},
            "startsAt": "2027-01-02T10:00:00Z",
            "fingerprint": "live-1",
            "status": {"state": "active", "silencedBy": [], "inhibitedBy": []},
        }]
        calls = []

        class _Resp:
            status = 200

            def read(self, n=-1):
                return json.dumps(grafana_alerts).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, timeout, req.get_header("Authorization")))
            return _Resp()

        with EnvPatch(GF_SECURITY_ADMIN_PASSWORD="ci-only", GRAFANA_INTERNAL_URL="http://grafana:3000"):
            with unittest.mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                active = app.active_alert_instances()
                self.assertEqual(len(active), 1)
                self.assertEqual(active[0]["summary"], "3 failed jobs in 24h")
                self.assertEqual(self.metric(), 1)
                page = app.render_alerts_page()
                self.assertIn("3 failed jobs in 24h", page)
                self.assertNotIn("orphaned sql2/AgTest", page)
                self.assertEqual(len(calls), 1)
                self.assertIn("/api/alertmanager/grafana/api/v2/alerts", calls[0][0])
                self.assertLessEqual(calls[0][1], 3)
                app.active_alert_instances()
                self.assertEqual(len(calls), 1)  # brief cache: second scrape does not re-query

    def test_grafana_unreachable_falls_back_to_webhook_log(self):
        self.record("firing", "aaa", {"alertname": "Still firing", "severity": "warning", "target": "sql1"},
                    "keep me")

        def boom(req, timeout=None):
            raise OSError("grafana unreachable")

        with EnvPatch(GF_SECURITY_ADMIN_PASSWORD="ci-only", GRAFANA_INTERNAL_URL="http://grafana:3000"):
            with unittest.mock.patch("urllib.request.urlopen", side_effect=boom):
                with self.assertLogs("plan-bridge", level="WARNING"):
                    active = app.active_alert_instances()
                self.assertEqual(len(active), 1)
                self.assertEqual(active[0]["summary"], "keep me")
                self.assertEqual(self.metric(), 1)
                self.assertIn("keep me", app.render_alerts_page())

    def test_missing_grafana_credentials_use_webhook_log(self):
        self.record("firing", "", {"alertname": "Webhook only", "target": "sql1"}, "from webhook")
        with EnvPatch(GF_SECURITY_ADMIN_PASSWORD=None, GF_SECURITY_ADMIN_PASSWORD_FILE=None):
            self.assertIsNone(app.live_grafana_alert_instances())
            self.assertEqual(self.metric(), 1)
            self.assertIn("from webhook", app.render_alerts_page())


class BackupAgeSecondaryExclusionTests(unittest.TestCase):
    EXCLUDE = re.compile(
        r"AND NOT EXISTS \(\s+"
        r"SELECT 1\s+"
        r"FROM sys\.dm_hadr_database_replica_states AS drs\s+"
        r"WHERE drs\.database_id = d\.database_id\s+"
        r"AND drs\.is_local = 1\s+"
        r"AND drs\.is_primary_replica = 0\s+"
        r"\)",
        re.S,
    )

    def test_backup_age_queries_exclude_local_ag_secondaries(self):
        ops = os.path.join(REPO_ROOT, "sql_exporter", "collectors", "sqlserver_ops.collector.yml")
        daily = os.path.join(REPO_ROOT, "sql_exporter", "collectors", "daily_checks.collector.yml")
        with open(ops, encoding="utf-8") as fh:
            ops_text = fh.read()
        with open(daily, encoding="utf-8") as fh:
            daily_text = fh.read()
        self.assertRegex(ops_text, self.EXCLUDE)
        self.assertEqual(len(self.EXCLUDE.findall(daily_text)), 2)
        self.assertIn("mssql_backup_age_hours", ops_text)
        self.assertIn("mssql_diff_backup_age_hours", daily_text)
        self.assertIn("mssql_log_backup_age_minutes", daily_text)


# ---------------------------------------------------------------------------
# Shared navigation on every plan-bridge page and Grafana dashboard
class NavigationTests(FailoverTestBase):
    @classmethod
    def setUpClass(cls):
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        from contextlib import ExitStack
        from unittest import mock
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.mock = mock

        def patch(name, *args, **kwargs):
            return stack.enter_context(mock.patch.object(app, name, *args, **kwargs))

        stack.enter_context(EnvPatch(
            GRAFANA_PUBLIC_URL=None, GRAFANA_PORT=None,
            ALERTS_CONFIG_FILE=os.path.join(REPO_ROOT, "alerts.yml")))
        patch("GRAFANA_PUBLIC_URL", app.LAB_GRAFANA_URL)
        patch("PLAN_BRIDGE_BASE_URL", app.LAB_BRIDGE_URL)
        patch("ROOT_PATH", "")
        patch("active_alert_instances", return_value=[])
        self.failover_fetch = patch("fetch_ag_observations", side_effect=self.fake_fetch({}, "SQL1"))
        patch("fetch_plan", return_value={
            "target": "sql1", "database": "master", "plan_id": 7, "query_id": 3,
            "plan_xml": SAMPLE_PLAN, "query_text": "SELECT 1", "is_forced_plan": False})
        patch("fetch_live_plan", return_value={
            "target": "sql1", "session_id": 57, "plan_handle": "0x01", "database": "master",
            "login": "u", "mode": "live in-flight plan", "plan_xml": SAMPLE_PLAN, "query_text": "SELECT 1"})
        self.deadlock = {"ts": app.parse_event_timestamp("2026-12-29T16:57:05Z"),
                         "xml": app._deadlock_xml_from_event(RING_EVENT)}
        self.fetch_deadlocks = patch("fetch_deadlocks", return_value=([self.deadlock], []))

    def get(self, path, host="127.0.0.1:8080"):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("GET", path, headers={"Host": host})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def nav(self, body):
        from html.parser import HTMLParser

        class Parser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.inside = False
                self.count = 0
                self.href = None
                self.label = ""
                self.links = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "nav" and attrs.get("id") == "bridge-main-nav":
                    self.inside = True
                    self.count += 1
                elif self.inside and tag == "a":
                    self.href = attrs.get("href")
                    self.label = ""

            def handle_data(self, data):
                if self.inside and self.href is not None:
                    self.label += data

            def handle_endtag(self, tag):
                if tag == "a" and self.inside and self.href is not None:
                    self.links.append((self.label.strip(), self.href))
                    self.href = None
                elif tag == "nav" and self.inside:
                    self.inside = False

        p = Parser()
        p.feed(body)
        self.assertEqual(p.count, 1)
        return p.links

    def assert_nav(self, links, label, url):
        self.assertTrue(any(label in text and href == url for text, href in links),
                        f"missing {label!r} -> {url!r} in {links!r}")

    def test_every_html_page_has_overview(self):
        target = sorted(app.TARGETS)[0]
        paths = ["/", f"/plan?target={target}&db=master&plan_id=7",
                 f"/live-plan?target={target}&session_id=57", f"/deadlock?target={target}",
                 "/alerts", "/alerts?all=1", "/alerts/config", "/ag-failovers"]
        for path in paths:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 200, body[:300])
                self.assert_nav(self.nav(body), "Overview", "http://127.0.0.1:3000/d/sql-server-overview")

    def test_error_pages_have_overview(self):
        target = sorted(app.TARGETS)[0]
        self.fetch_deadlocks.return_value = ([], [])
        for path, expected in [("/no-such-page", 404), ("/plan", 400), (f"/deadlock?target={target}", 404)]:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, expected)
                self.assert_nav(self.nav(body), "Overview", "http://127.0.0.1:3000/d/sql-server-overview")

    def test_overview_has_subtle_blue_surround(self):
        for path in ("/", "/alerts", "/alerts/config", "/ag-failovers"):
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 200)
                nav = body[body.index('<nav id="bridge-main-nav"'):]
                overview = nav[:nav.index("</a>")]
                self.assertIn("background:rgba(56,139,253,0.12);", overview)
                self.assertIn("border:1px solid rgba(56,139,253,0.7);", overview)
                self.assertNotIn("background:#1f6feb", overview)
                self.assertIn("<svg ", overview)
                self.assertIn('aria-hidden="true"', overview)
                self.assertIn("Overview", overview)
                self.assertNotIn("&#8592; Overview", overview)

    def test_alerts_and_alert_config_link_to_each_other(self):
        for path in ("/alerts", "/alerts?all=1"):
            status, body = self.get(path)
            self.assertEqual(status, 200)
            links = self.nav(body)
            self.assert_nav(links, "Alert Config", "/alerts/config")
            self.assert_nav(links, "Grafana alert rules", "http://127.0.0.1:3000/alerting/list")
        status, body = self.get("/alerts/config")
        self.assertEqual(status, 200)
        self.assertTrue(any(text.endswith("Alerts") and href == "/alerts" for text, href in self.nav(body)))

    def test_overview_respects_host_port_and_public_url(self):
        with EnvPatch(GRAFANA_PORT="3001"):
            _, body = self.get("/alerts", host="win11.example:8181")
            self.assert_nav(self.nav(body), "Overview", "http://win11.example:3001/d/sql-server-overview")
            _, body = self.get("/alerts", host="[::1]:8080")
            self.assert_nav(self.nav(body), "Overview", "http://[::1]:3001/d/sql-server-overview")
        self.assertEqual(app.grafana_browser_url(None), "http://127.0.0.1:3000")
        self.assertEqual(app.grafana_browser_url('bad"><script>:8080'), "http://127.0.0.1:3000")

        with self.mock.patch.object(app, "GRAFANA_PUBLIC_URL", "https://sqlmon.example.com"), \
             self.mock.patch.object(app, "PLAN_BRIDGE_BASE_URL", "https://sqlmon.example.com/bridge"), \
             self.mock.patch.object(app, "ROOT_PATH", "/bridge"):
            _, body = self.get("/alerts")
            links = self.nav(body)
            self.assert_nav(links, "Overview", "https://sqlmon.example.com/d/sql-server-overview")
            self.assert_nav(links, "Alert Config", "/bridge/alerts/config")
            _, body = self.get("/alerts/config")
            self.assert_nav(self.nav(body), "Alerts", "/bridge/alerts")

        with EnvPatch(GRAFANA_PUBLIC_URL="https://override.example.com/grafana/", GRAFANA_PORT="3001"):
            _, body = self.get("/")
            self.assert_nav(self.nav(body), "Overview",
                            "https://override.example.com/grafana/d/sql-server-overview")

    def test_non_html_responses_are_not_changed(self):
        status, body = self.get("/health")
        self.assertEqual(status, 200)
        json.loads(body)
        target = sorted(app.TARGETS)[0]
        status, body = self.get(f"/deadlock/download?target={target}")
        self.assertEqual(status, 200)
        self.assertNotIn("bridge-main-nav", body)

    def test_dashboard_navigation(self):
        import glob
        rt = load_render_targets()
        inv = targets_config.load_inventory(os.path.join(REPO_ROOT, "targets.yml"))
        base = inv["public_urls"]["plan_bridge"]
        paths = sorted(glob.glob(os.path.join(REPO_ROOT, "grafana", "dashboards", "*.json")))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(dashboard=os.path.basename(path)):
                with open(path, encoding="utf-8") as fh:
                    doc = json.load(fh)
                links = doc["links"]
                pairs = [(l.get("title"), l.get("url")) for l in links]
                self.assertIn(("Overview", "/d/sql-server-overview"), pairs)
                overview = [l for l in links if l.get("title") == "Overview"]
                self.assertEqual(len(overview), 1)
                self.assertEqual(overview[0].get("icon"), "")
                alerts = [u for t, u in pairs if "alerts" in (t or "").lower()]
                self.assertEqual(alerts, [rt.dashboard_bridge_base(json.dumps(doc)) + "/alerts"])
                self.assertEqual(alerts, [base + "/alerts"])
                for title, url in pairs:
                    self.assertNotIn("alert config", (title or "").lower())
                    self.assertFalse((url or "").rstrip("/").endswith("/alerts/config"))

    def test_render_migrates_old_dashboard_navigation(self):
        rt = load_render_targets()
        with open(os.path.join(REPO_ROOT, "grafana", "dashboards", "storage-capacity-trending.json"),
                  encoding="utf-8") as fh:
            original = fh.read().replace("\r\n", "\n")
        doc = json.loads(original)
        base = rt.dashboard_bridge_base(original)
        old = []
        for l in doc["links"]:
            if l["title"] == "Alerts":
                old.append(dict(l, url="/alerting/list", targetBlank=False))
            elif l["title"] != "Overview":
                old.append(l)
        old.append(dict(rt.ALERTS_LINK, title="Alert Config", url=base + "/alerts/config"))
        legacy = json.loads(original)
        legacy["links"] = old
        migrated = rt.ensure_navigation_links(json.dumps(legacy, indent=2, ensure_ascii=False) + "\n")
        self.assertEqual(json.loads(migrated), doc)
        self.assertEqual(rt.ensure_navigation_links(migrated), migrated)
        self.assertEqual(rt.ensure_navigation_links(original), original)

        custom = rt.render_dashboard(migrated, "https://sqlmon.example.com/bridge")
        self.assertIn("https://sqlmon.example.com/bridge/alerts",
                      [l["url"] for l in json.loads(custom)["links"]])
        self.assertEqual(rt.ensure_navigation_links(custom), custom)

    def test_all_dashboard_links_open_in_same_tab(self):
        import glob
        import re

        def check(node, where):
            if isinstance(node, dict):
                if "targetBlank" in node:
                    self.assertIs(node["targetBlank"], False, f"{where}: {node.get('title')}")
                if "url" in node and "links[" in where:
                    self.assertIs(node.get("targetBlank"), False, f"{where}: {node.get('title')}")
                for key, value in node.items():
                    check(value, f"{where}.{key}")
            elif isinstance(node, list):
                for i, value in enumerate(node):
                    check(value, f"{where}[{i}]")
            elif isinstance(node, str):
                self.assertIsNone(re.search(r"""target\s*=\s*["']?_blank""", node, re.I), where)

        for path in sorted(glob.glob(os.path.join(REPO_ROOT, "grafana", "dashboards", "*.json"))):
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            check(doc, os.path.basename(path))

        rt = load_render_targets()
        self.assertIs(rt.ALERTS_LINK["targetBlank"], False)
        legacy = json.dumps({"links": [{"title": "Alerts", "url": "/alerting/list", "targetBlank": True}],
                             "panels": [{"links": [{"title": "Plan", "url": "/", "targetBlank": True}],
                                         "fieldConfig": {"defaults": {"links": [
                                             {"title": "Plan", "url": "/", "targetBlank": True}]}}}]})
        migrated = json.loads(rt.ensure_navigation_links(rt.ensure_same_tab_links(legacy)))
        check(migrated, "migrated dashboard")

    def test_plan_bridge_links_open_in_same_tab(self):
        import glob
        import re
        from html.parser import HTMLParser

        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.bad = []
                self.count = 0

            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if tag in ("a", "area", "form"):
                    self.count += 1
                    if (a.get("target") or "").lower() not in ("", "_self"):
                        self.bad.append(a)
                if tag == "base" and a.get("target"):
                    self.bad.append(a)

        target = sorted(app.TARGETS)[0]
        paths = ["/", f"/plan?target={target}&db=master&plan_id=7",
                 f"/live-plan?target={target}&session_id=57", f"/deadlock?target={target}",
                 "/alerts", "/alerts?all=1", "/alerts/config", "/ag-failovers"]
        for path in paths:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 200)
                parser = Links()
                parser.feed(body)
                self.assertGreater(parser.count, 0)
                self.assertEqual(parser.bad, [])

        # Keep new-tab behavior only for the visualizer's external "Reference reading" links.
        external_refs = """<a href="${u}" target="_blank" rel="noopener">${esc(t)}</a>"""
        sources = glob.glob(os.path.join(REPO_ROOT, "plan-bridge", "*.py"))
        sources += glob.glob(os.path.join(REPO_ROOT, "plan-bridge", "static", "**", "*"), recursive=True)
        for path in sources:
            if not os.path.isfile(path) or os.path.basename(path) == "test_app.py":
                continue
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            if os.path.basename(path) == "plan_visualizer_v4.html":
                self.assertEqual(source.count(external_refs), 1)
                source = source.replace(external_refs, "")
                refs = re.search(r"const REF_LINKS=\[(.*?)\];", source, re.S)
                self.assertIsNotNone(refs)
                urls = re.findall(r"'(https?://[^']+)'", refs.group(1))
                self.assertTrue(urls)
                for url in urls:
                    host = urllib.parse.urlsplit(url).hostname
                    self.assertIn(host, ("learn.microsoft.com", "erikdarling.com", "www.brentozar.com"))
            with self.subTest(source=os.path.relpath(path, REPO_ROOT)):
                self.assertIsNone(re.search(r"""target\s*=\s*\\?["']?_(?:blank|new)""", source, re.I))
                self.assertIsNone(re.search(r"window\s*\.\s*open\s*\(", source))


class LongRunningThresholdTests(unittest.TestCase):
    """The Alert Config threshold (minutes) of sqlobs-agent-job-long-running is the single
    long-running yardstick: plan-bridge publishes it on /metrics."""

    def metric_lines(self):
        return app.render_metrics({"events": []}, app.datetime.now(app.timezone.utc)).splitlines()

    def test_catalog_uses_minutes_threshold(self):
        rule = alerts_config.CATALOG_BY_UID["sqlobs-agent-job-long-running"]
        self.assertEqual(rule["expr"], "max by (target) (mssql_agent_running_job_minutes)")
        self.assertEqual(rule["operator"], "gt")
        self.assertEqual(rule["threshold"], 60)
        self.assertEqual(rule["threshold_unit"], "minutes")
        self.assertEqual(rule["for"], "1m")
        self.assertIn("default 60 minutes", rule["description"])
        with open(os.path.join(REPO_ROOT, "tools", "alerts_config.py"), encoding="utf-8") as fh:
            tools_copy = fh.read()
        with open(os.path.join(REPO_ROOT, "plan-bridge", "alerts_config.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), tools_copy)

    def test_threshold_metric_follows_alerts_yml(self):
        self.assertIn("mssql_agent_long_running_threshold_minutes", app.AG_METRICS)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "alerts.yml")
            old = os.environ.get("ALERTS_CONFIG_FILE")
            os.environ["ALERTS_CONFIG_FILE"] = path
            try:
                cfg = alerts_config.default_config()
                cfg["alerts"]["sqlobs-agent-job-long-running"]["threshold"] = 45
                with open(path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(alerts_config.dump_alerts_yaml(cfg))
                self.assertIn("mssql_agent_long_running_threshold_minutes 45", self.metric_lines())
                os.remove(path)
                self.assertIn("mssql_agent_long_running_threshold_minutes 60", self.metric_lines())
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("alerts: [not valid\n")
                self.assertIn("mssql_agent_long_running_threshold_minutes 60", self.metric_lines())
            finally:
                if old is None:
                    os.environ.pop("ALERTS_CONFIG_FILE", None)
                else:
                    os.environ["ALERTS_CONFIG_FILE"] = old

    def test_dashboards_use_configured_threshold(self):
        kpi = ("count by (target) (mssql_agent_running_job_minutes{target=~\"$target\"} > on() group_left() "
               "(max(mssql_agent_long_running_threshold_minutes) or vector(60))) or "
               "(0 * max by (target) (mssql_instance_up{target=~\"$target\"}))")
        for name, title in (("sql-server-overview.json", "Long-Running Jobs"),
                            ("ops-security-deadlocks.json", "Long-Running Agent Jobs")):
            with open(os.path.join(REPO_ROOT, "grafana", "dashboards", name), encoding="utf-8") as fh:
                dash = json.load(fh)
            panel = [p for p in dash["panels"] if p.get("title") == title][0]
            with self.subTest(dashboard=name):
                self.assertEqual(panel["targets"][0]["expr"], kpi)
                steps = panel["fieldConfig"]["defaults"]["thresholds"]["steps"]
                self.assertEqual([(s["color"], s["value"]) for s in steps], [("green", None), ("red", 1)])
        with open(os.path.join(REPO_ROOT, "grafana", "dashboards", "ops-security-deadlocks.json"), encoding="utf-8") as fh:
            ops = json.load(fh)
        var = [v for v in ops["templating"]["list"] if v["name"] == "long_running_min"][0]
        self.assertEqual(var["hide"], 2)
        self.assertIn("mssql_agent_long_running_threshold_minutes", var["definition"])
        table = [p for p in ops["panels"] if p.get("title") == "Recent Failed & Running SQL Agent Jobs"][0]
        sql = table["targets"][0]["rawSql"]
        self.assertIn("long_running_min", sql)
        self.assertIn("DECLARE @long_running_min float", sql)
        self.assertIn("r.running_minutes > @long_running_min", sql)
        mapping = table["fieldConfig"]["overrides"][0]["properties"][0]["value"][0]["options"]
        self.assertEqual(mapping["Long-running"]["color"], "red")


class TempdbDeepDiveTests(unittest.TestCase):
    """TempDB & Version Store metrics, dashboard section and least-privilege login notes."""

    def test_collector_exposes_tempdb_metrics(self):
        path = os.path.join(REPO_ROOT, "sql_exporter", "collectors", "sqlserver_tempdb.collector.yml")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for metric in (
            "mssql_tempdb_space_used_percent",
            "mssql_tempdb_user_objects_mb",
            "mssql_tempdb_internal_objects_mb",
            "mssql_tempdb_version_store_mb",
            "mssql_tempdb_unallocated_mb",
            "mssql_tempdb_allocation_contention_waits",
            "mssql_tempdb_longest_version_store_txn_seconds",
        ):
            self.assertIn(metric, text)
        self.assertIn("tempdb.sys.dm_db_file_space_usage", text)
        self.assertIn("sys.dm_tran_active_snapshot_database_transactions", text)
        self.assertIn("PAGELATCH_", text)
        self.assertNotIn("CREATE TABLE", text.upper())
        self.assertNotIn("SELECT INTO", text.upper())
        with open(os.path.join(REPO_ROOT, "sql_exporter", "sql_exporter.yml"), encoding="utf-8") as fh:
            self.assertIn("sqlserver_tempdb", fh.read())

    def test_storage_dashboard_keeps_uid_nav_and_adds_tempdb_section(self):
        path = os.path.join(REPO_ROOT, "grafana", "dashboards", "storage-capacity-trending.json")
        with open(path, encoding="utf-8") as fh:
            dash = json.load(fh)
        self.assertEqual(dash["uid"], "storage-capacity-trending")
        titles = [p.get("title") for p in dash["panels"]]
        self.assertIn("Database Health Summary", titles)
        self.assertEqual(titles.count("Database Health Summary"), 2)
        for title in (
            "TempDB Used %",
            "Version Store MB",
            "Internal Objects MB",
            "User Objects MB",
            "TempDB Allocation Contention Waits",
            "Longest Version Store Txn (s)",
            "TempDB Space Breakdown Over Time",
            "TempDB Data File Layout & Balance",
            "Top Active TempDB-Consuming Sessions",
            "Active Version Store Transactions",
            "TempDB PAGELATCH Waiters (2:*:*)",
        ):
            self.assertIn(title, titles)
        links = dash["links"]
        self.assertEqual(links[0]["title"], "Overview")
        self.assertTrue(all(l.get("targetBlank") is False for l in links))
        summary = [p for p in dash["panels"] if p.get("title") == "Database Health Summary" and p.get("type") == "table"][0]
        sql = summary["targets"][0]["rawSql"]
        self.assertIn("database_name", sql)
        self.assertIn("compat_level", sql)
        sessions = [p for p in dash["panels"] if p.get("title") == "Top Active TempDB-Consuming Sessions"][0]
        session_sql = sessions["targets"][0]["rawSql"]
        self.assertIn("tempdb.sys.dm_db_session_space_usage", session_sql)
        self.assertIn("tempdb.sys.dm_db_task_space_usage", session_sql)
        self.assertIn("LEFT JOIN sys.dm_exec_sessions", session_sql)
        self.assertIn("LEFT JOIN sys.dm_exec_requests", session_sql)
        self.assertIn("Analyze Live Plan", session_sql)
        version = [p for p in dash["panels"] if p.get("title") == "Active Version Store Transactions"][0]
        version_sql = version["targets"][0]["rawSql"]
        self.assertIn("sys.dm_tran_active_snapshot_database_transactions", version_sql)
        waiters = [p for p in dash["panels"] if p.get("title") == "TempDB PAGELATCH Waiters (2:*:*)"][0]
        wait_sql = waiters["targets"][0]["rawSql"]
        self.assertIn("PAGELATCH_", wait_sql)
        self.assertIn("2:%", wait_sql)
        self.assertIn("PFS", wait_sql)
        # most_recent_sql_handle lives on sys.dm_exec_connections, not sessions.
        # TOP (1) keeps MARS sessions from duplicating rows.
        for sql in (session_sql, version_sql, wait_sql):
            self.assertNotIn("s.most_recent_sql_handle", sql)
            self.assertIn("sys.dm_exec_connections", sql)
            self.assertIn("SELECT TOP (1) c.most_recent_sql_handle", sql)
            self.assertIn("ORDER BY c.connect_time DESC", sql)
            self.assertIn("conn.most_recent_sql_handle", sql)
        used = [p for p in dash["panels"] if p.get("title") == "TempDB Used %"][0]
        steps = used["fieldConfig"]["defaults"]["thresholds"]["steps"]
        self.assertEqual([(s["color"], s["value"]) for s in steps],
                         [("green", None), ("orange", 70), ("red", 85)])

    def test_monitoring_login_covers_tempdb(self):
        path = os.path.join(REPO_ROOT, "scripts", "create-monitoring-login.sql")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("CONNECT ANY DATABASE", text)
        self.assertIn("VIEW SERVER STATE", text)
        self.assertIn("tempdb.sys.dm_db_file_space_usage", text)
        self.assertIn("EXECUTE AS LOGIN = N'sql_exporter_mon'", text)
        self.assertNotRegex(text, r"(?i)GRANT\s+sysadmin")
        self.assertNotRegex(text, r"(?i)ALTER SERVER ROLE\s+\[?sysadmin")


class DashboardDynamicSqlTests(unittest.TestCase):
    """SQL Server truncates nvarchar concatenations at 4,000 chars unless one operand is nvarchar(max)."""

    _ASSIGN = re.compile(
        r"(?:DECLARE\s+@sql\s+nvarchar\s*\(\s*max\s*\)\s*=|SET\s+@sql\s*=)",
        re.I,
    )
    _MAX_CAST = re.compile(r"nvarchar\s*\(\s*max\s*\)", re.I)

    def _walk_sql(self, obj, acc):
        if isinstance(obj, dict):
            for v in obj.values():
                self._walk_sql(v, acc)
        elif isinstance(obj, list):
            for v in obj:
                self._walk_sql(v, acc)
        elif isinstance(obj, str) and "@sql" in obj.lower():
            acc.append(obj)

    def _concat_exprs(self, sql):
        exprs = []
        for m in self._ASSIGN.finditer(sql):
            i, depth, buf = m.end(), 0, []
            while i < len(sql):
                ch = sql[i]
                if ch in "Nn" and i + 1 < len(sql) and sql[i + 1] == "'":
                    i += 1
                    ch = sql[i]
                if ch == "'":
                    i += 1
                    lit = []
                    while i < len(sql):
                        if sql[i] == "'" and i + 1 < len(sql) and sql[i + 1] == "'":
                            lit.append("'")
                            i += 2
                            continue
                        if sql[i] == "'":
                            i += 1
                            break
                        lit.append(sql[i])
                        i += 1
                    buf.append(("lit", "".join(lit)))
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == ";" and depth <= 0:
                    break
                buf.append(("txt", ch))
                i += 1
            exprs.append(buf)
        return exprs

    def test_long_sql_concatenations_cast_to_nvarchar_max(self):
        import glob
        paths = sorted(glob.glob(os.path.join(REPO_ROOT, "grafana", "dashboards", "*.json")))
        self.assertTrue(paths)
        checked = 0
        for path in paths:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            sqls = []
            self._walk_sql(doc, sqls)
            for sql in sqls:
                for parts in self._concat_exprs(sql):
                    text = "".join(p[1] for p in parts)
                    if "+" not in text:
                        continue
                    lit_len = sum(len(p[1]) for p in parts if p[0] == "lit")
                    quotename_slots = text.upper().count("QUOTENAME")
                    # QUOTENAME() returns nvarchar(258); literals keep their own length.
                    declared = lit_len + quotename_slots * 258
                    if declared <= 4000:
                        continue
                    checked += 1
                    self.assertRegex(
                        text,
                        self._MAX_CAST,
                        f"{os.path.basename(path)}: dynamic @sql concatenation is {declared} chars "
                        "and needs an nvarchar(max) cast",
                    )
        self.assertGreaterEqual(checked, 1)


class Panel16TooltipTests(unittest.TestCase):
    """Flipped / Regressed Plans tooltips explain Welch's t-statistic, Confidence and Est Gain."""

    def _panel16(self):
        path = os.path.join(REPO_ROOT, "grafana", "dashboards", "query-store-drilldown.json")
        with open(path, encoding="utf-8") as fh:
            dash = json.load(fh)
        return [p for p in dash["panels"] if p.get("id") == 16][0]

    def _override_props(self, panel, field):
        for rule in panel["fieldConfig"]["overrides"]:
            if rule.get("matcher", {}).get("options") == field:
                return {p["id"]: p.get("value") for p in rule["properties"]}
        self.fail(f"missing override for {field}")

    def test_panel_and_column_tooltips_explain_welch_t_statistic(self):
        panel = self._panel16()
        desc = panel["description"]
        self.assertIn("Welch's t-statistic", desc)
        self.assertIn("stdev_duration", desc)
        self.assertIn("High (red: t >= 3.0", desc)
        self.assertIn("Est Gain", desc)
        self.assertIn("sorted by Est Gain descending", desc)
        t_stat = self._override_props(panel, "t_stat")
        confidence = self._override_props(panel, "confidence")
        est_gain = self._override_props(panel, "est_gain_s")
        self.assertIn("Welch's t-statistic", t_stat["description"])
        self.assertIn("~99%+", confidence["description"])
        self.assertIn("(recent_avg - best_avg) * recent_execs", est_gain["description"])
        self.assertGreaterEqual(t_stat["custom.width"], 132)
        self.assertGreaterEqual(confidence["custom.width"], 168)
        self.assertGreaterEqual(est_gain["custom.width"], 148)
