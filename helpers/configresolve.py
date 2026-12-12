"""Resolve a testlist CONFIG's {tokens} the way a run will, and say where each value came from.

The run-time resolver (dispatch_common.resolve_path) uses str.format, so a single unknown token leaves the whole
string unresolved. This one resolves token by token, keeps the chain of keys it followed, and leaves an unknown token
in place, so one bad key does not hide the others.

Token sources, in the order a run builds them:
  CONFIG after the cell is applied (cascade.apply: vm_matrix VM config or PARENT cascade cell)
  dispatch_common.build_vars: structure.project leaves, src_dir, projbasedir, projdir, host_id
  RUNTIME_TOKENS: set only inside a run (group members); reported as runtime, never as unresolved
"""

import copy
import os
import re
import socket

TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
RUNTIME_TOKENS = {"group_id", "group_member", "group_index", "group_size", "group_names"}
MAX_DEPTH = 12


def host_id(name=None):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or socket.gethostname()) or "host"


def build_vars(config, host=None):
    """dispatch_common.build_vars, with host_id taken from `host` when given."""
    try:
        import dispatch_common
        vars_map = dispatch_common.build_vars(config)
    except Exception:
        vars_map = dict(config)
        project = (config.get("structure") or {}).get("project") or {}
        for k, v in project.items():
            if isinstance(v, (str, int)):
                vars_map.setdefault(k, v)
        src = project.get("sourcecode_dir", "")
        vars_map.setdefault("src_dir", src.get("_rel", "") if isinstance(src, dict) else src)
    if host or "host_id" not in vars_map:
        vars_map["host_id"] = host_id(host)
    return vars_map


def resolve_value(val, vars_map, _depth=0, _seen=None):
    """(resolved string, chain, unresolved tokens, runtime tokens) for one string value."""
    if not isinstance(val, str) or "{" not in val:
        return val, [], set(), set()
    seen = set(_seen or ())
    chain, missing, runtime = [], set(), set()

    def sub(m):
        name = m.group(1)
        if name in RUNTIME_TOKENS:
            runtime.add(name)
            return m.group(0)
        v = vars_map.get(name)
        if not isinstance(v, (str, int)) or isinstance(v, bool):
            missing.add(name)
            return m.group(0)
        if name in seen or _depth >= MAX_DEPTH:
            missing.add(name)
            return m.group(0)
        inner, c2, miss2, rt2 = resolve_value(str(v), vars_map, _depth + 1, seen | {name})
        chain.append({"token": name, "raw": v, **({"via": c2} if c2 else {})})
        missing.update(miss2)
        runtime.update(rt2)
        return inner

    out = TOKEN_RE.sub(sub, val)
    return out, chain, missing, runtime


def resolve_tree(obj, vars_map):
    """Deep copy of obj with every string resolved; (copy, unresolved tokens, runtime tokens)."""
    missing, runtime = set(), set()

    def walk(o):
        if isinstance(o, str):
            r, _, m, rt = resolve_value(o, vars_map)
            missing.update(m)
            runtime.update(rt)
            return r
        if isinstance(o, list):
            return [walk(x) for x in o]
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        return o

    return walk(copy.deepcopy(obj)), missing, runtime


def apply_cell(config, full_path, cell=None):
    """(config with the cell applied, cell id or None, error or None). Testlists without cells come back unchanged."""
    import cascade
    import vmconfig
    try:
        parent = cascade.parent_for(full_path)
        has_cells = cascade.is_vm_matrix(config) or bool(cascade.cells(config, parent, os.path.dirname(full_path)))
    except Exception as e:
        return config, None, f"{type(e).__name__}: {e}"
    if not has_cells:
        return config, None, None
    try:
        out, cid = cascade.apply(config, parent, cell or None, os.path.dirname(os.path.abspath(full_path)))
        return out, cid, None
    except (cascade.CascadeError, vmconfig.VmConfigError, Exception) as e:
        return config, None, f"{type(e).__name__}: {e}"


def resolve_config(config, full_path, cell=None, host=None, keys=None, steps=False):
    """The resolved view a run would see. keys: only these top-level keys. steps: also resolve step params
    (the caller passes CONFIG whose steps are already expanded)."""
    applied, cid, cell_error = apply_cell(config, full_path, cell)
    vars_map = build_vars(applied, host)
    values, all_missing, all_runtime = {}, set(), set()
    for k in sorted(vars_map):
        if keys and k not in keys:
            continue
        v = vars_map[k]
        if k == "steps":
            continue
        if isinstance(v, str):
            r, chain, miss, rt = resolve_value(v, vars_map)
            all_missing.update(miss)
            all_runtime.update(rt)
            entry = {"value": r}
            if chain or miss or rt:
                entry.update(raw=v, chain=chain)
            if miss:
                entry["unresolved"] = sorted(miss)
            if rt:
                entry["runtime"] = sorted(rt)
            values[k] = entry
        elif isinstance(v, (dict, list)):
            r, miss, rt = resolve_tree(v, vars_map)
            all_missing.update(miss)
            all_runtime.update(rt)
            values[k] = {"value": r, **({"unresolved": sorted(miss)} if miss else {})}
        else:
            values[k] = {"value": v}
    out = {"cell": cid, "cell_error": cell_error, "host_id": vars_map.get("host_id"), "values": values,
           "unresolved_tokens": sorted(all_missing), "runtime_tokens": sorted(all_runtime)}
    if steps:
        import stepplan
        try:
            expanded, notes = stepplan.resolve_config(applied, full_path, strict=False)
        except Exception as e:
            expanded, notes = applied, [f"{type(e).__name__}: {e}"]
        st, miss, rt = resolve_tree(expanded.get("steps") or [], vars_map)
        out["steps"] = st
        out["expansion_notes"] = notes
        out["unresolved_tokens"] = sorted(all_missing | miss)
        out["runtime_tokens"] = sorted(all_runtime | rt)
    return out, applied, vars_map
