"""Persistent snapshot store for a testlist's QEMU snapshot timeline (survives runs; archived per report).

On disk, beside the testlist (<project>/), <testlist> = file name less "__testlist__":
    <testlist>_snapscurrent/            live store
        <instance>_<param>.qcow2        disks QEMU runs on (snapshots inside)
        snaps.json                      registry mirror
    <testlist>_snapsarchive/<run_id>/   earlier stores (moved), same files

Registry: CONFIG["snap_registry"] in the testlist .py (top-level, not per step):
    {"run_id", "runs": [...], "store": <snapscurrent dir>,
     "disks": {"qemu1": {"floppy1_path": {"path": <store copy>, "source": <original>}}},
     "snaps": [{"id", "tag", "label", "step_uid", "step_title", "step_action",
                "plan_pos", "ordinal", "branch", "instances", "taken_at", "run_id"}, ...]}
  snap -> step by step_uid ("e<pos>" for an un-drafted .py) and step_title.

Disk relocation (CONFIG["snapshots"] on): qemu.start_emu's floppy1_path, floppy2_path, hdd2_path, hdd1_qcow_path
are pointed at copies in the store. Raw disks and extra_disks are left alone.

Resume (interactive Play, disks hold the last snapshot's tag, reset_snaps_on_start off): emulator-start steps run with
loadvm=<tag>, steps up to the snapshot step are SKIPPED, timeline rebuilt from the registry.
Otherwise (reset ticked, batch run, mismatched registry, snap's step deleted) the store is archived under its run_id and
a fresh one starts. Host-side effects of skipped steps are not redone.
"""

import json
import os
import shutil
import subprocess
import sys
import time

REGISTRY_KEY = "snap_registry"
RESET_KEY = "reset_snaps_on_start"
CURRENT_SUFFIX = "_snapscurrent"
ARCHIVE_SUFFIX = "_snapsarchive"
REGISTRY_FILE = "snaps.json"
import testsrcpaths
PYHELPERS = testsrcpaths.PYHELPERS

# qemu.start_emu params that name a writable disk worth relocating
DISK_PARAMS = ("floppy1_path", "floppy2_path", "hdd1_qcow_path", "hdd2_path")


def _qr():
    if PYHELPERS not in sys.path:
        sys.path.insert(0, PYHELPERS)
    import qcow2reader
    return qcow2reader


def flag(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def testlist_name(full_path):
    base = os.path.splitext(os.path.basename(full_path))[0]
    return base[len("__testlist__"):] if base.startswith("__testlist__") else base


def current_dir(full_path):
    return os.path.join(os.path.dirname(os.path.abspath(full_path)),
                        testlist_name(full_path) + CURRENT_SUFFIX)


def archive_root(full_path):
    return os.path.join(os.path.dirname(os.path.abspath(full_path)),
                        testlist_name(full_path) + ARCHIVE_SUFFIX)


def read_registry(full_path):
    """CONFIG["snap_registry"] from the .py (static parse; thread-safe)."""
    import ast
    try:
        with open(full_path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=full_path)
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CONFIG"
                                                 for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and k.value == REGISTRY_KEY:
                    try:
                        return ast.literal_eval(v)
                    except ValueError:
                        return None
    return None


def write_registry(full_path, reg):
    from newprojecthelper import update_config_in_file
    update_config_in_file(full_path, {REGISTRY_KEY: reg})


def describe(reg, changed_only=False, verify=False):
    """Registry snaps with per-disk sizes and changed flags (qcow2reader.snapshot_report; hashes data only if verify)."""
    reg = reg or {}
    disks = []
    for inst, params in (reg.get("disks") or {}).items():
        for param, d in params.items():
            disks.append((inst, param, d.get("path")))
    per_disk = {}
    for inst, param, path in disks:
        key = f"{inst}.{param}"
        if not path or not os.path.isfile(path):
            per_disk[key] = {"path": path, "error": "missing"}
            continue
        try:
            rep = _qr().snapshot_report(path)
        except Exception as e:
            per_disk[key] = {"path": path, "error": f"{type(e).__name__}: {e}"}
            continue
        per_disk[key] = {"path": path, "file_size": rep["file_size"],
                         "virtual_size": rep["virtual_size"],
                         "by_tag": {s["tag"]: s for s in rep["snapshots"]}}
    out = []
    for s in reg.get("snaps") or []:
        row = dict(s)
        row["disks"] = {}
        total_vm = 0
        any_changed, present = False, True
        for key, info in per_disk.items():
            if "error" in info:
                row["disks"][key] = {"path": info["path"], "error": info["error"]}
                present = False
                continue
            t = info["by_tag"].get(s["tag"])
            if t is None:
                row["disks"][key] = {"path": info["path"], "error": "tag not in image"}
                present = False
                continue
            d = {k: t[k] for k in ("vm_state_size", "allocated_bytes", "changed",
                                   "changed_bytes", "changed_clusters", "fingerprint")}
            if verify:
                d["sha256"] = _qr().content_sha256(info["path"], s["tag"])
            row["disks"][key] = d
            total_vm += t["vm_state_size"]
            any_changed = any_changed or t["changed"]
        row["vm_state_size"] = total_vm
        row["changed_bytes"] = sum(d.get("changed_bytes", 0) for d in row["disks"].values())
        row["changed"] = any_changed
        row["present"] = present
        out.append(row)
    if changed_only:
        out = [r for r in out if r["changed"]]
    return {"run_id": reg.get("run_id"), "runs": reg.get("runs") or [],
            "store": reg.get("store"), "disks": reg.get("disks") or {},
            "disk_files": {k: {x: v.get(x) for x in ("path", "file_size", "virtual_size", "error")}
                           for k, v in per_disk.items()},
            "count": len(out), "snaps": out}


def list_archive(full_path):
    root = archive_root(full_path)
    out = []
    try:
        names = sorted(os.listdir(root), reverse=True)
    except OSError:
        return out
    for n in names:
        d = os.path.join(root, n)
        reg = None
        try:
            with open(os.path.join(d, REGISTRY_FILE), encoding="utf-8") as f:
                reg = json.load(f)
        except (OSError, ValueError):
            pass
        out.append({"run_id": n, "dir": d, "registry": reg,
                    "archived_at": (reg or {}).get("archived_at")})
    return out


class SnapStore:
    """One run's view of the store; built by RunSession when snapshots are on; session thread only."""

    def __init__(self, full_path, config, run_id, log=print):
        self.full_path = full_path
        self.config = config
        self.run_id = run_id
        self.dir = current_dir(full_path)
        self.log = log
        self.reg = read_registry(full_path) or {}
        self._last_written = None
        self.resume = None      # the registry snap entry being resumed from
        self.resume_note = ""


    def decide(self, plan, uid_key, interactive, is_boot):
        """Resume or start fresh (archiving the old store) -> registry snap to resume from, or None."""
        snaps = self.reg.get("snaps") or []
        reset = flag(self.config.get(RESET_KEY, False))
        why = None
        if not snaps:
            why = None if not self._store_has_files() else "store has no registry"
        elif reset:
            why = f"{RESET_KEY} is on"
        elif not interactive:
            why = "batch run"
        else:
            last = snaps[-1]
            pos = self.plan_pos(plan, last, uid_key)
            bad = self._check_disks(last["tag"])
            if pos is None:
                why = f"the step that took snapshot {last['tag']} ({last.get('step_title')}) is no longer in the plan"
            elif bad:
                why = bad
            elif not any(is_boot(s) for s in plan[:pos]):
                why = "no emulator-start step before the snapshot's step"
            else:
                self.resume = last
                self.resume_note = (f"resuming from snapshot #{last['id']} {last['tag']} "
                                    f"({last.get('label')}), taken by run {last.get('run_id')}")
                self.reg.setdefault("runs", [])
                if self.run_id not in self.reg["runs"]:
                    self.reg["runs"].append(self.run_id)
                self.log(f"[snapstore] {self.resume_note}")
                return last
        if why is not None or snaps:
            dest = self.archive(why or "fresh run")
            self.resume_note = f"previous snapshots archived to {dest} ({why})" if dest else ""
        self.reg = {"run_id": self.run_id, "runs": [self.run_id], "store": self.dir,
                    "disks": {}, "snaps": []}
        return None

    def plan_pos(self, plan, entry, uid_key):
        """Plan position just after the step that took `entry` (by uid, else title)."""
        for i, st in enumerate(plan):
            if st.get(uid_key) == entry.get("step_uid"):
                return i + 1
        hits = [i for i, st in enumerate(plan)
                if entry.get("step_title") and st.get("title") == entry.get("step_title")]
        return hits[0] + 1 if len(hits) == 1 else None

    def _store_has_files(self):
        try:
            return bool(os.listdir(self.dir))
        except OSError:
            return False

    def _check_disks(self, tag):
        disks = [d for p in (self.reg.get("disks") or {}).values() for d in p.values()]
        if not disks:
            return "registry lists no disks"
        qr = _qr()
        for d in disks:
            path = d.get("path")
            if not path or not os.path.isfile(path):
                return f"store disk missing: {path}"
            try:
                with qr.Qcow2Image(path) as img:
                    if not any(s["tag"] == tag for s in img.snapshots()):
                        return f"{os.path.basename(path)} has no snapshot {tag}"
            except Exception as e:
                return f"{path}: {e}"
        return None

    def archive(self, why=""):
        """Move the live store to <testlist>_snapsarchive/<run_id>/ (snaps.json paths rewritten); clear the .py registry."""
        if not self._store_has_files() and not (self.reg.get("snaps")):
            if self.reg:
                self._write({})
            return None
        rid = self.reg.get("run_id") or time.strftime("%Y%m%d_%H%M%S") + "_unknown"
        root = archive_root(self.full_path)
        dest = os.path.join(root, rid)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(root, f"{rid}_{n}")
            n += 1
        os.makedirs(dest)
        moved = {}
        if os.path.isdir(self.dir):
            for name in os.listdir(self.dir):
                src = os.path.join(self.dir, name)
                shutil.move(src, os.path.join(dest, name))
                moved[src] = os.path.join(dest, name)
        reg = json.loads(json.dumps(self.reg or {}))
        for params in (reg.get("disks") or {}).values():
            for d in params.values():
                d["path"] = moved.get(d.get("path"), d.get("path"))
        reg.update(store=dest, archived_at=time.time(), archived_by_run=self.run_id,
                   archive_reason=why)
        with open(os.path.join(dest, REGISTRY_FILE), "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2)
        self._write({})
        self.log(f"[snapstore] archived {len(moved)} file(s) to {dest} ({why})")
        return dest


    def prepare_boot(self, step, kwargs, resolve):
        """Point a qemu.start_emu step's qcow2 disks at the store (copy on fresh run); on resume add loadvm. Mutates and returns kwargs; log lines too."""
        name = kwargs.get("name") or "qemu1"
        notes = []
        os.makedirs(self.dir, exist_ok=True)
        mine = self.reg.setdefault("disks", {}).setdefault(name, {})
        qr = _qr()
        resuming = self.resume is not None and name in (self.resume.get("instances") or [name])
        for key in DISK_PARAMS:
            raw = kwargs.get(key)
            if not raw:
                continue
            src = resolve(raw)
            if not src:
                continue
            target = os.path.join(self.dir, f"{name}_{key.replace('_path', '').replace('_qcow', '')}.qcow2")
            templated = key == "hdd1_qcow_path" and kwargs.get("hdd1_template")
            if resuming:
                rec = mine.get(key)
                if rec and os.path.isfile(rec["path"]):
                    kwargs[key] = rec["path"]
                    notes.append(f"{key}: resumed store disk {rec['path']}")
                continue
            if templated:
                if os.path.exists(target):
                    os.remove(target)
                kwargs[key] = target
                mine[key] = {"path": target, "source": src, "made_by": "hdd1_template"}
                notes.append(f"{key}: overlay will be created in the store: {target}")
                continue
            if not (os.path.isfile(src) and qr.is_qcow2(src)):
                continue
            if os.path.exists(target):
                os.remove(target)
            shutil.copyfile(src, target)
            self._absolutise_backing(src, target)
            self._drop_old_snapshots(target)
            kwargs[key] = target
            mine[key] = {"path": target, "source": src}
            notes.append(f"{key}: {src} -> store copy {target}")
        if resuming:
            kwargs["loadvm"] = self.resume["tag"]
            kwargs["hdd1_persist"] = "True"
            kwargs["hdd2_prepare"] = "False"
            notes.append(f"loadvm {self.resume['tag']} (resume -- no boot)")
        self._write(self.reg)
        return notes

    def _drop_old_snapshots(self, target):
        """Fresh set starts without internal snapshots carried by the source image."""
        try:
            with _qr().Qcow2Image(target) as img:
                tags = [s["tag"] for s in img.snapshots()]
        except Exception:
            return
        for t in tags:
            subprocess.run(["qemu-img", "snapshot", "-d", t, target],
                           check=False, capture_output=True)

    def _absolutise_backing(self, src, target):
        """Rewrite a RELATIVE backing path of a copied overlay as absolute (qemu-img -u)."""
        qr = _qr()
        try:
            with qr.Qcow2Image(target) as img:
                bf, fmt = img.backing_file, img.backing_format
        except Exception:
            return
        if not bf or os.path.isabs(bf):
            return
        absbf = os.path.normpath(os.path.join(os.path.dirname(src), bf))
        cmd = ["qemu-img", "rebase", "-u", "-b", absbf] + (["-F", fmt] if fmt else []) + [target]
        subprocess.run(cmd, check=False, capture_output=True)


    def sync(self, timeline, plan_uid_title):
        """Mirror context["_snapshots"] into the registry. plan_uid_title(uid) -> (title, action)."""
        by_id = {s["id"]: s for s in self.reg.get("snaps") or []}
        snaps = []
        for e in timeline:
            if e.get("cursor") is None:
                continue
            old = by_id.get(e["id"], {})
            title, action = plan_uid_title(e.get("uid"))
            snaps.append({
                "id": e["id"], "tag": e["tag"], "label": e.get("label"),
                "step_uid": e.get("uid"), "step_title": e.get("title") or title,
                "step_action": action, "plan_pos": e.get("cursor"),
                "ordinal": e.get("ordinal"), "branch": e.get("branch", 1),
                "instances": list(e.get("instances") or []),
                "taken_at": e.get("taken_at"), "source": e.get("source"),
                "run_id": old.get("run_id") or e.get("run_id") or self.run_id,
            })
        self.reg["snaps"] = snaps
        self._write(self.reg)

    def _write(self, reg):
        blob = json.dumps(reg, sort_keys=True, default=str)
        if blob == self._last_written:
            return
        self._last_written = blob
        try:
            write_registry(self.full_path, json.loads(blob) if reg else {})
        except Exception as e:
            self.log(f"[snapstore] could not write registry into {self.full_path}: {e}")
        if reg and os.path.isdir(self.dir):
            try:
                with open(os.path.join(self.dir, REGISTRY_FILE), "w", encoding="utf-8") as f:
                    json.dump(reg, f, indent=2, default=str)
            except OSError as e:
                self.log(f"[snapstore] could not write {REGISTRY_FILE}: {e}")
