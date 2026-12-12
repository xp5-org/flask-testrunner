"""Process cleanup check through a whole run: runhelper._execute -> test_runner.run_testfile -> report.sqlite.

The process snapshots are mocked: the after snapshot holds one process the before one lacks, a child of this runner.
A temp testlist with fake step functions runs against a temp report DB and reports dir, so the list view status
is read back the way the UI reads it (dbhelper rollups)."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import appstate
import buildhelper
import apphelpers
import dbhelper
import storagepaths
import dispatchhelper
import proccheck
import resultstore
import runhelper
import test_runner

TESTLIST = '''import sys
from apphelpers import register_testfile
CONFIG = {"steps": %s}
register_testfile(id="pcfake", types=["unit"], system="proccheck")(sys.modules[__name__])
'''

INIT = {"pid": 1, "ppid": 0, "start": "t0", "rss_kb": 1, "cmd": "/sbin/init"}
RUNNER = {"pid": os.getpid(), "ppid": 1, "start": "t0", "rss_kb": 1, "cmd": "python3 app.py"}
LEAK = {"pid": 424242, "ppid": os.getpid(), "start": "t1", "rss_kb": 2048, "cmd": "qemu-system-i386 -leftover"}


def snap(*procs):
    return {f"{p['pid']}@{p['start']}": dict(p) for p in procs}


def fake_ok(context=None, config=None):
    return True, "ok"


def fake_fail(context=None, config=None):
    return False, "step failed on purpose"


class RunWithProcessCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="proccheck_run_")
        self.reports = os.path.join(self.tmp, "reports")
        os.makedirs(self.reports)
        self.saved_registry = dict(apphelpers.testfile_registry)
        self.saved_db = dbhelper.db.DB_PATH
        dbhelper.db.DB_PATH = os.path.join(self.tmp, "report.sqlite")
        dbhelper.db._init_db()
        dbhelper.db._host_columns_ok = False
        conn = sqlite3.connect(dbhelper.db.DB_PATH)
        dbhelper.db._ensure_report_host_columns(conn)
        conn.commit()
        conn.close()
        buildhelper._schema_ready = False
        buildhelper.ensure_schema()
        self.errors = []
        dispatch = {"fake_ok": fake_ok, "fake_fail": fake_fail}
        self.patches = [
            # the query cache stamps on the module-level path
            mock.patch.object(dbhelper, "DB_PATH", dbhelper.db.DB_PATH),
            mock.patch.dict(storagepaths._overrides, {"testlistruns": self.reports, "reports_scratch": self.reports}),
            mock.patch.object(test_runner, "TESTSRC_ROOT", self.tmp),
            mock.patch.object(test_runner, "reload_tests", lambda *a, **k: None),
            mock.patch.object(test_runner, "refresh_for_run", lambda *a, **k: None),
            mock.patch.object(dispatchhelper, "load_step_dispatch", lambda *a, **k: dispatch),
            mock.patch.object(runhelper.errorlog, "log", lambda *a, **k: self.errors.append((a, k))),
            mock.patch.object(proccheck, "SETTLE_CAP", 0),
            mock.patch.object(proccheck, "memory", lambda: "Mem: mocked"),
            mock.patch.object(proccheck, "processes",
                              side_effect=[snap(INIT, RUNNER), snap(INIT, RUNNER, LEAK)]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        dbhelper.db.DB_PATH = self.saved_db
        dbhelper.db._host_columns_ok = False
        buildhelper._schema_ready = False
        apphelpers.testfile_registry.clear()
        apphelpers.testfile_registry.update(self.saved_registry)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_list(self, steps, mode):
        path = os.path.join(self.tmp, "__testlist__pcfake.py")
        with open(path, "w") as f:
            f.write(TESTLIST % json.dumps(steps))
        apphelpers.testfile_registry["__testlist__pcfake"] = {
            "id": "pcfake", "system": "proccheck", "types": {"unit": "__testlist__pcfake"}, "__full_path__": path}
        run_id = f"pcrun_{mode}_{len(steps)}"
        appstate.run_registry.create(run_id, "__testlist__pcfake")
        appstate.active_runs.begin(run_id, "__testlist__pcfake")
        notes = []
        with mock.patch.object(proccheck, "mode", return_value=mode), \
                mock.patch.object(proccheck, "create_task_note",
                                  side_effect=lambda diff, test_id, scope=None: notes.append((diff, scope)) or "n1"):
            status = runhelper._execute("__testlist__pcfake", run_id, {"interactive": False})
        crashed = [k.get("traceback") or a for a, k in self.errors if a[0] != "step_fail"]
        self.assertEqual(crashed, [], "the run crashed instead of finishing")
        return run_id, status, notes

    def report(self, run_id):
        conn = sqlite3.connect(dbhelper.db.DB_PATH)
        try:
            rid = conn.execute("SELECT report_id FROM ingested_run WHERE run_id = ?", (run_id,)).fetchone()[0]
        finally:
            conn.close()
        return rid, dbhelper.db.get_report_json(rid)

    def list_view(self):
        """Status the container test list shows and the status the results/report list rolls up."""
        named = [r for r in dbhelper.db.get_latest_namedteststatus("pcfake") if r["test_id"] == "__testlist__pcfake"]
        rolled = dbhelper.db.get_results_since(0, test_ids=("__testlist__pcfake",), status="ALL")
        return named[0]["status"], rolled[0]["status"]

    def test_new_process_is_caught_and_run_goes_warn(self):
        run_id, status, notes = self.run_list([{"action": "fake_ok", "title": "one"},
                                                {"action": "fake_ok", "title": "two"}], "task")
        with open(os.path.join(self.reports, run_id, proccheck.FILE_NAME)) as f:
            diff = json.load(f)
        self.assertEqual([p["pid"] for p in diff["leftover"]], [LEAK["pid"]])
        self.assertEqual(diff["memory"], {"before": "Mem: mocked", "after": "Mem: mocked"})

        _, rep = self.report(run_id)
        steps = [(r["name"], r["status"]) for r in rep["results"]]
        self.assertEqual([s for _, s in steps], ["PASS", "PASS", "WARN"])
        self.assertIn("process_cleanup", steps[-1][0])
        self.assertIn("qemu-system-i386 -leftover", rep["results"][-1]["output"])
        self.assertIn("/api/v1/notes/n1", rep["results"][-1]["output"])
        self.assertEqual(rep["status"], "WARN")
        self.assertEqual(self.list_view(), ("WARN", "WARN"))
        # a WARN does not fail the run
        self.assertEqual(status, "done")
        self.assertEqual(appstate.run_registry.get(run_id)["status"], "done")
        # task mode: one note, on the test's container
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][1], "pcfake--proccheck")

    def test_diff_mode_stores_diff_but_status_stays_pass(self):
        run_id, status, notes = self.run_list([{"action": "fake_ok", "title": "one"}], "diff")
        self.assertTrue(os.path.exists(os.path.join(self.reports, run_id, proccheck.FILE_NAME)))
        _, rep = self.report(run_id)
        self.assertEqual([r["status"] for r in rep["results"]], ["PASS"])
        self.assertEqual(self.list_view(), ("PASS", "PASS"))
        self.assertEqual(notes, [])

    def test_fail_before_final_step_keeps_fail_and_adds_remark(self):
        run_id, status, notes = self.run_list([{"action": "fake_ok", "title": "one"},
                                                {"action": "fake_fail", "title": "two"},
                                                {"action": "fake_ok", "title": "three"}], "warn")
        _, rep = self.report(run_id)
        steps = [(r["name"], r["status"]) for r in rep["results"]]
        # the remark is one extra row after every step; the FAIL step's row is untouched
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[:2], [(steps[0][0], "PASS"), (steps[1][0], "FAIL")])
        self.assertIn("two", steps[1][0])
        self.assertIn("three", steps[2][0])
        self.assertEqual(steps[3][1], "WARN")
        self.assertIn("process_cleanup", steps[3][0])
        self.assertIn("qemu-system-i386 -leftover", rep["results"][3]["output"])
        self.assertEqual(rep["results"][1]["output"], "step failed on purpose")
        # list view: the FAIL wins over the remark's WARN
        self.assertEqual(rep["status"], "FAIL")
        self.assertEqual(self.list_view(), ("FAIL", "FAIL"))
        # the run's error names the failed step, not the process remark
        self.assertEqual(status, "error")
        err = appstate.run_registry.get(run_id).get("error") or ""
        self.assertIn("step failed on purpose", err)
        self.assertNotIn("process", err.lower())


if __name__ == "__main__":
    unittest.main()
