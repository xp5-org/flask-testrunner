"""Container-level step-group templates and step matrices; expanded to the flat CONFIG["steps"] before anything else sees them.
CONFIG stays a literal dict (update_config_in_file needs it). Reference entries in a testlist:
    {"use": "boot_to_dos", "with": {...}, "override": {...}}
    {"matrix": "stereo_ring", "cells": [...]}
Definitions: PLAN dict in __testplan__.py beside the container's __testparent__.py.
Plan knobs and matrix axis values are substituted here (only names explicitly given); other {tokens} are left for
dispatch_functions.build_vars/resolve_path at call time. A knob shadowing a CONFIG key is an error.

Per-platform templates: one testlist step list for every host OS, the plan picks the steps for the host it runs on.
    "modem_start": {"params": {...}, "steps": [...],               # optional default: no variant matched
                    "platforms": {"WINDOWS": {"steps": [...], "params": {...}},
                                  "MACOS":   {"steps": [...]},
                                  "LINUX":   {"steps": [...]}}}
A variant key is a host tag: a host flag such as WIN_PHY, APPLE_SILICON, LINUX_PHY, SOL_OMNIOS, or the OS tag
WINDOWS, MACOS, LINUX, FREEBSD, SOLARIS. The first key, in definition order, that the host has wins; the variant's
params go over the template's. No match and no default "steps" = PlanError naming the host's tags. Expansion runs on the
worker in runsession, so the tags are the executing host's; elsewhere, in the editor and the API, they are the local
host's. platform_problems checks planned hosts up front, at group submit.
"""

import copy
import importlib.util
import os
import re
import sys

import hostflags
import vmconfig

PLAN_FILE = "__testplan__.py"

# reserved keys on an expanded step; read by editor and API
ORIGIN_KEY = "_origin"

# override value: step must not carry this param at all (absent != empty)
REMOVE = "__remove__"

# step-level keys an override may set (not "param" entries); pause_on excluded; action/subaction obey `overridable`
FREE_STEP_KEYS = ("title", "description", "snap")
GATED_STEP_KEYS = ("action", "subaction")

_plan_cache = {}


class PlanError(Exception):
    """A __testplan__.py is missing, malformed, or used incorrectly."""


def plan_path(dirpath):
    return os.path.join(dirpath, PLAN_FILE)


def load_plan(dirpath):
    """PLAN dict from a directory's __testplan__.py; None if no plan file."""
    if not dirpath:
        return None
    path = plan_path(dirpath)
    if path in _plan_cache:
        return _plan_cache[path]

    plan = None
    if os.path.exists(path):
        modname = "_testplan_%s" % abs(hash(path))
        try:
            spec = importlib.util.spec_from_file_location(modname, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            plan = getattr(mod, "PLAN", None)
        except Exception as e:
            raise PlanError(f"{path} failed to load: {e}")
        finally:
            sys.modules.pop(modname, None)

        if not isinstance(plan, dict):
            raise PlanError(f"{path} defines no PLAN dict")
        _validate_plan(plan, path)

    _plan_cache[path] = plan
    return plan


def clear_plan_cache():
    """Drop cached plans (called from apphelpers.clear_registries())."""
    _plan_cache.clear()


def _validate_plan(plan, path):
    for section in ("templates", "matrices", "machines"):
        block = plan.get(section)
        if block is not None and not isinstance(block, dict):
            raise PlanError(f"{path}: PLAN[{section!r}] must be a dict")

    for tid, tpl in (plan.get("templates") or {}).items():
        if tid == vmconfig.TEMPLATE_ID:
            raise PlanError(f"{path}: template id {tid!r} is reserved for a VM config "
                            f"cell's boot unit (vmconfig.py)")
        if not isinstance(tpl, dict):
            raise PlanError(f"{path}: template {tid!r} must be a dict")
        variants = tpl.get("platforms")
        if variants is not None:
            if not isinstance(variants, dict) or not variants:
                raise PlanError(f"{path}: template {tid!r} platforms must be a non-empty dict")
            for key, var in variants.items():
                try:
                    ok_key = bool(key) and hostflags.normalize(key) == key
                except ValueError:
                    ok_key = False
                if not ok_key:
                    raise PlanError(f"{path}: template {tid!r} platform key {key!r} is not a host tag "
                                    f"(upper case: a host flag or one of {', '.join(OS_TAGS)})")
                if not isinstance(var, dict):
                    raise PlanError(f"{path}: template {tid!r} platform {key!r} must be a dict")
                _validate_steps(var.get("steps"), f"{path}: template {tid!r} platform {key!r}")
        if tpl.get("steps") is not None or variants is None:
            _validate_steps(tpl.get("steps"), f"{path}: template {tid!r}")

    for mid, mtx in (plan.get("matrices") or {}).items():
        if not isinstance(mtx, dict):
            raise PlanError(f"{path}: matrix {mid!r} must be a dict")
        if not isinstance(mtx.get("steps"), list) or not mtx["steps"]:
            raise PlanError(f"{path}: matrix {mid!r} has no cell step template")


def _validate_steps(steps, what):
    if not isinstance(steps, list) or not steps:
        raise PlanError(f"{what} has no steps list")
    seen = set()
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not step.get("action"):
            raise PlanError(f"{what} step {i} has no action")
        sid = step.get("id")
        if sid:
            if sid in seen:
                raise PlanError(
                    f"{what} reuses step id {sid!r}; ids "
                    f"are how a testlist addresses a step to override it")
            seen.add(sid)


# ---------------------------------------------------------------- per-platform variants

OS_TAGS = ("WINDOWS", "MACOS", "LINUX", "FREEBSD", "SOLARIS")


def os_tag(platform_name=None):
    """OS tag of sys.platform, or of the given one: WINDOWS, MACOS, LINUX, FREEBSD, SOLARIS; "" if unknown."""
    p = platform_name or sys.platform
    for prefix, tag in (("win", "WINDOWS"), ("cygwin", "WINDOWS"), ("darwin", "MACOS"), ("linux", "LINUX"),
                        ("freebsd", "FREEBSD"), ("sunos", "SOLARIS"), ("solaris", "SOLARIS")):
        if p.startswith(prefix):
            return tag
    return ""


def os_tag_of_flags(flags):
    """OS tag a host's flags imply; for another host, what the manager knows from its heartbeat or the host map."""
    have = set(flags or [])
    for flag, tag in (("WIN_PHY", "WINDOWS"), ("APPLE_SILICON", "MACOS"), ("FREEBSD", "FREEBSD"),
                      ("OPENSOLARIS", "SOLARIS"), ("LINUX_PHY", "LINUX"), ("LINUX_VIRT", "LINUX")):
        if flag in have:
            return tag
    return ""


def host_tags(flags=None):
    """Tags a variant key can match: the host flags plus its OS tag. No argument = this host."""
    if flags is None:
        try:
            flags = hostflags.host_flags()
        except Exception:
            flags = []
        tag = os_tag()
    else:
        tag = os_tag_of_flags(flags)
    return [*flags, *([tag] if tag and tag not in flags else [])]


def select_variant(tpl, tags):
    """Platform key or None, steps, params: the variant of a template for a host with these tags. PlanError when none fits."""
    variants = tpl.get("platforms") or {}
    have = set(tags or [])
    for key, var in variants.items():
        if key in have:
            return key, var["steps"], {**(tpl.get("params") or {}), **(var.get("params") or {})}
    if tpl.get("steps"):
        return None, tpl["steps"], dict(tpl.get("params") or {})
    raise PlanError(f"has no steps for this host: its tags are {', '.join(sorted(have)) or 'none'}; "
                    f"the template covers {', '.join(variants)}")


def platform_problems(config, plan, flags):
    """Every template use in config's steps that has no steps for a host with these flags, as a list of messages; empty = runs there."""
    if not plan:
        return []
    tags = host_tags(flags)
    out = []
    templates = plan.get("templates") or {}
    for pos, entry in enumerate((config or {}).get("steps") or [], 1):
        if entry_kind(entry) != "template" or entry["use"] not in templates:
            continue
        try:
            select_variant(templates[entry["use"]], tags)
        except PlanError as e:
            out.append(f"steps[{pos}] template {entry['use']!r} {e}")
    return out


def entry_kind(entry):
    """What a CONFIG["steps"] entry is: 'step', 'template', 'matrix'."""
    if not isinstance(entry, dict):
        return "step"
    if entry.get("use"):
        return "template"
    if entry.get("matrix") or (entry.get("axes") and entry.get("steps")):
        return "matrix"
    return "step"


def has_references(config):
    """True if this testlist's steps need expanding at all."""
    return any(entry_kind(e) != "step" for e in (config or {}).get("steps") or [])


_TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _subst(value, vars_map):
    """Substitute only names in vars_map, recursively; unknown {token}s survive for resolve_path."""
    if isinstance(value, str):
        return _TOKEN_RE.sub(
            lambda m: str(vars_map[m.group(1)]) if m.group(1) in vars_map else m.group(0),
            value)
    if isinstance(value, list):
        return [_subst(v, vars_map) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, vars_map) for k, v in value.items()}
    return value


def _check_shadowing(vars_map, config, what):
    clashes = sorted(set(vars_map) & set(k for k in (config or {}) if k != "steps"))
    if clashes:
        raise PlanError(
            f"{what} defines {', '.join(clashes)}, which CONFIG also defines. "
            f"Expansion and the runtime token resolver would both claim "
            f"{{{clashes[0]}}} and which one wins would depend on ordering. "
            f"Rename the knob.")


def expand_steps(config, plan=None, strict=True, tags=None):
    """Resolve reference entries in config["steps"] -> (steps, notes). strict=True raises PlanError on a bad reference.
    tags: host tags that pick per-platform template variants; default this host's, from host_tags."""
    steps_in = (config or {}).get("steps") or []
    out, notes = [], []

    for pos, entry in enumerate(steps_in, 1):
        kind = entry_kind(entry)
        try:
            if kind == "template":
                produced = _expand_template(entry, config, plan, tags)
            elif kind == "matrix":
                produced = _expand_matrix(entry, config, plan)
            else:
                produced = [copy.deepcopy(entry)]
        except PlanError as e:
            if strict:
                raise PlanError(f"steps[{pos}]: {e}")
            notes.append(f"steps[{pos}]: {e}")
            produced = [{
                "action": "__unresolved_reference__",
                "param": {},
                "subaction": "",
                "title": f"unresolved: {e}",
                ORIGIN_KEY: {"kind": kind, "error": str(e)},
            }]

        # source entry that produced this step
        for step in produced:
            step.setdefault(ORIGIN_KEY, {"kind": "step"})["entry"] = pos
        out.extend(produced)

    return out, notes


def _require_plan(plan, what):
    if not plan:
        raise PlanError(
            f"{what}, but this container has no {PLAN_FILE} beside its "
            f"__testparent__.py")
    return plan


def _machine_params(entry_with, plan, what):
    """Start-step params contributed by a named machine, if one is named."""
    machine = (entry_with or {}).get("machine")
    if not machine:
        return {}
    machines = (plan or {}).get("machines") or {}
    if machine not in machines:
        known = ", ".join(sorted(machines)) or "none defined"
        raise PlanError(f"{what} names machine {machine!r}; known: {known}")
    return dict((machines[machine] or {}).get("params") or {})


def _expand_template(entry, config, plan, tags=None):
    tid = entry["use"]
    what = f"template {tid!r}"
    if tid == vmconfig.TEMPLATE_ID:
        # VM config cell boot unit (vmconfig.py)
        try:
            tpl = vmconfig.template(config)
        except vmconfig.VmConfigError as e:
            raise PlanError(f"{what}: {e}")
        if not tpl:
            raise PlanError(f"{what} is the VM config's boot unit, but no VM config "
                            f"cell is applied (this testlist needs a vm_matrix)")
    else:
        _require_plan(plan, f"{what} is used")
        templates = plan.get("templates") or {}
        if tid not in templates:
            known = ", ".join(sorted(templates)) or "none defined"
            raise PlanError(f"unknown template {tid!r}; known: {known}")
        tpl = templates[tid]

    platform_key = None
    if tpl.get("platforms"):
        try:
            platform_key, tsteps, tparams = select_variant(tpl, host_tags() if tags is None else tags)
        except PlanError as e:
            raise PlanError(f"{what} {e}")
        tpl = {**tpl, "steps": tsteps, "params": tparams}

    # Knob values: template defaults, then the machine's, then this use's.
    vars_map = dict(tpl.get("params") or {})
    vars_map.update(_machine_params(entry.get("with"), plan, what))
    vars_map.update(entry.get("with") or {})
    vars_map.pop("machine", None)
    missing = sorted(k for k, v in vars_map.items() if v is None)
    if missing:
        raise PlanError(
            f"{what} needs {', '.join(missing)} — pass them in \"with\"")
    _check_shadowing(vars_map, config, what)

    overrides = entry.get("override") or {}
    _check_override_targets(overrides, tpl["steps"], what)
    skip = entry.get("skip") or []
    _check_override_targets({k: None for k in skip}, tpl["steps"], f"{what} skip")

    label = entry.get("as") or tid
    out = []
    for idx, tstep in enumerate(tpl["steps"], 1):
        if _skipped(skip, tstep.get("id"), idx):
            continue
        step = copy.deepcopy(tstep)
        sid = step.pop("id", None)
        overridable = step.pop("overridable", None)
        step = _subst(step, vars_map)

        over = _step_override(overrides, sid, idx)
        if over:
            _apply_override(step, over, overridable, f"{what} step {sid or idx}")

        for key in ("group", "subgroup", "phase"):
            if entry.get(key) and not step.get(key):
                step[key] = entry[key]

        step[ORIGIN_KEY] = {
            "kind": "template",
            "source": tid,
            **({"platform": platform_key, "platforms": list(tpl["platforms"])} if tpl.get("platforms") else {}),
            **({"cell": config.get("vm_id")} if tid == vmconfig.TEMPLATE_ID else {}),
            "instance": label,
            "step_id": sid,
            "index": idx,
            "overridable": overridable,
            "overridden": sorted(over) if over else [],
        }
        out.append(step)
    return out


def _check_override_targets(overrides, tsteps, what):
    ids = {s.get("id") for s in tsteps if s.get("id")}
    for key in overrides:
        if isinstance(key, int):
            if not 1 <= key <= len(tsteps):
                raise PlanError(
                    f"{what} override targets step {key}, which has only "
                    f"{len(tsteps)} steps")
        elif key not in ids:
            known = ", ".join(sorted(ids)) or "none -- the template's steps have no ids"
            raise PlanError(
                f"{what} override targets step id {key!r}; known ids: {known}")


def _skipped(skip, sid, idx):
    """Whether a template/cell step is dropped at this use site."""
    if not skip:
        return False
    return (sid is not None and sid in skip) or idx in skip


def _step_override(overrides, sid, idx):
    """An override keyed by step id wins over one keyed by position."""
    if sid and sid in overrides:
        return overrides[sid]
    return overrides.get(idx)


def _merge_cell_overrides(base, extra):
    """Use site's cell_override layered onto the plan cell's override, merged per target step."""
    if not extra:
        return base
    merged = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for key, over in extra.items():
        if isinstance(merged.get(key), dict) and isinstance(over, dict):
            merged[key].update(over)
        else:
            merged[key] = dict(over) if isinstance(over, dict) else over
    return merged


def _apply_override(step, over, overridable, what):
    """Merge one override onto an expanded step; only params in the step's `overridable` are allowed."""
    for key, value in (over or {}).items():
        if key == "pause_on":
            raise PlanError(
                f"{what}: pause_on cannot be set by an override. Put pause_on on "
                f"a step of the test itself (or on the template step's own definition).")
        if key in FREE_STEP_KEYS:
            step[key] = value
            continue
        if key in GATED_STEP_KEYS:
            _check_allowed([key], overridable, what)
            step[key] = value
            continue
        if key == "param":
            _merge_params(step, value, overridable, what)
            continue
        _merge_params(step, {key: value}, overridable, what)


def _check_allowed(keys, overridable, what):
    if overridable is None:
        return
    blocked = sorted(k for k in keys if k not in overridable)
    if blocked:
        raise PlanError(
            f"{what}: {', '.join(blocked)} is not overridable "
            f"(this step allows: {', '.join(overridable) or 'nothing'})")


def _merge_params(step, params, overridable, what):
    _check_allowed(params, overridable, what)
    step.setdefault("param", {})
    for key, value in params.items():
        if value == REMOVE:
            step["param"].pop(key, None)
        else:
            step["param"][key] = copy.deepcopy(value)


def matrix_cells(block, plan=None):
    """Ordered cells of a matrix: cartesian product of `axes` or explicit `cells` (explicit wins); axis values plus per-cell overrides."""
    spec = _matrix_spec(block, plan)
    explicit = spec.get("cells")
    if explicit:
        return [dict(c) for c in explicit]

    axes = spec.get("axes") or {}
    cells = [{}]
    for name, values in axes.items():
        cells = [dict(c, **{name: v}) for c in cells for v in values]
    return cells


def _matrix_spec(block, plan):
    """The matrix definition: named in the plan, or inline in the testlist."""
    mid = block.get("matrix")
    if mid and not block.get("steps"):
        _require_plan(plan, f"matrix {mid!r} is used")
        matrices = (plan or {}).get("matrices") or {}
        if mid not in matrices:
            known = ", ".join(sorted(matrices)) or "none defined"
            raise PlanError(f"unknown matrix {mid!r}; known: {known}")
        spec = dict(matrices[mid])
        if block.get("cells"):
            spec["cells"] = block["cells"]
        if block.get("axes"):
            spec["axes"] = block["axes"]
        return spec
    return dict(block)


def _expand_matrix(entry, config, plan):
    mid = entry.get("matrix") or "inline"
    what = f"matrix {mid!r}"
    spec = _matrix_spec(entry, plan)
    cell_steps = spec.get("steps")
    if not cell_steps:
        raise PlanError(f"{what} has no cell step template")

    cells = matrix_cells(entry, plan)
    if not cells:
        raise PlanError(f"{what} expands to no cells")

    # per-cell overrides at the use site, keyed by cell id:
    #     {"matrix": "ring_lr_stereo", "cell_override": {
    #         "stereo_16_22050": {"recwav": {"title": "..."}}}}
    use_over = entry.get("cell_override") or {}
    use_skip = entry.get("cell_skip") or {}
    cell_ids = [c.get("id") or f"cell{i}" for i, c in enumerate(cells, 1)]
    for block in ("cell_override", "cell_skip"):
        unknown = sorted(set(entry.get(block) or {}) - set(cell_ids))
        if unknown:
            raise PlanError(
                f"{what}: {block} names unknown cell(s) "
                f"{', '.join(unknown)}; known: {', '.join(cell_ids)}")

    out = []
    for cell_no, cell in enumerate(cells, 1):
        cell_vars = {k: v for k, v in cell.items()
                     if k not in ("override", "skip")}
        cell_vars.setdefault("cell_no", cell_no)
        cell_vars.setdefault("cell_index", cell_no - 1)
        _check_shadowing(cell_vars, config, f"{what} cell {cell_no}")

        cell_id = cell_ids[cell_no - 1]
        overrides = _merge_cell_overrides(cell.get("override") or {},
                                          use_over.get(cell_id) or {})
        _check_override_targets(overrides, cell_steps, f"{what} cell {cell_no}")
        skip = list(cell.get("skip") or []) + list(use_skip.get(cell_id) or [])
        _check_override_targets({k: None for k in skip}, cell_steps,
                                f"{what} cell {cell_no} skip")

        for idx, cstep in enumerate(cell_steps, 1):
            if _skipped(skip, cstep.get("id"), idx):
                continue
            step = copy.deepcopy(cstep)
            sid = step.pop("id", None)
            overridable = step.pop("overridable", None)
            step = _subst(step, cell_vars)

            over = _step_override(overrides, sid, idx)
            if over:
                _apply_override(step, over, overridable,
                                f"{what} cell {cell_no} step {sid or idx}")

            if entry.get("group") and not step.get("group"):
                step["group"] = entry["group"]
            if not step.get("subgroup"):
                step["subgroup"] = cell_id
            if entry.get("phase") and not step.get("phase"):
                step["phase"] = entry["phase"]

            step[ORIGIN_KEY] = {
                "kind": "matrix",
                "source": mid,
                "cell": cell_id,
                "cell_no": cell_no,
                "cell_values": cell_vars,
                "step_id": sid,
                "index": idx,
                "overridable": overridable,
                "overridden": sorted(over) if over else [],
            }
            out.append(step)
    return out


def step_target(entry, origin, pause=False):
    """Dict holding step-level keys (pause_on) for an expanded step on disk: plain step = the step; template use = by step id; matrix = by step id and cell id."""
    kind = origin.get("kind")
    if kind in (None, "step"):
        return entry
    if pause:
        raise PlanError(
            "pause_on belongs on a step of the test itself, not on a step that comes "
            f"from a {kind} use. Set it on the template/plan step's own definition, "
            "or on a test step next to the use.")
    key = origin.get("step_id") or origin.get("index")
    if kind == "template":
        return entry.setdefault("override", {}).setdefault(key, {})
    if kind == "matrix":
        cell_id = origin.get("cell")
        local = entry.get("cells")
        if local:
            return _own_cell(local, cell_id).setdefault("override", {}).setdefault(key, {})
        return (entry.setdefault("cell_override", {})
                     .setdefault(cell_id, {})
                     .setdefault(key, {}))
    raise KeyError(f"cannot address a step of kind {kind!r}")


def skip_step(entry, origin):
    """Drop one expanded step at its use site: template use -> "skip"; matrix use -> cell's "cell_skip" (or the cell's "skip"). Plain step: KeyError."""
    kind = origin.get("kind")
    key = origin.get("step_id") or origin.get("index")
    if kind == "template":
        skip = entry.setdefault("skip", [])
    elif kind == "matrix":
        local = entry.get("cells")
        if local:
            skip = _own_cell(local, origin.get("cell")).setdefault("skip", [])
        else:
            skip = entry.setdefault("cell_skip", {}).setdefault(origin.get("cell"), [])
    else:
        raise KeyError(f"cannot skip a step of kind {kind!r}")
    if key not in skip:
        skip.append(key)


def _own_cell(cells, cell_id):
    for i, cell in enumerate(cells, 1):
        if (cell.get("id") or f"cell{i}") == cell_id:
            return cell
    raise KeyError(f"cell {cell_id!r} is not in this entry's own cells")


def flatten_reference(config, plan, position):
    """Replace ONE reference entry (1-based position in the unexpanded steps) with its literal expansion -> new steps list."""
    steps_in = list((config or {}).get("steps") or [])
    if not 1 <= position <= len(steps_in):
        raise PlanError(f"no step at position {position}")
    entry = steps_in[position - 1]
    kind = entry_kind(entry)
    if kind == "step":
        raise PlanError(f"step {position} is a plain step, not a reference")

    expanded, _ = expand_steps({**(config or {}), "steps": [entry]}, plan, strict=True)
    for step in expanded:
        step.pop(ORIGIN_KEY, None)
    return steps_in[:position - 1] + expanded + steps_in[position:]


def derive_matrix(blocks, *, base_id=None):
    """blocks {cell-id: [steps]} -> (cell_steps, cells). First (or base_id) block is the cell template; differences become per-cell overrides; `overridable` = params that varied. Expansion reproduces the input exactly."""
    ids = list(blocks)
    if not ids:
        raise PlanError("no blocks to derive a matrix from")
    base_key = base_id or ids[0]
    if base_key not in blocks:
        raise PlanError(f"base block {base_key!r} is not one of: {', '.join(ids)}")
    base = blocks[base_key]

    cell_steps = []
    for i, step in enumerate(base, 1):
        tstep = copy.deepcopy(step)
        for key in ("group", "subgroup", ORIGIN_KEY):
            tstep.pop(key, None)
        tstep["id"] = f"s{i}"
        cell_steps.append(tstep)

    varying = set()
    for cid in ids:
        for i, step in enumerate(blocks[cid]):
            if i >= len(base):
                continue
            for key in _step_diff(step, base[i]):
                if key not in FREE_STEP_KEYS:
                    varying.add((i, key))
    for i, key in varying:
        cell_steps[i].setdefault("overridable", [])
        if key not in cell_steps[i]["overridable"]:
            cell_steps[i]["overridable"].append(key)
    for tstep in cell_steps:
        if "overridable" in tstep:
            tstep["overridable"].sort()

    cells = []
    for cid in ids:
        block = blocks[cid]
        cell = {"id": cid}
        if len(block) < len(base):
            cell["skip"] = [f"s{i}" for i in range(len(block) + 1, len(base) + 1)]
        elif len(block) > len(base):
            raise PlanError(
                f"block {cid!r} has {len(block)} steps but the template block "
                f"{base_key!r} has {len(base)}; a cell can drop steps but not "
                f"add them -- pick the longest block as the base")
        override = {}
        for i, step in enumerate(block):
            diff = _step_diff(step, base[i])
            if diff:
                override[f"s{i+1}"] = diff
        if override:
            cell["override"] = override
        cells.append(cell)
    return cell_steps, cells


def _step_diff(step, base):
    """What `step` overrides relative to `base`, in override syntax."""
    diff = {}
    sp, bp = step.get("param") or {}, base.get("param") or {}
    for key in set(sp) | set(bp):
        if sp.get(key) != bp.get(key):
            diff[key] = sp[key] if key in sp else REMOVE
    for key in FREE_STEP_KEYS + GATED_STEP_KEYS:
        if step.get(key) != base.get(key):
            diff[key] = step.get(key)
    return diff


def group_blocks(steps, group):
    """Steps of one group, split into blocks by their subgroup, in order."""
    blocks = {}
    order = []
    for step in steps:
        if step.get("group") != group:
            continue
        key = step.get("subgroup") or group
        if key not in blocks:
            blocks[key] = []
            order.append(key)
        blocks[key].append(step)
    return {k: blocks[k] for k in order}


def resolve_config(config, source_path, strict=False):
    """CONFIG with step references expanded -> (config, notes). source_path: testlist file or dir (plan is the __testplan__.py beside it). Shallow copy; caller's dict not mutated; unchanged if no references."""
    if not has_references(config):
        return config, []
    dirpath = source_path
    if dirpath and os.path.isfile(dirpath):
        dirpath = os.path.dirname(os.path.abspath(dirpath))
    plan = load_plan(dirpath)
    steps, notes = expand_steps(config, plan, strict=strict)
    return {**config, "steps": steps}, notes
