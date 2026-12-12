"""Container page download links: the Builds table OUTPUT path and the Tools table Output name link to the stored file
(python3 -m unittest test_download_links). Throwaway DB, sourcedir and build store; a mock container with a pinned build
and a registered tool."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import html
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

CID = "dlmock--i386"
BUILD_BYTES = b"mock 86Box build bytes"
TOOL_BYTES = b"mock tool output bytes"


class DownloadLinkTest(unittest.TestCase):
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

        # the page reads report history: a fresh DB per test needs its tables and the host/tags columns db adds once
        db._host_columns_ok = False
        self.addCleanup(setattr, db, "_host_columns_ok", False)
        db.init_report_db()
        self.make_container()
        test_runner.reload_tests(force=True)
        # the page reloads the registry; keep the forced scan of the mock tree, never a manager snapshot
        p = mock.patch.object(test_runner, "reload_tests", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)

        plat = buildhelper.host_platform()
        self.bid = buildhelper.register_manual(CID, self.build_out, "box_binary", platform=plat, slot="A")
        self.num = buildhelper.get_build(self.bid)["num"]
        buildhelper.set_ab(CID, "A", self.num, platform=plat, output_key="box_binary")

        store_dir = os.path.join(buildhelper.BUILD_STORE, "dlmock", "f" * 32)
        os.makedirs(store_dir)
        with open(os.path.join(store_dir, "TOOL.TGZ"), "wb") as f:
            f.write(TOOL_BYTES)
        buildhelper.insert_captured_tools(CID, "dlmock.tool", "tool", None, [{
            "name": "mock_tool", "orig_path": "/build/TOOL.TGZ", "store_path": f"dlmock/{'f' * 32}/TOOL.TGZ",
            "filename": "TOOL.TGZ", "file_size": len(TOOL_BYTES), "md5": "f" * 32,
            "src_hash": None, "src_paths": []}])
        self.tool_id = buildhelper.list_tools(CID, name="mock_tool")[0]["id"]

        appmod.app.testing = True
        self.client = appmod.app.test_client()

    def make_container(self):
        S = os.path.join(self.src, "dlmock")
        os.makedirs(os.path.join(S, "out"))
        self.build_out = os.path.join(S, "out", "86Box")
        with open(self.build_out, "wb") as f:
            f.write(BUILD_BYTES)
        with open(os.path.join(S, "__testparent__.py"), "w") as f:
            f.write('PARENT = {"name": "dlmock", "archtype": "i386", "platform": "MSDOS i386",\n'
                    ' "ab_testing": True, "build_tracker": True, "tool_registry": True,\n'
                    ' "release_lanes": ["box_binary"]}\n')
        base = ('from apphelpers import init_test_env\nCONFIG = {{"parent": "dlmock", "function": "{fn}",'
                ' "projdir": "dlmock", "projbasedir": "{src}/", "structure": {{"project": {{"_rel": "{{projdir}}"}}}},{extra}'
                ' "steps": [{{"action": "test_hostbuild", "param": {{"command": "true"}}, "subaction": ""}}]}}\n'
                'PATHS = init_test_env(CONFIG, __name__)\n')
        with open(os.path.join(S, "__testlist__build.py"), "w") as f:
            f.write(base.format(fn="build", src=self.src, extra=(
                ' "is_tool": True, "build_tool": True, "build_output": "box_binary",'
                f' "box_binary": "{self.build_out}",')))
        with open(os.path.join(S, "__testlist__tool.py"), "w") as f:
            f.write(base.format(fn="tool", src=self.src, extra=(
                ' "is_tool": True, "tool_build": True, "tool_outputs": {"mock_tool": "{projbasedir}{projdir}/TOOL.TGZ"},')))

    def page(self):
        r = self.client.get(f"/test/{CID}")
        self.assertEqual(r.status_code, 200, r.data[:500])
        return r.get_data(as_text=True)

    def section(self, text, start_id):
        """HTML from the element with id start_id to the end of its first table."""
        i = text.index(f'id="{start_id}"')
        return text[i:text.index("</table>", i)]

    def assert_download(self, href, filename, body):
        r = self.client.get(html.unescape(href))
        self.addCleanup(r.close)
        self.assertEqual(r.status_code, 200, href)
        self.assertEqual(r.data, body)
        self.assertIn(filename, r.headers.get("Content-Disposition", ""))

    def test_builds_table_output_links_to_stored_file(self):
        # the Builds table is the one with the slot pin pills; the pinned row must link its output
        builds = self.page()
        i = builds.index(f'data-build-id="{self.num}"')
        row = builds[i:builds.index("</tr>", i)]
        self.assertIn("slot-pill slot-a", row)
        hrefs = re.findall(r'<a href="([^"]+/builds/[^"]+/download)"', row)
        self.assertEqual(hrefs, [f"/api/v1/containers/{CID}/builds/{self.num}/download"])
        self.assertIn('download="86Box"', row)
        self.assert_download(hrefs[0], "86Box", BUILD_BYTES)

    def test_builds_table_missing_store_file_has_no_link(self):
        os.remove(buildhelper.get_build(self.bid)["store_path"])
        text = self.page()
        i = text.index(f'data-build-id="{self.num}"')
        row = text[i:text.index("</tr>", i)]
        self.assertNotIn("/download", row)
        self.assertIn("missing", row)

    def test_release_table_stored_path_links_to_stored_file(self):
        # PARENT release_lanes lists box_binary, so the Release builds table has its newest build per platform
        rel = self.section(self.page(), "latest-builds")
        want = f"/api/v1/containers/{CID}/builds/{self.num}/download"
        hrefs = re.findall(r'<a href="([^"]+)"[^>]*><code[^>]*>build_store/', rel)
        self.assertEqual(hrefs, [want])
        self.assertIn('download="86Box"', rel)
        self.assert_download(hrefs[0], "86Box", BUILD_BYTES)

    def test_release_table_system_install_has_no_link(self):
        sid = buildhelper.register_system(CID, sys.executable, "box_binary")
        rel = self.section(self.page(), "latest-builds")
        self.assertIn(f"<code style=\"word-break:break-all;\">system {sys.executable}</code>", rel)
        hrefs = re.findall(r'<a href="([^"]+/download)"', rel)
        self.assertEqual(len(hrefs), 2, "one stored build: its path and its download column; the system row has neither")
        self.assertNotIn(f"/builds/{buildhelper.get_build(sid)['num']}/download", rel)

    def test_release_table_hidden_when_store_file_missing(self):
        # a release row needs its stored file; with the only build gone the section is not rendered
        os.remove(buildhelper.get_build(self.bid)["store_path"])
        self.assertNotIn('id="latest-builds"', self.page())

    def test_tool_table_output_links_to_stored_file(self):
        tools = self.section(self.page(), "tool-registry")
        hrefs = re.findall(r'<a href="([^"]+/tools/\d+/download)"', tools)
        self.assertEqual(hrefs, [f"/api/v1/containers/{CID}/tools/{self.tool_id}/download"])
        self.assertIn('download="TOOL.TGZ"', tools)
        self.assert_download(hrefs[0], "TOOL.TGZ", TOOL_BYTES)

    def test_tool_table_missing_store_file_has_no_link(self):
        os.remove(buildhelper.get_tool(self.tool_id)["store_path"])
        tools = self.section(self.page(), "tool-registry")
        self.assertNotIn("/download", tools)
        self.assertIn("<code>TOOL.TGZ</code>", tools)


if __name__ == "__main__":
    unittest.main()
