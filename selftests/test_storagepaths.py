"""Write locations and their move (python3 -m unittest test_storagepaths): a legacy layout resolves to its old
places, the default move copies and verifies the databases and keeps the old copies, run folders are renamed into
reports/testlistruns, and a cross-filesystem folder move copies, verifies and keeps the old folder."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import storagepaths
import storagemove


class StorageMove(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="storagepaths_")
        self.addCleanup(shutil.rmtree, self.root, True)
        for p in (mock.patch.object(storagepaths, "APP_ROOT", self.root),
                  mock.patch.object(storagepaths, "CONFIG_FILE", os.path.join(self.root, "storage_paths.json"))):
            p.start()
            self.addCleanup(p.stop)
        storagepaths.invalidate()
        self.addCleanup(storagepaths.invalidate)
        c = sqlite3.connect(os.path.join(self.root, "report.sqlite"))
        c.execute("CREATE TABLE report (id INTEGER PRIMARY KEY, path TEXT)")
        c.executemany("INSERT INTO report (path) VALUES (?)", [(f"r{i}/x.html",) for i in range(40)])
        c.commit()
        c.close()
        sqlite3.connect(os.path.join(self.root, "archive.db")).close()
        self.runs = [f"2026120{i}_000000_host_t_{i:04x}" for i in range(4)]
        for r in self.runs:
            os.makedirs(os.path.join(self.root, "reports", r))
            with open(os.path.join(self.root, "reports", r, "x.html"), "w") as f:
                f.write(r)
        os.makedirs(os.path.join(self.root, "reports", "live"))
        with open(os.path.join(self.root, "reports", "start-qemu-q.sh"), "w") as f:
            f.write("x")
        for i in range(3):
            os.makedirs(os.path.join(self.root, "reports_archive", f"a{i}"))
            with open(os.path.join(self.root, "reports_archive", f"a{i}", "f"), "w") as f:
                f.write("a" * i)

    def rel(self, key):
        return os.path.relpath(storagepaths.path(key), self.root)

    def test_legacy_layout_then_default_move(self):
        self.assertEqual(self.rel("report_db"), "report.sqlite")
        self.assertEqual(self.rel("testlistruns"), "reports")
        self.assertEqual(self.rel("testlistrun_archives"), "reports_archive")
        self.assertEqual([p["key"] for p in storagemove.default_plan()],
                         ["report_db", "archive_db", "testlistruns", "testlistrun_archives"])
        for p in storagemove.default_plan():
            storagemove.move(p["key"], p["to"], offline=True, log=lambda m: None)
        storagepaths.invalidate()
        self.assertEqual(self.rel("report_db"), "reports/report.sqlite")
        self.assertEqual(self.rel("archive_db"), "reports/archive.db")
        self.assertEqual(self.rel("testlistruns"), "reports/testlistruns")
        self.assertEqual(self.rel("testlistrun_archives"), "reports/testlistrun_archives")
        n = sqlite3.connect(storagepaths.path("report_db")).execute("SELECT count(*) FROM report").fetchone()[0]
        self.assertEqual(n, 40)
        left = os.listdir(self.root)
        self.assertTrue(any(x.startswith("report.sqlite.moved_") for x in left), left)
        self.assertTrue(any(x.startswith("archive.db.moved_") for x in left), left)
        self.assertEqual(sorted(os.listdir(storagepaths.path("testlistruns"))), self.runs)
        self.assertEqual(sorted(os.listdir(storagepaths.path("testlistrun_archives"))), ["a0", "a1", "a2"])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "reports", "live")))
        self.assertTrue(storagepaths.report_file(f"{self.runs[1]}/x.html").endswith(f"testlistruns/{self.runs[1]}/x.html"))
        self.assertTrue(storagepaths.report_file("start-qemu-q.sh"))
        self.assertIsNone(storagepaths.report_file("../storage_paths.json"))
        cfg = json.load(open(storagepaths.CONFIG_FILE))["paths"]
        self.assertEqual(cfg["testlistruns"], "reports/testlistruns")
        self.assertEqual(storagemove.default_plan(), [])
        # old paths stay usable for hosts on old code
        for old, new in (("report.sqlite", "reports/report.sqlite"), ("reports_archive", "reports/testlistrun_archives")):
            p = os.path.join(self.root, old)
            self.assertTrue(os.path.islink(p), old)
            self.assertEqual(os.path.realpath(p), os.path.realpath(os.path.join(self.root, new)))
        # a run an old-code host writes at the legacy root afterwards is found, then swept
        late = "20261209_000000_host_late_beef"
        os.makedirs(os.path.join(self.root, "reports", late))
        self.assertEqual(os.path.relpath(storagepaths.run_dir(late), self.root), f"reports/{late}")
        plan = storagemove.default_plan()
        self.assertEqual([(p["key"], p.get("sweep")) for p in plan], [("testlistruns", True)])
        storagemove.move("testlistruns", plan[0]["to"], offline=True, log=lambda m: None)
        self.assertEqual(os.path.relpath(storagepaths.run_dir(late), self.root), f"reports/testlistruns/{late}")
        self.assertEqual(storagemove.default_plan(), [])

    def test_run_dir_falls_back_to_legacy_root(self):
        os.makedirs(os.path.join(self.root, "reports", "testlistruns"))
        self.assertEqual(self.rel("testlistruns"), "reports/testlistruns")
        self.assertEqual(os.path.relpath(storagepaths.run_dir(self.runs[0]), self.root), f"reports/{self.runs[0]}")
        self.assertEqual(os.path.relpath(storagepaths.run_dir("new_run"), self.root), "reports/testlistruns/new_run")
        self.assertIsNone(storagepaths.run_dir("live", must_exist=True))

    def test_cross_fs_copy_keeps_old(self):
        other = tempfile.mkdtemp(prefix="storagepaths_other_", dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
        self.addCleanup(shutil.rmtree, other, True)
        dst = os.path.join(other, "archives")
        storagemove.move("testlistrun_archives", dst, offline=True, log=lambda m: None)
        storagepaths.invalidate()
        self.assertEqual(storagepaths.path("testlistrun_archives"), dst)
        self.assertEqual(sorted(os.listdir(dst)), ["a0", "a1", "a2"])
        if storagemove._dev(self.root) != storagemove._dev(other):
            self.assertTrue(any(x.startswith("reports_archive.moved_") for x in os.listdir(self.root)))

    def test_check_refuses_non_empty_target(self):
        os.makedirs(os.path.join(self.root, "busy", "x"))
        r = storagemove.check("testlistrun_archives", os.path.join(self.root, "busy"))
        self.assertFalse(r["ok"])
        self.assertTrue(any(row["check"] == "target empty" and row["ok"] is False for row in r["rows"]))

    def test_restart_key_has_no_move(self):
        with self.assertRaises(storagemove.MoveError):
            storagemove.move("cluster", os.path.join(self.root, "c2"), offline=True, log=lambda m: None)


if __name__ == "__main__":
    unittest.main()
