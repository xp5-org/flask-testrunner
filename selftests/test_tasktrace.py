"""Task trace recording, folding, cookie attach and api-vs-ui compare (python3 -m unittest test_tasktrace).
Uses a bare Flask app with two stand-in routes and a throwaway trace root."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import os
import shutil
import tempfile
import unittest
from unittest import mock

from flask import Flask, jsonify, request

import tasktrace


def _app():
    app = Flask(__name__)
    tasktrace.init_app(app)

    @app.route("/api/v1/tests/<path:test_id>", methods=["GET", "PUT"])
    def _test(test_id):
        return jsonify({"data": {"test_id": test_id}})

    @app.route("/api/v1/runs", methods=["POST"])
    def _runs():
        return jsonify({"data": {"run_id": "r1", "echo": request.get_json()}})

    return app


class TaskTraceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = mock.patch.object(tasktrace, "TRACE_ROOT", self.tmp)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp)
        tasktrace._last.clear()
        tasktrace._seq.clear()
        self.c = _app().test_client()

    def _new(self, **kw):
        r = self.c.post("/api/v1/traces", json={"title": "Make new testlist", **kw})
        self.assertEqual(r.status_code, 201)
        return r.get_json()["data"]["id"]

    def test_records_routes_bodies_and_folds_polls(self):
        tid = self._new(prompt="make new testlist")
        h = {tasktrace.HEADER: tid}
        for _ in range(3):
            self.c.get("/api/v1/tests/a.b", headers=h)
        self.c.post("/api/v1/runs", json={"test": "a.b", "token": "s3cret"}, headers=h)
        self.c.get("/api/v1/tests/untraced")
        rows = tasktrace.calls(tid)
        self.assertEqual([(r["method"], r["route"], r["count"]) for r in rows],
                         [("GET", "/api/v1/tests/<path:test_id>", 3), ("POST", "/api/v1/runs", 1)])
        self.assertEqual(rows[1]["body"]["token"], "REDACTED")
        self.assertEqual(rows[1]["ids"]["run_id"], "r1")
        with open(os.path.join(self.tmp, tid, f"calls.{tasktrace._host()}.jsonl")) as f:
            self.assertNotIn("s3cret", f.read())

    def test_cookie_attach_and_compare(self):
        api = self._new()
        h = {tasktrace.HEADER: api}
        self.c.put("/api/v1/tests/a.b", json={}, headers=h)
        self.c.post("/api/v1/runs", json={"test": "a.b"}, headers=h)
        ui = self.c.post("/api/v1/traces", json={"title": "Make new testlist", "kind": "ui", "of": api}
                         ).get_json()["data"]["id"]
        self.assertTrue(ui.endswith("_ui"))
        self.c.get(f"/api/v1/traces/{ui}/attach?next=/")
        self.c.put("/api/v1/tests/a.b", json={})
        rows = tasktrace.calls(ui)
        self.assertEqual(rows[0]["client"], "browser")
        cmp = self.c.get(f"/api/v1/traces/compare?api={api}&ui={ui}").get_json()["data"]
        self.assertFalse(cmp["parity"])
        self.assertEqual([s["match"] for s in cmp["steps"]], ["ok", "missing"])
        self.c.post("/api/v1/runs", json={"test": "a.b"})
        self.assertTrue(tasktrace.compare(api, ui)["parity"])

    def test_close_writes_markdown_and_rejects_bad_ids(self):
        tid = self._new()
        self.c.post("/api/v1/runs", json={"test": "x"}, headers={tasktrace.HEADER: tid})
        r = self.c.post(f"/api/v1/traces/{tid}/close", json={"result": "testlist x.y created"})
        self.assertEqual(r.get_json()["data"]["state"], "closed")
        with open(os.path.join(self.tmp, tid, "trace.md")) as f:
            md = f.read()
        self.assertIn("`/api/v1/runs`", md)
        self.assertEqual(self.c.get("/api/v1/traces/..%2Fetc").status_code, 404)
        self.c.get("/api/v1/tests/q", headers={tasktrace.HEADER: "../../etc"})
        self.assertEqual(len(tasktrace.list_traces()), 1)

    def test_read_only_posts_are_not_writes(self):
        self.assertFalse(tasktrace.is_write({"method": "POST", "route": "/api/v1/tests/<path:test_id>/scan-drivers"}))
        self.assertTrue(tasktrace.is_write({"method": "POST", "route": "/api/v1/tests/<path:test_id>/steps"}))
        self.assertFalse(tasktrace.is_write({"method": "GET", "route": "/api/v1/tests"}))


if __name__ == "__main__":
    unittest.main()
