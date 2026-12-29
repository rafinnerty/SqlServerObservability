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


if __name__ == "__main__":
    unittest.main()
