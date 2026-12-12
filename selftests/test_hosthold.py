"""Host holds: a held host gets no new work; a restart hold reloads the host once it runs nothing."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import tempfile
import time
import unittest
from unittest import mock

import clusterhelper as ch
import hosthold
import hostflags


def _hb(host, used=0, state="idle", started=0.0):
    return {"host": host, "flags": ["LINUX_PHY", "LINUX_VIRT"], "platform": "linux", "roles": ["WORKER"],
            "timestamp": time.time() + 1, "used": used, "state": state, "app_started_at": started}


class Holds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workers = {"kvm1": _hb("kvm1"), "kvm2": _hb("kvm2")}
        self.calls = []
        self.patches = [mock.patch.object(hosthold, "HOLD_FILE", _os.path.join(self.tmp.name, "host_hold.json")),
                        mock.patch.object(ch, "live_workers", lambda *a, **k: self.workers),
                        mock.patch.object(ch, "_last_durations", lambda ids: {}),
                        mock.patch.object(ch, "_inbox_count", lambda h: 0),
                        mock.patch.object(ch, "host_url", lambda h, hb=None, o=None: (f"http://{h}:8080", "auto")),
                        mock.patch.object(ch.authz, "_host_call", lambda url, path, method="GET", timeout=4:
                                          self.calls.append((url, path, method)) or {}),
                        mock.patch.object(hostflags, "load_priority", lambda: {})]
        for p in self.patches:
            p.start()
        hosthold._cache[:] = [0.0, None]

    def tearDown(self):
        for p in self.patches:
            p.stop()
        hosthold._cache[:] = [0.0, None]
        self.tmp.cleanup()

    def placed(self, **kw):
        p = ch.plan([("c.t", "t", None, None)], load={"kvm2": 9999}, **kw)
        return p["items"][0]["host"] if p["items"] else None

    def test_plan_skips_held_host(self):
        self.assertEqual(self.placed(), "kvm1")
        hosthold.set_hold("kvm1", "maintenance")
        self.assertEqual(self.placed(), "kvm2")
        self.assertFalse(ch._free("kvm1", self.workers["kvm1"], set()))
        self.assertFalse(ch._can_run_item(self.workers["kvm1"], {"flag": None, "pinned": True}))

    def test_all_held_still_queues(self):
        hosthold.set_hold("kvm1", "maintenance")
        hosthold.set_hold("kvm2", "restart")
        self.assertIsNotNone(self.placed())

    def test_replan_moves_unpinned_only(self):
        hosthold.set_hold("kvm1", "maintenance")
        b = {"kind": "batch", "items": [{"state": "pending", "host": "kvm1", "flag": None},
                                         {"state": "pending", "host": "kvm1", "flag": None},
                                         {"state": "pending", "host": "kvm1", "flag": None, "pinned": True}]}
        self.assertTrue(ch._Manager()._replan(b, self.workers))
        self.assertEqual([i["host"] for i in b["items"]], ["kvm2", "kvm2", "kvm1"])

    def test_restart_waits_then_reloads_then_clears(self):
        m = ch._Manager()
        hosthold.set_hold("kvm1", "restart")
        self.workers["kvm1"] = _hb("kvm1", used=1, state="running")
        running = [{"items": [{"state": "running", "host": "kvm1"}]}]
        m._holds(self.workers, running)
        self.assertEqual(self.calls, [])
        self.workers["kvm1"] = _hb("kvm1")
        m._holds(self.workers, running)
        self.assertEqual(self.calls, [], "an item still running there holds the reload")
        m._holds(self.workers, [])
        self.assertEqual(self.calls, [("http://kvm1:8080", "/reload", "POST")])
        self.assertEqual(hosthold.get("kvm1")["mode"], "reloading")
        self.assertFalse(ch._free("kvm1", self.workers["kvm1"], set()))
        m._holds(self.workers, [])
        self.assertEqual(len(self.calls), 1, "old process still heartbeating: no second reload")
        self.workers["kvm1"] = _hb("kvm1", started=time.time())
        m._holds(self.workers, [])
        self.assertIsNone(hosthold.get("kvm1"))

    def test_restart_from_maintenance_returns_to_it(self):
        m = ch._Manager()
        hosthold.set_hold("kvm1", "maintenance")
        hosthold.set_hold("kvm1", "restart")
        m._holds(self.workers, [])
        self.workers["kvm1"] = _hb("kvm1", started=time.time())
        m._holds(self.workers, [])
        self.assertEqual(hosthold.get("kvm1")["mode"], "maintenance")

    def test_bad_mode(self):
        with self.assertRaises(ValueError):
            hosthold.set_hold("kvm1", "off")
        hosthold.set_hold("kvm1", "maintenance")
        hosthold.set_hold("kvm1", None)
        self.assertFalse(hosthold.held("kvm1"))


if __name__ == "__main__":
    unittest.main()
