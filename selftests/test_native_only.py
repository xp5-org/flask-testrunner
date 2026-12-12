"""Native-only hosts: the planner sends such a host only runs native to it, and runs pinned to it by name."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import json
import tempfile
import unittest
from unittest import mock

import clusterhelper as ch
import hostflags

MAC = {"host": "mac1", "flags": ["APPLE_SILICON"], "platform": "macos", "roles": ["WORKER"]}
WIN = {"host": "win1", "flags": ["WIN_PHY"], "platform": "windows", "roles": ["WORKER"]}
KVM = {"host": "kvm1", "flags": ["LINUX_PHY", "LINUX_VIRT"], "platform": "linux", "roles": ["WORKER"]}


class NativeFit(unittest.TestCase):
    def test_fit_rules(self):
        self.assertTrue(hostflags.native_fit(["APPLE_SILICON"], flag="APPLE_SILICON"))
        self.assertFalse(hostflags.native_fit(["APPLE_SILICON"]))
        self.assertTrue(hostflags.native_fit(["APPLE_SILICON"], build_platform="macos", platform="macos"))
        self.assertFalse(hostflags.native_fit(["LINUX_PHY", "LINUX_VIRT"], build_platform="linux", platform="linux"))
        self.assertFalse(hostflags.native_fit(["OPENSOLARIS", "LINUX_VIRT"], flag="LINUX_VIRT"))
        self.assertTrue(hostflags.native_fit(["OPENSOLARIS", "LINUX_VIRT"], flag="OPENSOLARIS"))
        self.assertTrue(hostflags.native_fit(["WIN_PHY"], archs=["WIN_PHY"]))


class Planner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = _os.path.join(self.tmp.name, "host_settings.json")
        with open(self.settings, "w") as f:
            json.dump({"native_only": {"mac1": True, "win1": True}}, f)
        self.patches = [mock.patch.object(hostflags, "SETTINGS_FILE", self.settings),
                        mock.patch.object(hostflags, "SETTINGS_REQUEST_FILE", self.settings + ".req"),
                        mock.patch.object(hostflags, "SETTINGS_LOG_FILE", self.settings + ".log"),
                        mock.patch.object(hostflags, "_pushed_copy", lambda *_: None),
                        mock.patch.object(ch, "live_workers", lambda: {"mac1": MAC, "win1": WIN, "kvm1": KVM}),
                        mock.patch.object(ch, "_last_durations", lambda ids: {}),
                        mock.patch.object(hostflags, "load_priority", lambda: {})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def placed(self, flag=None, **kw):
        p = ch.plan([("c.t", "t", flag, None)], load={"kvm1": 9999}, **kw)
        return p["items"][0]["host"] if p["items"] else None

    def test_generic_run_skips_native_hosts(self):
        self.assertEqual(self.placed(), "kvm1")
        self.assertEqual(self.placed("LINUX_VIRT"), "kvm1")

    def test_native_run_lands(self):
        self.assertEqual(self.placed("APPLE_SILICON"), "mac1")
        self.assertEqual(self.placed("WIN_PHY"), "win1")

    def test_pin_overrides(self):
        self.assertEqual(self.placed(hosts=["mac1"], pinned=True), "mac1")
        self.assertIsNone(self.placed(hosts=["mac1"]))

    def test_platform_build_lands(self):
        self.assertEqual(self.placed(hosts=["mac1"], platform="macos"), "mac1")

    def test_item_moves(self):
        self.assertFalse(ch._can_run_item(MAC, {"flag": None}))
        self.assertTrue(ch._can_run_item(MAC, {"flag": None, "pinned": True}))
        self.assertTrue(ch._can_run_item(MAC, {"flag": "APPLE_SILICON"}))
        self.assertTrue(ch._can_run_item(KVM, {"flag": None}))

    def test_setting_round_trip(self):
        hostflags.set_native_only("kvm1", True)
        self.assertTrue(hostflags.native_only_on("kvm1"))
        hostflags.set_native_only("mac1", False)
        self.assertFalse(hostflags.native_only_on("mac1"))
        self.assertEqual(self.placed(), "mac1")   # kvm1 and win1 native-only now, mac1 not


if __name__ == "__main__":
    unittest.main()
