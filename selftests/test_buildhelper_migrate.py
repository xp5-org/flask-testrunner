"""ensure_schema must bring any earlier report.sqlite (none at all, or an older build/run_build layout) up to date."""
import os, sqlite3, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import dbhelper, buildhelper

OLD_BUILD_OBJECT = ("CREATE TABLE build_object(id INTEGER PRIMARY KEY AUTOINCREMENT, container TEXT NOT NULL, "
                    "test_id TEXT, variant TEXT, report_id INTEGER, created_at REAL, source TEXT, output_key TEXT, "
                    "orig_path TEXT, store_path TEXT, filename TEXT, file_size INTEGER, md5 TEXT, sha256 TEXT, "
                    "repo_path TEXT, git_sha TEXT, git_branch TEXT, git_dirty INTEGER, git_subject TEXT, "
                    "label TEXT, hidden INTEGER DEFAULT 0)")
OLD_RUN_BUILD = ("CREATE TABLE run_build(id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL, "
                 "container TEXT, test_id TEXT, slot TEXT, output_key TEXT, path_used TEXT, md5 TEXT, build_id INTEGER)")


class MigrateTest(unittest.TestCase):
    def migrate(self, *old_ddl):
        path = os.path.join(tempfile.mkdtemp(), "report.sqlite")
        conn = sqlite3.connect(path)
        for ddl in old_ddl:
            conn.execute(ddl)
        conn.commit()
        conn.close()
        buildhelper._schema_ready = False
        with mock.patch.object(dbhelper, "_may_write_schema", lambda: True), \
             mock.patch.object(buildhelper.db, "DB_PATH", path, create=True):
            buildhelper.ensure_schema()
            self.addCleanup(setattr, buildhelper, "_schema_ready", False)
            return buildhelper.list_builds("newproject"), sqlite3.connect(path)

    def test_no_database(self):
        rows, conn = self.migrate()
        self.assertEqual(rows, [])
        self.assertIn("platform", [r[1] for r in conn.execute("PRAGMA table_info(run_build)")])

    def test_old_layout(self):
        rows, conn = self.migrate(OLD_BUILD_OBJECT, OLD_RUN_BUILD)
        self.assertEqual(rows, [])
        for table in ("build_object", "run_build"):
            self.assertIn("platform", [r[1] for r in conn.execute(f"PRAGMA table_info({table})")])

    def test_runtime_prereqs_column(self):
        _rows, conn = self.migrate(OLD_BUILD_OBJECT, OLD_RUN_BUILD)
        self.assertIn("runtime_prereqs", [r[1] for r in conn.execute("PRAGMA table_info(build_object)")])

    def test_cell_backfilled_from_report_tag(self):
        _rows, conn = self.migrate(
            OLD_BUILD_OBJECT, OLD_RUN_BUILD,
            "CREATE TABLE report(id INTEGER PRIMARY KEY, path TEXT, tags TEXT)",
            "INSERT INTO report VALUES (1, 'a', '{\"cell\": \"loop_awgn\"}'), (2, 'b', NULL), (3, 'c', 'not json')",
            "INSERT INTO run_build(report_id, container, slot) VALUES (1, 'c', 'B'), (2, 'c', 'B'), (3, 'c', 'B')")
        self.assertEqual([r[0] for r in conn.execute("SELECT cell FROM run_build ORDER BY report_id")],
                         ["loop_awgn", None, None])


class RuntimePrereqsTest(unittest.TestCase):
    """A build carries what its host must have to run it; a run takes those beside CONFIG["prereqs"]."""

    def test_elf_lists_needed_minus_libc(self):
        exe = sys.executable if os.path.isfile(sys.executable) else "/bin/ls"
        needed = buildhelper.elf_needed(os.path.realpath(exe))
        self.assertIsNotNone(needed)
        rp = buildhelper.file_runtime_prereqs(os.path.realpath(exe))
        self.assertEqual(rp["method"], "elf")
        self.assertNotIn("lib:libc.so.6", rp["prereqs"])
        self.assertEqual(rp["prereqs"], [f"lib:{n}" for n in needed if not buildhelper._LIBC_SONAMES.match(n)])

    def test_non_elf_has_none(self):
        self.assertEqual(buildhelper.file_runtime_prereqs(__file__)["prereqs"], [])
        self.assertIsNone(buildhelper.elf_needed(__file__))

    def test_system_install_is_its_docker_component(self):
        rp = buildhelper.system_runtime_prereqs("/usr/local/bin/86box")
        if os.path.isfile(os.path.join(buildhelper.DOCKER_PKGS, "86box.apt")):
            self.assertEqual(rp["prereqs"], ["docker:86box"])
        self.assertEqual(buildhelper.system_runtime_prereqs("nosuchemu")["prereqs"], [])

    def test_run_takes_the_files_prereqs_when_unregistered(self):
        exe = os.path.realpath(sys.executable)
        got = buildhelper.run_prereqs({"output_key": "box_binary", "path_used": exe, "build_id": None})
        want = buildhelper.file_runtime_prereqs(exe)["prereqs"]
        self.assertEqual((got or {}).get("prereqs") or [], want)

    def test_toolaudit_merges_build_prereqs(self):
        sys.path.insert(0, "/testsrc/pyhelpers")
        import toolaudit
        cfg = {"prereqs": ["bin:sh"], "_build_prereqs": {"prereqs": ["lib:libz.so.1", "bin:sh"],
                                                          "packages": {"libz.so.1": "zlib1g"}}}
        rows = toolaudit.check_prereqs(cfg)
        self.assertEqual([r["prereq"] for r in rows], ["bin:sh", "lib:libz.so.1"])
        self.assertEqual(toolaudit._apt_package(rows[1]), "zlib1g")


class TargetSlotTest(unittest.TestCase):
    """One lane, two products: build_slot_fixed picks the slot, build_target keeps linux_x86_64 and linux_i586 apart."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.dir = tmp
        buildhelper._schema_ready = False
        for patch in (mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
                      mock.patch.object(buildhelper.db, "DB_PATH", os.path.join(tmp, "report.sqlite"), create=True),
                      mock.patch.object(buildhelper, "BUILD_STORE", os.path.join(tmp, "store")),
                      mock.patch.object(buildhelper, "_parent", lambda c: {}),
                      mock.patch.object(buildhelper, "_default_run_slot", lambda c: None),
                      mock.patch.object(buildhelper, "host_platform", lambda: "linux"),
                      mock.patch.object(buildhelper, "host_target", lambda: "linux_x86_64")):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(setattr, buildhelper, "_schema_ready", False)
        buildhelper.ensure_schema()

    def build(self, name, target, slot, launched=None):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(name)
        cfg = {"build_output": "modem_zip", "modem_zip": path, "build_platform": target.split("_")[0],
               "build_target": target, "build_slot_fixed": slot}
        caps = buildhelper.capture_from_run("t", cfg, "c")
        return buildhelper.get_build(buildhelper.insert_captured_from_run("c", "t", None, None, caps, slot=launched)[0])

    def test_fixed_slot_wins_over_launch_slot(self):
        b = self.build("c89.zip", "linux_x86_64", "B", launched="A")
        self.assertEqual((b["slot"], b["target"], b["output_key"]), ("B", "linux_x86_64", "modem_zip"))

    def test_target_keeps_arches_apart(self):
        qt = self.build("qt.zip", "linux_x86_64", "A")
        c89 = self.build("c89.zip", "linux_x86_64", "B")
        i586 = self.build("c89fb.zip", "linux_i586", "B")
        ab = buildhelper.get_ab("c", "linux", "modem_zip", target="linux_x86_64")
        self.assertEqual((ab["A"]["id"], ab["B"]["id"]), (qt["id"], c89["id"]))
        self.assertEqual(buildhelper.get_ab("c", "linux", "modem_zip", target="linux_i586")["B"]["id"], i586["id"])
        o = buildhelper.override_for("c", slot="B", keys=["modem_zip"])
        self.assertEqual(o["build_id"], c89["id"])
        self.assertEqual(buildhelper.override_for("c", slot="B", keys=["modem_zip"], target="linux_i586")["build_id"],
                         i586["id"])

    def test_universal_serves_every_arch_and_pins_are_per_target(self):
        uni = self.build("mac.zip", "macos_universal", "B")
        self.assertEqual(buildhelper.get_ab("c", "macos", "modem_zip", target="macos_arm64")["B"]["id"], uni["id"])
        old = self.build("c89.zip", "linux_x86_64", "B")
        self.build("c89b.zip", "linux_x86_64", "B")
        fb = self.build("fb.zip", "linux_i586", "B")
        buildhelper.set_ab("c", "B", old["num"])
        self.assertEqual(buildhelper.get_ab("c", "linux", "modem_zip", target="linux_x86_64")["B"]["id"], old["id"])
        self.assertEqual(buildhelper.get_ab("c", "linux", "modem_zip", target="linux_i586")["B"]["id"], fb["id"])
        buildhelper.set_ab("c", "B", None, platform="linux")
        self.assertFalse(buildhelper.slot_state("c", "linux", "modem_zip", target="linux_x86_64")["B"]["pinned"])

    def test_bad_target_registers_nothing(self):
        self.assertEqual(buildhelper.capture_from_run("t", {"build_output": "k", "k": "/x", "build_target": "linux"}), [])
        self.assertEqual(buildhelper.normalize_target("Linux_AMD64"), "linux_x86_64")
        self.assertTrue(buildhelper.target_matches(None, "linux_i586"))
        self.assertFalse(buildhelper.target_matches("linux_i586", "linux_x86_64"))

    def test_results_per_cell_slot_and_target(self):
        conn = buildhelper._connect()
        conn.execute("CREATE TABLE IF NOT EXISTS report(id INTEGER PRIMARY KEY, path TEXT, tags TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS test_result(report_id INTEGER, status TEXT)")
        runs = [(1, "A", "linux_x86_64", "loop", "FAIL"), (2, "B", "linux_x86_64", "loop", "PASS"),
                (3, "B", "linux_x86_64", "awgn", "PASS"), (4, "B", "linux_i586", "loop", "FAIL"),
                (5, "B", "linux_x86_64", "loop", "FAIL"), (6, "B", "linux_x86_64", None, "PASS")]
        for rid, _s, _t, _c, status in runs:
            conn.execute("INSERT INTO report(id, path) VALUES (?, ?)", (rid, f"r{rid}"))
            conn.execute("INSERT INTO test_result VALUES (?, ?)", (rid, status))
        conn.commit()
        conn.close()
        for rid, slot, target, cell, _st in runs:
            buildhelper.record_run(rid, "c", "t", {"slot": slot, "output_key": "modem_zip", "target": target}, cell=cell)
        res, platforms = buildhelper._latest_slot_runs("c")
        b = res["t"]["B"]
        self.assertEqual(sorted(b["by_cell"]), ["", "awgn", "loop"])
        self.assertEqual(b["by_cell"]["loop"]["by_platform"]["linux_x86_64"]["report_id"], 5)
        self.assertEqual(b["by_cell"]["loop"]["by_platform"]["linux_i586"]["status"], "FAIL")
        self.assertEqual(b["by_cell"]["awgn"]["latest"]["status"], "PASS")
        self.assertEqual((b["latest"]["report_id"], b["by_platform"]["linux_x86_64"]["report_id"]), (6, 6))
        self.assertEqual(res["t"]["A"]["by_cell"]["loop"]["latest"]["status"], "FAIL")
        self.assertEqual(platforms, ["linux_i586", "linux_x86_64"])


if __name__ == "__main__":
    unittest.main()
