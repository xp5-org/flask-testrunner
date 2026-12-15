"""86Box VMs of the registered testlists as downloadable VM folders.

A VM config testlist describes its VM as a box_cfg, a seed folder with nvr/ and disk images that may lie
anywhere on the share. Download needs one folder with an 86box.cfg, the layout xp5-studio's vmxfer pulls
block by block. vm_config_dir() lays that folder out under CACHE_DIR the way 86box.write_cfg writes a VM dir:

    86box.cfg   the box_cfg with tokens resolved, box_cfg_over and the seed's box_cfg_saved.json applied,
                every image path absolute, and the cluster's fixed rmm_port left out
    nvr/        copied from the seed, with the step's nvr_patch applied
    roms/       each ROM named by vm_roms in CONFIG or PARENT, relative to ROMS_DIR, for ROMs the 86Box
                roms set lacks, such as the NV15 video BIOS

The disk images stay where they are: vmxfer's package() puts every image the cfg names into media/.
An image that a fresh-copy step makes before each run, and so is missing between runs, is taken from the
VM config's saved media folder: the media folder beside its seed.

A testlist that starts 86Box on a VM dir of its own, without a VM config, is served as that dir.

Every other emulator's VM is laid out as a vm.json folder, node_dir(): the studio node that starts it, from
vminputs.node(), and the files it needs, which stay where they are on the share like 86Box disk images do.
Files are only rewritten when their bytes change, so vmxfer's hash cache stays valid.
"""

import hashlib
import json
import os
import shutil
import sys
import threading

import dispatchhelper
import vmconfig

RMM_LIB = "/testsrc/sourcedir/86box_remote_monitor/GIT_SRC_DIR/xp5-studio"
ROMS_DIR = "/testsrc/86box_roms"
CACHE_DIR = os.environ.get("VMPKG_CACHE") or os.path.join(__import__("storagepaths").path("cluster"), "vmpkg")
SAVED_CFG_NAME = "box_cfg_saved.json"
IMAGE_SUFFIXES = ("_fn", "_image_path")
WP = "wp://"
_lock = threading.Lock()
_manifests = {}     # xfer id -> ({path: file entry}, block size)


class PackageError(Exception):
    pass


def vmxfer():
    """xp5-studio's rmm_86box.vmxfer, stdlib only, from the RMM container's tree."""
    if RMM_LIB not in sys.path:
        sys.path.insert(0, RMM_LIB)
    from rmm_86box import vmxfer as X
    return X


def xfer_id(module, instance=None):
    return hashlib.sha1(f"{module}\0{instance or ''}".encode()).hexdigest()[:12]


def safe_name(name):
    out = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in str(name or "vm"))[:64].strip(".")
    return out or "vm"


def _write_if_changed(path, data):
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _cfg_text(sections):
    lines = []
    for sec, kv in sections.items():
        if not kv:
            continue
        lines.append(f"[{sec}]")
        lines += [f"{k} = {v}" for k, v in kv.items()]
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


def _merge(sections, over):
    for sec, ent in (over or {}).items():
        for k, v in (ent or {}).items():
            if v is None:
                sections.get(sec, {}).pop(k, None)
            else:
                sections.setdefault(sec, {})[k] = v


def _cfg_step(cfg):
    for s in cfg.get("steps") or []:
        if isinstance(s, dict) and dispatchhelper.canonical(s.get("action")) == "86box.write_cfg":
            return s.get("param") or {}
    return {"vm_path": cfg.get("vm_dir"), "vm_template": cfg.get("vm_seed"), "cfg_key": "box_cfg"}


def _parent(container_dir):
    try:
        return vmconfig._literal_config(os.path.join(container_dir, "__testparent__.py"), "PARENT") or {}
    except Exception:
        return {}


def _apply_nvr_patch(data, patches):
    data = bytearray(data)
    for p in patches:
        cs = p.get("checksum")
        if cs:
            have = int.from_bytes(data[cs["at"]:cs["at"] + 2], cs["order"])
            if sum(data[cs["from"]:cs["to"]]) & 0xFFFF != have:
                raise PackageError("the seed's CMOS does not have the layout nvr_patch assumes")
        for off, val in p["set"].items():
            data[int(off)] = int(val)
        if cs:
            data[cs["at"]:cs["at"] + 2] = (sum(data[cs["from"]:cs["to"]]) & 0xFFFF).to_bytes(2, cs["order"])
    return bytes(data)


def _vm_config_layout(testlist_path):
    """The resolved cfg of a VM config testlist, as a tuple: CONFIG, cfg step, seed, sections, missing, dropped."""
    cfg = vmconfig._literal_config(testlist_path)
    if not isinstance(cfg, dict):
        raise PackageError(f"{testlist_path}: no literal CONFIG")
    step = _cfg_step(cfg)
    res = lambda v: vmconfig.resolve(v, cfg)
    vm_path = res(step.get("vm_path") or cfg.get("vm_dir") or "")
    template = res(step.get("vm_template") or "") or None
    sections = {s: dict(kv) for s, kv in (cfg.get(step.get("cfg_key") or "box_cfg") or {}).items()}
    if not sections:
        raise PackageError(f"{os.path.basename(testlist_path)} has no box_cfg")
    over = step.get("box_cfg_over")
    _merge(sections, over)
    if template and os.path.isfile(os.path.join(template, SAVED_CFG_NAME)):
        with open(os.path.join(template, SAVED_CFG_NAME), encoding="utf-8") as f:
            _merge(sections, json.load(f))
        _merge(sections, over)
    media_dir = os.path.join(os.path.dirname(template), "media") if template else None
    out, missing, dropped = {}, [], []
    for sec, kv in sections.items():
        for k, v in kv.items():
            if v is None:
                continue
            v = res(str(v))
            if "{" in v:
                dropped.append(f"[{sec}] {k}")
                continue
            if sec == "General" and k == "rmm_port":
                continue
            if k.endswith(IMAGE_SUFFIXES) and v:
                prefix = WP if v.startswith(WP) else ""
                p = v[len(prefix):]
                p = os.path.normpath(p if os.path.isabs(p) else os.path.join(vm_path, p))
                if not os.path.isfile(p) and media_dir and os.path.isfile(os.path.join(media_dir, os.path.basename(p))):
                    p = os.path.join(media_dir, os.path.basename(p))
                if not os.path.isfile(p):
                    missing.append(f"[{sec}] {k} = {p}")
                v = prefix + p
            out.setdefault(sec, {})[k] = v
    return cfg, step, template, out, missing, dropped


def vm_config_health(testlist_path):
    """{state, problems, notes} of a VM config testlist: every image its cfg names, its seed and its vm_roms."""
    try:
        cfg, step, template, out, missing, dropped = _vm_config_layout(testlist_path)
    except PackageError as e:
        return {"state": "broken", "problems": [str(e)], "notes": []}
    problems = [f"image missing: {m}" for m in missing]
    notes = [f"{d} is set by the consumer" for d in dropped]
    if template and not os.path.isdir(template):
        problems.append(f"seed folder {template} is missing")
    elif template and not os.path.isdir(os.path.join(template, "nvr")):
        notes.append(f"seed {template} has no nvr/: the BIOS starts from defaults")
    if not out.get("Machine", {}).get("machine") and "[Machine] machine" not in dropped:
        notes.append("box_cfg names no [Machine] machine: a modifier of each cell picks it")
    container_dir = os.path.dirname(os.path.abspath(testlist_path))
    for rel in list(_parent(container_dir).get("vm_roms") or []) + list(cfg.get("vm_roms") or []):
        if not os.path.isfile(os.path.join(ROMS_DIR, str(rel).strip("/"))):
            problems.append(f"vm_roms {rel} is not under {ROMS_DIR}")
    return {"state": "broken" if problems else "ok", "problems": problems, "notes": notes}


INSTALLED_NAME = "installed.json"


def _game_title(gid, entry):
    """A game's title from its installed.json describe, "the Quake III Arena demo from ...", else its id."""
    text = entry.get("describe") if isinstance(entry, dict) else None
    if isinstance(text, str) and text.startswith("the ") and " from " in text:
        return text[4:text.index(" from ")]
    return gid


def vm_config_contents(testlist_path):
    """{games, contents} of a VM config, from installed.json in the media folder beside its seed: games is
    [{id, title}] for each entry of its "games" and "demos", contents its "state" line. Empty without one."""
    none = {"games": [], "contents": ""}
    try:
        cfg = vmconfig._literal_config(testlist_path)
        seed = vmconfig.resolve(_cfg_step(cfg).get("vm_template") or "", cfg) if isinstance(cfg, dict) else ""
        if not seed or "{" in seed:
            return none
        with open(os.path.join(os.path.dirname(seed), "media", INSTALLED_NAME), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError, TypeError):
        return none
    if not isinstance(d, dict):
        return none
    games = [{"id": k, "title": _game_title(k, v)} for k, v in (d.get("games") or {}).items()]
    seen = {g["id"] for g in games}
    games += [{"id": k, "title": k.title()} for k in (d.get("demos") or {}) if k not in seen]
    return {"games": games, "contents": str(d.get("state") or "")}


def vm_config_dir(testlist_path, name):
    """Lay out the VM folder of a VM config testlist under CACHE_DIR and return it. Raises PackageError."""
    cfg, step, template, out, missing, dropped = _vm_config_layout(testlist_path)
    if missing:
        raise PackageError("images not on the share: " + "; ".join(missing))
    container_dir = os.path.dirname(os.path.abspath(testlist_path))
    dest = os.path.join(CACHE_DIR, xfer_id(testlist_path), safe_name(name))
    _write_if_changed(os.path.join(dest, "86box.cfg"), _cfg_text(out))
    keep = {"86box.cfg"}
    nvr_src = os.path.join(template, "nvr") if template else None
    if nvr_src and os.path.isdir(nvr_src):
        names = sorted(n for n in os.listdir(nvr_src) if os.path.isfile(os.path.join(nvr_src, n)))
        patch = step.get("nvr_patch")
        for n in names:
            with open(os.path.join(nvr_src, n), "rb") as f:
                data = f.read()
            if patch and n.endswith(".nvr"):
                data = _apply_nvr_patch(data, patch)
            _write_if_changed(os.path.join(dest, "nvr", n), data)
            keep.add("nvr/" + n)
    for rel in list(_parent(container_dir).get("vm_roms") or []) + list(cfg.get("vm_roms") or []):
        rel = str(rel).strip("/")
        src = os.path.join(ROMS_DIR, rel)
        if ".." in rel.split("/") or not os.path.isfile(src):
            raise PackageError(f"vm_roms entry {rel!r} is not a file under {ROMS_DIR}")
        with open(src, "rb") as f:
            _write_if_changed(os.path.join(dest, "roms", rel), f.read())
        keep.add("roms/" + rel)
    for d, _dirs, files in os.walk(dest):          # entries a changed testlist no longer names
        for n in files:
            rel = os.path.relpath(os.path.join(d, n), dest).replace(os.sep, "/")
            if rel not in keep:
                os.unlink(os.path.join(d, n))
    _write_if_changed(dest + ".json",
                      json.dumps({"testlist": testlist_path, "dropped": dropped}, indent=1).encode())
    return dest


def node_dir(row, node, files, start=None):
    """Lay out a vm.json VM folder for a row of another emulator: node is the studio node, files maps media/NAME
    in the copy to its source on the share. vmxfer packages the files from where they are."""
    import vminputs
    missing = [f"{rel} = {src}" for rel, src in files.items() if not os.path.isfile(src)]
    if missing:
        raise PackageError("files not on the share: " + "; ".join(missing))
    vid = row["xfer_id"]
    dest = os.path.join(CACHE_DIR, vid, safe_name(row["name"]))
    vm = {"schema": "xp5-vm/1", "backend": row["backend"], "name": row["name"], "machine": row.get("machine") or "",
          "test": row.get("test"), "container_id": row.get("container_id"), "node": node, "files": files,
          "start": start, "studio": row["backend"] in vminputs.STUDIO_BACKENDS and node is not None}
    _write_if_changed(os.path.join(dest, "vm.json"), json.dumps(vm, indent=1, sort_keys=True).encode())
    for d, _dirs, names in os.walk(dest):
        for n in names:
            if os.path.relpath(os.path.join(d, n), dest) != "vm.json":
                os.unlink(os.path.join(d, n))
    return dest


def source_dir(row, testlist_path):
    """The folder vmxfer packages for a /vms row: a VM config's laid-out folder, a vm.json folder for another
    emulator, or a testlist's own VM dir."""
    if row.get("kind") == "vm config":
        return vm_config_dir(testlist_path, row["name"])
    if row.get("_package"):
        pk = row["_package"]
        return node_dir(row, pk["node"], pk["files"], pk.get("start"))
    for d in row.get("media") or []:
        d = str(d)
        d = os.path.dirname(d) if d.endswith(".cfg") else d
        if os.path.isfile(os.path.join(d, "86box.cfg")):
            return d
    raise PackageError(f"{row['name']}: no VM dir with an 86box.cfg on the share; run the testlist once")


def files(vm_dir):
    """[{path, size, role}] and the total, without hashing."""
    X = vmxfer()
    out = []
    for e in X.package(vm_dir):
        out.append({"path": e["path"], "size": os.path.getsize(e["src"]), "role": e["role"]})
    return out, sum(f["size"] for f in out)


def manifest(vid, vm_dir, name):
    X = vmxfer()
    m = X.manifest(vm_dir, cache=X.HashCache(CACHE_DIR), name=safe_name(name))
    with _lock:
        _manifests[vid] = ({f["path"]: f for f in m["files"]}, m["block"])
    return m


def blocks(vid, path, start, count):
    X = vmxfer()
    with _lock:
        entry = _manifests.get(vid)
    if entry is None:
        raise X.SourceChanged("no manifest for this VM yet; fetch it first")
    return X.read_blocks(entry[0], entry[1], path, start, count)
