"""VM configs: a machine set up once as a runnable testlist (CONFIG["vm_config"] = True), reused by consumer tests.

Producer (VM config testlist):
    "vm_config": True,
    "vm_id":   "pb430_486",          # unique in the container; the cell id
    "tags":    ["486", "fdd2"],
    "vm_meta": {"cpu_class": "486", "uart": "16450"},
    "vm_seed": "{projbasedir}{projdir}/vmcfg/pb430_486/seed",   # nvr/ template
    "box_cfg": {"Machine": {...}, ...},                         # the machine's 86box.cfg
    "steps": [kill_stale, cfg, start, <boot steps>, hold, save_seed, terminate]
Boot unit = steps up to "hold" (or the first teardown step): kill, cfg, start, boot waits. hold and teardown stay with the VM config.
New VM configs are written from the VM_TEMPLATE an emulator helper in /testsrc/pyhelpers declares; see vmtemplates.py.

Consumer (one queued run per cell, see cascade.py):
    "vm_matrix": {"tags_all": [...], "tags_any": [...], "exclude": [...],
                  "where": {"cpu_class": "486", "box_cfg.Machine.machine": [...]},
                  "ids": [...], "default": "<vm_id>", "port_base": N, "mods": {...}},
    steps: {"use": "vm_boot", "with": {"vm_dir": "{box1_dir}"}}      (step-group template, stepplan.py)
  with.vm_dir: required unless the consumer defines vm_dir. with.instance: the machine's instance name, default the VM config's instance_name.
  "override" keyed by VM config step ids, within each step's "overridable" (default: cfg step box_cfg_over;
  start step binary/timeout/takeascreenshot/monitor_port; boot waits takeascreenshot).
  Payload media is prepared before the use, referenced by absolute path in box_cfg (fdd_02_fn = "{b_drive_img}").

apply(): box_cfg = VM config < modifiers < consumer (overrides listed in CONFIG["_vm_overrides"]);
  tokens vm_id, vm_seed, vm_meta (dict), vm_meta_<key>, plus the VM config's other scalar CONFIG keys the consumer lacks;
  CONFIG[BOOT_KEY] = boot unit, turned by template() into the vm_boot template for stepplan.expand_steps.

Modifiers (hardware components layered on a VM): container PARENT["modifiers"]:
    "modifiers": {"hdd_ide": {"group": "storage", "box_cfg": {"Storage controllers": {...}},
                              "tags": ["ide"], "requires": ["386"], "excludes": ["8088"],
                              "covers": ["hdd_image_rmm_*"], "expect": "ok" | "refused:8", "description": "..."}}
  vm_matrix "mods": {"groups": ["storage"], "ids": ["adlib"], "mode": "single" | "product", "pairs": [["hdd_ide", "sb16"]]}
  single: each VM alone plus each modifier alone; product: at most one modifier per group; pairs: explicit extras.
  requires/excludes: tags checked against the VM's and other modifiers' tags.
  Cell id = vm_id[@modifier...], ordered by group name ("ms4144_486@hdd_ide@vga_gd5420"); "@" because kill_stale matches ids as a regex.
  Extra tokens: vm_base, vm_mods, vm_mod_<group>, mod_expect_<group>; vm_id = whole cell id.
  A combination that changes nothing in box_cfg is not a cell. "port_base": N -> token {vm_port} = N + cell position.

Guest hardware requirements (consumer):
    "guest_hw_req": {"cpu_min": "486", "mem_min_kb": 4096, "fpu": True, "hdd_min": 1, "cdrom_min": 1,
                     "sound": ["sb16"], "video": ["cl_gd5428_vlb"], "tags_all": [...], "tags_none": [...]}
  All keys optional; checked against hw_facts() (vm_meta cpu_class + box_cfg with modifiers merged; consumer box_cfg not counted).
  An unknown fact fails its requirement. Requirements only prune: list supplying modifiers in "mods".
  excluded() lists dropped cells and reasons; apply() refuses such a cell with them.

VM configs are read as CONFIG literals of the __testlist__*.py files in the consumer's directory (not the runner registry).
"""

import ast
import copy
import glob
import os

import dispatchhelper
import testsrcpaths
import vmtemplates

TEMPLATE_ID = "vm_boot"
BOOT_KEY = "_vm_boot_steps"
OVERRIDES_KEY = "_vm_overrides"
INFO_KEY = "vm_config_info"
HOLD_ID = "hold"

# keys apply() sets on the consumer's CONFIG; consumer-defined → refused
SET_KEYS = ("vm_id", "vm_seed", "vm_meta", "vm_base", "vm_mods", "vm_port", BOOT_KEY, OVERRIDES_KEY, INFO_KEY)

# VM-config keys not carried into a consumer as tokens
_OWN_KEYS = {"parent", "function", "description", "tags", "steps", "structure",
             "projdir", "projbasedir", "instance_name", "host_flag", "avoid_manager",
             "vm_config", "vm_id", "vm_dir", "vm_meta", "vm_seed", "box_cfg", "vm_matrix",
             "is_tool", "tool_build", "tool_outputs", "tool_sources", "build_tool",
             "batch_exclude", "cascade", "archtype", "guest_hw_req", "run_group", "vm_backend"}

SPEC_KEYS = ("tags_all", "tags_any", "exclude", "where", "ids", "default", "mods", "port_base")
MOD_SPEC_KEYS = ("groups", "ids", "mode", "pairs", "base")
MOD_MODES = ("single", "product")
MOD_KEYS = ("group", "box_cfg", "tags", "requires", "excludes", "covers", "expect", "description", "nvr_patch")
CELL_SEP = "@"


class VmConfigError(Exception):
    """A VM config or a vm_matrix is missing, malformed or used incorrectly."""


_cache = {}   # (path, name) -> (mtime, size, literal or None)


def _literal_config(path, name="CONFIG"):
    """CONFIG (or `name`) of a testlist file as a literal without importing; None if absent."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    hit = _cache.get((path, name))
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    cfg = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in tree.body:
            if (isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)):
                cfg = ast.literal_eval(node.value)
                break
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError, OSError):
        cfg = None
    _cache[(path, name)] = (st.st_mtime, st.st_size, cfg)
    return cfg


def boot_steps(cfg):
    """VM config boot unit: steps up to "hold" or the first teardown step; [] if no step starts a machine."""
    steps = [s for s in (cfg or {}).get("steps") or [] if isinstance(s, dict)]
    out = []
    for s in steps:
        if s.get("id") == HOLD_ID or s.get("teardown") or dispatchhelper.canonical(s.get("action")) == "run.terminate_all":
            break
        out.append(s)
    starts = vmtemplates.start_actions()
    if not any(dispatchhelper.canonical(s.get("action")) in starts for s in out):
        return []
    return out


def _entry(path, cfg):
    stem = os.path.basename(path)[:-3]
    return {
        "vm_id": cfg.get("vm_id"),
        "file": path,
        "module": stem,
        "function": cfg.get("function"),
        "description": cfg.get("description"),
        "tags": list(cfg.get("tags") or []),
        "vm_meta": dict(cfg.get("vm_meta") or {}),
        "vm_seed": cfg.get("vm_seed"),
        "box_cfg": copy.deepcopy(cfg.get("box_cfg") or {}),
        "boot_steps": len(boot_steps(cfg)),
        "config": cfg,
    }


def validate(cfg):
    """Problems with one VM config's CONFIG, as a list of strings."""
    out = []
    vid = cfg.get("vm_id")
    if not isinstance(vid, str) or not vid.strip():
        out.append("vm_id must be a non-empty string")
    elif not all(c.isalnum() or c in "_-." for c in vid):
        out.append(f"vm_id {vid!r} may only hold letters, digits, _ - .")
    meta = cfg.get("vm_meta", {})
    if not isinstance(meta, dict):
        out.append("vm_meta must be a {key: scalar} dict")
    else:
        bad = [k for k, v in meta.items() if isinstance(v, (dict, list, tuple, set))]
        if bad:
            out.append(f"vm_meta values must be scalars: {', '.join(sorted(bad))}")
    box = cfg.get("box_cfg")
    if box is not None and (not isinstance(box, dict)
                            or not all(isinstance(v, dict) for v in box.values())):
        out.append("box_cfg must be a {section: {key: value}} dict")
    if not boot_steps(cfg):
        out.append('no emulator start step before "hold" or the first teardown step: '
                   "a VM config's boot unit has to start its machine; start steps come from the "
                   "helpers' VM_TEMPLATE")
    for s in boot_steps(cfg):
        p = s.get("param") or {}
        if dispatchhelper.canonical(s.get("action")) == "screen.find_text" and not (p.get("successphrase")
                                                           or p.get("whilephrase")):
            out.append(f"boot step {s.get('id') or s.get('title') or 'screen.find_text'!r} "
                       f"has no successphrase, so it does not wait for anything")
    return out


def scan(container_dir):
    """({vm_id: entry}, [error strings]) for the VM configs in one directory."""
    found, errors = {}, []
    for path in sorted(glob.glob(os.path.join(container_dir, "__testlist__*.py"))):
        cfg = _literal_config(path)
        if not isinstance(cfg, dict) or not cfg.get("vm_config"):
            continue
        problems = validate(cfg)
        vid = cfg.get("vm_id")
        if isinstance(vid, str) and vid in found:
            errors.append(f"{os.path.basename(path)}: vm_id {vid!r} is also used by "
                          f"{os.path.basename(found[vid]['file'])}")
            continue
        if problems:
            errors.append(f"{os.path.basename(path)}: {'; '.join(problems)}")
            continue
        found[vid] = _entry(path, cfg)
    return found, errors


def container_dirs():
    """Every container directory under sourcedir (one with a __testparent__.py)."""
    return sorted(os.path.dirname(p) for p in
                  glob.glob(os.path.join(testsrcpaths.SOURCEDIR, "*", "__testparent__.py")))


def lookup(entry, key):
    """Dotted key on a VM config entry, or None. Bare key: vm_meta first, then entry (vm_id, function, module); "box_cfg.Machine.machine", "vm_meta.cpu_class", "config.<key>" walk dicts."""
    if "." not in key:
        if key in entry["vm_meta"]:
            return entry["vm_meta"][key]
        return entry.get(key) if key in ("vm_id", "function", "module", "vm_seed") else None
    head, rest = key.split(".", 1)
    cur = {"box_cfg": entry["box_cfg"], "vm_meta": entry["vm_meta"],
           "config": entry["config"]}.get(head)
    for part in rest.split(".") if cur is not None else []:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _norm(v):
    return str(v).strip().lower()


def matches(entry, where=None, tags_all=(), tags_any=(), exclude=()):
    """True if an entry satisfies a filter; `where` values scalar or list (any); case-insensitive text."""
    tags = {_norm(t) for t in entry["tags"]}
    if any(_norm(t) not in tags for t in tags_all or ()):
        return False
    if tags_any and not any(_norm(t) in tags for t in tags_any):
        return False
    if entry["vm_id"] in (exclude or ()):
        return False
    for key, want in (where or {}).items():
        have = lookup(entry, key)
        if have is None:
            return False
        wants = want if isinstance(want, (list, tuple)) else [want]
        if _norm(have) not in {_norm(w) for w in wants}:
            return False
    return True


def check_spec(spec):
    if not isinstance(spec, dict):
        raise VmConfigError("vm_matrix must be a dict")
    unknown = sorted(set(spec) - set(SPEC_KEYS))
    if unknown:
        raise VmConfigError(f"vm_matrix has unknown keys {', '.join(unknown)} "
                            f"(known: {', '.join(SPEC_KEYS)})")
    for k in ("tags_all", "tags_any", "exclude", "ids"):
        if k in spec and not isinstance(spec[k], list):
            raise VmConfigError(f"vm_matrix {k} must be a list")
    if "where" in spec and not isinstance(spec["where"], dict):
        raise VmConfigError("vm_matrix where must be a {key: value} dict")
    if "port_base" in spec:
        pb = spec["port_base"]
        if isinstance(pb, bool) or not isinstance(pb, int) or not 1024 <= pb <= 60000:
            raise VmConfigError("vm_matrix port_base must be an int from 1024 to 60000")
    if "mods" in spec:
        mods = spec["mods"]
        if not isinstance(mods, dict):
            raise VmConfigError("vm_matrix mods must be a dict")
        unknown = sorted(set(mods) - set(MOD_SPEC_KEYS))
        if unknown:
            raise VmConfigError(f"vm_matrix mods has unknown keys {', '.join(unknown)} "
                                f"(known: {', '.join(MOD_SPEC_KEYS)})")
        for k in ("groups", "ids", "pairs"):
            if k in mods and not isinstance(mods[k], list):
                raise VmConfigError(f"vm_matrix mods {k} must be a list")
        if "base" in mods and not isinstance(mods["base"], bool):
            raise VmConfigError("vm_matrix mods base must be true or false (false: only the modifier cells, "
                                "no bare VM)")
        if mods.get("mode", "single") not in MOD_MODES:
            raise VmConfigError(f"vm_matrix mods mode must be one of {', '.join(MOD_MODES)}")
        if not (mods.get("groups") or mods.get("ids") or mods.get("pairs")):
            raise VmConfigError("vm_matrix mods needs groups, ids or pairs: it selects no modifier")


def modifiers_of(container_dir):
    """PARENT["modifiers"] ({id: modifier}) read as a literal; {} if none."""
    parent = _literal_config(os.path.join(container_dir, "__testparent__.py"), "PARENT")
    mods = (parent or {}).get("modifiers") if isinstance(parent, dict) else None
    return mods if isinstance(mods, dict) else {}


def check_modifiers(registry):
    """Raise VmConfigError for a malformed modifier registry."""
    if registry is not None and _checked_registry[0] is registry:
        return  # same dict object, already validated (many consumers share one per request)
    _check_modifiers(registry)
    _checked_registry[0] = registry


_checked_registry = [None]


def _check_modifiers(registry):
    for mid, m in (registry or {}).items():
        where = f"modifier {mid!r}"
        if not isinstance(mid, str) or not mid or not all(c.isalnum() or c in "_-." for c in mid):
            raise VmConfigError(f"{where}: the id may only hold letters, digits, _ - .")
        if not isinstance(m, dict):
            raise VmConfigError(f"{where} must be a dict")
        unknown = sorted(set(m) - set(MOD_KEYS))
        if unknown:
            raise VmConfigError(f"{where} has unknown keys {', '.join(unknown)} "
                                f"(known: {', '.join(MOD_KEYS)})")
        if not isinstance(m.get("group"), str) or not m["group"]:
            raise VmConfigError(f"{where} needs a group (the axis it is on, e.g. storage)")
        if not all(c.isalnum() or c == "_" for c in m["group"]):
            raise VmConfigError(f"{where}: group may only hold letters, digits, _")
        box = m.get("box_cfg", {})
        if not isinstance(box, dict) or not all(isinstance(v, dict) for v in box.values()):
            raise VmConfigError(f"{where}: box_cfg must be a {{section: {{key: value}}}} dict")
        for k in ("tags", "requires", "excludes", "covers"):
            if k in m and not isinstance(m[k], list):
                raise VmConfigError(f"{where}: {k} must be a list")
        exp = m.get("expect", "ok")
        if exp != "ok" and not (isinstance(exp, str) and exp.startswith("refused")):
            raise VmConfigError(f'{where}: expect must be "ok" or "refused[:<error>]"')
        if "nvr_patch" in m:
            check_nvr_patch(m["nvr_patch"], where)


def check_nvr_patch(patch, where="nvr_patch"):
    """nvr_patch: [{"set": {offset: byte}, "checksum": {"from", "to", "at", "order"}}] applied by the cfg step to the seed's nvr/*.nvr (86box.write_cfg); ints."""
    if not isinstance(patch, list) or not patch:
        raise VmConfigError(f"{where}: nvr_patch must be a non-empty list")
    for p in patch:
        if not isinstance(p, dict) or set(p) - {"set", "checksum"} or not isinstance(p.get("set"), dict):
            raise VmConfigError(f"{where}: each nvr_patch entry is {{'set': {{offset: byte}}, 'checksum': {{...}}}}")
        for off, val in p["set"].items():
            if not isinstance(off, int) or not isinstance(val, int) or not 0 <= val <= 255 or off < 0:
                raise VmConfigError(f"{where}: nvr_patch set needs int offsets and byte values 0-255")
        cs = p.get("checksum")
        if cs is not None and (not isinstance(cs, dict) or set(cs) != {"from", "to", "at", "order"}
                               or cs["order"] not in ("big", "little")
                               or not all(isinstance(cs[k], int) for k in ("from", "to", "at"))):
            raise VmConfigError(f"{where}: nvr_patch checksum is {{from, to, at, order: big|little}} "
                                f"(sum of bytes [from, to) stored at `at`, 2 bytes)")


def split_cell(cell):
    """(vm_id, [modifier ids]) of a cell id."""
    base, *mods = str(cell).split(CELL_SEP)
    return base, mods


def cell_id(base, mod_ids, registry):
    """The canonical cell id: modifiers ordered by (group, id)."""
    ordered = sorted(mod_ids, key=lambda m: (registry[m]["group"], m))
    return CELL_SEP.join([base] + ordered)


def combo_ok(entry, mod_ids, registry):
    """True if the modifiers fit this VM: one per group, requires/excludes hold over VM + other modifiers' tags."""
    groups = [registry[m]["group"] for m in mod_ids]
    if len(set(groups)) != len(groups):
        return False
    for m in mod_ids:
        pool = {_norm(t) for t in entry["tags"]}
        for other in mod_ids:
            if other != m:
                pool |= {_norm(t) for t in registry[other].get("tags") or []}
        if any(_norm(t) not in pool for t in registry[m].get("requires") or []):
            return False
        if any(_norm(t) in pool for t in registry[m].get("excludes") or []):
            return False
    return True


def mod_combos(mods_spec, registry):
    """Modifier id tuples a spec's "mods" asks for (singles or per-group product, then pairs). Raises VmConfigError for unknown id/group."""
    if not registry:
        raise VmConfigError("vm_matrix has mods, but the container's PARENT defines no 'modifiers'")
    groups = set(mods_spec.get("groups") or [])
    known_groups = {m["group"] for m in registry.values()}
    bad = sorted(groups - known_groups)
    if bad:
        raise VmConfigError(f"vm_matrix mods groups {', '.join(bad)} are not modifier groups "
                            f"(known: {', '.join(sorted(known_groups))})")
    ids = list(mods_spec.get("ids") or [])
    pool = [m for m in registry if registry[m]["group"] in groups or m in ids]
    for combo in [list(mods_spec.get("ids") or [])] + [p for p in mods_spec.get("pairs") or []]:
        missing = [m for m in combo if m not in registry]
        if missing:
            raise VmConfigError(f"vm_matrix mods names {', '.join(map(str, missing))}, which are "
                                f"not modifiers here (known: {', '.join(sorted(registry))})")
    for pair in mods_spec.get("pairs") or []:
        if len(pair) < 2:
            raise VmConfigError(f"vm_matrix mods pair {pair!r} needs two or more modifiers")
        if len({registry[m]["group"] for m in pair}) != len(pair):
            raise VmConfigError(f"vm_matrix mods pair {pair!r} has two modifiers of one group")
    out = []
    if mods_spec.get("mode", "single") == "product":
        by_group = {}
        for m in pool:
            by_group.setdefault(registry[m]["group"], []).append(m)
        import itertools
        for pick in itertools.product(*[[None] + v for v in by_group.values()]):
            combo = tuple(m for m in pick if m)
            if combo:
                out.append(combo)
    else:
        out += [(m,) for m in pool]
    out += [tuple(p) for p in mods_spec.get("pairs") or []]
    return out


def combo_noop(entry, mod_ids, registry):
    """True if every modifier box_cfg entry already equals the VM's value."""
    box = entry["box_cfg"]
    for m in mod_ids:
        for sec, ents in (registry[m].get("box_cfg") or {}).items():
            for key, want in (ents or {}).items():
                have = (box.get(sec) or {}).get(key)
                if (have is not None) if want is None else (str(have) != str(want)):
                    return False
    return True


# cpu_class order, oldest first
CPU_CLASSES = ("8086", "8088", "286", "386", "486", "p5", "p6")
_CPU_RANK = {"8086": 0, "8088": 0, "286": 1, "386": 2, "486": 3, "p5": 4, "p6": 5}
HW_REQ_KEY = "guest_hw_req"
HW_REQ_KEYS = ("cpu_min", "mem_min_kb", "fpu", "hdd_min", "cdrom_min", "sound", "video",
               "tags_all", "tags_none")


def _count_set(section, prefix, suffix, ok=lambda v: True):
    return sum(1 for k, v in (section or {}).items()
               if k.startswith(prefix) and k.endswith(suffix) and str(v).strip() and ok(str(v)))


def hw_facts(entry, mod_ids=(), registry=None):
    """Cell machine facts: {cpu_class, mem_kb, fpu, hdd, cdrom, sound, video, machine, tags}; unknown = None."""
    registry = registry or {}
    box = entry["box_cfg"]
    tags = {_norm(t) for t in entry["tags"]}
    for m in mod_ids:
        box, _ = merge_box_cfg(box, registry[m].get("box_cfg") or {})
        tags |= {_norm(t) for t in registry[m].get("tags") or []}
    mach = box.get("Machine") or {}
    cpu = _norm(entry["vm_meta"].get("cpu_class", "")) or None
    try:
        mem = int(str(mach.get("mem_size", "")).strip())
    except ValueError:
        mem = None
    fpu = _norm(mach.get("fpu_type", "")) or None
    drives = box.get("Floppy and CD-ROM drives") or {}
    return {
        "cpu_class": cpu if cpu in _CPU_RANK else None,
        "mem_kb": mem,
        "fpu": None if fpu is None else fpu != "none",
        "hdd": _count_set(box.get("Hard disks"), "hdd_", "_fn"),
        # in: "cdrom_01_parameters = 1, atapi" -> bus = 2nd field
        "cdrom": _count_set(drives, "cdrom_", "_parameters",
                            lambda v: _norm(v.split(",")[-1]) not in ("", "none")),
        "sound": _norm((box.get("Sound") or {}).get("sndcard", "")) or "none",
        "video": _norm((box.get("Video") or {}).get("gfxcard", "")) or None,
        "machine": mach.get("machine"),
        "tags": sorted(tags),
    }


def check_hw_req(req):
    """Raise VmConfigError for a malformed CONFIG["guest_hw_req"]."""
    if req is None:
        return
    if not isinstance(req, dict):
        raise VmConfigError("guest_hw_req must be a dict")
    unknown = sorted(set(req) - set(HW_REQ_KEYS))
    if unknown:
        raise VmConfigError(f"guest_hw_req has unknown keys {', '.join(unknown)} "
                            f"(known: {', '.join(HW_REQ_KEYS)})")
    if "cpu_min" in req and _norm(req["cpu_min"]) not in _CPU_RANK:
        raise VmConfigError(f"guest_hw_req cpu_min must be one of {', '.join(CPU_CLASSES)}")
    for k in ("mem_min_kb", "hdd_min", "cdrom_min"):
        if k in req and (isinstance(req[k], bool) or not isinstance(req[k], int) or req[k] < 0):
            raise VmConfigError(f"guest_hw_req {k} must be a non-negative int")
    if "fpu" in req and not isinstance(req["fpu"], bool):
        raise VmConfigError("guest_hw_req fpu must be true or false")
    for k in ("sound", "video", "tags_all", "tags_none"):
        if k in req and not isinstance(req[k], list):
            raise VmConfigError(f"guest_hw_req {k} must be a list")


def hw_problems(req, facts):
    """Why a machine can't run a guest_hw_req: list of short strings; [] if it can."""
    out = []
    if not req:
        return out
    if "cpu_min" in req:
        have = facts["cpu_class"]
        if have is None:
            out.append(f"needs cpu {req['cpu_min']}+, the VM config has no vm_meta cpu_class")
        elif _CPU_RANK[have] < _CPU_RANK[_norm(req["cpu_min"])]:
            out.append(f"needs cpu {req['cpu_min']}+, has {have}")
    if "mem_min_kb" in req and (facts["mem_kb"] or 0) < req["mem_min_kb"]:
        out.append(f"needs {req['mem_min_kb']} KB RAM, has {facts['mem_kb'] or '?'}")
    if req.get("fpu") and not facts["fpu"]:
        out.append("needs an FPU")
    if req.get("fpu") is False and facts["fpu"]:
        out.append("needs no FPU")
    if facts["hdd"] < req.get("hdd_min", 0):
        out.append(f"needs {req['hdd_min']} hard disk(s), has {facts['hdd']}")
    if facts["cdrom"] < req.get("cdrom_min", 0):
        out.append(f"needs {req['cdrom_min']} CD-ROM drive(s), has {facts['cdrom']}")
    for key in ("sound", "video"):
        if req.get(key) and facts[key] not in {_norm(x) for x in req[key]}:
            out.append(f"needs {key} {' or '.join(req[key])}, has {facts[key] or 'none'}")
    tags = set(facts["tags"])
    missing = [t for t in req.get("tags_all") or [] if _norm(t) not in tags]
    if missing:
        out.append(f"needs tag(s) {', '.join(missing)}")
    banned = [t for t in req.get("tags_none") or [] if _norm(t) in tags]
    if banned:
        out.append(f"cannot have tag(s) {', '.join(banned)}")
    return out


def _candidates(spec, entries, registry):
    """[(cell id, entry, modifier ids)] a vm_matrix selects before guest_hw_req."""
    check_spec(spec)
    ids = spec.get("ids")
    if ids:
        missing = [i for i in ids if i not in entries]
        if missing:
            raise VmConfigError(f"vm_matrix ids {', '.join(missing)} are not VM configs here "
                                f"(known: {', '.join(sorted(entries)) or 'none'})")
        pool = [entries[i] for i in ids]
    else:
        pool = [entries[i] for i in sorted(entries)]
    chosen = [e for e in pool
              if matches(e, spec.get("where"), spec.get("tags_all"), spec.get("tags_any"),
                         spec.get("exclude"))]
    if "mods" not in spec:
        return [(e["vm_id"], e, ()) for e in chosen]
    check_modifiers(registry)
    combos = mod_combos(spec["mods"], registry)
    out, seen = [], set()
    for e in chosen:
        if spec["mods"].get("base", True):
            out.append((e["vm_id"], e, ()))
            seen.add(e["vm_id"])
        for combo in combos:
            if combo_ok(e, combo, registry) and not combo_noop(e, combo, registry):
                cid = cell_id(e["vm_id"], combo, registry)
                if cid not in seen:
                    seen.add(cid)
                    out.append((cid, e, tuple(combo)))
    return out


def excluded(spec, entries, modifiers=None, hw_req=None):
    """[(cell id, [reasons])] cells ruled out by guest_hw_req, in selection order."""
    check_hw_req(hw_req)
    registry = modifiers or {}
    out = []
    for cid, e, combo in _candidates(spec, entries, registry):
        why = hw_problems(hw_req, hw_facts(e, combo, registry))
        if why:
            out.append((cid, why))
    return out


def select(spec, entries, modifiers=None, hw_req=None):
    """Cell ids a vm_matrix selects: "ids" order else sorted by vm_id; each VM then its modifier cells (when "mods"), minus impossible/no-op combinations and, with hw_req (CONFIG["guest_hw_req"]), cells failing hw_problems."""
    check_hw_req(hw_req)
    registry = modifiers or {}
    return [cid for cid, e, combo in _candidates(spec, entries, registry)
            if not hw_problems(hw_req, hw_facts(e, combo, registry))]


def cells(config, container_dir, modifiers=None, entries=None):
    """[(cell id, description)] a consumer test runs as; [] without vm_matrix. `entries` = scan(container_dir)[0] when the caller already has it."""
    spec = (config or {}).get("vm_matrix")
    if not spec:
        return []
    if entries is None:
        entries, _errors = scan(container_dir)
    if modifiers is None:
        modifiers = modifiers_of(container_dir)
    out = []
    for cid in select(spec, entries, modifiers, config.get(HW_REQ_KEY)):
        base, mods = split_cell(cid)
        desc = entries[base]["function"] or ""
        if mods:
            desc = f"{desc} + {', '.join(mods)}".strip()
        out.append((cid, desc))
    return out


def query(where=None, tags_all=(), tags_any=(), container_dir=None, dirs=None):
    """VM configs matching a filter across containers (`dirs`, default every sourcedir/*/) -> (entries, errors); entries carry "container_dir"."""
    out, errors = [], []
    for d in ([container_dir] if container_dir else (dirs or container_dirs())):
        entries, errs = scan(d)
        errors += [f"{os.path.basename(d)}/{e}" for e in errs]
        for vid in sorted(entries):
            e = entries[vid]
            if matches(e, where, tags_all, tags_any):
                out.append({**e, "container_dir": d})
    return out, errors


def merge_box_cfg(base, over):
    """(merged, overridden keys): `over` {section: {key: value}} on `base`; None in `over` removes the key."""
    merged = copy.deepcopy(base or {})
    overridden = []
    for section, entries in (over or {}).items():
        dst = merged.setdefault(section, {})
        for key, value in (entries or {}).items():
            if key in dst and dst[key] != value:
                overridden.append(f"{section}.{key}")
            if value is None:
                dst.pop(key, None)
            else:
                dst[key] = copy.deepcopy(value)
    return merged, overridden


def uses(steps):
    """The {"use": "vm_boot"} entries of a step list."""
    return [s for s in steps or [] if isinstance(s, dict) and s.get("use") == TEMPLATE_ID]


# action -> fields a use site may override; emulator steps add theirs in their helper's VM_TEMPLATE
DEFAULT_OVERRIDABLE = {
    "screen.find_text": ["takeascreenshot"],
    "pc.type_text": ["takeascreenshot"],
}


# actions addressing one instance by `name`, plus every template's start step; template() binds to the use's {instance}
INSTANCE_ACTIONS = {
    "screen.find_text", "pc.type_text",
    "qemu.type_text", "qemu.press_key", "qemu.press_keys",
    "mac.mouse_macro", "screen.gif_start", "screen.gif_stop",
    "86box.save_seed",
}


def apply(config, container_dir, cell=None, modifiers=None):
    """(config, cell id | None) for one VM config cell; never mutates config. No cell: vm_matrix "default", else CONFIG as is. Cell id: vm_id or vm_id@modifier@..."""
    spec = config.get("vm_matrix")
    if not spec:
        if cell:
            raise VmConfigError("this testlist has no vm_matrix, so it has no VM configs to run on")
        return config, None
    check_spec(spec)
    cell = cell or spec.get("default")
    if not cell:
        return config, None
    entries, errors = scan(container_dir)
    base, mod_ids = split_cell(cell)
    if base not in entries:
        extra = f"; problems: {' | '.join(errors)}" if errors else ""
        raise VmConfigError(f"no VM config {base!r} in {os.path.basename(container_dir)} "
                            f"(known: {', '.join(sorted(entries)) or 'none'}){extra}")
    registry = modifiers_of(container_dir) if modifiers is None else modifiers
    hw_req = config.get(HW_REQ_KEY)
    selected = select(spec, entries, registry, hw_req)
    if cell not in selected:
        why = dict(excluded(spec, entries, registry, hw_req)).get(cell)
        if why:
            raise VmConfigError(f"VM config {cell!r} cannot run this test (guest_hw_req): "
                                f"{'; '.join(why)}")
        raise VmConfigError(f"VM config {cell!r} is not selected by this testlist's vm_matrix")
    clash = [k for k in SET_KEYS if k in config]
    if clash:
        raise VmConfigError(f"CONFIG defines {', '.join(clash)}, which a VM config cell sets")
    used = uses(config.get("steps"))
    knobs = [u.get("with") or {} for u in used]
    insts = [k.get("instance") or "" for k in knobs]
    if not used or len(set(insts)) != len(insts):
        raise VmConfigError(f'vm_matrix needs a {{"use": "{TEMPLATE_ID}"}} entry where the VM '
                            f"config's boot unit goes: exactly one, or one per machine of a "
                            f'multi-VM test, each with a different "instance"')
    dirs = [k.get("vm_dir") for k in knobs]
    if not all(dirs) and "vm_dir" not in config:
        raise VmConfigError(f'every {TEMPLATE_ID} use needs "with": {{"vm_dir": ...}} (the VM '
                            f"dir that machine runs in), or CONFIG needs its own vm_dir: "
                            f"otherwise it would boot in the VM config's own dir")
    if len(set(d or "{vm_dir}" for d in dirs)) != len(dirs):
        raise VmConfigError(f"two {TEMPLATE_ID} uses boot into the same vm_dir")

    entry = entries[base]
    vcfg = entry["config"]
    mods = [(m, registry[m]) for m in sorted(mod_ids, key=lambda m: (registry[m]["group"], m))]
    out = dict(config)
    for k, v in vcfg.items():
        if k in _OWN_KEYS or k.startswith("_") or k in out:
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
    box = vcfg.get("box_cfg") or {}
    for _mid, m in mods:
        box, _ = merge_box_cfg(box, m.get("box_cfg") or {})
    box, overridden = merge_box_cfg(box, config.get("box_cfg") or {})
    out["box_cfg"] = box
    out["vm_base"] = base
    if "port_base" in spec:
        out["vm_port"] = str(spec["port_base"] + selected.index(cell))
        if int(out["vm_port"]) > 65535:
            raise VmConfigError(f"port_base {spec['port_base']} + {selected.index(cell)} is past port 65535")
    out["vm_mods"] = ",".join(m for m, _ in mods)
    for mid, m in mods:
        out[f"vm_mod_{m['group']}"] = mid
        out[f"mod_expect_{m['group']}"] = m.get("expect", "ok")
    out[OVERRIDES_KEY] = overridden
    out["vm_id"] = cell
    out["vm_seed"] = (vcfg.get("vm_seed") or "").replace("{vm_id}", base)
    out["vm_meta"] = dict(entry["vm_meta"])
    for k, v in entry["vm_meta"].items():
        key = f"vm_meta_{k}"
        if key not in out:
            out[key] = v
    steps = []
    for n, s in enumerate(boot_steps(vcfg), 1):
        s = copy.deepcopy(s)
        for k in ("vm_phase", "pause_on", "snap", "_uid"):
            s.pop(k, None)
        s["id"] = s.get("id") or f"boot{n}"
        steps.append(s)
    patches = [p for _mid, m in mods for p in m.get("nvr_patch") or []]
    if patches:
        cfg_steps = [s for s in steps if dispatchhelper.canonical(s.get("action")) == "86box.write_cfg"]
        if len(cfg_steps) != 1:
            raise VmConfigError(f"{cell}: nvr_patch needs exactly one 86box.write_cfg step in the boot unit")
        cfg_steps[0].setdefault("param", {})["nvr_patch"] = copy.deepcopy(patches)
    out[BOOT_KEY] = steps
    out[INFO_KEY] = {"vm_id": cell, "vm_base": base, "modifiers": [m for m, _ in mods],
                     "covers": sorted({c for _, m in mods for c in m.get("covers") or []}),
                     "function": entry["function"], "module": entry["module"],
                     "tags": entry["tags"], "vm_meta": entry["vm_meta"],
                     "boot_steps": len(steps), "box_cfg_overridden": overridden,
                     "hw": hw_facts(entry, [m for m, _ in mods], registry),
                     "instance_name": vcfg.get("instance_name") or "box86_1"}
    return out, cell


def template(config):
    """Applied cell's boot unit as a stepplan template {"label", "description", "params", "steps"}, or None. {instance} knob = VM config's instance name; {vm_dir} required unless the consumer defines it."""
    boot = (config or {}).get(BOOT_KEY)
    if not boot:
        return None
    info = config.get(INFO_KEY) or {}
    own = info.get("instance_name") or "box86_1"
    instance_actions = INSTANCE_ACTIONS | vmtemplates.start_actions()
    overridable = dict(DEFAULT_OVERRIDABLE, **vmtemplates.overridable())
    steps = []
    for s in boot:
        s = copy.deepcopy(s)
        param = s.setdefault("param", {})
        name = param.get("name")
        action = dispatchhelper.canonical(s.get("action"))
        if name == own or (not name and action in instance_actions):
            param["name"] = "{instance}"
        elif name and action in instance_actions:
            raise VmConfigError(f"VM config {config.get('vm_id')!r} step "
                                f"{s.get('id') or s.get('action')!r} names instance "
                                f"{name!r}, not its own instance_name {own!r}")
        if "overridable" not in s:
            s["overridable"] = list(overridable.get(action, []))
        steps.append(s)
    params = {"instance": own}
    if "vm_dir" not in config:
        params["vm_dir"] = None
    return {
        "label": f"Boot VM config {config.get('vm_id')}",
        "description": (f"{info.get('function') or config.get('vm_id')}: the VM config's "
                        f"steps up to hold, run for this machine."),
        "params": params,
        "steps": steps,
    }


# 86box.cfg entries for host/window, not machine
_IMPORT_DROP = {("General", "host_cpu"), ("General", "uuid"),
                ("General", "emu_build_dynarec_type")}
_IMPORT_DROP_PREFIX = ("window_", "main_window_")


def parse_86box_cfg(path):
    """{section: {key: value}} from an 86box.cfg in file order, minus host/window entries."""
    out, section = {}, None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith((";", "#")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                out.setdefault(section, {})
                continue
            if section is None or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if (section, key) in _IMPORT_DROP or key.startswith(_IMPORT_DROP_PREFIX):
                continue
            out[section][key] = value
    return {s: e for s, e in out.items() if e}


def resolve(value, cfg, depth=6):
    """Expand {tokens} against a CONFIG's scalars (unknown left in place), as dispatch_functions.resolve_path."""
    if not isinstance(value, str):
        return value
    flat = {k: v for k, v in (cfg or {}).items() if isinstance(v, (str, int, float))}
    import re
    pat = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
    for _ in range(depth):
        new = pat.sub(lambda m: str(flat[m.group(1)]) if m.group(1) in flat else m.group(0), value)
        if new == value:
            break
        value = new
    return value


def vm_dir_of(cfg):
    """VM config's own VM dir: its 86box.write_cfg / 86box.start_emu vm_path resolved; else CONFIG["vm_dir"]."""
    for s in cfg.get("steps") or []:
        if isinstance(s, dict) and dispatchhelper.canonical(s.get("action")) in ("86box.write_cfg", "86box.start_emu"):
            vp = (s.get("param") or {}).get("vm_path")
            if vp:
                return resolve(vp, cfg)
    return resolve(cfg.get("vm_dir"), cfg) if cfg.get("vm_dir") else None


def stub_source(config, vm_id):
    """The .py text for a new VM config testlist, CONFIG from vmtemplates.build_config()."""
    import pprint
    body = pprint.pformat(config, indent=1, width=100, sort_dicts=False)
    return f'''"""VM config {vm_id}: boots one {config.get("vm_backend") or ""} machine, for vm_matrix tests.

Created from the container page / testbuilder; edit it in the testbuilder.
"""

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
TESTSRC_HELPERDIR = "/testsrc/pyhelpers"
if TESTSRC_HELPERDIR not in sys.path:
    sys.path.insert(0, TESTSRC_HELPERDIR)

from apphelpers import init_test_env

CONFIG = {body}

PATHS = init_test_env(CONFIG, __name__)
'''
