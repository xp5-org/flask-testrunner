"""Run slots: per-run progress state and processes, slot counting, exclusive keys."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import subprocess
import tempfile
import threading
import time
import unittest

import appstate
import clusterhelper as ch


class ProgressBinding(unittest.TestCase):
    def tearDown(self):
        for ps in appstate.active_runs.active():
            appstate.active_runs.end(ps)

    def test_threads_see_their_own_run(self):
        a = appstate.active_runs.begin("run_a", "mod.a")
        b = appstate.active_runs.begin("run_b", "mod.b")
        seen = {}

        def work(ps, tag):
            appstate.active_runs.bind(ps)
            appstate.progress_state.step = f"1/{tag}"
            child = {}
            t = threading.Thread(target=lambda: child.update(step=appstate.progress_state.step,
                                                             run=appstate.progress_state.run_id))
            t.start()
            t.join()
            seen[tag] = (appstate.progress_state.run_id, child)
            appstate.active_runs.unbind()

        ts = [threading.Thread(target=work, args=(a, "a")), threading.Thread(target=work, args=(b, "b"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(seen["a"], ("run_a", {"step": "1/a", "run": "run_a"}))
        self.assertEqual(seen["b"], ("run_b", {"step": "1/b", "run": "run_b"}))
        self.assertEqual(a.step, "1/a")
        self.assertEqual(b.step, "1/b")
        # an unbound reader sees the newest run, then the last finished one
        self.assertEqual(appstate.progress_state.run_id, "run_b")
        appstate.active_runs.end(b)
        self.assertEqual(appstate.progress_state.run_id, "run_a")
        appstate.active_runs.end(a)
        self.assertEqual(appstate.progress_state.run_id, "run_a")

    def test_live_context_per_run(self):
        a = appstate.active_runs.begin("ctx_a")
        b = appstate.active_runs.begin("ctx_b")
        for ps, ctx in ((a, {"x": 1}), (b, {"x": 2})):
            appstate.active_runs.bind(ps)
            appstate.live_context.publish(ctx, ps.run_id)
            appstate.active_runs.unbind()
        appstate.active_runs.bind(a)
        self.assertEqual(appstate.live_context.context(), {"x": 1})
        appstate.active_runs.unbind()
        self.assertEqual(appstate.live_context.for_run("ctx_b")[0], {"x": 2})
        self.assertEqual({r for r, _m, _c in appstate.live_context.all()}, {"ctx_a", "ctx_b"})


class ProcessesPerRun(unittest.TestCase):
    def test_kill_one_run_only(self):
        reg = appstate.process_registry
        procs = {}
        for rid in ("pr_a", "pr_b"):
            ps = appstate.active_runs.begin(rid)
            appstate.active_runs.bind(ps)
            procs[rid] = subprocess.Popen(["sleep", "30"])
            reg.register("box86_1", procs[rid])
            appstate.active_runs.unbind()
        try:
            self.assertEqual(len([p for p in reg.snapshot() if p["name"] == "box86_1"]), 2)
            reg.kill_all(escalate_after=2, run_id="pr_a")
            time.sleep(0.2)
            self.assertIsNotNone(procs["pr_a"].poll())
            self.assertIsNone(procs["pr_b"].poll())
            self.assertEqual([p["run_id"] for p in reg.snapshot("pr_b")], ["pr_b"])
        finally:
            reg.kill_all(escalate_after=2, run_id="pr_b")
            for rid in procs:
                ps = appstate.active_runs.get(rid)
                if ps:
                    appstate.active_runs.end(ps)


class SlotUse(unittest.TestCase):
    def test_free_counts_slots(self):
        workers = {"big": {"host": "big", "slots": 3, "used": 1, "state": "running", "roles": ["WORKER"]},
                   "old": {"host": "old", "state": "idle", "roles": ["WORKER"]},
                   "oldbusy": {"host": "oldbusy", "state": "running", "roles": ["WORKER"]}}
        use = ch._SlotUse(workers)
        use.add("big")   # the run the heartbeat shows
        self.assertTrue(ch._free("big", workers["big"], use))
        use.add("big")
        self.assertTrue(ch._free("big", workers["big"], use))
        use.add("big")
        self.assertFalse(ch._free("big", workers["big"], use))
        self.assertIn("big", use)
        self.assertTrue(ch._free("old", workers["old"], use))
        self.assertFalse(ch._free("oldbusy", workers["oldbusy"], use))
        use.add("old")
        self.assertFalse(ch._free("old", workers["old"], use))

    def test_hb_items_old_and_new(self):
        self.assertEqual(ch._hb_items({"item": {"idx": 1}}), [{"idx": 1}])
        self.assertEqual(ch._hb_items({"item": {"idx": 1}, "items": [{"idx": 1}, {"idx": 2}]}),
                         [{"idx": 1}, {"idx": 2}])
        self.assertEqual(ch._hb_items({}), [])


class ExclusiveKeys(unittest.TestCase):
    def test_vm_cell_and_ports(self):
        import apphelpers
        d = tempfile.mkdtemp()
        files = {
            "__testlist__vm_one.py": "CONFIG = {'vm_config': True, 'vm_id': 'one', 'rmm_port': '56590'}\n",
            "__testlist__use_a.py": "CONFIG = {'vm_matrix': {'default': 'one'}, 'steps': []}\n",
            "__testlist__use_b.py": "CONFIG = {'vm_matrix': {'default': 'one'}, 'qmp_port': 4444, "
                                    "'exclusive': ['gpu0']}\n",
        }
        for n, body in files.items():
            with open(_os.path.join(d, n), "w") as f:
                f.write(body)
        saved = dict(apphelpers.testfile_registry)
        apphelpers.testfile_registry.update({
            "t.vm_one": {"vm_config": True, "vm_id": "one", "__full_path__": _os.path.join(d, "__testlist__vm_one.py")},
            "t.use_a": {"__full_path__": _os.path.join(d, "__testlist__use_a.py")},
            "t.use_b": {"__full_path__": _os.path.join(d, "__testlist__use_b.py")},
        })
        ch._excl_cache.clear()
        try:
            a = ch._exclusive_keys({"test_id": "t.use_a"})
            b = ch._exclusive_keys({"test_id": "t.use_b", "run_options": {"cell": "one"}})
            vm = ch._exclusive_keys({"test_id": "t.vm_one"})
            self.assertIn("test:t.use_a#one", a)
            self.assertIn(f"vm:{d}/one", a)
            self.assertIn("port:56590", a)
            self.assertTrue({"port:4444", "port:56590", "x:gpu0", f"vm:{d}/one"} <= b)
            self.assertIn("port:56590", vm)
            active = ch._excl_hold(a, "h1")
            self.assertIsNotNone(ch._excl_clash(b, "h1", active))
            self.assertIsNone(ch._excl_clash(b, "h2", active))
            # the same testlist and cell is held cluster-wide: its vm_path is on the shared mount
            self.assertEqual(ch._excl_clash(a, "h2", active), "test:t.use_a#one")
            self.assertEqual(ch._exclusive_keys({"test_id": "t.use_a", "run_options": {"group": {"id": 1}}}),
                             frozenset())
        finally:
            apphelpers.testfile_registry.clear()
            apphelpers.testfile_registry.update(saved)
            ch._excl_cache.clear()


if __name__ == "__main__":
    unittest.main()
