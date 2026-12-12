"""Validates CONFIG["steps"] against dispatch function signatures (via dispatchhelper.load_step_dispatch).
Pass 1: param keys vs inspect.signature().
Pass 2: param values, list and dict leaves included -> hardcoded_srcpath | format_breaks | unresolved_token |
doubled_segment | bare_filename.
validate_config_shape: the CONFIG itself -> no_steps | missing_structure | parent_mismatch | duplicate_function |
ignored_key.
"""

import inspect
import re
import difflib


ABS_RE     = re.compile(r"^/[a-zA-Z]")
TOKEN_RE   = re.compile(r"\{[^}]+\}")
NAME_RE    = re.compile(r"\{[A-Za-z_]\w*\}")    # a {token} resolve_path can fill; other braces break str.format
DOUBLED_RE = re.compile(r"(/[^/]+)\1")
PATH_PARAM = re.compile(r"(_path|_dir|_file)$")

# Keys that dispatch functions receive implicitly — not declared in signatures
ALWAYS_VALID = frozenset({"context", "config"})
META_KEYS    = frozenset({"action", "subaction"})


def validate_config_steps(config: dict, dispatch_dir: str,
                           resolved_vars: dict | None = None) -> list[dict]:
    """Validate every step in config["steps"].
    config: raw CONFIG; dispatch_dir: dir of dispatch_functions.py; resolved_vars: var map (default: config).
    Returns [{step_index, action, found, valid_params, issues: [{key, kind, value, resolved, suggestion, detail}]}]
    kind: load_error | unknown_action | unknown_param | hardcoded_srcpath | unresolved_token | doubled_segment | bare_filename
    """
    vars_map = resolved_vars if resolved_vars is not None else dict(config)
    if resolved_vars is None and config.get("group"):
        # distributed test group: the tokens grouphelper.apply_member sets per member at run time
        vars_map.update(group_id="G", group_member="M", group_index=0, group_size=0, group_names="M")

    try:
        dispatch = _load(dispatch_dir)
    except Exception as e:
        return [_err_result(str(e))]

    results     = []
    src_projdir = config.get("projdir", "")

    for idx, step in enumerate(config.get("steps", [])):
        action = step.get("action", "")
        param  = step.get("param") or {}

        result = {
            "step_index":   idx,
            "action":       action,
            "found":        action in dispatch,
            "valid_params": [],
            "issues":       [],
        }

        if action not in dispatch:
            result["issues"].append({
                "key": action, "kind": "unknown_action",
                "value": "", "resolved": "",
                "suggestion": _suggest(action, dispatch.keys()),
                "detail": f"No dispatch function named '{action}'",
            })
            results.append(result)
            continue

        valid = _sig_params(dispatch[action])
        result["valid_params"] = sorted(valid)

        for key in param:
            if key in META_KEYS or key in ALWAYS_VALID:
                continue
            if key not in valid:
                result["issues"].append({
                    "key": key, "kind": "unknown_param",
                    "value": str(param[key] or ""), "resolved": "",
                    "suggestion": _suggest(key, valid),
                    "detail": f"'{key}' is not a parameter of {action}()",
                })

        for key, raw_val in param.items():
            if key in META_KEYS or key in ALWAYS_VALID or raw_val is None:
                continue
            # a list or dict param is checked leaf by leaf; its repr would look like one big {token}
            for label, leaf_key, raw_str in _leaves(key, raw_val):
                _check_value(result, label, leaf_key, raw_str, vars_map, src_projdir)

        results.append(result)

    return results


def _leaves(key, val, label=None):
    """(label, leaf key, string) for every string in a param value; ints and bools are skipped."""
    label = label or key
    if isinstance(val, dict):
        for k, v in val.items():
            yield from _leaves(str(k), v, f"{label}.{k}")
    elif isinstance(val, (list, tuple)):
        for i, v in enumerate(val):
            yield from _leaves(key, v, f"{label}[{i}]")
    elif isinstance(val, str):
        yield label, key, val


def _check_value(result, label, key, raw_str, vars_map, src_projdir):
    def issue(kind, resolved, detail, suggestion=None):
        result["issues"].append({"key": label, "kind": kind, "value": raw_str, "resolved": resolved,
                                 "suggestion": suggestion, "detail": detail})

    resolved = _resolve(raw_str, vars_map)
    if ABS_RE.match(raw_str) and not TOKEN_RE.search(raw_str) and src_projdir and src_projdir in raw_str:
        return issue("hardcoded_srcpath", resolved, f"Absolute path still contains source folder '{src_projdir}'")
    other = [m for m in TOKEN_RE.findall(raw_str) if not NAME_RE.fullmatch(m)]
    if other and NAME_RE.search(raw_str):
        return issue("format_breaks", resolved,
                     "resolve_path formats the whole value with str.format, so the braces "
                     + ", ".join(other[:3]) + " stop every {token} in it from resolving; move the tokens to a "
                     "value without other braces")
    if NAME_RE.search(resolved):
        return issue("unresolved_token", resolved, f"Token(s) remain after resolution: {resolved}")
    if DOUBLED_RE.search(resolved):
        return issue("doubled_segment", resolved, f"Repeated path component: {resolved}")
    if (PATH_PARAM.search(key) and resolved and "/" not in resolved
            and resolved.lower() not in ("none", "null", "")):
        return issue("bare_filename", resolved, f"Param '{key}' is a bare filename with no path",
                     _suggest_full_path(resolved, vars_map))


def _config_function(path):
    """CONFIG["function"] of a testlist file, read without importing it; None when unreadable."""
    import ast
    try:
        with open(path) as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "CONFIG" for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and k.value == "function" and isinstance(v, ast.Constant):
                    return v.value
    return None


def validate_config_shape(config: dict, container_dir: str | None = None, own_path: str | None = None) -> list[dict]:
    """Checks on the CONFIG itself, beside the per-step ones: steps present, structure.project present, parent
    equal to the container's PARENT name, function unique among the siblings other than own_path, and keys
    that the container sets so a testlist value is ignored. One result with step_index None, action CONFIG."""
    import glob
    import os
    res = {"step_index": None, "action": "CONFIG", "found": True, "valid_params": [], "issues": []}

    def issue(kind, key, detail, suggestion=None, value=""):
        res["issues"].append({"key": key, "kind": kind, "value": str(value), "resolved": "",
                              "suggestion": suggestion, "detail": detail})

    if not config.get("steps"):
        issue("no_steps", "steps", "CONFIG has no steps")
    st = config.get("structure")
    if not (isinstance(st, dict) and isinstance(st.get("project"), dict)):
        issue("missing_structure", "structure",
              'init_test_env needs structure.project, such as {"project": {"_rel": "{projdir}"}}')
    if container_dir:
        parent = None
        try:
            import apphelpers
            parent = apphelpers.load_parent(container_dir)
        except Exception:
            parent = None
        if parent and config.get("parent") != parent.get("name"):
            issue("parent_mismatch", "parent",
                  f"parent must equal the container's PARENT name {parent.get('name')!r}, or the file does not load",
                  parent.get("name"), config.get("parent"))
        if parent:
            for k in ("archtype", "platform"):
                if k in config and str(config[k]) != str(parent.get(k)):
                    issue("ignored_key", k,
                          f"{k} comes from the container's __testparent__.py, {parent.get(k)!r}; the testlist value "
                          f"{config[k]!r} is replaced at load. A step that takes {k}, such as vice.start_emu, "
                          f"can be given it as a param", value=config[k])
        fn = config.get("function")
        own = os.path.abspath(own_path) if own_path else None
        for p in sorted(glob.glob(os.path.join(container_dir, "__testlist__*.py"))):
            if own and os.path.abspath(p) == own:
                continue
            if fn and _config_function(p) == fn:
                issue("duplicate_function", "function",
                      f"function {fn!r} is already used by {os.path.basename(p)}; it must be unique in the container",
                      value=fn)
    return [res] if res["issues"] else []


def has_blocking_issues(results: list[dict]) -> bool:
    """True if any issue should block the clone proceeding."""
    BLOCKING = {"load_error", "unknown_action", "unknown_param",
                "hardcoded_srcpath", "unresolved_token", "doubled_segment", "format_breaks",
                "no_steps", "missing_structure", "parent_mismatch", "duplicate_function"}
    return any(
        iss["kind"] in BLOCKING
        for r in results
        for iss in r["issues"]
    )


def format_results_text(results: list[dict]) -> str:
    lines = []
    for r in results:
        where = "config" if r["step_index"] is None else f"step {r['step_index']} {r['action']}"
        if not r["issues"]:
            lines.append(f"  {where}: OK")
        else:
            for iss in r["issues"]:
                sug = f" → '{iss['suggestion']}'" if iss.get("suggestion") else ""
                lines.append(f"  {where}: [{iss['kind']}] {iss['key']}{sug} — {iss['detail']}")
    return "\n".join(lines)


def _load(dispatch_dir: str) -> dict:
    """Load dispatch functions via dispatchhelper (shared with testbuilder)."""
    import dispatchhelper
    raw = dispatchhelper.load_step_dispatch(dispatch_dir)
    return {
        name: func
        for name, func in raw.items()
        if getattr(func, "_is_teststep", False)
    }


def _sig_params(func) -> set:
    sig = inspect.signature(func)
    return {
        name for name, p in sig.parameters.items()
        if p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)
    }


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


def _suggest(bad: str, candidates) -> str | None:
    m = difflib.get_close_matches(bad, candidates, n=1, cutoff=0.55)
    return m[0] if m else None


def _suggest_full_path(bare_filename: str, vars_map: dict) -> str | None:
    """Bare-filename *_path/_dir/_file param -> "{key}" of a sibling whose resolved value is a full path ending in that filename, else None."""
    candidates = []
    for k, v in vars_map.items():
        if not isinstance(v, str) or not v:
            continue
        resolved_v = _resolve(v, vars_map)
        if TOKEN_RE.search(resolved_v):
            continue
        if "/" not in resolved_v:
            continue
        if resolved_v.endswith("/" + bare_filename) or resolved_v == bare_filename:
            candidates.append(k)

    if not candidates:
        return None

    candidates.sort(key=lambda k: len(_resolve(vars_map[k], vars_map)))
    return "{" + candidates[0] + "}"


def _err_result(detail: str) -> dict:
    return {
        "step_index": -1, "action": "", "found": False, "valid_params": [],
        "issues": [{"key": "", "kind": "load_error", "value": "", "resolved": "",
                    "suggestion": None, "detail": detail}],
    }