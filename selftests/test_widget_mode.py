"""Floating step-matrix widget mode per page: compact on the home page, full on a container page and the matrix page
(python3 -m unittest test_widget_mode). Renders the real pages through the Flask test client on a throwaway DB and
sourcedir with one mock container."""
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
import storagepaths
from dbhelper import db
import testsrcpaths
import buildhelper
import projecthelper
import apphelpers

CID = "wmmock--i386"
TEST_ID = "wmmock.__testlist__one"
HIDDEN_IN_COMPACT = ("#stepmatrix-ctl", "#stepmatrix-edit", "#stepmatrix-expand")


class WidgetModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.testsrc = os.path.join(self.tmp, "testsrc")
        self.src = os.path.join(self.testsrc, "sourcedir")
        os.makedirs(self.src)
        import test_runner
        import app as appmod
        patches = [
            mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
            mock.patch.object(dbhelper, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
            mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
            mock.patch.object(testsrcpaths, "SOURCEDIR", self.src),
            mock.patch.object(testsrcpaths, "TESTSRC_BASE", self.testsrc),
            mock.patch.object(buildhelper, "BUILD_STORE", os.path.join(self.testsrc, "build_store")),
            mock.patch.object(buildhelper, "_schema_ready", False),
            mock.patch.object(projecthelper, "_schema_ready", False),
            mock.patch.object(test_runner, "TESTSRC_ROOT", self.src),
            mock.patch.dict(storagepaths._overrides, {"testlistruns": os.path.join(self.tmp, "reports"),
                                                      "reports_scratch": os.path.join(self.tmp, "reports")}),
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
        appmod.app.testing = True
        self.client = appmod.app.test_client()

    def make_container(self):
        S = os.path.join(self.src, "wmmock")
        os.makedirs(S)
        with open(os.path.join(S, "__testparent__.py"), "w") as f:
            f.write('PARENT = {"name": "wmmock", "archtype": "i386", "platform": "MSDOS i386"}\n')
        with open(os.path.join(S, "__testlist__one.py"), "w") as f:
            f.write('from apphelpers import init_test_env\n'
                    f'CONFIG = {{"parent": "wmmock", "function": "one", "projdir": "wmmock",'
                    f' "projbasedir": "{self.src}/", "structure": {{"project": {{"_rel": "{{projdir}}"}}}},'
                    ' "steps": [{"action": "test_hostbuild", "param": {"command": "true"}, "subaction": ""}]}\n'
                    'PATHS = init_test_env(CONFIG, __name__)\n')

    def get(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, r.data[:500])
        return r.get_data(as_text=True)

    def widget_root(self, html):
        roots = re.findall(r'<div id="stepmatrix-float"([^>]*)>', html)
        self.assertEqual(len(roots), 1, "the page must carry exactly one floating widget")
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', roots[0]))
        return attrs.get("data-mode"), attrs.get("class", "").split()

    def assertMode(self, html, want):
        mode, classes = self.widget_root(html)
        self.assertEqual(mode, want)
        self.assertIn("sm-" + want, classes)
        self.assertNotIn("sm-" + ("full" if want == "compact" else "compact"), classes)

    def test_home_page_is_compact(self):
        self.assertMode(self.get("/"), "compact")

    def test_container_page_is_full(self):
        self.assertMode(self.get(f"/test/{CID}"), "full")

    def test_matrix_page_is_full(self):
        self.assertMode(self.get(f"/matrix/{TEST_ID}"), "full")

    def test_compact_hides_run_controls_full_keeps_them(self):
        html = self.get("/")
        css = html[html.index("<style>", html.index('id="stepmatrix-float"')):]
        css = css[:css.index("</style>")]
        for sel in HIDDEN_IN_COMPACT:
            rule = re.search(r"#stepmatrix-float\.sm-compact " + re.escape(sel) + r"[^{]*\{([^}]*)\}", css)
            self.assertIsNotNone(rule, f"compact mode must hide {sel}")
            self.assertIn("display:none !important", re.sub(r"\s+", " ", rule.group(1)).replace(": ", ":"))
        self.assertNotIn(".sm-full", css, "full mode must not hide anything")

    def test_script_follows_rendered_mode(self):
        html = self.get("/")
        js = html[html.index("<script>", html.index('id="stepmatrix-float"')):]
        js = js[:js.index("</script>")]
        self.assertIn('var compact = float.dataset.mode === "compact";', js)
        # the cluster panel starts open only in full mode on a container page
        self.assertRegex(js, r"panelOpen = !compact && !!container")
        # compact never takes over another host's run, which would bring its label and Pause/Stop back
        self.assertRegex(js, r"if \(!compact\) remote\.forEach")


if __name__ == "__main__":
    unittest.main()
