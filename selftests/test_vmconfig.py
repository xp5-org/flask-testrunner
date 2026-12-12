"""vmconfig + cascade / stepplan / drafthelper hooks (python3 -m unittest test_vmconfig)."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import os
import pprint
import shutil
import tempfile
import unittest

import cascade
import drafthelper
import stepplan
import vmconfig
import vmtemplates

PARENT = {"name": "c", "archtype": "i386", "platform": "p"}


def vm(vm_id, tags, meta, machine, boot=True, **extra):
    steps = [{"id": "cfg", "action": "test_86box_cfg", "param": {"vm_path": "{vm_dir}"}},
             {"id": "start", "action": "test_start_86box", "param": {"name": "box86_1"}}]
    if boot:
        steps += [{"id": "f1", "pause_on": True,
                   "action": "test_sendcommand", "param": {"special_keys": "F1"}},
                  {"id": "prompt", "action": "test_ocrwordsearch",
                   "param": {"successphrase": "{boot_prompt}"}}]
    steps += [{"id": "hold", "pause_on": True, "action": "test_ocrwordsearch", "param": {}},
              {"id": "save_seed", "action": "test_vm_save_seed", "teardown": True, "param": {}},
              {"id": "stop", "action": "test_terminate_all", "param": {}}]
    return {"parent": "c", "function": f"vm: {vm_id}", "vm_config": True, "vm_id": vm_id,
            "tags": tags, "vm_meta": meta, "vm_seed": "{projbasedir}seed/" + vm_id,
            "vm_dir": "/tmp/x/" + vm_id, "boot_prompt": "A:\\>", "projbasedir": "/p/",
            "box_cfg": {"Machine": {"machine": machine, "cpu_family": "x"},
                        "Ports (COM & LPT)": {"serial1_device": "none"}},
            "steps": steps, **extra}


def consumer(**over):
    cfg = {"parent": "c", "function": "sertest",
           "vm_matrix": {"tags_all": ["fdd2"], "default": "pb430"},
           "box_cfg": {"Ports (COM & LPT)": {"serial1_device": "loopback"}},
           "steps": [{"use": "vm_boot", "with": {"vm_dir": "/r/{vm_id}"}},
                     {"id": "run", "action": "test_sendcommand", "param": {}}]}
    cfg.update(over)
    return cfg


class VmTestBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.write("pb430", vm("pb430", ["486", "fdd2"], {"cpu_class": "486", "uart": "16450"}, "pb430"))
        self.write("xt", vm("glabios", ["8088", "fdd2"], {"cpu_class": "8088"}, "glabios"))
        self.write("p2", vm("bx6", ["p6", "fdd1"], {"cpu_class": "p6"}, "bx6"))
        with open(os.path.join(self.dir, "__testlist__plain.py"), "w") as f:
            f.write("CONFIG = {'function': 'plain', 'steps': []}\n")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def write(self, stem, cfg):
        with open(os.path.join(self.dir, f"__testlist__vm_{stem}.py"), "w") as f:
            f.write("import os\nCONFIG = " + pprint.pformat(cfg) + "\n")


class ScanSelect(VmTestBase):
    def test_scan_finds_only_vm_configs(self):
        entries, errors = vmconfig.scan(self.dir)
        self.assertEqual(sorted(entries), ["bx6", "glabios", "pb430"])
        self.assertEqual(errors, [])
        self.assertEqual(entries["pb430"]["boot_steps"], 4)

    def test_duplicate_vm_id_is_an_error(self):
        self.write("zz", vm("pb430", [], {}, "pb430"))
        entries, errors = vmconfig.scan(self.dir)
        self.assertIn("pb430", entries)
        self.assertTrue(any("also used by" in e for e in errors))

    def test_start_only_is_a_boot_unit(self):
        self.write("noboot", vm("noboot", [], {}, "m", boot=False))
        entries, errors = vmconfig.scan(self.dir)
        self.assertEqual(entries["noboot"]["boot_steps"], 2)
        self.assertEqual(errors, [])

    def test_no_start_is_an_error(self):
        cfg = vm("nostart", [], {}, "m")
        cfg["steps"] = [s for s in cfg["steps"] if s["id"] != "start"]
        self.write("nostart", cfg)
        entries, errors = vmconfig.scan(self.dir)
        self.assertNotIn("nostart", entries)
        self.assertTrue(any("no emulator start step" in e for e in errors))

    def test_boot_ocr_without_phrase_is_an_error(self):
        cfg = vm("nophrase", [], {}, "m")
        del cfg["steps"][3]["param"]["successphrase"]
        self.write("nophrase", cfg)
        entries, errors = vmconfig.scan(self.dir)
        self.assertNotIn("nophrase", entries)
        self.assertTrue(any("no successphrase" in e for e in errors))

    def test_bad_meta_rejected(self):
        self.write("bad", vm("bad", [], {"x": [1]}, "m"))
        entries, errors = vmconfig.scan(self.dir)
        self.assertNotIn("bad", entries)
        self.assertTrue(any("scalars" in e for e in errors))

    def test_select_tags_where_exclude_ids(self):
        entries, _ = vmconfig.scan(self.dir)
        self.assertEqual(vmconfig.select({"tags_all": ["fdd2"]}, entries), ["glabios", "pb430"])
        self.assertEqual(vmconfig.select({"tags_any": ["8088", "p6"]}, entries), ["bx6", "glabios"])
        self.assertEqual(vmconfig.select({"where": {"cpu_class": ["486", "P6"]}}, entries), ["bx6", "pb430"])
        self.assertEqual(vmconfig.select({"where": {"box_cfg.Machine.machine": "glabios"}}, entries), ["glabios"])
        self.assertEqual(vmconfig.select({"tags_all": ["fdd2"], "exclude": ["pb430"]}, entries), ["glabios"])
        self.assertEqual(vmconfig.select({"ids": ["pb430", "bx6"]}, entries), ["pb430", "bx6"])
        with self.assertRaises(vmconfig.VmConfigError):
            vmconfig.select({"ids": ["nope"]}, entries)
        with self.assertRaises(vmconfig.VmConfigError):
            vmconfig.select({"tagz": []}, entries)

    def test_query_one_container(self):
        out, _ = vmconfig.query({"uart": "16450"}, container_dir=self.dir)
        self.assertEqual([e["vm_id"] for e in out], ["pb430"])

    def test_cascade_cells(self):
        cells = cascade.cells(consumer(), PARENT, self.dir)
        self.assertEqual([c for c, _ in cells], ["glabios", "pb430"])


class Apply(VmTestBase):
    def test_default_cell_and_merge(self):
        out, cell = cascade.apply(consumer(), PARENT, None, container_dir=self.dir)
        self.assertEqual(cell, "pb430")
        self.assertEqual(out["cascade_cell"], "pb430")
        self.assertEqual(out["vm_id"], "pb430")
        self.assertEqual(out["vm_seed"], "{projbasedir}seed/pb430")
        self.assertEqual(out["box_cfg"]["Machine"]["machine"], "pb430")
        self.assertEqual(out["box_cfg"]["Ports (COM & LPT)"]["serial1_device"], "loopback")
        self.assertEqual(out["_vm_overrides"], ["Ports (COM & LPT).serial1_device"])
        self.assertEqual(out["vm_meta_cpu_class"], "486")
        self.assertEqual(out["boot_prompt"], "A:\\>")
        self.assertNotIn("vm_config", out)

    def test_consumer_keys_win(self):
        out, _ = cascade.apply(consumer(boot_prompt="C:\\>"), PARENT, "pb430", container_dir=self.dir)
        self.assertEqual(out["boot_prompt"], "C:\\>")

    def test_explicit_cell_must_be_selected(self):
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(consumer(), PARENT, "bx6", container_dir=self.dir)
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(consumer(), PARENT, "nope", container_dir=self.dir)

    def test_needs_one_use(self):
        cfg = consumer()
        cfg["steps"] = [s for s in cfg["steps"] if not s.get("use")]
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)

    def test_reserved_key_clash(self):
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(consumer(vm_id="x"), PARENT, "pb430", container_dir=self.dir)

    def test_not_both_cascade_and_vm_matrix(self):
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(consumer(cascade="mx"), PARENT, "pb430", container_dir=self.dir)

    def test_no_matrix_no_cell(self):
        cfg = consumer()
        del cfg["vm_matrix"]
        out, cell = cascade.apply(cfg, PARENT, None, container_dir=self.dir)
        self.assertIsNone(cell)
        self.assertIs(out, cfg)


MODS = {
    "vga_gd5446": {"group": "video", "box_cfg": {"Video": {"gfxcard": "cl_gd5446_pci"}},
                   "tags": ["vga"], "requires": ["pci"], "covers": ["video_rmm_capture"],
                   "expect": "refused:8"},
    "vga_gd5420": {"group": "video", "box_cfg": {"Video": {"gfxcard": "cl_gd5420_isa"}},
                   "tags": ["vga"], "covers": ["video_rmm_capture", "gd54xx_rmm_snap"]},
    "hdd_ide": {"group": "storage", "box_cfg": {"Hard disks": {"hdd_01_fn": "c.img"},
                                                "Ports (COM & LPT)": {"serial1_device": "none"}},
                "tags": ["ide"], "excludes": ["8088"], "covers": ["ide_rmm_snap"]},
    "sb16": {"group": "sound", "box_cfg": {"Sound": {"sndcard": "sb16"}},
             "requires": ["ide"]},
}


class Modifiers(VmTestBase):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.dir, "__testparent__.py"), "w") as f:
            f.write("PARENT = " + pprint.pformat({**PARENT, "modifiers": MODS}) + "\n")

    def matrix(self, **mods):
        return consumer(vm_matrix={"tags_all": ["fdd2"], "default": "pb430", "mods": mods})

    def cells(self, cfg):
        return [c for c, _ in cascade.cells(cfg, PARENT, self.dir)]

    def test_base_false_leaves_out_the_bare_vms(self):
        cells = self.cells(self.matrix(ids=["hdd_ide"], base=False))
        self.assertTrue(cells and all("@" in c for c in cells), cells)
        with_base = self.cells(self.matrix(ids=["hdd_ide"]))
        self.assertEqual([c for c in with_base if "@" in c], cells)
        self.assertGreater(len(with_base), len(cells))

    def test_base_must_be_bool(self):
        with self.assertRaises(cascade.CascadeError):
            self.cells(self.matrix(ids=["sb16"], base="no"))

    def test_nvr_patch_goes_to_the_cfg_step(self):
        patch = [{"set": {18: 32}, "checksum": {"from": 16, "to": 46, "at": 46, "order": "big"}}]
        mods = {**MODS, "hdd_ide": {**MODS["hdd_ide"], "nvr_patch": patch}}
        with open(os.path.join(self.dir, "__testparent__.py"), "w") as f:
            f.write("PARENT = " + pprint.pformat({**PARENT, "modifiers": mods}) + "\n")
        out, cell = cascade.apply(self.matrix(ids=["hdd_ide"]), PARENT, "pb430@hdd_ide", container_dir=self.dir)
        cfg = [s for s in out["_vm_boot_steps"] if s["action"] == "test_86box_cfg"]
        self.assertEqual(cfg[0]["param"]["nvr_patch"], patch)
        out, _ = cascade.apply(self.matrix(ids=["hdd_ide"]), PARENT, "pb430", container_dir=self.dir)
        cfg = [s for s in out["_vm_boot_steps"] if s["action"] == "test_86box_cfg"]
        self.assertNotIn("nvr_patch", cfg[0]["param"])

    def test_nvr_patch_is_validated(self):
        for bad in ([], [{"set": {"x": 1}}], [{"set": {1: 300}}],
                    [{"set": {1: 2}, "checksum": {"from": 0, "to": 4, "at": 4, "order": "mid"}}]):
            with self.assertRaises(vmconfig.VmConfigError, msg=bad):
                vmconfig.check_modifiers({"m": {"group": "g", "nvr_patch": bad}})

    def test_seed_is_the_base_vms_whatever_the_modifiers(self):
        d = os.path.join(self.dir, "vmcfg")
        for f in os.listdir(self.dir):
            if f.startswith("__testlist__vm_pb430"):
                path = os.path.join(self.dir, f)
                t = open(path).read()
                open(path, "w").write(t.replace("seed/pb430", "seed/{vm_id}"))
        vmconfig._CACHE.clear() if hasattr(vmconfig, "_CACHE") else None
        out, _ = cascade.apply(self.matrix(ids=["hdd_ide"]), PARENT, "pb430@hdd_ide", container_dir=self.dir)
        self.assertEqual(out["vm_seed"], "{projbasedir}seed/pb430")

    def test_no_mods_unchanged(self):
        self.assertEqual(self.cells(consumer()), ["glabios", "pb430"])

    def test_single_is_a_sum_and_canonical(self):
        got = self.cells(self.matrix(groups=["video", "storage"]))
        self.assertEqual(got, ["glabios", "glabios@vga_gd5420",
                               "pb430", "pb430@hdd_ide", "pb430@vga_gd5420"])

    def test_ids_and_requires_across_mods(self):
        got = self.cells(self.matrix(ids=["sb16"], pairs=[["sb16", "hdd_ide"]]))
        self.assertEqual(got, ["glabios", "pb430", "pb430@sb16@hdd_ide"])

    def test_product_one_per_group(self):
        got = self.cells(self.matrix(groups=["video", "storage"], mode="product"))
        self.assertEqual(got, ["glabios", "glabios@vga_gd5420",
                               "pb430", "pb430@vga_gd5420", "pb430@hdd_ide",
                               "pb430@hdd_ide@vga_gd5420"])

    def test_spec_errors(self):
        for bad in ({"groups": ["nope"]}, {"ids": ["nope"]}, {"groups": ["video"], "mode": "x"},
                    {}, {"pairs": [["vga_gd5420", "vga_gd5446"]]}, {"pairs": [["sb16"]]},
                    {"groups": ["video"], "typo": 1}):
            with self.assertRaises((vmconfig.VmConfigError, cascade.CascadeError), msg=str(bad)):
                self.cells(self.matrix(**bad))

    def test_registry_errors(self):
        for bad in ({"x": {"box_cfg": {}}}, {"x": {"group": "g", "box_cfg": {"S": 1}}},
                    {"x": {"group": "g", "expect": "maybe"}}, {"x": {"group": "g", "typo": 1}},
                    {"a+b": {"group": "g"}}):
            with self.assertRaises(vmconfig.VmConfigError, msg=str(bad)):
                vmconfig.check_modifiers(bad)

    def test_mods_without_registry(self):
        os.remove(os.path.join(self.dir, "__testparent__.py"))
        with self.assertRaises(cascade.CascadeError):
            self.cells(self.matrix(groups=["video"]))

    def test_apply_merge_order_and_tokens(self):
        cfg = self.matrix(groups=["video", "storage"], mode="product")
        out, cell = cascade.apply(cfg, PARENT, "pb430@hdd_ide@vga_gd5420", container_dir=self.dir)
        self.assertEqual(cell, "pb430@hdd_ide@vga_gd5420")
        self.assertEqual(out["vm_id"], cell)
        self.assertEqual(out["cascade_cell"], cell)
        self.assertEqual(out["vm_base"], "pb430")
        self.assertEqual(out["vm_mods"], "hdd_ide,vga_gd5420")
        self.assertEqual(out["vm_mod_video"], "vga_gd5420")
        self.assertEqual(out["mod_expect_storage"], "ok")
        self.assertEqual(out["vm_seed"], "{projbasedir}seed/pb430")
        box = out["box_cfg"]
        self.assertEqual(box["Video"]["gfxcard"], "cl_gd5420_isa")
        self.assertEqual(box["Hard disks"]["hdd_01_fn"], "c.img")
        self.assertEqual(box["Machine"]["machine"], "pb430")
        self.assertEqual(box["Ports (COM & LPT)"]["serial1_device"], "loopback")
        self.assertEqual(out["_vm_overrides"], ["Ports (COM & LPT).serial1_device"])
        self.assertEqual(out["vm_config_info"]["covers"],
                         ["gd54xx_rmm_snap", "ide_rmm_snap", "video_rmm_capture"])

    def test_expect_token(self):
        cfg = self.matrix(ids=["vga_gd5446"])
        entries, _ = vmconfig.scan(self.dir)
        entries["pb430"]["tags"].append("pci")
        self.write("pci", vm("pci486", ["486", "fdd2", "pci"], {}, "pb430pci"))
        out, _ = cascade.apply(cfg, PARENT, "pci486@vga_gd5446", container_dir=self.dir)
        self.assertEqual(out["mod_expect_video"], "refused:8")

    def test_unselected_combination_refused(self):
        cfg = self.matrix(groups=["video"])
        for cell in ("pb430@hdd_ide", "glabios@hdd_ide", "pb430@nope", "pb430@vga_gd5446"):
            with self.assertRaises(cascade.CascadeError, msg=cell):
                cascade.apply(cfg, PARENT, cell, container_dir=self.dir)

    def test_noop_combination_is_not_a_cell(self):
        reg = {**MODS, "same_machine": {"group": "cpu", "box_cfg": {"Machine": {"machine": "pb430"}}},
               "unset": {"group": "misc", "box_cfg": {"Machine": {"cpu_family": None}}}}
        entries, _ = vmconfig.scan(self.dir)
        got = vmconfig.select({"tags_all": ["fdd2"], "mods": {"ids": ["same_machine", "unset"]}},
                              entries, reg)
        self.assertEqual(got, ["glabios", "glabios@same_machine", "glabios@unset",
                               "pb430", "pb430@unset"])

    def test_port_base(self):
        cfg = self.matrix(groups=["video", "storage"])
        cfg["vm_matrix"]["port_base"] = 56000
        cells = self.cells(cfg)
        ports = {}
        for c in cells:
            out, _ = cascade.apply(cfg, PARENT, c, container_dir=self.dir)
            ports[c] = out["vm_port"]
        self.assertEqual(ports["glabios"], "56000")
        self.assertEqual(len(set(ports.values())), len(cells))
        self.assertEqual(ports[cells[-1]], str(56000 + len(cells) - 1))
        for bad in (80, 70000, "x", True):
            cfg["vm_matrix"]["port_base"] = bad
            with self.assertRaises((vmconfig.VmConfigError, cascade.CascadeError)):
                self.cells(cfg)

    def test_no_port_without_port_base(self):
        out, _ = cascade.apply(self.matrix(groups=["video"]), PARENT, "pb430", container_dir=self.dir)
        self.assertNotIn("vm_port", out)

    def test_default_cell_stays_bare_vm(self):
        out, cell = cascade.apply(self.matrix(groups=["video"]), PARENT, None, container_dir=self.dir)
        self.assertEqual(cell, "pb430")
        self.assertEqual(out["vm_mods"], "")


class GuestHwReq(Modifiers):
    def test_cpu_min_prunes_bare_vms(self):
        cfg = consumer(guest_hw_req={"cpu_min": "486"})
        self.assertEqual(self.cells(cfg), ["pb430"])
        self.assertEqual(vmconfig.excluded(cfg["vm_matrix"], vmconfig.scan(self.dir)[0], {},
                                           cfg["guest_hw_req"]),
                         [("glabios", ["needs cpu 486+, has 8088"])])

    def test_hardware_from_modifiers_counts(self):
        cfg = consumer(vm_matrix={"tags_all": ["fdd2"], "default": "pb430@sb16@hdd_ide",
                                  "mods": {"ids": ["hdd_ide"], "pairs": [["hdd_ide", "sb16"]]}},
                       guest_hw_req={"sound": ["sb16"], "hdd_min": 1})
        self.assertEqual(self.cells(cfg), ["pb430@sb16@hdd_ide"])
        out, cell = vmconfig.apply(cfg, self.dir)
        self.assertEqual(cell, "pb430@sb16@hdd_ide")
        self.assertEqual(out["vm_config_info"]["hw"]["sound"], "sb16")
        self.assertEqual(out["vm_config_info"]["hw"]["hdd"], 1)

    def test_excluded_cell_refused_with_reason(self):
        cfg = consumer(vm_matrix={"tags_all": ["fdd2"], "mods": {"ids": ["hdd_ide"]}},
                       guest_hw_req={"hdd_min": 1})
        with self.assertRaisesRegex(vmconfig.VmConfigError, "guest_hw_req.*needs 1 hard disk"):
            vmconfig.apply(cfg, self.dir, "pb430")

    def test_unknown_fact_fails_requirement(self):
        self.write("nometa", vm("nometa", ["fdd2"], {}, "m"))
        cfg = consumer(guest_hw_req={"cpu_min": "286"})
        self.assertNotIn("nometa", self.cells(cfg))

    def test_port_follows_pruned_selection(self):
        cfg = consumer(vm_matrix={"tags_all": ["fdd2"], "default": "pb430", "port_base": 5000},
                       guest_hw_req={"cpu_min": "486"})
        self.assertEqual(vmconfig.apply(cfg, self.dir)[0]["vm_port"], "5000")

    def test_req_validated(self):
        for bad in ({"cpu": "486"}, {"cpu_min": "z80"}, {"hdd_min": "1"}, {"sound": "sb16"},
                    {"fpu": 1}, []):
            with self.assertRaises(cascade.CascadeError, msg=bad):
                self.cells(consumer(guest_hw_req=bad))

    def test_facts_count_drives_by_bus(self):
        e = {"tags": [], "vm_meta": {"cpu_class": "p5"},
             "box_cfg": {"Machine": {"mem_size": "8192", "fpu_type": "none"},
                         "Hard disks": {"hdd_01_fn": "a.img", "hdd_02_fn": ""},
                         "Floppy and CD-ROM drives": {"cdrom_01_parameters": "1, atapi",
                                                      "cdrom_02_parameters": "0, none"}}}
        f = vmconfig.hw_facts(e)
        self.assertEqual((f["hdd"], f["cdrom"], f["mem_kb"], f["fpu"], f["sound"]),
                         (1, 1, 8192, False, "none"))
        self.assertEqual(vmconfig.hw_problems({"fpu": True, "mem_min_kb": 16384}, f),
                         ["needs 16384 KB RAM, has 8192", "needs an FPU"])


class BootSteps(unittest.TestCase):
    def test_everything_up_to_hold(self):
        ids = [s["id"] for s in vmconfig.boot_steps(vm("x", [], {}, "m"))]
        self.assertEqual(ids, ["cfg", "start", "f1", "prompt"])

    def test_no_hold_stops_at_teardown(self):
        cfg = vm("x", [], {}, "m")
        cfg["steps"] = [s for s in cfg["steps"] if s["id"] != "hold"]
        self.assertEqual([s["id"] for s in vmconfig.boot_steps(cfg)], ["cfg", "start", "f1", "prompt"])

    def test_none_without_start(self):
        cfg = vm("x", [], {}, "m")
        cfg["steps"] = [s for s in cfg["steps"] if s["id"] != "start"]
        self.assertEqual(vmconfig.boot_steps(cfg), [])
        self.assertEqual(vmconfig.boot_steps({"steps": [{"id": "a", "action": "test_hostbuild"}]}), [])
        self.assertTrue(any("no emulator start step" in p for p in vmconfig.validate(cfg)))


def use(vm_dir=None, instance=None, as_=None, **extra):
    e = {"use": "vm_boot", "with": {}}
    if vm_dir:
        e["with"]["vm_dir"] = vm_dir
    if instance:
        e["with"]["instance"] = instance
    if as_:
        e["as"] = as_
    e.update(extra)
    return e


class Expand(VmTestBase):
    def test_splice_lkg_and_draft(self):
        out, _ = cascade.apply(consumer(), PARENT, "glabios", container_dir=self.dir)
        steps, notes = stepplan.expand_steps(out, None, strict=True)
        actions = [s["action"] for s in steps]
        self.assertEqual(actions, ["test_86box_cfg", "test_start_86box", "test_sendcommand",
                                   "test_ocrwordsearch", "test_sendcommand"])
        self.assertEqual(steps[0]["param"]["vm_path"], "/r/{vm_id}")
        self.assertEqual(steps[1]["param"]["name"], "box86_1")
        f1 = steps[2]
        self.assertEqual(f1["_origin"]["kind"], "template")
        self.assertEqual(f1["_origin"]["source"], "vm_boot")
        self.assertEqual(f1["_origin"]["cell"], "glabios")
        self.assertEqual(f1["_origin"]["step_id"], "f1")
        self.assertEqual(f1["_origin"]["entry"], 1)
        self.assertNotIn("pause_on", f1)
        self.assertNotIn("vm_phase", f1)
        raw = drafthelper.stamp([dict(s) for s in out["steps"]], seed=True)
        dsteps, _ = drafthelper.expand(raw, out, None)
        uids = [s["_uid"] for s in dsteps]
        self.assertEqual(len(uids), len(set(uids)))
        self.assertEqual(uids[2], "e1:f1")

    def test_use_without_cell_is_unresolved(self):
        cfg = consumer()
        with self.assertRaises(stepplan.PlanError):
            stepplan.expand_steps(cfg, None, strict=True)
        steps, notes = stepplan.expand_steps(cfg, None, strict=False)
        self.assertEqual(steps[0]["action"], "__unresolved_reference__")
        self.assertTrue(notes)

    def test_plan_may_not_define_vm_boot(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, stepplan.PLAN_FILE), "w") as f:
                f.write("PLAN = {'templates': {'vm_boot': {'steps': [{'action': 'x'}]}}}\n")
            with self.assertRaises(stepplan.PlanError):
                stepplan.load_plan(d)
        finally:
            stepplan.clear_plan_cache()
            shutil.rmtree(d)

    def test_two_machines_one_use_each(self):
        cfg = consumer(steps=[
            use("/r/a", "box86_1", "boot_a"),
            use("/r/b", "box86_2", "boot_b",
                override={"cfg": {"box_cfg_over": {"Named Pipe (COM) #1": {"mode": "2"}}}})])
        out, _ = cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)
        steps, _ = stepplan.expand_steps(out, None, strict=True)
        self.assertEqual([s["_origin"]["instance"] for s in steps], ["boot_a"] * 4 + ["boot_b"] * 4)
        self.assertEqual([steps[0]["param"]["vm_path"], steps[4]["param"]["vm_path"]], ["/r/a", "/r/b"])
        self.assertEqual([steps[1]["param"]["name"], steps[5]["param"]["name"]], ["box86_1", "box86_2"])
        self.assertNotIn("box_cfg_over", steps[0]["param"])
        self.assertEqual(steps[4]["param"]["box_cfg_over"], {"Named Pipe (COM) #1": {"mode": "2"}})
        self.assertNotIn("Named Pipe (COM) #1", out["box_cfg"])

    def test_nameless_boot_steps_bind_to_each_instance(self):
        cfg = consumer(steps=[use("/r/a", "box86_1", "boot_a"), use("/r/b", "box86_2", "boot_b")])
        out, _ = cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)
        steps, _ = stepplan.expand_steps(out, None, strict=True)
        self.assertEqual([s["param"].get("name") for s in steps],
                         [None, "box86_1", "box86_1", "box86_1",
                          None, "box86_2", "box86_2", "box86_2"])

    def test_boot_step_naming_another_instance_is_refused(self):
        bad = vm("pb430", ["486", "fdd2"], {}, "pb430")
        bad["steps"][3]["param"]["name"] = "box86_2"
        self.write("pb430", bad)
        out, _ = cascade.apply(consumer(), PARENT, "pb430", container_dir=self.dir)
        with self.assertRaises(stepplan.PlanError):
            stepplan.expand_steps(out, None, strict=True)

    def test_override_limited_to_overridable(self):
        cfg = consumer(steps=[use("/r/a", override={"start": {"vm_path": "/elsewhere"}})])
        out, _ = cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)
        with self.assertRaises(stepplan.PlanError):
            stepplan.expand_steps(out, None, strict=True)

    def test_two_uses_need_distinct_instances(self):
        cfg = consumer(steps=[use("/r/a"), use("/r/b")])
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)

    def test_use_needs_vm_dir(self):
        cfg = consumer(steps=[use()])
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)
        out, _ = cascade.apply(consumer(vm_dir="/mine", steps=[use()]),
                               PARENT, "pb430", container_dir=self.dir)
        steps, _ = stepplan.expand_steps(out, None, strict=True)
        self.assertEqual(steps[0]["param"]["vm_path"], "{vm_dir}")
        self.assertEqual(out["vm_dir"], "/mine")

    def test_vm_config_vm_dir_not_inherited(self):
        out, _ = cascade.apply(consumer(), PARENT, "pb430", container_dir=self.dir)
        self.assertNotIn("vm_dir", out)

    def test_two_machines_need_distinct_vm_dirs(self):
        cfg = consumer(steps=[use("/r/a", "box86_1"), use("/r/a", "box86_2")])
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(cfg, PARENT, "pb430", container_dir=self.dir)


class Authoring(unittest.TestCase):
    def test_parse_86box_cfg(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "86box.cfg")
            with open(p, "w") as f:
                f.write("[Machine]\nmachine = ms4144\nmem_size = 6144\n\n[General]\nuuid = x\n"
                        "host_cpu = y\nvid_renderer = qt_software\n\n[Empty]\n")
            self.assertEqual(vmconfig.parse_86box_cfg(p),
                             {"Machine": {"machine": "ms4144", "mem_size": "6144"},
                              "General": {"vid_renderer": "qt_software"}})
        finally:
            shutil.rmtree(d)

    def test_every_template_makes_a_valid_vm_config(self):
        tpls = vmtemplates.registered()
        self.assertIn("86box", tpls)
        for backend, tpl in tpls.items():
            with self.subTest(backend=backend):
                cfg = vmtemplates.build_config(tpl, "/testsrc/sourcedir/foo", "Foo", "pb430")
                self.assertEqual(vmconfig.validate(cfg), [])
                self.assertEqual(cfg["instance_name"], tpl["instance"])
                self.assertEqual(vmconfig.resolve(cfg["vm_seed"], cfg), "/testsrc/sourcedir/foo/vmcfg/pb430/seed")
                self.assertEqual(vmconfig.vm_dir_of(cfg), "/testsrc/sourcedir/foo/vmcfg/pb430/run")
                compile(vmconfig.stub_source(cfg, "pb430"), "stub", "exec")

    def test_template_fields_set_nested_keys(self):
        tpl = vmtemplates.get("86box")
        cfg = vmtemplates.build_config(tpl, "/testsrc/sourcedir/foo", "Foo", "pb430",
                                       values={"box_cfg.Machine.machine": "ms4144", "box_cfg.Machine.mem_size": ""})
        self.assertEqual(cfg["box_cfg"]["Machine"]["machine"], "ms4144")
        self.assertEqual(cfg["box_cfg"]["Machine"]["mem_size"], "640")


if __name__ == "__main__":
    unittest.main()
