"""Cascades: one testlist run as one of several cells, each cell its own queued run and report.

Declared in the container's __testparent__.py; a testlist opts in with CONFIG["cascade"] = "rmm_matrix":
    PARENT = {"cascades": {"rmm_matrix": {
        "description": "...",
        "keys":    {"box_cfg": "...", "mx_groups": "..."},   # keys a cell may set
        "default": "monitor",                                # optional cell for runs with no "cell"
        "cells": {
            "monitor": {"set": {"mx_groups": "media,mem,machine"}},
            "probe":   {"set": {"box_cfg": {"Sound": {"sndcard": "sb16"}}},
                        "skip": ["boot", "workload", "spec"]},
        }}}}
"set": replaces CONFIG values (keys must be declared in "keys" and exist in CONFIG); dict values merge recursively, None deletes.
"skip": step ids dropped before the plan is built (each must match a step).
CONFIG["cascade_cell"] = cell id, usable as {cascade_cell}.
A cell that sets host_flag picks the hosts its run is planned on; one that sets ab_target picks the build Run A/B
resolves for it.  "every_cell": True on the cascade = a POST /runs that names no cell queues one run per cell,
so Run, Run A and Run B cover every cell.

Queued with POST /api/v1/runs {"test": ..., "cell": "<cell id>"}; cell travels in run_options; test_runner calls apply().
No "cell": the "default" cell, else CONFIG as is.

CONFIG["vm_matrix"] testlists: one cell per VM config testlist in the directory (vmconfig.py); cell id = vm_id or vm_id@modifier@...;
supplies {"use": "vm_boot"}; no steps swapped; may run from a draft; cannot also name a cascade.
"""

import copy
import os

import vmconfig

CELL_KEY = "cascade_cell"


class CascadeError(Exception):
    """A cascade is missing, malformed, or used incorrectly."""


def is_vm_matrix(config):
    """True if this testlist's cells are VM configs (vmconfig.py)."""
    return bool((config or {}).get("vm_matrix"))


def cascade_of(config, parent):
    """(name, cascade dict) the testlist opts into, or (None, None)."""
    if is_vm_matrix(config) and (config or {}).get("cascade"):
        raise CascadeError("CONFIG sets both cascade and vm_matrix; a testlist's "
                           "cells come from one or the other")
    name = (config or {}).get("cascade")
    if not name:
        return None, None
    cascades = (parent or {}).get("cascades") or {}
    if not isinstance(cascades, dict) or name not in cascades:
        known = ", ".join(sorted(cascades)) if isinstance(cascades, dict) else ""
        raise CascadeError(f"CONFIG cascade {name!r} is not in this container's "
                           f"PARENT['cascades'] (known: {known or 'none'})")
    spec = cascades[name]
    if not isinstance(spec, dict) or not isinstance(spec.get("cells"), dict) or not spec["cells"]:
        raise CascadeError(f"cascade {name!r} has no cells")
    return name, spec


def cells(config, parent, container_dir=None):
    """[(cell id, description)] for a testlist; [] if none. vm_matrix cells need container_dir."""
    if is_vm_matrix(config):
        cascade_of(config, parent)
        try:
            return vmconfig.cells(config, container_dir)
        except vmconfig.VmConfigError as e:
            raise CascadeError(str(e))
    name, spec = cascade_of(config, parent)
    if not spec:
        return []
    return [(cid, (c or {}).get("description", "")) for cid, c in spec["cells"].items()]


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def apply(config, parent, cell=None, container_dir=None):
    """(config, cell id | None) for one cell; never mutates config.
    Raises CascadeError: unknown cell, undeclared/absent key, unknown skip id, existing cascade_cell.
    """
    if is_vm_matrix(config):
        cascade_of(config, parent)
        if CELL_KEY in config:
            raise CascadeError(f"CONFIG defines {CELL_KEY!r}, which the cascade sets")
        try:
            out, vid = vmconfig.apply(config, container_dir, cell)
        except vmconfig.VmConfigError as e:
            raise CascadeError(str(e))
        if vid:
            out[CELL_KEY] = vid
        return out, vid
    name, spec = cascade_of(config, parent)
    if not spec:
        if cell:
            raise CascadeError("this testlist has no cascade, so it has no cells")
        return config, None
    cell = cell or spec.get("default")
    if not cell:
        return config, None
    if cell not in spec["cells"]:
        raise CascadeError(f"cascade {name!r} has no cell {cell!r} "
                           f"(cells: {', '.join(spec['cells'])})")
    if CELL_KEY in config:
        raise CascadeError(f"CONFIG defines {CELL_KEY!r}, which the cascade sets")
    c = spec["cells"][cell] or {}
    declared = spec.get("keys") or {}
    out = dict(config)
    for key, val in (c.get("set") or {}).items():
        if key not in declared:
            raise CascadeError(f"cell {cell!r} sets {key!r}, which cascade {name!r} "
                               f"does not declare in 'keys'")
        if key not in config:
            raise CascadeError(f"cell {cell!r} sets {key!r}, which CONFIG does not define")
        if val is None:
            raise CascadeError(f"cell {cell!r}: {key!r} is a declared key and cannot be deleted")
        if isinstance(val, dict) and isinstance(config[key], dict):
            out[key] = _merge(config[key], val)
        else:
            out[key] = copy.deepcopy(val)
    skip = list(c.get("skip") or [])
    if skip:
        ids = [s.get("id") for s in config.get("steps") or [] if isinstance(s, dict)]
        missing = [s for s in skip if s not in ids]
        if missing:
            raise CascadeError(f"cell {cell!r} skips {', '.join(missing)}, which no step has as its id")
        out["steps"] = [s for s in config.get("steps") or []
                        if not (isinstance(s, dict) and s.get("id") in skip)]
    out[CELL_KEY] = cell
    return out, cell


def parent_for(full_path):
    """The PARENT dict of the container a testlist file is in."""
    import apphelpers
    return apphelpers.load_parent(os.path.dirname(os.path.abspath(full_path)))
