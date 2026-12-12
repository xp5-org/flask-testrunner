"""composehelper end to end through the API: composition, preview, create, rollback (python3 -m unittest test_compose).
Throwaway DB, sourcedir and build store; a synthetic container with VM configs, a tool, a generated consumer and a pinned build."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import dbhelper
from dbhelper import db
import testsrcpaths
import buildhelper
import projecthelper
import composehelper
import apphelpers


class ComposeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.testsrc = os.path.join(self.tmp, "testsrc")
        self.src = os.path.join(self.testsrc, "sourcedir")
        os.makedirs(self.src)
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
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        sys.path.insert(0, self.src)
        self.addCleanup(sys.path.remove, self.src)
        self.addCleanup(apphelpers.clear_registries)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.test_runner = test_runner
        app = Flask("compose_test")
        app.register_blueprint(apiv1.api_v1)
        self.client = app.test_client()

    def test_compose_end_to_end(self):
        src, testsrc, test_runner = self.src, self.testsrc, self.test_runner
        S = os.path.join(src, "rmm")
        os.makedirs(os.path.join(S, "GIT", "86Box")); subprocess.run(["git", "init", "-q", os.path.join(S, "GIT", "86Box")], check=True)
        open(os.path.join(S, "GIT", "86Box", "86Box"), "w").write("binary")
        for d in ("client", "xsrc", "vmcfg/a/seed/nvr", "vmcfg/b/seed/nvr", "out"):
            os.makedirs(os.path.join(S, d), exist_ok=True)
        open(os.path.join(S, "client", "run.py"), "w").write("print(1)\n")
        open(os.path.join(S, "xsrc", "x.c"), "w").write("int x;\n")
        open(os.path.join(S, "out", "X.EXE"), "w").write("exe")
        open(os.path.join(S, "vmcfg/a/seed/nvr/a.nvr"), "w").write("nvr")
        open(os.path.join(S, "__testparent__.py"), "w").write(
            'PARENT = {"name": "rmm", "archtype": "i386", "platform": "MSDOS i386", "build_tracker": True,\n'
            ' "modifiers": {"snd": {"group": "sound", "box_cfg": {"Sound": {"sndcard": "sb16"}}}, "cd": {"group": "storage"}},\n'
            ' "run_groups": {"spec": {"default": True}, "demos": {"batch": False}}}\n')
        HEAD = 'from apphelpers import init_test_env\n'
        TAIL = '\nPATHS = init_test_env(CONFIG, __name__)\n'
        BIN = os.path.join(S, "GIT", "86Box", "86Box")
        def vm(vid):
            return {"parent": "rmm", "function": f"vm: {vid}", "projdir": "rmm", "projbasedir": src + "/",
                    "vm_config": True, "vm_id": vid, "tags": ["dos"], "vm_meta": {"cpu_class": "486"},
                    "vm_dir": "{projbasedir}{projdir}/vmcfg/{vm_id}/run", "vm_seed": "{projbasedir}{projdir}/vmcfg/{vm_id}/seed",
                    "box_binary": BIN, "box_cfg": {"Machine": {"machine": "m"}},
                    "structure": {"project": {"_rel": "{projdir}"}},
                    "steps": [{"action": "test_86box_cfg", "param": {"vm_path": "{vm_dir}"}},
                              {"action": "test_start_86box", "param": {"name": "box86_1"}},
                              {"action": "test_terminate_all", "param": {}, "teardown": True}]}
        for vid in ("a", "b"):
            open(os.path.join(S, f"__testlist__vm_{vid}.py"), "w").write(HEAD + "CONFIG = " + repr(vm(vid)) + TAIL)
        tool = {"parent": "rmm", "function": "tool: x", "projdir": "rmm", "projbasedir": src + "/", "is_tool": True,
                "tool_build": True, "tool_outputs": {"x_exe": "{projbasedir}{projdir}/out/X.EXE"},
                "tool_sources": ["{projbasedir}{projdir}/xsrc"], "structure": {"project": {"_rel": "{projdir}"}}, "steps": []}
        open(os.path.join(S, "__testlist__tool_x.py"), "w").write(HEAD + "CONFIG = " + repr(tool) + TAIL)
        demo = {"parent": "rmm", "function": "demo: x", "projdir": "rmm", "projbasedir": src + "/", "run_group": "demos",
                "box_binary": BIN, "vm_matrix": {"ids": ["a"], "mods": {"ids": ["snd"], "base": False}, "port_base": 56550},
                "vm_path": "{projbasedir}{projdir}/vmrun/demo/{vm_id}",
                "structure": {"project": {"_rel": "{projdir}"}},
                "steps": [{"action": "test_hostbuild", "param": {"cwd": "{projbasedir}{projdir}/client", "cmd": "run {x_exe}"}},
                          {"action": "test_fileexists", "param": {"file_path": "{box_binary}"}}]}
        open(os.path.join(S, "__testlist__demo_x.py"), "w").write('"""GENERATED by gen_demo.py -- edit the generator."""\n' + HEAD + "CONFIG = " + repr(demo) + TAIL)
        other = {"parent": "rmm", "function": "other", "projdir": "rmm", "projbasedir": src + "/",
                 "structure": {"project": {"_rel": "{projdir}"}}, "steps": []}
        open(os.path.join(S, "__testlist__other.py"), "w").write(HEAD + "CONFIG = " + repr(other) + TAIL)

        c = self.client
        test_runner.reload_tests(force=True)
        SRC = "rmm--i386"
        # a tool output and a pinned build in the source
        os.makedirs(os.path.join(buildhelper.BUILD_STORE, "rmm--i386", "0" * 32))   # snapshots live under BUILD_STORE only
        open(os.path.join(buildhelper.BUILD_STORE, "rmm--i386", "0" * 32, "X.EXE"), "w").write("exe")
        buildhelper.insert_captured_tools(SRC, "rmm.tool", "tool: x", None, [{
            "name": "x_exe", "orig_path": os.path.join(S, "out/X.EXE"), "store_path": "rmm--i386/" + "0" * 32 + "/X.EXE",
            "filename": "X.EXE", "file_size": 3, "md5": "0" * 32, "src_hash": None, "src_paths": []}])
        bid = buildhelper.register_system(SRC, sys.executable, "box_binary", slot="A")
        buildhelper.set_ab(SRC, "A", buildhelper.get_build(bid)["num"], platform="linux")

        def check(label, good, extra=""):
            self.assertTrue(good, f"{label}: {extra}")

        g = c.get(f"/api/v1/containers/{SRC}/composition").get_json()["data"]
        ids = {n["id"]: n for n in g["nodes"]}
        check("composition kinds", {n["kind"] for n in g["nodes"]} == {"vm", "tool", "list", "setting", "binary"}, sorted(ids))
        check("demo edges", {(e["from"], e["kind"]) for e in g["edges"] if e["to"] == "list:demo_x"} >=
              {("vm:a", "boot"), ("mod:snd", "hw"), ("tool:tool_x", "tok"), ("group:demos", "set"), ("pin:box_binary:A:linux", "bin")},
              [e for e in g["edges"] if e["to"] == "list:demo_x"])

        body = {"source": SRC, "target": {"name": "rmm_part"}, "items": ["list:demo_x"], "project": None}
        p = c.post("/api/v1/compose/preview", json=body).get_json()["data"]
        check("no project with borrows is an error", not p["ok"] and any("need a project" in x["text"] for x in p["checks"]))
        body["project"] = {"new": "RMM"}
        p = c.post("/api/v1/compose/preview", json=body).get_json()["data"]
        check("preview ok", p["ok"], [x for x in p["checks"] if x["level"] == "error"])
        check("closure", p["copied"] == ["group:demos", "list:demo_x", "mod:snd", "vm:a"], p["copied"])
        check("tool borrowed, pin borrowed", p["borrowed_tools"] == ["tool:tool_x"] and [x["build_id"] for x in p["pins"]] == [buildhelper.get_build(bid)["ref"]])
        rel = sorted(os.path.relpath(f["src"], S) for f in p["files"])
        check("files", rel == ["__testlist__demo_x.py", "__testlist__vm_a.py", "client", "vmcfg/a/seed"], rel)
        check("binary kept", all(k["reason"] == "emulator binary" for k in p["kept"] if k["key"] == "box_binary") and p["kept"])
        check("warnings", {x["text"].split(" ")[-1] for x in p["checks"] if x["level"] == "warn"} >= {"gen_demo.py"}
              and any("port_base" in x["text"] for x in p["checks"]))
        check("parent filtered", sorted(p["parent"]["modifiers"]) == ["snd"] and sorted(p["parent"]["run_groups"]) == ["demos", "spec"])
        check("preview wrote nothing", not os.path.exists(os.path.join(src, "rmm_part")))

        # own the tool instead: its sources get copied, no tool ref
        p2 = c.post("/api/v1/compose/preview", json={**body, "own_tools": ["tool:tool_x"]}).get_json()["data"]
        rel2 = sorted(os.path.relpath(f["src"], S) for f in p2["files"])
        check("own tool copies its sources", "xsrc" in rel2 and "__testlist__tool_x.py" in rel2 and not p2["tool_refs"], rel2)

        r = c.post("/api/v1/compose", json=body); out = r.get_json()
        check("create 201", r.status_code == 201, out)
        d = out["data"]; T = d["container"]
        check("loaded 2 testlists, no failures", d["loaded"] == 2 and d["failed_loads"] == [], d)
        newcfg = composehelper._literal(os.path.join(src, "rmm_part", "__testlist__demo_x.py"))
        check("copy rewritten", newcfg["parent"] == "rmm_part" and newcfg["projdir"] == "rmm_part" and newcfg["box_binary"] == BIN, newcfg)
        check("seed + client copied", os.path.isfile(os.path.join(src, "rmm_part/vmcfg/a/seed/nvr/a.nvr"))
              and os.path.isfile(os.path.join(src, "rmm_part/client/run.py")))
        refs = c.get(f"/api/v1/containers/{T}/refs").get_json()["data"]
        check("borrowed pin + tool ref live", [(x["build_id"], x["borrowed"]) for x in refs["pins"]] == [(bid, SRC)]
              and [(x["token"], x["state"]) for x in refs["tool_refs"]] == [("x_exe", "unknown")] or
              [(x["token"]) for x in refs["tool_refs"]] == ["x_exe"], refs)
        cfg, rows = buildhelper.apply_tools(T, newcfg, newcfg["steps"])
        check("{x_exe} binds to the source's output", cfg["x_exe"] == os.path.join(buildhelper.BUILD_STORE, "rmm--i386", "0" * 32, "X.EXE"), cfg.get("x_exe"))
        check("project made", [x["members"] for x in projecthelper.list_projects()] == [[SRC, T]])
        check("second create refused (exists)", c.post("/api/v1/compose", json=body).status_code == 400)

        # rollback: pin step fails -> nothing left behind
        with mock.patch.object(buildhelper, "set_ab", side_effect=buildhelper.BuildError("boom")):
            r = c.post("/api/v1/compose", json={**body, "target": {"name": "rmm_fail"}, "project": {"new": "Other"}})
        check("failed create rolls back", r.status_code == 500 and not os.path.exists(os.path.join(src, "rmm_fail"))
              and "Other" not in [x["name"] for x in projecthelper.list_projects()]
              and not any(row["rel_dir"] == "rmm_fail" for row in projecthelper.list_registered()), r.get_json())



if __name__ == "__main__":
    unittest.main()
