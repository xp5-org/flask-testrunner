import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import json
import os
import tempfile
import unittest

import vminputs as V


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, rel, data=b"x"):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p


class Inputs(Base):
    def test_qemu_template_feeds_the_overlay(self):
        tpl = self.file("tpl.qcow2")
        cfg = {"projbasedir": self.root + "/", "projdir": "p", "hdd1_template": tpl}
        ins = V.inputs("test_startqemu", {"hdd1_qcow_path": "{projbasedir}{projdir}/run.qcow2",
                                          "floppy1_path": "{projbasedir}a.img", "floppy1_size": "1440",
                                          "cdrom_path": "{projbasedir}cd.iso",
                                          "extra_disks": ["if=scsi,file={projbasedir}x.img,index=2"]}, cfg)
        kinds = {e["param"]: (e["kind"], e["path"]) for e in ins}
        self.assertEqual(kinds["hdd1_template"], ("in", tpl))
        self.assertEqual(kinds["hdd1_qcow_path"][0], "out")
        self.assertEqual(kinds["floppy1_path"][0], "out")
        self.assertEqual(kinds["cdrom_path"], ("in", self.root + "/cd.iso"))
        self.assertEqual(kinds["extra_disks[0]"], ("in", self.root + "/x.img"))

    def test_vice_falls_back_to_config_keys(self):
        cfg = {"d64_drive8_file": "/x/prog.d64", "emubinary": "x64sc"}
        ins = V.inputs("test_emulator_start", {"disk8_path": ""}, cfg)
        self.assertIn({"param": "disk8_path", "path": "/x/prog.d64", "kind": "in", "raw": None}, ins)

    def test_simh_script_attaches_come_along(self):
        self.file("w/gen/scratch.dsk")
        ini = self.file("w/gen/disk.ini", b"set cpu 32k\nattach -n dkp0 gen/scratch.dsk ; scratch\n")
        ins = V.inputs("test_startnovasimh", {"script_path": ini, "cwd": os.path.join(self.root, "w")}, {})
        att = [e for e in ins if e["param"] == "attach dkp0"][0]
        self.assertEqual((att["path"], att["rel"]), (os.path.join(self.root, "w/gen/scratch.dsk"), "gen/scratch.dsk"))
        m = V.Media()
        node = V.node("test_startnovasimh", {"script_path": ini}, {}, ins, m)
        self.assertEqual(node["simh"]["cwd"], "{vm_dir}/media")
        self.assertIn("media/gen/scratch.dsk", m.files)


class Health(Base):
    def test_states(self):
        ok = self.file("a.img")
        h = V.health([V._entry("a", ok, "in")])
        self.assertEqual(h["state"], "ok")
        h = V.health([V._entry("a", "/nowhere/a.img", "in")])
        self.assertEqual(h["state"], "broken")
        h = V.health([V._entry("a", "/c/test_objoutput/a.d64", "in")])
        self.assertEqual(h["state"], "warn")
        h = V.health([V._entry("a", "/c/{vm_id}/x", "dir")])
        self.assertEqual(h["state"], "ok")
        self.assertTrue(h["notes"])
        h = V.health([V._entry("a", "/c/{nope}/x", "in")])
        self.assertEqual(h["state"], "broken")
        h = V.health([V._entry("binary", "{box_binary}", "bin")])
        self.assertEqual(h["state"], "ok")
        h = V.health([V._entry("binary", "/opt/none/86Box", "bin")])
        self.assertEqual(h["state"], "warn")
        h = V.health([V._entry("out", "/nowhere", "out")])
        self.assertEqual(h["state"], "ok")

    def test_an_earlier_step_that_makes_the_input_is_a_warn(self):
        steps = [{"action": "test_compiletheprogram", "param": {"out": "{projbasedir}build/prog.d64"}},
                 {"action": "test_emulator_start", "param": {"disk8_path": "{projbasedir}build/prog.d64"}}]
        cfg = {"projbasedir": "/c/"}
        ins = V.inputs("test_emulator_start", steps[1]["param"], cfg)
        h = V.health(ins, V.earlier_steps(steps, 1, cfg))
        self.assertEqual(h["state"], "warn")
        self.assertIn("step 1", h["notes"][0])

    def test_merge_takes_the_worst(self):
        h = V.merge_health({"state": "warn", "problems": [], "notes": ["n"]},
                           {"state": "broken", "problems": ["p"], "notes": []})
        self.assertEqual((h["state"], h["problems"], h["notes"]), ("broken", ["p"], ["n"]))


class MediaNames(Base):
    def test_same_basename_twice_and_folders(self):
        a, b = self.file("x/disk.img"), self.file("y/disk.img")
        self.file("roms/bios1.bin")
        m = V.Media()
        self.assertEqual(m.add(a), "{vm_dir}/media/disk.img")
        self.assertEqual(m.add(b), "{vm_dir}/media/disk-2.img")
        self.assertEqual(m.add(a), "{vm_dir}/media/disk.img")
        self.assertEqual(m.add(os.path.join(self.root, "roms")), "{vm_dir}/media/roms")
        self.assertEqual(m.files["media/roms/bios1.bin"], os.path.join(self.root, "roms", "bios1.bin"))


class Projects(Base):
    def project(self):
        disk = self.file("out/w31/c.qcow2")
        ini = self.file("src/loop.ini")
        doc = {"schema": "rmm-project/1", "group": {
            "name": "lock", "vars": {"out": os.path.join(self.root, "out"), "src": os.path.join(self.root, "src")},
            "templates": {"qemu": {"backend": "qemu", "host": "127.0.0.1"}},
            "nodes": {"a": {"vm_config": "ms4144_486"},
                      "w31": {"extends": "qemu", "port": 56611,
                              "qemu_argv": ["qemu-system-i386", "-drive", "file={out}/w31/c.qcow2,if=ide",
                                            "-cdrom", "{out}/none.iso"]},
                      "nova": {"backend": "simh", "simh": {"script_path": "{src}/loop.ini"}}}}}
        p = self.file("p.rmmproj.json", json.dumps(doc).encode())
        return p, disk, ini

    def test_nodes_and_health(self):
        p, disk, ini = self.project()
        pns = {pn["name"]: pn for pn in V.project_nodes(p)}
        self.assertEqual(set(pns), {"w31", "nova"})             # 86Box nodes are VM configs, listed already
        self.assertEqual(pns["w31"]["node"]["host"], "127.0.0.1")
        h = V.project_node_health(pns["w31"])
        self.assertEqual(h["state"], "broken")                  # none.iso
        self.assertEqual(V.project_node_health(pns["nova"])["state"], "ok")
        m = V.Media()
        n = V.project_node(pns["nova"], m)
        self.assertEqual(n["simh"]["script_path"], "{vm_dir}/media/loop.ini")
        self.assertEqual(m.files, {"media/loop.ini": ini})

    def test_refs_resolve_tokens(self):
        cfg = {"projbasedir": "/s/", "projdir": "c", "proj": "{projbasedir}{projdir}/x.rmmproj.json",
               "steps": [{"action": "test_hostbuild", "param": {"command": "run --project a.rmmproj.json"}}]}
        self.assertEqual(V.project_refs(cfg), ["/s/c/x.rmmproj.json"])


if __name__ == "__main__":
    unittest.main()
