"""What an emulator start step needs on disk, whether it is there, and the studio node it downloads as.

GET /vms lists one row per emulator start step. This module reads one such step, with the testlist's CONFIG, and
sorts the files its params name into:

    inputs    files that must exist before the run: a disk template, a ROM, an ISO, a SIMH script
    outputs   files the run makes: a per-run qcow2 overlay, a fresh floppy, a serial log

health() turns that into the row's verdict, shown as a dot in xp5-studio's Test manager VMs:

    ok        every input is on the share
    warn      an input is missing that an earlier step of the testlist makes, such as a d64 a compile step
              writes, or a binary is missing: run the testlist once
    broken    an input is missing that nothing makes, or still holds an unresolved {token}

node() is the xp5-studio node that starts the VM from a downloaded copy, in the shape a rmm-group/1 file
writes, with every file written as {vm_dir}/media/NAME; vmxfer fills {vm_dir} on the copy. It is None for a
backend the studio has no launcher for; such a VM still downloads, as its files.

Project nodes: a testlist that opens an rmm-project/1 or rmm-group/1 file, such as lockstep7.rmmproj.json,
starts its machines from that file. project_nodes() reads the file's nodes the same way.
"""

import json
import os
import re

import dispatchhelper
import vmconfig

TOKEN = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
CELL_TOKENS = re.compile(r"^\{(vm_id|vm_seed|vm_dir|cascade_cell|cell|vm_meta_[A-Za-z0-9_]*)\}$")   # set per cell at run time
RUN_OUTPUT_DIR = "/test_objoutput/"   # a container's git-ignored run output, made by its runs
VM_TOKEN = "{vm_dir}"
VICE_BINARY = {"c64": "x64sc", "c128": "x128", "vic20": "xvic", "pet": "xpet"}
QEMU_IMAGE_SUFFIXES = (".qcow2", ".img", ".raw", ".iso", ".dsk", ".vhd", ".vmdk", ".bin", ".rom", ".ROM")
STUDIO_BACKENDS = ("86box", "qemu", "simh", "vice")

# action: backend, then per param the CONFIG key it falls back to, or None, and its kind
#   kind: in = file that must exist, dir = folder that must exist, out = made by the run, bin = an executable
STEPS = {
    "qemu.start_emu": ("qemu", None),                 # qemu_inputs() sorts its params
    "86box.start_emu": ("86box", None),
    "simh.start_emu": ("simh", [("disk_image_path", None, "in"), ("script_path", None, "in"),
                                    ("binary", None, "bin")]),
    "vice.start_emu": ("vice", [("disk8_path", "d64_drive8_file", "in"), ("disk9_path", "d64_drive9_file", "in"),
                                     ("tape_path", "tape_file", "in"), ("viceconf", "viceconf", "in"),
                                     ("autostart_path", None, "in"), ("rom_path", None, "in"),
                                     ("emubin", "emubinary", "bin")]),
    "apple.start_emu": ("apple2", [("disk1_path", "disk1_path", "in"), ("disk2_path", "disk2_path", "in"),
                                    ("config_path", "apple_config", "in")]),
    "hatari.start_emu": ("hatari", [("config_path", None, "in"), ("mountpath", None, "dir"),
                                     ("romfile_path", None, "in")]),
    "dosbox.start_emu": ("dosbox", [("config_path", None, "in")]),
    "basilisk.start_emu": ("basilisk", [("rom", None, "in"), ("boot_disk", None, "in"), ("extra_disk", None, "in")]),
    "pcsx2.start_emu": ("pcsx2", [("elf_path", None, "in"), ("iso_path", None, "in"), ("bios_file", None, "in"),
                                   ("binary", None, "bin")]),
    "xemu.start_emu": ("xemu", [("dvd_path", None, "in"), ("hdd_path", None, "in"), ("bootrom_file", None, "in"),
                                 ("flashrom_file", None, "in"), ("binary", None, "bin")]),
    "verilator.start_live": ("verilator", [("binary", None, "bin")]),
}
SIMH_DEFAULT_DISK = "/testsrc/sourcedir/nova_rdos/rdos_d31.dsk"


def backend_of(action):
    s = STEPS.get(dispatchhelper.canonical(action))
    return s[0] if s else None


def _vars(cfg):
    """CONFIG plus the scalar leaves of structure.project, as dispatch_functions.build_vars sees them."""
    out = dict(cfg or {})
    proj = ((cfg or {}).get("structure") or {}).get("project") or {}
    for k, v in proj.items():
        if isinstance(v, (str, int)) and k not in out:
            out[k] = v
    return out


def _res(v, cfg):
    return vmconfig.resolve(str(v), cfg) if isinstance(v, (str, int)) else v


def _val(prm, key, fallback, cfg):
    v = prm.get(key)
    if (v is None or v == "") and fallback:
        v = cfg.get(fallback)
    if v is None or v == "" or isinstance(v, (bool, list, dict)):
        return None
    v = str(_res(v, cfg)).strip()
    return None if v.lower() in ("", "none", "null") else v


def _entry(param, path, kind, raw=None):
    return {"param": param, "path": path, "kind": kind, "raw": raw}


def qemu_inputs(prm, cfg):
    """qemu.start_emu: hdd1_template feeds the per-run overlay hdd1_qcow_path; floppies with a size, and hdd2 with
    hdd2_prepare, are made by the run; extra_disks entries name their file= part."""
    out = []
    v = lambda k, fb=None: _val(prm, k, fb, cfg)
    tpl = v("hdd1_template", "hdd1_template")
    if tpl:
        out.append(_entry("hdd1_template", tpl, "in"))
        if v("hdd1_qcow_path"):
            out.append(_entry("hdd1_qcow_path", v("hdd1_qcow_path"), "out"))
    elif v("hdd1_qcow_path"):
        out.append(_entry("hdd1_qcow_path", v("hdd1_qcow_path"), "in"))
    prep = prm.get("hdd2_prepare", True)
    if v("hdd2_path"):
        out.append(_entry("hdd2_path", v("hdd2_path"), "out" if str(prep).lower() not in ("false", "0", "no") else "in"))
    for k, sk in (("floppy1_path", "floppy1_size"), ("floppy2_path", "floppy2_size")):
        if v(k, k):
            out.append(_entry(k, v(k, k), "out" if v(sk, sk) else "in"))
    for k in ("cdrom_path", "cdrom2_path", "bios_path", "kernel_path", "dtb_path"):
        if v(k, k):
            out.append(_entry(k, v(k, k), "in"))
    if v("qemu_binary", "qemu_binary"):
        out.append(_entry("qemu_binary", v("qemu_binary", "qemu_binary"), "bin"))
    extra = prm.get("extra_disks") if prm.get("extra_disks") is not None else cfg.get("extra_disks")
    for i, d in enumerate(extra if isinstance(extra, list) else ([extra] if extra else [])):
        d = str(_res(d, cfg))
        m = re.search(r"(?:^|,)file=([^,]+)", d)
        out.append(_entry(f"extra_disks[{i}]", m.group(1) if m else d, "in"))
    if v("serial_path", "serial_path") and v("serial_path", "serial_path").startswith("/"):
        out.append(_entry("serial_path", v("serial_path", "serial_path"), "out"))
    return out


def box86_inputs(prm, cfg):
    """86box.start_emu outside a VM config: vm_template is copied into vm_path, so the template is the input."""
    out = []
    tpl = _val(prm, "vm_template", None, cfg)
    vm = _val(prm, "vm_path", "vm_path", cfg)
    if tpl:
        out.append(_entry("vm_template", tpl, "dir"))
    if vm:
        out.append(_entry("vm_path", vm, "out" if tpl else "dir"))
    if _val(prm, "binary", None, cfg):
        out.append(_entry("binary", _val(prm, "binary", None, cfg), "bin"))
    return out


def inputs(action, prm, cfg):
    """[{param, path, kind}] of one start step; paths resolved against CONFIG."""
    action = dispatchhelper.canonical(action)
    cfg = _vars(cfg)
    prm = prm or {}
    if action == "qemu.start_emu":
        return qemu_inputs(prm, cfg)
    if action == "86box.start_emu":
        return box86_inputs(prm, cfg)
    out = []
    for key, fb, kind in STEPS.get(action, (None, []))[1] or []:
        p = _val(prm, key, fb, cfg)
        if p:
            out.append(_entry(key, p, kind))
    if action == "simh.start_emu" and not any(e["param"] == "disk_image_path" for e in out) \
            and not any(e["param"] == "script_path" for e in out):
        out.append(_entry("disk_image_path", SIMH_DEFAULT_DISK, "in"))
    if action == "simh.start_emu":
        out += simh_script_files(out, _val(prm, "cwd", None, cfg))
    if action == "hatari.start_emu":
        mp, prg = _val(prm, "mountpath", None, cfg), _val(prm, "prg_filename", None, cfg)
        if mp and prg:
            out.append(_entry("prg_filename", os.path.join(mp, prg), "in"))
    return out


def simh_script_files(entries, cwd):
    """Files a SIMH script attaches, by the path it names them: relative ones resolve against the step's cwd,
    else the script's folder, and keep that relative path in the copy, under media/."""
    out = []
    for e in entries:
        if e["param"] != "script_path" or not os.path.isfile(e["path"]):
            continue
        base = cwd or os.path.dirname(e["path"])
        try:
            with open(e["path"], errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for ln in lines:
            w = ln.split(";")[0].split()
            if len(w) < 3 or w[0].lower() not in ("att", "attach"):
                continue
            args = [a for a in w[1:] if not a.startswith("-")]
            if len(args) < 2:
                continue
            ref = args[1]
            path = ref if os.path.isabs(ref) else os.path.normpath(os.path.join(base, ref))
            ent = _entry(f"attach {args[0]}", path, "in", raw=ref)
            if not os.path.isabs(ref) and ".." not in ref.split("/"):
                ent["rel"] = ref
            out.append(ent)
    return out


def earlier_steps(steps, upto, cfg):
    """Index from 1, action and params as resolved text of each step before upto that starts no emulator."""
    out, flat = [], _vars(cfg)
    for i, st in enumerate(steps[:upto], 1):
        if isinstance(st, dict) and dispatchhelper.canonical(st.get("action")) not in STEPS:
            out.append((i, st.get("action"), vmconfig.resolve(json.dumps(st.get("param") or {}), flat)))
    return out


def _made_earlier(entry, earlier):
    """Index and action of an earlier step whose params name this path or its file name, else None."""
    base = os.path.basename(entry["path"])
    for i, action, text in earlier:
        if entry["path"] in text or (len(base) > 4 and base in text):
            return i, action
    return None


def health(entries, earlier=()):
    """{state: ok|warn|broken, problems: [text], notes: [text]} for a start step's inputs. earlier: earlier_steps()
    of the testlist, so an input one of them makes is a warn, not broken."""
    problems, notes = [], []
    worst = "ok"
    for e in entries:
        if e["kind"] == "out":
            continue
        p = e["path"]
        toks = sorted(set(TOKEN.findall(p)))
        if toks and all(CELL_TOKENS.match(t) for t in toks):
            notes.append(f"{e['param']}: {p} is set per cell, by {', '.join(toks)}")
            continue
        if toks and e["kind"] == "bin":
            notes.append(f"{e['param']}: {p} is set at run time, by the build slot or the host")
            continue
        if toks:
            problems.append(f"{e['param']}: unresolved {', '.join(toks)} in {p}")
            worst = "broken"
            continue
        if e["kind"] == "bin":
            if os.path.isabs(p) and not os.path.exists(p):
                notes.append(f"{e['param']}: {p} is not built yet")
                worst = "warn" if worst == "ok" else worst
            continue
        exists = os.path.isdir(p) if e["kind"] == "dir" or p.endswith("/") else os.path.exists(p)
        if exists:
            continue
        if not os.path.isabs(p):
            notes.append(f"{e['param']}: relative path {p}, resolved by the emulator's working folder")
            continue
        by = _made_earlier(e, earlier)
        if by:
            notes.append(f"{e['param']}: {p} is made by step {by[0]}, {by[1]}; run the testlist once")
            worst = "warn" if worst == "ok" else worst
        elif RUN_OUTPUT_DIR in p:
            notes.append(f"{e['param']}: {p} is a run output, not made yet; run the testlist once")
            worst = "warn" if worst == "ok" else worst
        else:
            problems.append(f"{e['param']}: {p} is missing")
            worst = "broken"
    return {"state": worst, "problems": problems, "notes": notes}


def merge_health(*hs):
    order = {"ok": 0, "warn": 1, "broken": 2}
    out = {"state": "ok", "problems": [], "notes": []}
    for h in hs:
        if not h:
            continue
        if order[h["state"]] > order[out["state"]]:
            out["state"] = h["state"]
        out["problems"] += h.get("problems", [])
        out["notes"] += h.get("notes", [])
    return out


# -- the node a download starts ---------------------------------------------------------------------------

class Media:
    """Source path -> media/NAME in the copy, one name per file."""

    def __init__(self):
        self.files, self.by_src, self.taken = {}, {}, set()

    def _name(self, base):
        name, n = base, 1
        while f"media/{name}" in self.files or name in self.taken:
            n += 1
            stem, ext = os.path.splitext(base)
            name = f"{stem}-{n}{ext}"
        return name

    def add(self, src, rel=None):
        """media/NAME for a file; a folder, such as a BIOS folder, comes as media/NAME/ with the files in it.
        rel: keep this relative path under media/, for a script that names the file relative to its folder."""
        src = os.path.normpath(src)
        if src in self.by_src:
            return self.by_src[src]
        if rel and os.path.isfile(src) and f"media/{rel}" not in self.files:
            self.files[f"media/{rel}"] = src
            self.taken.add(rel.split("/")[0])
            self.by_src[src] = f"{VM_TOKEN}/media/{rel}"
            return self.by_src[src]
        if os.path.isdir(src):
            name = self._name(os.path.basename(src) or "dir")
            for f in sorted(os.listdir(src)):
                if os.path.isfile(os.path.join(src, f)):
                    self.files[f"media/{name}/{f}"] = os.path.join(src, f)
            self.taken.add(name)
            self.by_src[src] = f"{VM_TOKEN}/media/{name}"
            return self.by_src[src]
        name = self._name(os.path.basename(src) or "file")
        self.taken.add(name)
        self.files[f"media/{name}"] = src
        self.by_src[src] = f"{VM_TOKEN}/media/{name}"
        return self.by_src[src]


def _media_inputs(entries):
    return [e for e in entries if e["kind"] in ("in", "dir") and os.path.exists(e["path"])]


def node(action, prm, cfg, entries, media):
    """The studio node for a start step, its files added to media; None when the studio has no launcher."""
    action = dispatchhelper.canonical(action)
    cfg = _vars(cfg)
    prm = prm or {}
    got = {e["param"]: media.add(e["path"], e.get("rel")) for e in _media_inputs(entries)}
    if action == "qemu.start_emu":
        return _qemu_node(prm, cfg, got)
    if action == "vice.start_emu":
        arch = str(_val(prm, "archtype", "archtype", cfg) or "c64").lower()
        args = ["-sounddev", "dummy"]
        if got.get("viceconf"):
            args += ["-config", got["viceconf"]]
        if got.get("disk8_path"):
            args += ["-8", got["disk8_path"]]
        if got.get("disk9_path"):
            args += ["-drive9type", "1541", "-9", got["disk9_path"]]
        if got.get("tape_path"):
            args += ["-trapdevice1", "-1", got["tape_path"]]
        if got.get("rom_path"):
            args += ["-kernal", got["rom_path"]]
        v = {"binary": VICE_BINARY.get(arch, "x64sc"), "args": args}
        if got.get("autostart_path"):
            v["image"] = got["autostart_path"]
        elif got.get("disk8_path"):
            v["image"] = got["disk8_path"]
        return {"backend": "vice", "vice": v}
    if action == "simh.start_emu":
        s = {"cwd": f"{VM_TOKEN}/media"}
        if got.get("script_path"):
            s["script_path"] = got["script_path"]
        if got.get("disk_image_path"):
            s["disk_image"] = got["disk_image_path"]
        if prm.get("memory"):
            s["memory"] = _res(prm["memory"], cfg)
        if not s.get("script_path") and prm.get("boot_rdos", True) not in (False, "false", "False"):
            s["rdos_boot"] = True
        return {"backend": "simh", "simh": s}
    return None


def _qemu_node(prm, cfg, got):
    """A legacy-shape QEMU node, qemu_argv plus its QMP port, built by the runner's own QemuInstance so the copy
    starts the machine the test starts. The disk is the template itself: the copy is the VM's own disk."""
    import sys
    if "/testsrc/pyhelpers" not in sys.path:
        sys.path.insert(0, "/testsrc/pyhelpers")
    from qemuhelpers import QemuInstance
    v = lambda k: _val(prm, k, k, cfg)
    try:
        port = int(_res(prm.get("port") or 55555, cfg))
    except ValueError:
        port = 55555
    extra = []
    raw_extra = prm.get("extra_disks") if prm.get("extra_disks") is not None else cfg.get("extra_disks")
    for i, d in enumerate(raw_extra if isinstance(raw_extra, list) else ([raw_extra] if raw_extra else [])):
        d = str(_res(d, cfg))
        tgt = got.get(f"extra_disks[{i}]")
        extra.append(re.sub(r"(^|,)file=[^,]+", lambda m: f"{m.group(1)}file={tgt}", d) if tgt and "file=" in d
                     else (tgt or d))
    as_list = lambda k: [str(_res(x, cfg)) for x in (prm.get(k) if prm.get(k) is not None else cfg.get(k) or [])] \
        if isinstance(prm.get(k) if prm.get(k) is not None else cfg.get(k), list) else \
        ([str(_res(prm.get(k) or cfg.get(k), cfg))] if (prm.get(k) or cfg.get(k)) else [])
    inst = QemuInstance(
        "dl", _val(prm, "cpuarch", "cpuarch", cfg) or cfg.get("archtype") or "i386", port,
        hdd1imagepath=got.get("hdd1_template") or got.get("hdd1_qcow_path"),
        hdd2imagepath=got.get("hdd2_path"), cdrom_path=got.get("cdrom_path"), cdrom2_path=got.get("cdrom2_path"),
        floppy_path=got.get("floppy1_path"), floppy2_path=got.get("floppy2_path"),
        memory=v("memory") or "4M", machine=v("machine"), cpu=v("cpu"), vga=v("vga"),
        net_device=v("net_device"), mac_address=v("mac_address"), hostfwd=v("hostfwd"),
        bios_path=got.get("bios_path"), boot_order=v("boot_order"),
        prom_env=as_list("prom_env"), extra_args=as_list("extra_args"), extra_disks=extra,
        qemu_binary=None, kernel_path=got.get("kernel_path"), dtb_path=got.get("dtb_path"),
        kernel_append=v("kernel_append"))
    argv = inst.build_args()
    if not argv:
        return None
    return {"backend": "qemu", "port": inst.qmp_port, "qemu_argv": argv, "qemu_cwd": f"{VM_TOKEN}/media"}


# -- project files ----------------------------------------------------------------------------------------

def project_refs(cfg):
    """Every rmm-project/1 or rmm-group/1 file a testlist's CONFIG names as a whole value, resolved."""
    out = []

    def walk(v):
        if isinstance(v, str):
            if v.endswith((".rmmproj.json", ".rmmgroup.json")) and " " not in v:
                out.append(vmconfig.resolve(v, _vars(cfg)))
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
    walk({k: v for k, v in cfg.items() if k != "steps"})
    for st in cfg.get("steps") or []:
        if isinstance(st, dict):
            walk(st.get("param") or {})
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _fill(v, tokens):
    if isinstance(v, str):
        for _ in range(6):
            new = TOKEN.sub(lambda m: str(tokens.get(m.group(0)[1:-1], m.group(0))), v)
            if new == v:
                break
            v = new
        return v
    if isinstance(v, list):
        return [_fill(x, tokens) for x in v]
    if isinstance(v, dict):
        return {k: _fill(x, tokens) for k, x in v.items()}
    return v


def _extends(nodes, templates, name, depth=0):
    n = dict(nodes[name])
    base = n.pop("extends", None)
    if base and depth < 8:
        t = templates.get(base)
        if t is None:
            raise ValueError(f"node {name} extends unknown template {base}")
        merged = json.loads(json.dumps(t))
        for k, val in n.items():
            if isinstance(val, dict) and isinstance(merged.get(k), dict):
                merged[k] = dict(merged[k], **val)
            else:
                merged[k] = val
        n = merged
    return n


PATH_FLAGS = ("-bios", "-kernel", "-initrd", "-dtb", "-cdrom", "-fda", "-fdb", "-hda", "-hdb", "-hdc", "-hdd")
DIR_FLAGS = ("-L",)


def _node_files(backend, n):
    """Where and path of each file a project node names; where says how to rewrite it."""
    out = []
    if backend == "qemu":
        argv = n.get("qemu_argv") or []
        for i, a in enumerate(argv):
            a = str(a)
            if i and str(argv[i - 1]) in PATH_FLAGS + DIR_FLAGS:
                p = a if os.path.isabs(a) or not n.get("qemu_cwd") else os.path.join(n["qemu_cwd"], a)
                out.append((("argv", i, None), p))
            for m in re.finditer(r"(?:^|,)file=([^,]+)", a):
                p = m.group(1)
                p = p if os.path.isabs(p) or not n.get("qemu_cwd") else os.path.join(n["qemu_cwd"], p)
                out.append((("argv", i, m.group(1)), p))
            if a.startswith("file:") and i and str(argv[i - 1]) == "-serial":
                pass                                     # an output
    elif backend == "vice":
        if (n.get("vice") or {}).get("image"):
            out.append((("vice", "image", None), n["vice"]["image"]))
    elif backend == "simh":
        s = n.get("simh") or {}
        for k in ("script_path", "disk_image"):
            if s.get(k):
                out.append((("simh", k, None), s[k]))
    return out


def project_nodes(path):
    """Name, backend, node, title, project and files of each non-86Box node of a project file, with its
    vars filled. 86Box nodes name a VM config, which /vms lists already. Raises OSError or ValueError."""
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    grp = doc.get("group") if isinstance(doc.get("group"), dict) else doc
    tokens = dict(grp.get("vars") or {})
    nodes, templates = grp.get("nodes") or {}, grp.get("templates") or {}
    out = []
    for name in nodes:
        n = _fill(_extends(nodes, templates, name), dict(tokens, node=name))
        backend = n.get("backend") or ("qemu" if n.get("qemu") is not None or n.get("qemu_argv") else "86box")
        if backend == "86box":
            continue
        out.append({"name": name, "title": n.get("title") or name, "backend": backend, "node": n,
                    "files": _node_files(backend, n), "project": grp.get("name") or os.path.basename(path)})
    return out


def _is_dir_flag(pn, where):
    kind, i, sub = where
    return kind == "argv" and sub is None and i and str(pn["node"]["qemu_argv"][i - 1]) in DIR_FLAGS


def project_node_health(pn):
    entries = [_entry(f"{w[0]}:{w[1]}", p, "dir" if _is_dir_flag(pn, w) else "in") for w, p in pn["files"]]
    h = health(entries)
    if pn["backend"] == "qemu" and not pn["node"].get("qemu_argv") and pn["node"].get("qemu") is None:
        h = merge_health(h, {"state": "warn", "problems": [], "notes": ["attaches to a QEMU the testlist starts"]})
    return h


def project_node(pn, media):
    """The project node with its files rewritten to {vm_dir}/media/NAME, files added to media."""
    n = json.loads(json.dumps(pn["node"]))
    n.pop("extends", None)
    for (kind, key, sub), p in pn["files"]:
        if not os.path.exists(p):
            continue
        new = media.add(p)
        if kind == "argv":
            a = n["qemu_argv"][key]
            n["qemu_argv"][key] = a.replace(f"file={sub}", f"file={new}") if sub else new
        else:
            n[kind][key] = new
    if pn["backend"] == "qemu" and n.get("qemu_cwd"):
        n["qemu_cwd"] = f"{VM_TOKEN}/media"
    if pn["backend"] == "simh":
        n.setdefault("simh", {})["cwd"] = f"{VM_TOKEN}/media"
    return n
