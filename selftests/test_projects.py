"""projecthelper (container registry, projects, borrowed pins / tool refs, build scope) on a throwaway DB (python3 -m unittest test_projects)."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import dbhelper
from dbhelper import db
import buildhelper
import projecthelper
import testsrcpaths

OWNER, CLONE = "owner--i386", "clone--i386"


def stub(dirpath, name, archtype="i386"):
    os.makedirs(dirpath, exist_ok=True)
    with open(os.path.join(dirpath, "__testparent__.py"), "w") as f:
        f.write(f'PARENT = {{"name": "{name}", "archtype": "{archtype}", "platform": "p"}}\n')
    with open(os.path.join(dirpath, f"__testlist__{name}.py"), "w") as f:
        f.write("CONFIG = {}\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.testsrc = os.path.join(self.tmp, "testsrc")
        self.src = os.path.join(self.testsrc, "sourcedir")
        os.makedirs(self.src)
        patches = [
            mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
            mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
            mock.patch.object(testsrcpaths, "SOURCEDIR", self.src),
            mock.patch.object(testsrcpaths, "TESTSRC_BASE", self.testsrc),
            mock.patch.object(buildhelper, "container_slots", lambda c=None: ("A", "B")),
            mock.patch.object(buildhelper, "_schema_ready", False),
            mock.patch.object(projecthelper, "_schema_ready", False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)


class RegistryTest(Base):
    def test_scan_registers_reports_orphans_and_drops_gone(self):
        stub(os.path.join(self.src, "a"), "a")
        stub(os.path.join(self.src, "grp", "b"), "b")
        os.makedirs(os.path.join(self.src, "loose"))
        open(os.path.join(self.src, "loose", "__testlist__x.py"), "w").close()

        s = projecthelper.scan()
        self.assertEqual(sorted(a["dir"] for a in s["added"]), ["a", "grp/b"])
        self.assertEqual([a["container"] for a in s["added"] if a["dir"] == "a"], ["a--i386"])
        self.assertEqual(s["orphans"], ["loose"])
        self.assertEqual(sorted(projecthelper.registered_dirs()),
                         [os.path.join(self.src, "a"), os.path.join(self.src, "grp", "b")])

        s = projecthelper.scan()
        self.assertEqual((s["added"], s["kept"]), ([], 2))

        shutil.rmtree(os.path.join(self.src, "grp"))
        s = projecthelper.scan()
        self.assertEqual([r["dir"] for r in s["removed"]], ["grp/b"])

    def test_scan_refuses_when_sourcedir_looks_empty(self):
        stub(os.path.join(self.src, "a"), "a")
        projecthelper.scan()
        shutil.rmtree(os.path.join(self.src, "a"))
        with self.assertRaises(projecthelper.ProjectError):
            projecthelper.scan()
        self.assertEqual(len(projecthelper.list_registered()), 1)

    def test_bad_stub_is_registered_with_its_error(self):
        os.makedirs(os.path.join(self.src, "bad"))
        with open(os.path.join(self.src, "bad", "__testparent__.py"), "w") as f:
            f.write("PARENT = {'name': 'bad'}\n")
        s = projecthelper.scan()
        self.assertEqual([e["dir"] for e in s["errors"]], ["bad"])
        self.assertIn("missing", s["errors"][0]["error"])

    def test_seed_once_and_register_dir_only_after_seeding(self):
        a = os.path.join(self.src, "a")
        stub(a, "a")
        self.assertIsNone(projecthelper.registered_dirs())
        self.assertFalse(projecthelper.register_dir(a))
        self.assertTrue(projecthelper.seed([a]))
        self.assertFalse(projecthelper.seed([a]))
        b = os.path.join(self.src, "b")
        stub(b, "b")
        self.assertTrue(projecthelper.register_dir(b))
        self.assertEqual(sorted(projecthelper.registered_dirs()), [a, b])

    def test_walk_matches_depth_limit(self):
        stub(os.path.join(self.src, "x", "y", "c"), "c")
        stub(os.path.join(self.src, "x", "y", "z", "d"), "d")
        found, _ = projecthelper.find_container_dirs(self.src, 3)
        self.assertEqual(found, [os.path.join(self.src, "x", "y", "c")])


class ProjectTest(Base):
    def test_projects_and_membership(self):
        p = projecthelper.create_project("RMM", "86Box", [OWNER, CLONE])
        self.assertEqual(p["members"], [CLONE, OWNER])
        self.assertTrue(projecthelper.shares_project(OWNER, CLONE))
        self.assertFalse(projecthelper.shares_project(OWNER, "other--i386"))
        with self.assertRaises(projecthelper.ProjectError):
            projecthelper.create_project("RMM")
        projecthelper.set_members(p["id"], remove=[CLONE])
        self.assertFalse(projecthelper.shares_project(OWNER, CLONE))
        self.assertEqual([x["name"] for x in projecthelper.projects_of(OWNER)], ["RMM"])
        projecthelper.delete_project(p["id"])
        self.assertEqual(projecthelper.list_projects(), [])


class BorrowedPinTest(Base):
    def setUp(self):
        super().setUp()
        # a system build: nothing to snapshot; sys.executable exists, so store_exists is true
        self.bid = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        self.ref = buildhelper.get_build(self.bid)["ref"]

    def test_borrow_needs_a_shared_project(self):
        with self.assertRaises(buildhelper.BuildError):
            buildhelper.set_ab(CLONE, "A", self.ref)
        p = projecthelper.create_project("RMM", members=[OWNER, CLONE])
        buildhelper.set_ab(CLONE, "A", self.ref)

        st = buildhelper.slot_state(CLONE, output_key="box_binary")["A"]
        self.assertEqual((st["build"]["id"], st["pinned"], st["borrowed"], st["revoked"]),
                         (self.bid, True, OWNER, False))
        self.assertIn("box_binary", buildhelper.output_keys_for(CLONE))
        ov = buildhelper.override_for(CLONE, slot="A", keys=["box_binary"])
        self.assertEqual(ov["builds"], {"box_binary": self.bid})
        self.assertEqual(buildhelper.override_for(CLONE, build_id=self.ref)["build_id"], self.bid)

        # owner's own state is untouched by the borrower
        self.assertIsNone(buildhelper.slot_state(OWNER, output_key="box_binary")["A"]["borrowed"])

        projecthelper.set_members(p["id"], remove=[CLONE])
        st = buildhelper.slot_state(CLONE, output_key="box_binary")["A"]
        self.assertEqual((st["build"], st["pinned"], st["revoked"]), (None, False, True))
        with self.assertRaises(buildhelper.BuildError):
            buildhelper.override_for(CLONE, build_id=self.ref)

    def test_borrowed_build_stays_read_only_and_hiding_drops_every_pin(self):
        projecthelper.create_project("RMM", members=[OWNER, CLONE])
        buildhelper.set_ab(CLONE, "A", self.ref)
        with self.assertRaises(buildhelper.BuildError):
            buildhelper.update_build(self.bid, CLONE, label="mine now")
        buildhelper.update_build(self.bid, OWNER, hidden=True)
        self.assertFalse(buildhelper.slot_state(CLONE, output_key="box_binary")["A"]["pinned"])


class StaleSlotWarningTest(Base):
    def test_missing_store_file_warns_instead_of_silent_fallback(self):
        old = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        st = buildhelper.slot_state(OWNER, output_key="box_binary")["A"]
        self.assertIsNone(st["warning"])
        newer = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        conn = buildhelper._connect()
        conn.execute("UPDATE build_object SET source = 'run', store_path = ? WHERE id = ?",
                     (os.path.join(self.tmp, "gone", "86Box"), newer))
        conn.commit()
        conn.close()
        st = buildhelper.slot_state(OWNER, output_key="box_binary")["A"]
        self.assertEqual(st["build"]["id"], old)
        self.assertIn("needs maintenance", st["warning"])


class StalePinWarningTest(Base):
    def test_pin_older_than_newest_warns(self):
        old = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        buildhelper.set_ab(OWNER, "A", old, output_key="box_binary")
        self.assertIsNone(buildhelper.slot_state(OWNER, output_key="box_binary")["A"]["warning"])
        buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        st = buildhelper.slot_state(OWNER, output_key="box_binary")["A"]
        self.assertTrue(st["pinned"])
        self.assertIn("STALE PIN", st["warning"] or "")


class FollowLatestTest(Base):
    def test_follow_latest_ignores_old_pin_and_refuses_new_ones(self):
        old = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        buildhelper.set_ab(OWNER, "A", old, output_key="box_binary")
        new = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        with mock.patch.object(buildhelper, "_parent", lambda c: {"ab_follow_latest": True}):
            st = buildhelper.slot_state(OWNER, output_key="box_binary")["A"]
            self.assertEqual(st["build"]["id"], new)
            self.assertFalse(st["pinned"])
            self.assertIsNone(st["warning"])
            self.assertIsNone(buildhelper.check_new_build(new))
            with self.assertRaises(buildhelper.BuildError):
                buildhelper.set_ab(OWNER, "A", old, output_key="box_binary")
            buildhelper.set_ab(OWNER, "A", None, output_key="box_binary")


class NewBuildCheckTest(Base):
    def test_new_build_held_off_by_pin_warns(self):
        old = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        buildhelper.set_ab(OWNER, "A", old, output_key="box_binary")
        new = buildhelper.register_system(OWNER, sys.executable, "box_binary", slot="A")
        self.assertIn("NOT slot A", buildhelper.check_new_build(new))
        buildhelper.set_ab(OWNER, "A", None, output_key="box_binary")
        self.assertIsNone(buildhelper.check_new_build(new))


class ToolRefTest(Base):
    def setUp(self):
        super().setUp()
        store = os.path.join(self.tmp, "store")     # a tool's snapshot must live under BUILD_STORE
        p = mock.patch.object(buildhelper, "BUILD_STORE", store)
        p.start()
        self.addCleanup(p.stop)
        os.makedirs(os.path.join(store, "owner"))
        self.out = os.path.join(store, "owner", "VGAPLAY.EXE")
        open(self.out, "w").close()
        buildhelper.insert_captured_tools(OWNER, "owner.tool", "tool", None, [{
            "name": "vgaplay_exe", "orig_path": "R:/build/VGAPLAY.EXE", "store_path": "owner/VGAPLAY.EXE",
            "filename": "VGAPLAY.EXE", "file_size": 0, "md5": "0" * 32,
            "src_hash": None, "src_paths": []}])
        self.cfg = {"steps": [{"action": "x", "param": {"exe": "{vgaplay_exe}"}}]}

    def test_borrowed_token_binds_to_owner_output(self):
        # unknown token: left alone (it's not a tool here)
        cfg, rows = buildhelper.apply_tools(CLONE, self.cfg, self.cfg["steps"])
        self.assertEqual(rows, [])
        # a tool reporting a store path outside BUILD_STORE (the builder's R: ramdisk) is never registered
        buildhelper.insert_captured_tools(OWNER, "owner.tool", "tool", None, [{
            "name": "ramdisk_exe", "orig_path": "R:/x/R.EXE", "store_path": "R:/x/R.EXE",
            "filename": "R.EXE", "file_size": 0, "md5": "1" * 32, "src_hash": None, "src_paths": []}])
        self.assertEqual(buildhelper.list_tools(OWNER, name="ramdisk_exe"), [])
        with self.assertRaises(projecthelper.ProjectError):
            projecthelper.set_tool_ref(CLONE, "vgaplay_exe", OWNER)
        p = projecthelper.create_project("RMM", members=[OWNER, CLONE])
        projecthelper.set_tool_ref(CLONE, "{vgaplay_exe}", OWNER)
        cfg, rows = buildhelper.apply_tools(CLONE, self.cfg, self.cfg["steps"])
        self.assertEqual(cfg["vgaplay_exe"], self.out)
        reg = {e["name"]: e for e in buildhelper.tool_registry(CLONE)}
        self.assertEqual((reg["vgaplay_exe"]["owner"], reg["vgaplay_exe"]["shared"]), (OWNER, True))

        projecthelper.delete_project(p["id"])
        with self.assertRaises(buildhelper.BuildError):
            buildhelper.apply_tools(CLONE, self.cfg, self.cfg["steps"])


class BuildScopeTest(Base):
    def test_outside_writes(self):
        own = os.path.join(self.src, "mine")
        other = os.path.join(self.src, "theirs", "GIT_SRC_ROOT", "A", "86Box")
        paths = [("inside", os.path.join(own, "out", "86Box")),
                 ("relative", "build/86Box"),
                 ("other", other),
                 ("shared", os.path.join(self.testsrc, "images", "x.img")),
                 ("hostlocal", "/var/tmp/reactos_build/bootcd.iso"),
                 ("windows", "C:/build_86box_winlocal/src/86Box.exe")]
        bad = projecthelper.outside_writes(own, paths)
        self.assertEqual([k for k, _ in bad], ["other", "shared"])

    def test_check_build_scope(self):
        own = os.path.join(self.src, "mine")
        ok = {"build_output": "box_binary", "box_binary": "{projbasedir}mine/out/86Box",
              "projbasedir": self.src + "/", "tool_outputs": {"t": "{projbasedir}mine/T.EXE"}}
        buildhelper.check_build_scope(own, ok)
        bad = dict(ok, build_workdir="{projbasedir}theirs/GIT_SRC_ROOT/A")
        with self.assertRaises(buildhelper.BuildError) as cm:
            buildhelper.check_build_scope(own, bad)
        self.assertIn("build_workdir", str(cm.exception))


class StatusTest(Base):
    """build_status on a real git tree (dirty, like most registered builds), tool_status, system_status."""

    def git(self, *args):
        import subprocess
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", self.repo, *args],
                       check=True, capture_output=True)

    def setUp(self):
        super().setUp()
        p = mock.patch.object(buildhelper, "BUILD_STORE", os.path.join(self.tmp, "store"))
        p.start()
        self.addCleanup(p.stop)
        buildhelper._tree_cache.clear()
        self.repo = os.path.join(self.src, "own", "GIT_SRC_ROOT", "A")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.write("main.c", "int main(){}\n")
        self.git("add", "main.c")
        self.git("commit", "-qm", "one")
        self.write("main.c", "int main(){return 1;}\n")     # dirty tree, like real builds
        self.out = os.path.join(self.repo, "86Box")
        self.write("86Box", "build one")
        self.bid = buildhelper.register_manual(OWNER, self.out, "box_binary", repo=self.repo)
        # the build happened after the edit
        t = buildhelper.get_build(self.bid)["created_at"]
        os.utime(os.path.join(self.repo, "main.c"), (t - 60, t - 60))

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as f:
            f.write(text)

    def status(self):
        buildhelper._tree_cache.clear()
        return buildhelper.build_status(buildhelper.get_build(self.bid))

    def test_dirty_build_current_until_edited(self):
        self.assertEqual(self.status()["state"], "current")
        self.write("main.c", "int main(){return 2;}\n")
        st = self.status()
        self.assertEqual((st["state"], st["edited"]), ("stale", ["main.c"]))

    def test_head_moved(self):
        self.git("commit", "-qam", "two")
        st = self.status()
        self.assertEqual(st["state"], "stale")
        self.assertIn("1 commits later", st["why"])

    def test_output_rebuilt(self):
        self.write("86Box", "build two")
        self.assertEqual(self.status()["state"], "stale")

    def test_missing_snapshot_and_unreadable_repo(self):
        os.remove(buildhelper.get_build(self.bid)["store_path"])
        self.assertEqual(self.status()["state"], "missing")

    def test_unreadable_repo(self):
        shutil.rmtree(os.path.join(self.repo, ".git"))
        self.assertEqual(self.status()["state"], "unknown")

    def test_tool_and_system(self):
        src = os.path.join(self.tmp, "SRC.C")
        with open(src, "w") as f:
            f.write("a")
        os.makedirs(os.path.join(buildhelper.BUILD_STORE, "o"), exist_ok=True)
        out = os.path.join(buildhelper.BUILD_STORE, "o", "T.EXE")
        open(out, "w").close()
        buildhelper.insert_captured_tools(OWNER, "o.t", "t", None, [{
            "name": "t_exe", "orig_path": out, "store_path": "o/T.EXE", "filename": "T.EXE",
            "file_size": 0, "md5": "0" * 32, "src_hash": buildhelper.source_hash([src]),
            "src_paths": [src]}])
        tid = buildhelper.list_tools(OWNER, name="t_exe")[0]["id"]
        self.assertEqual(buildhelper.tool_status(buildhelper.get_tool(tid))["state"], "current")
        # different size: the app's per-file hash cache keys on (size, mtime), and a same-size
        # rewrite inside one timestamp tick would read as unchanged
        with open(src, "w") as f:
            f.write("bb")
        self.assertEqual(buildhelper.tool_status(buildhelper.get_tool(tid))["state"], "stale")
        self.assertEqual(buildhelper.system_status(sys.executable)["state"], "current")
        self.assertEqual(buildhelper.system_status("no-such-emulator-xyz")["state"], "missing")


if __name__ == "__main__":
    unittest.main()
