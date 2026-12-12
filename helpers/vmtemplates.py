"""New VM config templates, declared by each emulator helper in /testsrc/pyhelpers as a literal VM_TEMPLATE.

A helper that can boot a VM config declares, beside its instance class:

    VM_TEMPLATE = {
        "backend":      "qemu",                 # id shown in the New VM config dropdown; unique
        "label":        "QEMU",
        "start_action": "qemu.start_emu",       # the step that starts the machine
        "instance":     "qemu1",                # instance_name and the steps' "name"
        "fields":       [{"key": "qemu_arch", "label": "arch", "default": "i386", "placeholder": "..."}],
        "config":       {...},                  # CONFIG keys the new testlist starts with; tokens allowed
        "steps":        [...],                  # kill, start, boot waits, "hold", teardown
        "seed_dirs":    ["nvr"],                # made under vm_seed when the config is created
        "import":       {"marker": "86box.cfg", "into": "box_cfg", "seed": "nvr",
                         "drop": ["General.uuid"], "drop_prefix": ["window_"]},
        "overridable":  {"qemu.start_emu": ["memory"]},   # start-step fields a vm_matrix use may override
        "description":  "...",
    }

A field's key is a CONFIG key, dotted for a nested one such as box_cfg.Machine.machine; a blank value keeps
the template's. "import" copies an INI file such as an 86box.cfg from a dir one level down in the container.
The file is read as a literal, never imported, so a helper with heavy imports still lists.
"""

import ast
import copy
import glob
import os
import time

HELPER_DIR = os.environ.get("TESTSRC_HELPERDIR", "/testsrc/pyhelpers")
NAME = "VM_TEMPLATE"
_REQUIRED = ("backend", "label", "start_action", "instance", "steps")
_cache = {}  # path -> mtime, size, template or None


def _read(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[:2] == (st.st_mtime, st.st_size):
        return hit[2]
    tpl = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in tree.body:
            if (isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == NAME for t in node.targets)):
                tpl = ast.literal_eval(node.value)
                break
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError, OSError):
        tpl = None
    if isinstance(tpl, dict) and all(tpl.get(k) for k in _REQUIRED):
        tpl = dict(tpl, module=os.path.basename(path)[:-3])
    else:
        tpl = None
    _cache[path] = (st.st_mtime, st.st_size, tpl)
    return tpl


REGISTERED_TTL = 2.0
_registered = {"at": 0.0, "dir": None, "out": None}


def registered():
    """{backend: template} for every helper declaring a VM_TEMPLATE, by backend id. Reused for REGISTERED_TTL
    seconds while the helper dir is unchanged, so one page that asks per VM config scans the dir once."""
    try:
        dstamp = os.stat(HELPER_DIR).st_mtime_ns
    except OSError:
        dstamp = None
    now = time.monotonic()
    hit = _registered
    if hit["out"] is not None and hit["dir"] == dstamp and now - hit["at"] < REGISTERED_TTL:
        return dict(hit["out"])
    out = _scan()
    _registered.update(at=now, dir=dstamp, out=out)
    return dict(out)


def _scan():
    out = {}
    for path in sorted(glob.glob(os.path.join(HELPER_DIR, "*.py"))):
        tpl = _read(path)
        if tpl and tpl["backend"] not in out:
            out[tpl["backend"]] = tpl
    return out


def get(backend):
    tpl = registered().get(backend)
    if not tpl:
        raise KeyError(f"no helper declares a VM_TEMPLATE for backend {backend!r} "
                       f"(registered: {', '.join(sorted(registered())) or 'none'})")
    return tpl


def start_actions():
    """Start steps of every registered template."""
    return {t["start_action"] for t in registered().values()}


def overridable():
    """{action: [fields]} merged from every registered template."""
    out = {}
    for t in registered().values():
        for action, fields in (t.get("overridable") or {}).items():
            out.setdefault(action, [])
            out[action] += [f for f in fields if f not in out[action]]
    return out


def summary(tpl):
    """What the New VM config form needs of one template."""
    return {"backend": tpl["backend"], "label": tpl["label"], "module": tpl["module"],
            "start_action": tpl["start_action"], "description": tpl.get("description") or "",
            "fields": copy.deepcopy(tpl.get("fields") or []),
            "import": ({"marker": tpl["import"]["marker"]} if tpl.get("import") else None)}


def _set(cfg, dotted, value):
    keys = dotted.split(".")
    cur = cfg
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = value


def import_dirs(tpl, container_dir):
    """Dirs one level down in the container holding the template's import marker file."""
    imp = tpl.get("import")
    if not imp:
        return []
    return sorted(os.path.dirname(p) for p in glob.glob(os.path.join(container_dir, "*", imp["marker"])))


def parse_ini(path, drop=(), drop_prefix=()):
    """{section: {key: value}} from a flat INI in file order; drop holds "Section.key" entries."""
    out, sec = {}, ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith((";", "#")):
                continue
            if line.startswith("[") and line.endswith("]"):
                sec = line[1:-1].strip()
                continue
            if "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            if f"{sec}.{k}" in drop or k.startswith(tuple(drop_prefix)):
                continue
            out.setdefault(sec, {})[k] = v
    return {s: e for s, e in out.items() if e}


def build_config(tpl, container_dir, parent_name, vm_id, function=None, values=None,
                 tags=None, vm_meta=None, imported=None):
    """CONFIG for a new VM config testlist from one template."""
    projdir = os.path.basename(container_dir.rstrip("/"))
    cfg = {
        "parent": parent_name,
        "function": function or f"vm: {vm_id}",
        "projdir": projdir,
        "projbasedir": os.path.dirname(container_dir.rstrip("/")) + "/",
        "instance_name": tpl["instance"],
        "vm_config": True,
        "vm_id": vm_id,
        "vm_backend": tpl["backend"],
        "tags": list(tags or []),
        "vm_meta": dict(vm_meta or {}),
        "vm_dir": "{projbasedir}{projdir}/vmcfg/{vm_id}/run",
        "vm_seed": "{projbasedir}{projdir}/vmcfg/{vm_id}/seed",
    }
    cfg.update(copy.deepcopy(tpl.get("config") or {}))
    if imported:
        cfg[tpl["import"]["into"]] = imported
    for f in tpl.get("fields") or []:
        v = (values or {}).get(f["key"])
        if v is None or str(v).strip() == "":
            v = f.get("default")
        if v is not None and str(v).strip() != "":
            _set(cfg, f["key"], str(v).strip())
    cfg["structure"] = {"project": {"_rel": "{projdir}"}}
    cfg["description"] = tpl.get("description") or (
        f"VM config: boots one {tpl['label']} machine. Tests with a vm_matrix that selects it run "
        f"their steps on it; its steps up to hold are what they get.")
    cfg["steps"] = copy.deepcopy(tpl["steps"])
    return cfg
