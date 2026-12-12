"""patterns and newproj through the API: overview, options, targets, uses, census, preview, create (python3 -m unittest test_newproj).
Throwaway DB, sourcedir, build store and pattern table; two synthetic containers, an 86Box one with sound and a QEMU one."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
for _p in ("/testsrc/pyhelpers", _HELPERS):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import json
import os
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
import patterns
import apphelpers

TABLE = {
    "roles": [{"id": "none", "kind": None, "label": "No code", "say": "x"},
              {"id": "subject", "kind": "tests-plain", "label": "Test subject", "say": "x", "seen": ["step.host.build"]},
              {"id": "release", "kind": "tools-build", "label": "Build objects", "say": "x",
               "parent": {"build_tracker": True, "ab_testing": True, "build_slots": ["A", "B"]}}],
    "needs": {"sound": {"label": "sound output", "seen": ["step.qemu.start_emu.sound_device", "box_cfg.Sound.sndcard"]},
              "cdrom": {"label": "CD-ROM drive", "seen": ["step.qemu.start_emu.cdrom_path"]}},
    "parts": {"tests-plain": "tests"},
    "rules": [{"arch": "i386", "platforms": ["dos"], "need": "sound", "backends": ["86box"], "say": "Sound is on 86Box only."}],
}
QEMU_STEPS = [
    {"action": "host.build", "param": {"command": "make prog"}},
    {"action": "qemu.start_emu", "param": {"name": "qemu1", "sound_device": "{sound_device}", "cdrom_path": "x.iso"}},
    {"action": "screen.find_text", "param": {"name": "qemu1", "successphrase": "C:\\>", "require_success": True}},
    {"action": "host.build", "param": {"command": "run prog"}},
    {"action": "run.terminate_all", "param": {}, "teardown": True},
]


class NewprojTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.testsrc = os.path.join(self.tmp, "testsrc")
        self.src = os.path.join(self.testsrc, "sourcedir")
        os.makedirs(self.src)
        table = os.path.join(self.tmp, "newproj.json")
        with open(table, "w") as f:
            json.dump(TABLE, f)
        import test_runner, apiv1
        from flask import Flask
        patches = [
            mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "report.sqlite")),
            mock.patch.object(dbhelper, "_may_write_schema", lambda: True),
            mock.patch.object(testsrcpaths, "SOURCEDIR", self.src),
            mock.patch.object(testsrcpaths, "TESTSRC_BASE", self.testsrc),
            mock.patch.object(buildhelper, "BUILD_STORE", os.path.join(self.testsrc, "build_store")),
            mock.patch.object(buildhelper, "_schema_ready", False),
            mock.patch.object(projecthelper, "_schema_ready", False),
            mock.patch.object(test_runner, "TESTSRC_ROOT", self.src),
            mock.patch.object(patterns, "TABLE", table),
            mock.patch.object(patterns, "_table_cache", [None, None]),
            mock.patch.object(apiv1, "_patterns_cache", {}),
            mock.patch.object(apiv1, "_vms_cache", {}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        sys.path.insert(0, self.src)
        self.addCleanup(sys.path.remove, self.src)
        self.addCleanup(apphelpers.clear_registries)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.test_runner = test_runner
        app = Flask("newproj_test")
        app.register_blueprint(apiv1.api_v1)
        self.client = app.test_client()

    def _container(self, dirname, parent, lists):
        d = os.path.join(self.src, dirname)
        os.makedirs(d)
        with open(os.path.join(d, "__testparent__.py"), "w") as f:
            f.write("PARENT = " + repr(parent) + "\n")
        for stem, cfg in lists.items():
            cfg = {"parent": parent["name"], "projdir": dirname, "projbasedir": self.src + "/",
                   "structure": {"project": {"_rel": "{projdir}"}}, **cfg}
            with open(os.path.join(d, f"__testlist__{stem}.py"), "w") as f:
                f.write("from apphelpers import init_test_env\nCONFIG = " + repr(cfg) + "\nPATHS = init_test_env(CONFIG, __name__)\n")
        return d

    def test_patterns_and_newproj(self):
        c, src = self.client, self.src
        box = self._container("boxy", {"name": "boxy", "archtype": "i386", "platform": "MSDOS i386"}, {
            "boot": {"function": "boot", "box_cfg": {"Sound": {"sndcard": "sb16"}}, "media": "{projbasedir}{projdir}/media",
                     "steps": [{"action": "86box.start_emu", "param": {"name": "box86_1"}},
                               {"action": "run.terminate_all", "param": {}}]},
            "build": {"function": "build", "is_tool": True, "build_tool": True, "build_output": "out_bin",
                      "out_bin": "{projbasedir}{projdir}/out/prog", "steps": [{"action": "host.build", "param": {"command": "make"}}]},
        })
        os.makedirs(os.path.join(box, "media"))
        open(os.path.join(box, "media", "a.img"), "w").write("img")
        self._container("qemy", {"name": "qemy", "archtype": "i386", "platform": "MSDOS i386"}, {
            "boot": {"function": "boot", "sound_device": "", "cascade": "after_x", "steps": QEMU_STEPS},
        })
        self.test_runner.reload_tests(force=True)

        def get(url):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            return r.get_json()["data"]

        def preview(body):
            r = c.post("/api/v1/newproj/preview", json=body)
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            return r.get_json()["data"]

        ov = get("/api/v1/patterns")
        self.assertEqual((ov["testlists"], ov["containers"]), (3, 2))
        self.assertEqual(ov["archs"]["i386"]["backends"], {"86box": 1, "host": 1, "qemu": 1})
        self.assertEqual(ov["archs"]["i386"]["sections"], ["MSDOS i386"])     # a heading two containers share
        self.assertEqual({r["id"]: r["tests"] for r in ov["roles"]}, {"none": 0, "subject": 1, "release": 1})
        self.assertEqual({tuple(g["parts"]): g["size"] for g in ov["patterns"]},
                         {("tests-plain", "cascade"): "mixed", ("tests-plain", "tools-build"): "mixed"})
        self.assertEqual(next(g for g in ov["patterns"] if "cascade" in g["parts"])["says"], ["tests", "cascade"])

        paths = {r["path"]: r for r in get("/api/v1/patterns/census?prefix=box_cfg.")["paths"]}
        self.assertEqual(paths["box_cfg.Sound.sndcard"]["values"], [["sb16", 1]])
        self.assertEqual(get("/api/v1/patterns/containers?part=tools-build")["containers"][0]["container_id"], "boxy--i386")

        o = get("/api/v1/patterns/options?arch=i386&platform=MSDOS+i386&need=sound&role=release")
        by = {b["backend"]: b for b in o["backends"]}
        self.assertTrue(by["86box"]["fits"])
        self.assertEqual(by["86box"]["needs"]["sound"]["by"], "rule")
        self.assertFalse(by["qemu"]["fits"])                       # an empty sound_device does not count, and the rule leaves it out
        self.assertEqual([e["test"] for e in o["role_examples"]], ["boxy.build"])
        self.assertEqual(c.get("/api/v1/patterns/options").status_code, 400)
        self.assertEqual([t["test"] for t in get("/api/v1/patterns/uses?arch=i386&backend=qemu&need=cdrom")["tests"]], ["qemy.boot"])

        t = get("/api/v1/patterns/targets?arch=i386&need=sound")
        self.assertEqual([u["test"] for u in t["units"]], ["boxy.boot", "qemy.boot"])    # the unit using sound first
        self.assertEqual(t["units"][0]["needs"], ["sound"])
        self.assertTrue({"86box", "qemu"} <= {x["backend"] for x in t["templates"]})

        base = {"name": "fresh", "archtype": "i386", "platform": "MSDOS i386"}
        p = preview({**base, "target": {"test": "qemy.boot", "machine": "pc"}})
        self.assertTrue(p["ok"], p["checks"])
        self.assertEqual(p["launch"]["test"], "fresh.launch")
        self.assertEqual([s["action"] for s in p["launch"]["steps"]], ["qemu.start_emu", "screen.find_text", "run.terminate_all"])
        self.assertEqual([os.path.basename(f["dst"]) for f in p["files"]], ["__testlist__launch.py"])
        self.assertFalse(preview(base)["ok"])                                         # nothing picked
        self.assertFalse(preview({**base, "role": "release"})["ok"])                  # a role needs its starter
        dup = preview({**base, "target": {"test": "qemy.boot"}, "examples": ["qemy.boot"]})
        self.assertTrue(any("picked twice" in x["text"] for x in dup["checks"]), dup["checks"])

        tp = preview({**base, "target": {"template": "dosbox", "values": {"dosbox_hdd": "/x/c.img"}}})
        self.assertTrue(tp["ok"], tp["checks"])
        self.assertEqual((tp["launch"]["test"], tp["launch"]["backend"]), ("fresh.vm-launch", "dosbox"))
        self.assertNotIn("text", tp["files"][0])

        same = preview({**base, "target": {"test": "qemy.boot"}, "role": "subject", "starter": "qemy.boot"})
        self.assertTrue(same["ok"], same["checks"])                                 # whole copy plus a cut copy
        self.assertEqual(sorted(os.path.basename(f["dst"]) for f in same["files"]), ["__testlist__boot.py", "__testlist__launch.py"])
        self.assertEqual((same["launch"]["test"], same["starter"]["test"]), ("fresh.launch", "fresh.boot"))

        body = {**base, "target": {"test": "qemy.boot"}, "role": "release", "starter": "boxy.build", "source": {"empty": True}}
        p = preview(body)
        self.assertTrue(p["ok"], p["checks"])
        self.assertEqual(p["parent"]["build_slots"], ["A", "B"])
        self.assertEqual(p["starter"]["src_dir"], "{projbasedir}{projdir}/src")
        self.assertFalse(os.path.exists(os.path.join(src, "fresh")))

        r = c.post("/api/v1/newproj", json=body)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        out = r.get_json()["data"]
        self.assertEqual((out["container"], out["tests"], out["failed_loads"]), ("fresh--i386", ["fresh.build", "fresh.launch"], []))
        self.assertEqual(out["check_run"], {"test": "fresh.launch"})
        import composehelper
        launch = composehelper._literal(os.path.join(src, "fresh", "__testlist__launch.py"))
        self.assertEqual(([s["action"] for s in launch["steps"]], launch["cascade"], launch["function"]),
                         (["qemu.start_emu", "screen.find_text", "run.terminate_all"], None, "launch: qemu"))
        build = composehelper._literal(os.path.join(src, "fresh", "__testlist__build.py"))
        self.assertEqual(build["src_dir"], "{projbasedir}{projdir}/src")
        self.assertTrue(os.path.isdir(os.path.join(src, "fresh", "src")))
        parent = apphelpers.load_parent(os.path.join(src, "fresh"))
        self.assertEqual((parent["name"], parent["platform"], parent["build_tracker"]), ("fresh", "MSDOS i386", True))
        self.assertEqual(c.post("/api/v1/newproj", json=body).status_code, 400)   # the name is taken now


if __name__ == "__main__":
    unittest.main()
