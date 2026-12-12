"""Testrun process cleanup check: snapshot diff classification and a real leaked process on this host."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import hostflags
import proccheck


def P(pid, ppid, cmd="x", start="s"):
    return {f"{pid}@{start}": {"pid": pid, "ppid": ppid, "start": start, "rss_kb": 1, "cmd": cmd}}


class Classify(unittest.TestCase):
    def test_child_orphan_other_run_unrelated(self):
        before = {**P(1, 0, "/sbin/init"), **P(100, 1, "python3 app.py"), **P(50, 1, "sshd")}
        after = {**before,
                 **P(101, 100, "qemu"),        # child of the runner
                 **P(102, 1, "daemonized"),    # orphan, reparented to init
                 **P(103, 100, "other run"),   # registered by another run
                 **P(104, 50, "ssh session"),  # unrelated
                 **P(105, 999, "parent gone")}
        left, other, unrel, gone = proccheck.classify(before, after, "r1", runner_pid=100, other_pids={103: "r2"})
        self.assertEqual(sorted(p["pid"] for p in left), [101, 102, 105])
        self.assertEqual([(p["pid"], p["run_id"]) for p in other], [(103, "r2")])
        self.assertEqual([p["pid"] for p in unrel], [104])
        self.assertEqual(gone, [])

    def test_reused_pid_is_new(self):
        before = P(200, 1, "old", start="t0")
        after = P(200, 1, "new", start="t1")
        left, _, _, gone = proccheck.classify(before, after, "r1", runner_pid=100)
        self.assertEqual([p["cmd"] for p in left], ["new"])
        self.assertEqual(len(gone), 1)


class Setting(unittest.TestCase):
    def test_clean_settings_mode(self):
        self.assertEqual(hostflags._clean_settings({})["process_check"], hostflags.PROCESS_CHECK_DEFAULT)
        self.assertEqual(hostflags._clean_settings({"process_check": "task"})["process_check"], "task")
        self.assertEqual(hostflags._clean_settings({"process_check": "bogus"})["process_check"],
                         hostflags.PROCESS_CHECK_DEFAULT)


class RealHost(unittest.TestCase):
    def test_snapshot_parses(self):
        procs = proccheck.processes()
        self.assertTrue(any(p["pid"] == os.getpid() for p in procs.values()))
        self.assertTrue(proccheck.memory())

    def test_leaked_and_clean_run(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(proccheck, "mode", return_value="warn"):
            proccheck.begin("leak")
            leaked = subprocess.Popen(["sleep", "300"])
            try:
                diff = proccheck.finish("leak", "t.leak", d)
            finally:
                leaked.kill(); leaked.wait()
            self.assertIn(leaked.pid, [p["pid"] for p in diff["leftover"]])
            with open(os.path.join(d, proccheck.FILE_NAME)) as f:
                self.assertEqual(json.load(f)["run_id"], "leak")
            self.assertIn("sleep 300", proccheck.summary(diff))

            proccheck.begin("clean")
            subprocess.run(["true"])
            diff = proccheck.finish("clean", "t.clean", d)
            self.assertEqual([p for p in diff["leftover"] if p["pid"] == leaked.pid], [])

    def test_off_takes_no_snapshot(self):
        with mock.patch.object(proccheck, "mode", return_value="off"):
            proccheck.begin("off")
            self.assertIsNone(proccheck.finish("off", "t", tempfile.gettempdir()))


if __name__ == "__main__":
    unittest.main()
