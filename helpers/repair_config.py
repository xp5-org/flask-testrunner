"""Pre-write repair of a CONFIG for a cloned testlist (mirrors step_validator.py).
Rule: resolved paths must start with config["projbasedir"].
1. Top-level templates: strip literal prefix leaving the {token} part:
   "/bad/prefix{projbasedir}{projdir}/output" -> "{projbasedir}{projdir}/output"
2. Step PATH_PARAM_KEY params resolving outside projbasedir (or bare filenames) -> None (dispatch falls back to config). Token templates are kept.
"""

import re
import copy

import dispatchhelper

TOKEN_RE   = re.compile(r"\{[^}]+\}")

# a key is a path if its name matches PATH_KEY_RE (same convention as step_validator)
PATH_KEY_RE = re.compile(r"(_path|_dir|_file|_filepath)$")

# explicit legacy path-key sets (fallback when PATH_KEY_RE misses)
_LEGACY_PATH_PARAM_KEYS = frozenset({
    "out_dir", "src_dir", "prg_filepath", "d64_path",
    "disk8_path", "disk9_path", "autostart_path",
    "driver1_path", "driver2_path",
})

_LEGACY_PATH_CONFIG_KEYS = frozenset({
    "out_dir", "src", "prg_filepath",
    "d64_drive8_file", "d64_drive9_file",
    "cmainfile_path", "mountpath",
})


def _is_path_param_key(key: str) -> bool:
    return bool(PATH_KEY_RE.search(key)) or key in _LEGACY_PATH_PARAM_KEYS


def _is_path_config_key(key: str) -> bool:
    return bool(PATH_KEY_RE.search(key)) or key in _LEGACY_PATH_CONFIG_KEYS

GLOBAL_KEYS = frozenset({
    "viceconf", "viceconf_filepath", "rom_path", "config_path", "hatari_config",
})

# legacy -> current dispatch-arg names for step params (mirrors KNOWN_STEP_PARAM_FIXES in cloneproj.html); None = drop
KNOWN_STEP_PARAM_FIXES = {
    "cc65.compile_to_prg": {
        "d64_drive8_file": "d64_path",
        "d64_file":        None,
    },
}


def repair_config(config: dict, new_vars: dict) -> tuple[dict, list[dict]]:
    """(repaired_config, repair_log).
    config: raw CONFIG; new_vars: clone identity overrides (projdir, projbasedir, testname, testtype, ...).
    repair_log entries: {scope, key, kind, old, new}
    """
    out         = copy.deepcopy(config)
    log         = []
    projbasedir = new_vars.get("projbasedir", "").rstrip("/")
    if not projbasedir:
        return out, log

    vars_map = {**out, **new_vars}

    # Pass 1: top-level template strings
    for k in [kk for kk in out if _is_path_config_key(kk) and kk not in GLOBAL_KEYS]:
        v = out.get(k)
        if not v or not isinstance(v, str) or not TOKEN_RE.search(v):
            continue

        resolved = _resolve(v, vars_map)

        if TOKEN_RE.search(resolved):
            fixed_tmpl = _strip_prefix(v)
            if fixed_tmpl != v:
                out[k] = fixed_tmpl
                vars_map[k] = fixed_tmpl
                log.append({"scope": "config", "key": k, "kind": "stripped_prefix",
                            "old": v, "new": fixed_tmpl})
            continue

        if not resolved.startswith(projbasedir):
            fixed_tmpl = _strip_prefix(v)
            if fixed_tmpl != v:
                out[k] = fixed_tmpl
                vars_map[k] = fixed_tmpl
                log.append({"scope": "config", "key": k, "kind": "stripped_prefix",
                            "old": v, "new": fixed_tmpl})

    # Pass 2: step param values (before d64_path default-fill)
    for step in out.get("steps", []):
        action = step.get("action", "")
        param  = step.get("param") or {}

        for pk in list(param):
            if not _is_path_param_key(pk) or pk in GLOBAL_KEYS:
                continue
            pv = param[pk]
            if pv is None:
                continue
            pv_str = str(pv)

            if TOKEN_RE.search(pv_str):
                resolved = _resolve(pv_str, vars_map)
                still_templated = TOKEN_RE.search(resolved)
                bare = not still_templated and resolved and "/" not in resolved
                if bare:
                    param[pk] = None
                    log.append({"scope": f"step/{action}", "key": pk,
                                "kind": "cleared_bare_filename",
                                "old": pv_str, "new": None})
                elif not still_templated and not resolved.startswith(projbasedir):
                    param[pk] = None
                    log.append({"scope": f"step/{action}", "key": pk,
                                "kind": "cleared_wrong_basepath",
                                "old": pv_str, "new": None})
                continue

            resolved = _resolve(pv_str, vars_map)

            if "/" not in pv_str:
                param[pk] = None
                log.append({"scope": f"step/{action}", "key": pk,
                            "kind": "cleared_bare_filename",
                            "old": pv_str, "new": None})
                continue

            if not resolved.startswith(projbasedir):
                param[pk] = None
                log.append({"scope": f"step/{action}", "key": pk,
                            "kind": "cleared_wrong_basepath",
                            "old": pv_str, "new": None})
                continue

            new_projdir = new_vars.get("projdir", "").strip("/")
            if new_projdir and _wrong_subfolder(resolved, projbasedir, new_projdir):
                param[pk] = None
                log.append({"scope": f"step/{action}", "key": pk,
                            "kind": "cleared_stale_projdir",
                            "old": pv_str, "new": None})

    # Pass 1.5: legacy step-param renames
    for step in out.get("steps", []):
        action = step.get("action", "")
        table  = KNOWN_STEP_PARAM_FIXES.get(dispatchhelper.canonical(action))
        if not table:
            continue
        param = step.get("param") or {}

        for old_key, new_key in table.items():
            if old_key not in param:
                continue
            old_val = param.pop(old_key)
            if new_key:
                if param.get(new_key) in (None, ""):
                    param[new_key] = old_val
                log.append({"scope": f"step/{action}", "key": old_key,
                            "kind": "renamed_param", "old": old_key, "new": new_key})
            else:
                log.append({"scope": f"step/{action}", "key": old_key,
                            "kind": "removed_param", "old": old_key, "new": None})

    # Pass 1.6: cc65.compile_to_prg d64_path mirrors d64_drive8_file
    _EMPTY_TOKENS = {"", "none", "null"}
    if "d64_drive8_file" in out:
        for step in out.get("steps", []):
            if dispatchhelper.canonical(step.get("action")) != "cc65.compile_to_prg":
                continue
            param   = step.setdefault("param", {})
            current = param.get("d64_path")
            is_empty = current is None or str(current).strip().lower() in _EMPTY_TOKENS
            if is_empty:
                log.append({"scope": "step/cc65.compile_to_prg", "key": "d64_path",
                            "kind": "set_default_d64_path",
                            "old": current, "new": "{d64_drive8_file}"})
                param["d64_path"] = "{d64_drive8_file}"

    # Pass 1.7: driver params from src/ scan (.emd .mou .ser .joy .tgi) -> step param {src}file.ext and top-level driver1_path / driver1_label
    import os as _os

    DRIVER_EXTS = (".emd", ".mou", ".ser", ".joy", ".tgi")
    DRIVER_SLOTS = [
        ("driver1_path", "driver1_label"),
        ("driver2_path", "driver2_label"),
    ]

    _raw_src = out.get("src", "")
    _res_src = _resolve(_raw_src, vars_map).rstrip("/") if _raw_src else ""

    for step in out.get("steps", []):
        if dispatchhelper.canonical(step.get("action")) != "cc65.compile_to_prg":
            continue
        param = step.setdefault("param", {})

        empty_slots = []
        for path_key, label_key in DRIVER_SLOTS:
            path_val  = param.get(path_key)
            label_val = param.get(label_key)
            path_empty  = path_val  is None or str(path_val).strip().lower()  in _EMPTY_TOKENS
            label_empty = label_val is None or str(label_val).strip().lower() in _EMPTY_TOKENS
            if path_empty and label_empty:
                empty_slots.append((path_key, label_key))

        if not empty_slots:
            continue

        if not _res_src or not _os.path.isdir(_res_src):
            continue

        found = sorted(
            f for f in _os.listdir(_res_src)
            if _os.path.splitext(f)[1].lower() in DRIVER_EXTS
        )
        if not found:
            continue

        for (path_key, label_key), fname in zip(empty_slots, found):
            stem       = _os.path.splitext(fname)[0]      # e.g. "c64-reu"
            path_token = "{src}" + fname                   # e.g. "{src}c64-reu.emd"

            param[path_key]  = path_token
            param[label_key] = stem
            log.append({"scope": "step/cc65.compile_to_prg", "key": path_key,
                        "kind": "injected_driver_param",
                        "old": None, "new": path_token})
            log.append({"scope": "step/cc65.compile_to_prg", "key": label_key,
                        "kind": "injected_driver_param",
                        "old": None, "new": stem})

            if path_key not in out or out[path_key] in (None, ""):
                out[path_key]      = path_token
                vars_map[path_key] = path_token
                log.append({"scope": "config", "key": path_key,
                            "kind": "injected_driver_config",
                            "old": None, "new": path_token})
            if label_key not in out or out[label_key] in (None, ""):
                out[label_key]      = stem
                vars_map[label_key] = stem
                log.append({"scope": "config", "key": label_key,
                            "kind": "injected_driver_config",
                            "old": None, "new": stem})

    return out, log


def apply_step_param_fixes(config: dict, fixes: list[dict] | None) -> tuple[dict, list[dict]]:
    """Apply clone-UI Step 4 fixes; run BEFORE repair_config().
    fixes: [{"step_index": i, "type": "rename_param", "old_key", "new_key"} | {"type": "remove_param", "old_key"} | {"type": "set_value", "key", "value"} | {"type": "set_action", "value"}]
    Returns (config, log) in repair_config()'s format.
    """
    out   = copy.deepcopy(config)
    log   = []
    steps = out.get("steps", [])

    for fix in (fixes or []):
        idx = fix.get("step_index")
        if not isinstance(idx, int) or idx < 0 or idx >= len(steps):
            continue
        step   = steps[idx]
        action = step.get("action", "")
        ftype  = fix.get("type")

        if ftype == "rename_param":
            param   = step.setdefault("param", {})
            old_key = fix.get("old_key")
            new_key = fix.get("new_key")
            if old_key and new_key and old_key in param:
                param[new_key] = param.pop(old_key)
                log.append({"scope": f"step/{action}", "key": old_key,
                            "kind": "ui_renamed_param", "old": old_key, "new": new_key})

        elif ftype == "remove_param":
            param   = step.setdefault("param", {})
            old_key = fix.get("old_key")
            if old_key and old_key in param:
                param.pop(old_key)
                log.append({"scope": f"step/{action}", "key": old_key,
                            "kind": "ui_removed_param", "old": old_key, "new": None})

        elif ftype == "set_value":
            param = step.setdefault("param", {})
            key   = fix.get("key")
            val   = fix.get("value")
            if key:
                old_val = param.get(key)
                param[key] = val
                log.append({"scope": f"step/{action}", "key": key,
                            "kind": "ui_set_value", "old": old_val, "new": val})

        elif ftype == "set_action":
            new_action = fix.get("value")
            if new_action:
                log.append({"scope": f"step/{idx}", "key": "action",
                            "kind": "ui_set_action", "old": action, "new": new_action})
                step["action"] = new_action

    return out, log


def _strip_prefix(tmpl: str) -> str:
    """Remove any literal characters before the first {token}."""
    m = TOKEN_RE.search(tmpl)
    if not m or m.start() == 0:
        return tmpl
    return tmpl[m.start():]


def _wrong_subfolder(resolved: str, projbasedir: str, expected_projdir: str) -> bool:
    """True if resolved is under projbasedir but its first subfolder is not expected_projdir."""
    base = projbasedir.rstrip("/") + "/"
    if not resolved.startswith(base):
        return False
    rest     = resolved[len(base):]      # e.g. "mcmfractal/output"
    next_seg = rest.split("/")[0]        # "mcmfractal"
    return bool(next_seg) and next_seg != expected_projdir.strip("/")


def _resolve(tmpl: str, vars_map: dict, passes: int = 6) -> str:
    s = tmpl
    for _ in range(passes):
        prev = s
        s = re.sub(
            r"\{([^}]+)\}",
            lambda m: str(vars_map[m.group(1)]) if m.group(1) in vars_map else m.group(0),
            s,
        )
        if s == prev:
            break
    return s