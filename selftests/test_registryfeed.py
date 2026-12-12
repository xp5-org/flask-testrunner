"""Registry feed: a worker installs the manager's testlist registry snapshot instead of exec'ing every testlist."""
import os as _os, sys as _sys
_sys.path[:0] = [_os.path.dirname(_os.path.abspath(__file__)),
                 _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")]

import copy
import json
import time
import unittest
from unittest import mock

import apphelpers
import clusterhub
import test_runner as tr


def _registry():
    with apphelpers.registry_lock:
        return copy.deepcopy(apphelpers.testfile_registry)


class FeedBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tr.reload_tests(local=True)
        cls.snap = json.loads(json.dumps(tr.registry_snapshot()))   # what crosses the wire
        cls.local = _registry()

    def setUp(self):
        c = clusterhub.CLIENT
        self._client = (c.base, c.manager, c.last_ok, c.registry_rev)
        self._hub_active = clusterhub.HUB.active

    def tearDown(self):
        c = clusterhub.CLIENT
        c.base, c.manager, c.last_ok, c.registry_rev = self._client
        clusterhub.HUB.active = self._hub_active
        tr.reload_tests(force=True)

    def link(self, rev):
        c = clusterhub.CLIENT
        c.base, c.manager, c.last_ok, c.registry_rev = "http://mgr:8080", "mgr", time.monotonic(), rev
        clusterhub.HUB.active = False


class Snapshot(FeedBase):
    def test_install_reproduces_the_local_registry(self):
        apphelpers.clear_registries()
        tr._install_snapshot(self.snap)
        self.assertEqual(_registry(), self.local)
        self.assertEqual(tr._fed_rev, self.snap["rev"])

    def test_snapshot_paths_are_relative(self):
        for e in self.snap["entries"].values():
            self.assertFalse(e["__full_path__"].startswith("/"), e["__full_path__"])
        self.assertTrue(all(not p.startswith("/") for p, _m, _s in self.snap["signature"]))

    def test_paths_map_onto_this_hosts_root(self):
        with mock.patch.object(tr, "TESTSRC_ROOT", "/elsewhere/sourcedir"):
            tr._install_snapshot(self.snap)
            for e in apphelpers.testfile_registry.values():
                self.assertTrue(e["__full_path__"].startswith("/elsewhere/sourcedir/"))
            self.assertTrue(all(p.startswith("/elsewhere/sourcedir/") for p in tr._last_load[2]))

    def test_local_scan_after_install_reloads_nothing_unchanged(self):
        tr._install_snapshot(self.snap)
        with mock.patch.object(tr, "_load_into_registry", wraps=tr._load_into_registry) as load:
            tr.reload_tests(local=True)
        self.assertEqual(load.call_count, 0)
        self.assertEqual(_registry(), self.local)

    def test_rev_is_stable_and_tracks_content(self):
        rev = tr.registry_rev()
        self.assertEqual(rev, self.snap["rev"])
        self.assertEqual(tr.registry_rev(), rev)
        m = next(iter(apphelpers.testfile_registry))
        apphelpers.testfile_registry[m]["description"] = "changed"
        tr._last_load = tuple(tr._last_load)[:1] + tuple(tr._last_load)[1:]   # new load object, same content
        self.assertNotEqual(tr.registry_rev(), rev)


class FedReload(FeedBase):
    def test_same_rev_fetches_nothing(self):
        tr._install_snapshot(self.snap)
        self.link(self.snap["rev"])
        with mock.patch.object(tr, "_fetch_snapshot") as fetch, mock.patch.object(tr, "_scan_testlists") as scan:
            tr.reload_tests()
        fetch.assert_not_called()
        scan.assert_not_called()

    def test_new_rev_fetches_once_and_installs(self):
        tr._install_snapshot(self.snap)
        newer = copy.deepcopy(self.snap)
        newer["rev"] = "newrev"
        m = next(iter(newer["entries"]))
        newer["entries"][m]["description"] = "from the manager"
        self.link("newrev")
        with mock.patch.object(tr, "_fetch_snapshot", return_value=newer) as fetch, \
                mock.patch.object(tr, "_scan_testlists") as scan:
            tr.reload_tests()
            tr.reload_tests()
        self.assertEqual(fetch.call_count, 1)
        scan.assert_not_called()
        self.assertEqual(apphelpers.testfile_registry[m]["description"], "from the manager")

    def test_fetch_failure_scans_locally(self):
        self.link("whatever")
        with mock.patch.object(tr, "_fetch_snapshot", return_value=None), \
                mock.patch.object(tr, "_scan_testlists", wraps=tr._scan_testlists) as scan:
            tr.reload_tests()
        scan.assert_called_once()
        self.assertEqual(_registry(), self.local)

    def test_no_feed_when_manager_unlinked_or_old(self):
        for setup in (lambda: setattr(clusterhub.HUB, "active", True),
                      lambda: setattr(clusterhub.CLIENT, "registry_rev", None),
                      lambda: setattr(clusterhub.CLIENT, "last_ok", time.monotonic() - 60),
                      lambda: setattr(clusterhub.CLIENT, "base", None)):
            self.link("r")
            setup()
            with mock.patch.object(tr, "_fetch_snapshot") as fetch:
                self.assertFalse(tr._fed_reload())
            fetch.assert_not_called()

    def test_feed_off_switch(self):
        self.link("r")
        with mock.patch.object(tr, "FEED_ON", False), mock.patch.object(tr, "_fetch_snapshot") as fetch:
            self.assertFalse(tr._fed_reload())
        fetch.assert_not_called()

    def test_malformed_snapshot_is_refused(self):
        self.link("r")
        bad = {"rev": "r", "entries": {"x": {"__full_path__": 5}}, "signature": []}
        with mock.patch.object(tr, "_fetch_snapshot", return_value=bad):
            self.assertFalse(tr._fed_reload())


class RunStartRefresh(FeedBase):
    """A snapshot that predates an edit must not reach a run: refresh_for_run rereads the run's container dir."""

    def stale_snapshot(self, mod, touch):
        """Snapshot where `mod`'s entry is wrong and the manager saw file `touch` (relative) with another mtime."""
        snap = copy.deepcopy(self.snap)
        snap["entries"][mod]["id"] = "stale-name"
        snap["signature"] = [(p, (m + 10**9 if p == touch else m), s) for p, m, s in snap["signature"]]
        return snap

    def pick(self):
        mod = sorted(self.snap["entries"])[0]
        rel = self.snap["entries"][mod]["__full_path__"]
        return mod, rel, rel.rsplit("/", 1)[0]

    def test_edited_testlist_is_reread(self):
        mod, rel, _d = self.pick()
        tr._install_snapshot(self.stale_snapshot(mod, rel))
        self.assertEqual(apphelpers.testfile_registry[mod]["id"], "stale-name")
        tr.refresh_for_run(mod)
        self.assertEqual(apphelpers.testfile_registry[mod]["id"], self.local[mod]["id"])

    def test_parent_edit_rereads_every_sibling(self):
        mod, _rel, d = self.pick()
        siblings = [m for m, e in self.snap["entries"].items() if e["__full_path__"].rsplit("/", 1)[0] == d]
        snap = self.stale_snapshot(mod, d + "/" + "__testparent__.py")
        for m in siblings:
            snap["entries"][m]["id"] = "stale-name"
        tr._install_snapshot(snap)
        tr.refresh_for_run(mod)
        for m in siblings:
            self.assertEqual(apphelpers.testfile_registry[m]["id"], self.local[m]["id"], m)

    def test_unchanged_dir_loads_nothing(self):
        mod, _rel, _d = self.pick()
        snap = copy.deepcopy(self.snap)
        snap["signature"] = [(p, m - (m % 1000) + 999 if m is not None else m, s) for p, m, s in snap["signature"]]
        tr._install_snapshot(snap)   # sub-microsecond differences, as between an SMB and an NFS client
        with mock.patch.object(tr, "_load_into_registry", wraps=tr._load_into_registry) as load:
            tr.refresh_for_run(mod)
        self.assertEqual(load.call_count, 0)

    def test_other_dirs_keep_the_snapshot(self):
        mod, rel, d = self.pick()
        other = next(m for m, e in self.snap["entries"].items() if e["__full_path__"].rsplit("/", 1)[0] != d)
        snap = self.stale_snapshot(mod, rel)
        snap["entries"][other]["description"] = "manager copy"
        tr._install_snapshot(snap)
        tr.refresh_for_run(mod)
        self.assertEqual(apphelpers.testfile_registry[other]["description"], "manager copy")


class HandoverDigest(FeedBase):
    def pick(self):
        return sorted(self.snap["entries"])[0]

    def test_same_files_verify_at_once(self):
        d = tr.testlist_digest(self.pick())
        self.assertIn("__testparent__.py", d["files"])
        t0 = time.monotonic()
        self.assertEqual(tr.verify_digest(d, cap=5), (True, None))
        self.assertLess(time.monotonic() - t0, 1)

    def test_lasting_mismatch_is_refused_naming_the_file(self):
        d = tr.testlist_digest(self.pick())
        own = d["rel"].rsplit("/", 1)[1]
        stale = dict(d, sha="0" * 16, files=dict(d["files"], **{own: "f" * 16}))
        ok, why = tr.verify_digest(stale, cap=0.3, poll=0.1)
        self.assertFalse(ok)
        self.assertIn(own, why)
        self.assertNotIn("__testparent__.py", why)

    def test_waits_for_the_mount_to_catch_up(self):
        d = tr.testlist_digest(self.pick())
        real, calls = tr._digest_at, []

        def lagging(rel):
            calls.append(1)
            got = real(rel)
            return dict(got, sha="old") if len(calls) < 3 else got
        with mock.patch.object(tr, "_digest_at", lagging):
            self.assertEqual(tr.verify_digest(d, cap=5, poll=0.05), (True, None))
        self.assertEqual(len(calls), 3)

    def test_digest_maps_onto_this_hosts_root(self):
        d = tr.testlist_digest(self.pick())
        self.assertFalse(d["rel"].startswith("/"))
        with mock.patch.object(tr, "TESTSRC_ROOT", "/nowhere"):
            self.assertFalse(tr.verify_digest(d, cap=0)[0])

    def test_hub_attaches_digest_at_handover(self):
        hub = clusterhub.Hub()
        hub.active = True
        mod = self.pick()
        hub.queue["n1"] = {"b__0000": {"batch_id": "b", "idx": 0, "test_id": mod}}
        body = {"host": "n1", "hb": {"timestamp": time.time()}, "ready": True}
        with mock.patch.object(clusterhub.hostflags, "load_settings", return_value={}), \
                mock.patch.object(clusterhub.hostflags, "load_host_map", return_value={}):
            item = hub.sync(body)["item"]
        self.assertEqual(item["testlist_digest"]["sha"], tr.testlist_digest(mod)["sha"])
        self.assertNotIn("testlist_digest", hub.delivered[("n1", "b__0000")][0])   # a redelivery hashes again


class HubCarriesRev(unittest.TestCase):
    def test_shared_names_the_registry_rev(self):
        hub = clusterhub.Hub()
        with mock.patch.object(clusterhub, "REGISTRY_REV", lambda: "abc"):
            self.assertEqual(hub.shared()["registry_rev"], "abc")

    def test_client_keeps_rev_from_sync(self):
        c = clusterhub.Client()
        c.base, c.epoch = "http://mgr:8080", "e"
        c.first = False
        reply = {"active": True, "epoch": "e", "manager": "mgr", "shared": {"registry_rev": "xyz"}}
        with mock.patch.object(c, "_post", return_value=reply), mock.patch.object(clusterhub.hostflags, "set_pushed"):
            c.sync({"host": "h", "timestamp": time.time()}, lambda: {}, False, [])
        self.assertEqual(c.registry_rev, "xyz")


if __name__ == "__main__":
    unittest.main()
