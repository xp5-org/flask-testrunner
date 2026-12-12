"""Container page status cells: each Status cell holds one status word, PASS, FAIL, WARN or SKIP, or a dash when never
run, coloured green, red, warn orange or gray (python3 -m unittest test_status_cell). Throwaway DB and sourcedir; a mock
A/B container with one testlist per status and every test marked stale against a parent build."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import dbhelper
from dbhelper import db
import testsrcpaths
import buildhelper
import projecthelper
import apphelpers

CID = "stmock--i386"
STATUSES = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "skip": "SKIP", "never": None}
WANT_CLASS = {"PASS": "green", "FAIL": "red", "WARN": "warn", "SKIP": "gray", None: "gray unrun"}
ALLOWED = {"PASS", "FAIL", "WARN", "SKIP"}
CSS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "style.css")


def text_of(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", fragment)).strip()


class StatusCellTest(unittest.TestCase):
    BY_PLATFORM = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.testsrc = os.path.join(self.tmp, "testsrc")
        self.src = os.path.join(self.testsrc, "sourcedir")
        os.makedirs(self.src)
        import test_runner
        import app as appmod
        patches = [
            mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
            mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
            mock.patch.object(testsrcpaths, "SOURCEDIR", self.src),
            mock.patch.object(testsrcpaths, "TESTSRC_BASE", self.testsrc),
            mock.patch.object(buildhelper, "BUILD_STORE", os.path.join(self.testsrc, "build_store")),
            mock.patch.object(buildhelper, "_schema_ready", False),
            mock.patch.object(projecthelper, "_schema_ready", False),
            mock.patch.object(test_runner, "TESTSRC_ROOT", self.src),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        sys.path.insert(0, self.src)
        self.addCleanup(sys.path.remove, self.src)
        self.addCleanup(apphelpers.clear_registries)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        db._host_columns_ok = False
        self.addCleanup(setattr, db, "_host_columns_ok", False)
        db.init_report_db()
        self.make_container()
        test_runner.reload_tests(force=True)
        p = mock.patch.object(test_runner, "reload_tests", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)

        # each testlist's newest slot A run has its status; every test is also stale against a parent's newer build
        runs = {}
        for i, (stem, st) in enumerate(STATUSES.items()):
            if st:
                run = {"status": st, "report_path": f"r{i}/stmock.{stem}.html", "report_id": i + 1}
                by_platform = {"linux": run}
                if self.BY_PLATFORM:
                    by_platform = {"linux": {"status": "PASS", "report_path": f"p{i}/x.html", "report_id": 0},
                                   "macos_universal": run}
                runs[f"stmock.__testlist__{stem}"] = {"A": {"latest": run, "by_platform": by_platform, "by_cell": {}}}
        platforms = ["linux", "macos_universal"] if self.BY_PLATFORM else ["linux"]
        stale = {f"stmock.__testlist__{stem}": {"A": {"lane": "box_binary", "owner": "parent--i386",
                                                      "ran": "parent--i386@1", "now": "parent--i386@2"}}
                 for stem in STATUSES}
        for name, value in (("latest_slot_runs", lambda c: (runs, platforms)),
                            ("dependency_view", lambda c, platform=None: {"parents": [{
                                "container": "parent--i386", "lanes": ["box_binary"], "slots": ["A"],
                                "resolved": []}], "children": []}),
                            ("dependency_staleness", lambda c: stale)):
            p = mock.patch.object(buildhelper, name, value)
            p.start()
            self.addCleanup(p.stop)

        appmod.app.testing = True
        self.client = appmod.app.test_client()

    def make_container(self):
        S = os.path.join(self.src, "stmock")
        os.makedirs(S)
        with open(os.path.join(S, "__testparent__.py"), "w") as f:
            f.write('PARENT = {"name": "stmock", "archtype": "i386", "platform": "MSDOS i386",\n'
                    f' "ab_testing": True, "build_tracker": True, "build_slots": ["A"], "status_by_platform": {self.BY_PLATFORM}}}\n')
        for stem in STATUSES:
            with open(os.path.join(S, f"__testlist__{stem}.py"), "w") as f:
                f.write('from apphelpers import init_test_env\n'
                        f'CONFIG = {{"parent": "stmock", "function": "{stem}", "projdir": "stmock",'
                        f' "projbasedir": "{self.src}/", "structure": {{"project": {{"_rel": "{{projdir}}"}}}},'
                        ' "steps": [{"action": "test_hostbuild", "param": {"command": "true"}, "subaction": ""}]}\n'
                        'PATHS = init_test_env(CONFIG, __name__)\n')

    def page(self):
        r = self.client.get(f"/test/{CID}")
        self.assertEqual(r.status_code, 200, r.data[:500])
        return r.get_data(as_text=True)

    def row(self, text, stem):
        i = text.index(f'<tr class="test-row" data-internal="stmock.__testlist__{stem}"')
        return text[i:text.index("</tr>", i)]

    def status_cells(self, row):
        return re.findall(r'<td class="cell-status ([^"]*)">(.*?)</td>', row, re.S)

    def test_table_status_cell_has_one_status_word(self):
        text = self.page()
        for stem, st in STATUSES.items():
            with self.subTest(stem=stem):
                cells = self.status_cells(self.row(text, stem))
                self.assertEqual(len(cells), 1, cells)
                body = cells[0][1]
                self.assertNotIn("dep-stale", body)
                self.assertNotIn("stale", text_of(body))
                if st:
                    self.assertIn(text_of(body), ALLOWED)
                    self.assertEqual(text_of(body), st)
                    self.assertEqual(len(re.findall(r"<a |<span", body)), 1, body)
                else:
                    self.assertEqual(text_of(body), "—")

    def test_table_status_cell_colour(self):
        text = self.page()
        for stem, st in STATUSES.items():
            with self.subTest(stem=stem):
                cls, body = self.status_cells(self.row(text, stem))[0]
                self.assertEqual(cls.strip(), WANT_CLASS[st])
                if st:
                    self.assertIn(f"/reports/r", body)

    def test_card_slot_status_has_one_status_word(self):
        text = self.page()
        for stem, st in STATUSES.items():
            with self.subTest(stem=stem):
                i = text.index(f'class="test-card')
                k = text.index(f'data-internal="stmock.__testlist__{stem}" data-type', i)
                card = text[text.rindex('<div class="test-card', 0, k):text.index('<button', k)]
                slot = card[card.index('<span class="slot-status">'):]
                self.assertNotIn("dep-stale", slot)
                self.assertTrue(text_of(slot).startswith(f"A: {st or 'N/A'}"), text_of(slot))
                self.assertIn(f'class="status-link {WANT_CLASS[st]}"' if st else f'class="{WANT_CLASS[st]}"', slot)

    def test_status_classes_are_green_red_orange_gray(self):
        with open(CSS) as f:
            css = f.read()
        want = {"green": "#d4edda", "red": "#f8d7da", "warn": "#ffe0b2", "gray": "#e2e3e5"}
        for cls, colour in want.items():
            with self.subTest(cls=cls):
                rule = re.search(rf"^\.{cls}\s*{{([^}}]*)}}", css, re.M)
                self.assertIsNotNone(rule, cls)
                self.assertIn(colour, rule.group(1))
                self.assertIn("!important", rule.group(1))


class StatusCellByPlatformTest(StatusCellTest):
    """The same checks on a container with status_by_platform and runs on two systems: the table cell still holds
    one status word, the worst system's, with no system name in it."""
    BY_PLATFORM = True


class TargetFoldTest(unittest.TestCase):
    """One testlist's runs with and without its build target recorded give one status line per system, the newest."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for p in (mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
                  mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
                  mock.patch.object(buildhelper, "_schema_ready", False)):
            p.start()
            self.addCleanup(p.stop)
        db._host_columns_ok = False
        self.addCleanup(setattr, db, "_host_columns_ok", False)
        db.init_report_db()
        buildhelper.ensure_schema()
        buildhelper._slot_runs_cache.clear()
        self.addCleanup(buildhelper._slot_runs_cache.clear)

    def add(self, rid, status, target, test="tf.__testlist__mac", cell=None):
        conn = buildhelper._connect()
        conn.execute("INSERT INTO report (id, path) VALUES (?, ?)", (rid, f"r{rid}/x.html"))
        conn.execute("INSERT INTO test_result (report_id, status) VALUES (?, ?)", (rid, status))
        conn.execute("INSERT INTO run_build (report_id, container, test_id, slot, platform, target, cell)"
                     " VALUES (?, 'tf--i386', ?, 'B', 'macos', ?, ?)", (rid, test, target, cell))
        conn.commit()
        conn.close()

    def runs(self):
        return buildhelper._latest_slot_runs("tf--i386")

    def test_newer_target_run_wins(self):
        self.add(1, "PASS", None)
        self.add(2, "FAIL", "macos_universal")
        runs, plats = self.runs()
        sr = runs["tf.__testlist__mac"]["B"]
        self.assertEqual(list(sr["by_platform"]), ["macos_universal"])
        self.assertEqual(sr["by_platform"]["macos_universal"]["report_id"], 2)
        self.assertEqual(list(sr["by_cell"][""]["by_platform"]), ["macos_universal"])
        self.assertEqual(plats, ["macos_universal"])

    def test_newer_untargeted_run_wins(self):
        self.add(1, "FAIL", "macos_universal")
        self.add(2, "PASS", None)
        sr = self.runs()[0]["tf.__testlist__mac"]["B"]
        self.assertEqual(list(sr["by_platform"]), ["macos_universal"])
        self.assertEqual(sr["by_platform"]["macos_universal"]["status"], "PASS")

    def test_untargeted_only_keeps_platform(self):
        self.add(1, "PASS", None)
        runs, plats = self.runs()
        self.assertEqual(list(runs["tf.__testlist__mac"]["B"]["by_platform"]), ["macos"])
        self.assertEqual(plats, ["macos"])

    def test_other_test_keeps_its_own_line(self):
        self.add(1, "PASS", None, test="tf.__testlist__other")
        self.add(2, "FAIL", "macos_universal")
        runs, plats = self.runs()
        self.assertEqual(list(runs["tf.__testlist__other"]["B"]["by_platform"]), ["macos"])
        self.assertEqual(plats, ["macos", "macos_universal"])


if __name__ == "__main__":
    unittest.main()
