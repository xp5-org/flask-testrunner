"""Distributed test groups (python3 -m unittest test_groups): placement, gang start, barriers/go, abort policy, results.
Drives grouphelper.manage() over a fake batch with fake workers; no manager, hosts or network involved."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import json
import tempfile
import threading
import time
import unittest

import clusterhelper
import clusterhub
import grouphelper as gh


def worker(*flags):
    return {"flags": list(flags), "roles": ["WORKER"], "state": "idle"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (gh.GROUPS_DIR, clusterhelper._write, clusterhelper._inbox_put, clusterhelper._inbox_drop,
                       clusterhelper._inbox_has, clusterhelper._free, clusterhelper.push_stop)
        gh.GROUPS_DIR = self.tmp
        self.inbox, self.stops = {}, []
        def write(path, payload):
            with open(path, "w") as f:
                f.write(json.dumps(payload))
        clusterhelper._write = write
        clusterhelper._inbox_put = lambda host, key, item: self.inbox.__setitem__((host, key), item)
        clusterhelper._inbox_drop = lambda host, key: self.inbox.pop((host, key), None)
        clusterhelper._inbox_has = lambda host, key: (host, key) in self.inbox
        clusterhelper._free = lambda h, hb, busy: h not in busy and hb.get("state") == "idle"
        clusterhelper.push_stop = lambda host, run_id=None, key=None: self.stops.append((host, key)) or True
        gh._groups.clear()
        self.workers = {"h1": worker("LINUX_VIRT", "LINUX_PHY"), "h2": worker("LINUX_VIRT"),
                        "h3": worker("LINUX_VIRT"), "w1": worker("WIN_PHY")}

    def tearDown(self):
        (gh.GROUPS_DIR, clusterhelper._write, clusterhelper._inbox_put, clusterhelper._inbox_drop,
         clusterhelper._inbox_has, clusterhelper._free, clusterhelper.push_stop) = self._saved

    def make(self, names="ABC", flag="LINUX_VIRT", **timeouts):
        members = gh.parse_members({"members": list(names)})
        planned = gh.place(members, self.workers, flag)
        rec = gh.new_record("g1", "c", "t", "t", members, flag, {**gh.TIMEOUTS, **timeouts}, None, planned)
        gh.register(rec)
        items = [{"idx": m["idx"], "test_id": "t", "host": m["host"], "state": "pending", "tries": 1,
                  "run_options": {}} for m in rec["members"]]
        return {"batch_id": "g1", "kind": "group", "group_id": "g1", "items": items}

    def tick(self, b, busy=None):
        return gh.manage(b, self.workers, busy if busy is not None else set())


class Place(Base):
    def test_distinct_hosts_and_constraints(self):
        m = gh.parse_members({"members": {"A": {}, "B": {"host_flag": "LINUX_PHY"}, "C": {}}})
        p = gh.place(m, self.workers, "LINUX_VIRT")
        self.assertEqual(len(set(p.values())), 3)
        self.assertEqual(p["B"], "h1")     # only LINUX_PHY host; most constrained is placed first

    def test_mixed_os_group(self):
        m = gh.parse_members({"members": {"A": {}, "B": {"host_flag": "WIN_PHY"}}})
        p = gh.place(m, self.workers, "LINUX_VIRT")
        self.assertEqual(p["B"], "w1")

    def test_not_enough_hosts(self):
        self.assertIsNone(gh.place(gh.parse_members({"members": list("ABCD")}), self.workers, "LINUX_VIRT"))

    def test_members_validation(self):
        with self.assertRaises(ValueError):
            gh.parse_members({"members": ["A"]})
        with self.assertRaises(ValueError):
            gh.parse_members({"members": ["A", "b/c"]})
        self.assertEqual([m["name"] for m in gh.parse_members({}, {"size": 3})], list("ABC"))

    def test_apply_member(self):
        cfg = {"x": {"a": 1, "b": 2}, "y": "z"}
        out = gh.apply_member(cfg, {"id": "g", "member": "B", "index": 1, "names": ["A", "B"], "set": {"x": {"b": 9}}})
        self.assertEqual(out["x"], {"a": 1, "b": 9})
        self.assertEqual((out["group_member"], out["group_size"], out["group_names"]), ("B", 2, "A,B"))
        self.assertEqual(cfg["x"]["b"], 2)
        with self.assertRaises(ValueError):
            gh.apply_member(cfg, {"id": "g", "member": "B", "index": 1, "names": ["A"], "set": {"nope": 1}})


class BuildSlot(Base):
    """POST /groups "build": each member gets its slot's build for its planned host's platform and keeps that platform."""

    def setUp(self):
        super().setUp()
        self.workers = {"l1": {**worker("LINUX_VIRT"), "platform": "linux"},
                        "l2": {**worker("LINUX_VIRT"), "platform": "linux"},
                        "l3": {**worker("LINUX_VIRT"), "platform": "linux"},
                        "m1": {**worker("MAC_PHY"), "platform": "macos"},
                        "w1": {**worker("WIN_PHY"), "platform": "windows"}}
        self.queued = []
        saved = (clusterhelper.live_workers, clusterhelper._queue, clusterhelper.new_batch_id)
        self.addCleanup(lambda: setattr(clusterhelper, "live_workers", saved[0]) or
                        setattr(clusterhelper, "_queue", saved[1]) or setattr(clusterhelper, "new_batch_id", saved[2]))
        clusterhelper.live_workers = lambda: self.workers
        clusterhelper._queue = lambda c, p, kind, mode=None, batch_id=None, extra=None: self.queued.append((p, extra))
        clusterhelper.new_batch_id = lambda c, kind: "g1"

    @staticmethod
    def resolve(test_id, slot, platform):
        bid = {"linux": 11, "macos": 22}.get(platform)
        if not bid:
            return None, f"{platform}: nothing in slot {slot}"
        return {"slot": slot, "build_id": bid, "builds": {"modem_zip": bid}}, None

    def submit(self, spec):
        return gh.submit("c", "t", "t", gh.parse_members(spec), "LINUX_VIRT", dict(gh.TIMEOUTS),
                         slot="B", resolve=self.resolve)

    def test_members_get_their_platforms_build(self):
        _gid, planned = self.submit({"members": {"A": {}, "M": {"host_flag": "MAC_PHY"}}})
        p, extra = self.queued[0]
        items = {i["group_member"]: i for i in p["items"]}
        self.assertEqual((items["A"]["build_id"], items["M"]["build_id"]), (11, 22))
        self.assertEqual((items["A"]["slot"], items["M"]["build_platform"]), ("B", "macos"))
        self.assertEqual(extra["group"]["slot"], "B")
        # gang start hands each member its build
        gh.register(extra["group"])
        b = {"batch_id": "g1", "kind": "group", "group_id": "g1",
             "items": [{**i, "idx": n, "state": "pending"} for n, i in enumerate(p["items"])]}
        self.assertTrue(self.tick(b))
        sent = {it["test_id"] + str(it["idx"]): it["build_override"]["build_id"] for it in self.inbox.values()}
        self.assertEqual(sorted(sent.values()), [11, 22])

    def test_member_without_a_build_refuses_the_group(self):
        with self.assertRaises(ValueError) as e:
            self.submit({"members": {"A": {}, "W": {"host_flag": "WIN_PHY"}}})
        self.assertIn("member W on w1", str(e.exception))
        self.assertFalse(self.queued)

    def test_moved_member_keeps_its_platform(self):
        m = [{"name": "A", "flag": None, "build_platform": "macos", "host": "m1"},
             {"name": "B", "flag": None, "build_platform": "linux", "host": "l1"}]
        p = gh.place(m, self.workers, None, free=lambda h, hb: h != "l1")
        self.assertEqual(p["A"], "m1")
        self.assertIn(p["B"], ("l2", "l3"))
        self.assertIsNone(gh.place(m, self.workers, None, free=lambda h, hb: h != "m1"))


class Sequencing(Base):
    def test_gang_start_waits_for_all_hosts(self):
        b = self.make()
        self.workers["h2"]["state"] = "busy"
        self.assertFalse(self.tick(b))
        self.assertEqual(gh.status("g1")["phase"], "queued")
        self.assertFalse(self.inbox)                       # nobody was started alone
        self.workers["h2"]["state"] = "idle"
        self.assertTrue(self.tick(b))
        self.assertEqual(gh.status("g1")["phase"], "setup")
        self.assertEqual(len(self.inbox), 3)
        self.assertEqual({i["host"] for i in b["items"]}, {"h1", "h2", "h3"})

    def test_start_timeout_aborts(self):
        b = self.make(start_timeout=0)
        for h in self.workers:
            self.workers[h]["state"] = "busy"
        time.sleep(0.01)
        self.tick(b)
        g = gh.status("g1")
        self.assertEqual(g["phase"], "aborted")
        self.assertIn("free hosts", g["abort"]["reason"])
        self.assertTrue(all(i["state"] == "cancelled" for i in b["items"]))

    def test_ready_barrier_then_go_and_results(self):
        b = self.make()
        self.tick(b)
        for i in b["items"]:
            i["state"] = "running"
        r = gh.arrive("g1", "A", data={"ip": "10.0.0.1"})
        self.assertEqual((r["state"], r["waiting_for"]), ("waiting", ["B", "C"]))
        gh.arrive("g1", "B", data={"ip": "10.0.0.2"})
        self.assertEqual(gh.poll("g1", "A")["state"], "waiting")
        r = gh.arrive("g1", "C", data={"ip": "10.0.0.3"})
        self.assertEqual(r["state"], "released")
        self.assertEqual(r["peers"]["B"]["data"]["ip"], "10.0.0.2")
        self.assertEqual(gh.status("g1")["phase"], "go")
        gh.arrive("g1", "A", "done"); gh.arrive("g1", "B", "done")
        self.assertEqual(gh.poll("g1", "A", "done")["state"], "waiting")
        gh.arrive("g1", "C", "done")
        self.assertEqual(gh.poll("g1", "A", "done")["state"], "released")
        for i in b["items"]:
            i.update(state="pass", run_id="r" + str(i["idx"]))
        self.tick(b)
        g = gh.status("g1")
        self.assertEqual((g["phase"], g["outcome"]), ("done", "pass"))
        self.assertEqual([r["member"] for r in g["results"]], list("ABC"))

    def test_go_wakes_all_waiters_together(self):
        b = self.make()
        self.tick(b)
        woke = {}

        def wait(n):
            r = gh.poll("g1", n, wait=10)
            woke[n] = (r["state"], time.monotonic())
        ts = [threading.Thread(target=wait, args=(n,)) for n in "AB"]
        for t in ts:
            t.start()
        gh.arrive("g1", "A"); gh.arrive("g1", "B")
        time.sleep(0.2)
        self.assertEqual(woke, {})                          # still waiting for C
        gh.arrive("g1", "C")
        for t in ts:
            t.join(3)
        self.assertEqual({v[0] for v in woke.values()}, {"released"})
        self.assertLess(abs(woke["A"][1] - woke["B"][1]), 0.2)

    def test_member_failure_aborts_waiters_and_stops_running(self):
        b = self.make(abort_grace=0)
        self.tick(b)
        for i in b["items"]:
            i["state"] = "running"
        gh.arrive("g1", "A")
        b["items"][1].update(state="fail", error="step 3 failed")     # B dies during setup
        self.tick(b)
        g = gh.status("g1")
        self.assertEqual(g["phase"], "aborted")
        self.assertIn("member B", g["abort"]["reason"])
        self.assertEqual(gh.poll("g1", "A")["state"], "aborted")      # A's wait step would fail now
        self.tick(b)
        self.assertEqual({h for h, _ in self.stops}, {"h1", "h3"})    # A and C stopped, not the dead B
        for i in b["items"]:
            i["state"] = "cancelled" if i["idx"] != 1 else "fail"
        self.tick(b)
        self.assertEqual(gh.status("g1")["outcome"], "fail")

    def test_ready_timeout_names_laggards(self):
        b = self.make(ready_timeout=0)
        self.tick(b)
        for i in b["items"]:
            i["state"] = "running"
        gh.arrive("g1", "A")
        time.sleep(0.01)
        self.tick(b)
        g = gh.status("g1")
        self.assertEqual(g["phase"], "aborted")
        self.assertIn("B, C", g["abort"]["reason"])

    def test_explicit_failure_report(self):
        b = self.make()
        self.tick(b)
        r = gh.arrive("g1", "C", ok=False, error="node did not answer")
        self.assertEqual(r["state"], "aborted")
        self.assertIn("node did not answer", r["abort"]["reason"])

    def test_member_finishing_early_without_barrier_aborts(self):
        b = self.make()
        self.tick(b)
        for i in b["items"]:
            i["state"] = "running"
        gh.arrive("g1", "A")
        b["items"][2].update(state="pass")                  # C ends "pass" without ever reporting ready
        self.tick(b)
        self.assertIn("finished without reaching barrier", gh.status("g1")["abort"]["reason"])

    def test_cancel_stops_at_once_and_unstarted_dropped(self):
        b = self.make()
        self.tick(b)
        b["items"][0]["state"] = "running"
        gh.abort("g1", "stop it", by="api", stop_now=True)
        self.tick(b)
        self.assertEqual(b["items"][1]["state"], "cancelled")         # still in inbox: dropped
        self.assertEqual(self.stops, [("h1", "g1__0000")])

    def test_snapshot_survives_manager_restart(self):
        b = self.make()
        self.tick(b)
        gh.arrive("g1", "A", data={"ip": "1"})
        gh._groups.clear()                                            # new manager process
        self.assertEqual(gh.status("g1")["barriers"]["ready"]["arrived"]["A"]["data"], {"ip": "1"})

    def test_unknown_member_and_group(self):
        self.make()
        with self.assertRaises(KeyError):
            gh.arrive("g1", "Z")
        with self.assertRaises(KeyError):
            gh.status("nope")


class MemberSteps(Base):
    """The real dispatch steps (/testsrc/pyhelpers/dispatch_group.py) against an in-process manager, one thread per member."""

    def setUp(self):
        super().setUp()
        if "/testsrc/pyhelpers" not in _sys.path:
            _sys.path.insert(0, "/testsrc/pyhelpers")
        try:
            import dispatch_group
        except ImportError as e:
            self.skipTest(f"dispatch_group not importable: {e}")
        self.dg = dispatch_group
        self._active = clusterhub.HUB.active
        clusterhub.HUB.active = True            # this process plays the manager: grouphelper.call() runs in-process
        self.dg.POLL = 1
        self.b = self.make()
        self.tick(self.b)
        for i in self.b["items"]:
            i["state"] = "running"

    def tearDown(self):
        clusterhub.HUB.active = self._active
        super().tearDown()

    def cfg(self, name):
        return {"_group": {"id": "g1", "member": name, "index": "ABC".index(name), "names": list("ABC")},
                "group_member": name}

    def member(self, name, out, lead=0.0, fail_before_ready=False):
        def run():
            time.sleep(lead)
            c = self.cfg(name)
            if fail_before_ready:
                out[name] = [self.dg.test_group_fail(reason="setup broke", config=c)]
                return
            out[name] = [self.dg.test_group_ready(config=c, context={}),
                         self.dg.test_group_wait_go(timeout=10, config=c, context={},
                                                    peers_env=_os.path.join(self.tmp, f"{name}.env"))]
            if out[name][-1][0]:
                out[name].append(self.dg.test_group_barrier(name="done", timeout=10, config=c, context={}))
        t = threading.Thread(target=run)
        t.start()
        return t

    def test_all_members_go_together(self):
        out = {}
        ts = [self.member("A", out), self.member("B", out, 0.3), self.member("C", out, 0.6)]
        for t in ts:
            t.join(15)
        for n in "ABC":
            self.assertEqual([r[0] for r in out[n]], [True, True, True], out[n])
        self.assertIn('PEER_C_HOSTNAME=', open(_os.path.join(self.tmp, "A.env")).read())
        self.assertEqual(gh.status("g1")["phase"], "go")

    def test_failing_member_releases_nobody(self):
        out = {}
        ts = [self.member("A", out), self.member("C", out, 0.2), self.member("B", out, 0.4, fail_before_ready=True)]
        for t in ts:
            t.join(15)
        for n in "AC":
            self.assertFalse(out[n][1][0], out[n])
            self.assertIn("group aborted", out[n][1][1])
            self.assertIn("setup broke", out[n][1][1])
        self.assertEqual(gh.status("g1")["phase"], "aborted")

    def test_not_in_group(self):
        ok, why = self.dg.test_group_ready(config={}, context={})
        self.assertFalse(ok)

    def test_wait_times_out(self):
        ok, why = self.dg.test_group_wait_go(timeout=1, config=self.cfg("A"), context={})
        self.assertFalse(ok)
        self.assertIn("timeout", why)

    def test_wait_stops_on_local_stop(self):
        ctx = {"abort": True}
        ok, why = self.dg.test_group_wait_go(timeout=30, config=self.cfg("A"), context=ctx)
        self.assertFalse(ok)
        self.assertIn("stopped", why)


if __name__ == "__main__":
    unittest.main()
