
"""newprojecthelper.py: clone an existing testlist project into a new directory."""

import os
import ast
import shutil
import re
import json
import threading
import importlib.util

import apphelpers
from apphelpers import TESTPARENT_FILE


BASE_DIR  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# project helpers (qemuhelpers.py, dispatch_functions.py) loaded from TESTSRC_HELPERDIR as in app.py
import testsrcpaths
TESTSRC_HELPERDIR = testsrcpaths.PYHELPERS
TEMPLATES_DIR     = os.path.join(os.path.dirname(TESTSRC_HELPERDIR), "templates")


def _load_qemuhelpers():
    """Load the project's qemuhelpers.py fresh, or None if it isn't there."""
    helper_file = os.path.join(TESTSRC_HELPERDIR, "qemuhelpers.py")
    if not os.path.isfile(helper_file):
        return None
    spec = importlib.util.spec_from_file_location("qemuhelpers_newproj", helper_file)
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _as_bool(v):
    """Config value (often 'True'/'False' string) -> bool; mirrors dispatch_functions._as_bool."""
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _regenerable_disk_names(config):
    """Basenames of disk images the qemu dispatch steps rebuild every run (skipped when cloning).
    Returns {basename: (kind, template_or_None)}; kind: "overlay" | "flat" | "srcdisk".
    """
    if not config:
        return {}
    names = {}
    overlay = config.get("hdd1_overlay")
    if overlay and config.get("hdd1_template") and not _as_bool(config.get("hdd1_persist")):
        names[os.path.basename(overlay)] = ("overlay", config["hdd1_template"])
    elif config.get("hdd1_qcow") and not config.get("hdd1_template"):
        names[os.path.basename(config["hdd1_qcow"])] = ("flat", None)
    srcdisk = config.get("srcdisk_img")
    if srcdisk:
        names[os.path.basename(srcdisk)] = ("srcdisk", None)
    return names


def _rebuild_overlays(dest_dir_abs, regenerable):
    """Recreate fresh COW overlays in the destination backed shared template"""
    qh = None
    for name, (kind, template) in regenerable.items():
        if kind != "overlay":
            continue
        if qh is None:
            qh = _load_qemuhelpers()
        if qh is None or not hasattr(qh, "create_overlay_image"):
            continue
        template_path = template if os.sep in str(template) else os.path.join(TEMPLATES_DIR, template)
        qh.create_overlay_image(template_path, os.path.join(dest_dir_abs, name), overwrite=True)


def copybuildtest(src_dir, outputname, testlist_name=None, dest_dir=None,
                  repaired_config=None, src_file=None, **kwargs):
    """Clone a test project into dest_dir (or a derived path).
    src_dir: dir with the source __testlist__ file and src/
    outputname: new project slug (fallback dest folder name)
    testlist_name: output filename (default __testlist__{outputname}.py)
    dest_dir: absolute destination (derived from src_dir if None)
    repaired_config: full CONFIG from repair_config.repair_config; supplies steps and scalars instead of source file + kwargs regex pass
    src_file: the source testlist .py; without it a same-dir clone falls back to the first testlist in src_dir
    **kwargs: CONFIG key overrides (projdir, testname, ...), applied after repaired_config
    """
    if not os.path.isdir(src_dir):
        raise ValueError(f"Source directory does not exist: {src_dir}")

    if dest_dir is None:
        parts = src_dir.split(os.sep)
        try:
            platform_index = parts.index("sourcedir") + 1
            platform_name  = parts[platform_index]
            dest_dir = os.path.join(testsrcpaths.SOURCEDIR, platform_name, outputname)
        except (ValueError, IndexError):
            dest_dir = os.path.join(src_dir, "..", outputname)

    src_dir_abs  = os.path.abspath(src_dir)
    dest_dir_abs = os.path.abspath(dest_dir)

    final_testlist_name = (
        "{}.py".format(testlist_name) if testlist_name and not testlist_name.endswith(".py")
        else testlist_name or "__testlist__{}.py".format(outputname)
    )
    target_testlist_path = os.path.join(dest_dir_abs, final_testlist_name)

    if src_dir_abs == dest_dir_abs:
        source_testlist_path = (src_file if src_file and os.path.isfile(src_file)
                                else _find_testlist(src_dir_abs))
        if source_testlist_path:
            shutil.copy2(source_testlist_path, target_testlist_path)
            existing = _read_parent(src_dir_abs)
            if existing:
                kwargs["parent"] = existing["name"]
            _write_config(target_testlist_path, repaired_config, **kwargs)
        return dest_dir_abs, final_testlist_name

    os.makedirs(dest_dir_abs, exist_ok=True)

    regenerable = _regenerable_disk_names(repaired_config)
    for entry in os.listdir(src_dir_abs):
        if entry == "__pycache__":
            continue
        if entry.startswith("__testlist__") and entry.endswith(".py"):
            continue
        if entry == TESTPARENT_FILE:
            continue
        if entry in regenerable:
            continue
        s = os.path.join(src_dir_abs, entry)
        d = os.path.join(dest_dir_abs, entry)
        if os.path.isdir(s):
            copy_sourcedir(s, d)
        else:
            shutil.copy2(s, d)
    _rebuild_overlays(dest_dir_abs, regenerable)

    src_parent = _read_parent(src_dir_abs) or {}
    requested = kwargs.get("parent") or (repaired_config or {}).get("parent")
    new_parent_name = (requested
                       if requested and requested != src_parent.get("name")
                       else outputname)
    _write_parent(dest_dir_abs, {
        "name": new_parent_name,
        "archtype": src_parent.get("archtype", "unknown"),
        "platform": src_parent.get("platform", ""),
    })
    # reload_tests() only reads registered container dirs
    import projecthelper
    projecthelper.register_dir(dest_dir_abs)

    source_testlist_path = (src_file if src_file and os.path.isfile(src_file)
                            else _find_testlist(src_dir_abs))
    if source_testlist_path:
        shutil.copy2(source_testlist_path, target_testlist_path)
        if "projdir" not in kwargs:
            kwargs["projdir"] = os.path.basename(dest_dir_abs.rstrip("/"))
        kwargs["parent"] = new_parent_name
        _write_config(target_testlist_path, repaired_config, **kwargs)

    return dest_dir_abs, final_testlist_name


def copy_sourcedir(src_path, dst_path):
    if os.path.exists(dst_path):
        shutil.rmtree(dst_path)
    shutil.copytree(src_path, dst_path)


def _find_testlist(directory):
    for fname in os.listdir(directory):
        if fname.startswith("__testlist__") and fname.endswith(".py"):
            return os.path.join(directory, fname)
    return None


def _read_parent(directory):
    """This directory's PARENT dict, or None if it has no stub."""
    try:
        return apphelpers.load_parent(directory)
    except Exception:
        return None


def _write_parent(directory, parent):
    """Write a directory's __testparent__.py."""
    with open(os.path.join(directory, TESTPARENT_FILE), "w", encoding="utf-8") as fh:
        fh.write(
            '"""Parent container for this directory.\n\n'
            'The __testlist__*.py files here declare themselves children of it\n'
            'by name, and each contributes one button. Name/archtype/platform\n'
            'live here so every child agrees on them by construction.\n'
            '"""\n\n'
            "PARENT = {\n"
            f'    "name": {json.dumps(parent["name"])},\n'
            f'    "archtype": {json.dumps(parent["archtype"])},\n'
            f'    "platform": {json.dumps(parent["platform"])},\n'
            "}\n"
        )


def parent_literal_keys(directory):
    """PARENT keys in a directory's stub whose value is a plain literal -> (literal_keys, computed_keys); both empty if no stub.
    Computed keys are not rewritten (editor reports them read-only).
    """
    path = os.path.join(directory, TESTPARENT_FILE)
    if not os.path.exists(path):
        return set(), set()
    with open(path, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    parent = _find_config_dict(tree, "PARENT")
    if parent is None:
        return set(), set()

    literal, computed = set(), set()
    for k, v in zip(parent.keys, parent.values):
        if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
            continue
        try:
            ast.literal_eval(v)
        except (ValueError, SyntaxError):
            computed.add(k.value)
        else:
            literal.add(k.value)
    return literal, computed


def update_parent_in_file(directory, updates):
    """Rewrite keys of PARENT in a directory's __testparent__.py in place, leaving every other line untouched."""
    path = os.path.join(directory, TESTPARENT_FILE)
    if not os.path.exists(path):
        raise ValueError(f"{directory} has no {TESTPARENT_FILE}")

    _, computed = parent_literal_keys(directory)
    blocked = sorted(k for k in updates if k in computed)
    if blocked:
        raise ValueError(
            f"{', '.join(blocked)} is computed in {TESTPARENT_FILE} rather than "
            f"written as a literal; edit the file directly to change it.")

    update_config_in_file(path, updates, dict_name="PARENT")
    apphelpers._parent_cache.clear()


def _write_config(pyfile_path, repaired_config=None, **kwargs):
    """Write CONFIG changes to a testlist .py.
    repaired_config given: authoritative for all values incl. steps (brace-tracking rewriter), then kwargs on top.
    None: kwargs scalar overrides only (legacy).
    """
    if repaired_config is not None:
        updates = {k: v for k, v in repaired_config.items() if k != "structure"}
        updates.update({k: v for k, v in kwargs.items()
                        if k not in ("src_dir", "dest_dir", "testlist_name",
                                     "repaired_config", "outputname",
                                     "_repaired_steps")})
        update_config_in_file(pyfile_path, updates)
    else:
        _update_scalars_only(pyfile_path, kwargs)


def _find_config_dict(tree, dict_name="CONFIG"):
    """ast.Dict assigned to dict_name at module level, else None. Default CONFIG; PARENT has the same shape."""
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == dict_name for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            return node.value
    return None


# Serialises read-modify-write of testlist/parent files: overlapping PUTs (e.g. clicking a
# collapse arrow quickly) otherwise both truncate-and-write, leaving the old tail behind.
_REWRITE_LOCK = threading.Lock()


def _write_atomic(file_path, text):
    """Write via a temp file + os.replace so a reader (or a racing writer) never sees a torn file."""
    tmp = f"{file_path}.tmp{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, file_path)


def update_config_in_file(file_path, updates, dict_name="CONFIG"):
    """Rewrite CONFIG keys in a testlist .py, any JSON-serialisable value (steps lists, None).
    AST gives each top-level key's exact value span; missing keys are inserted before the closing brace.
    Result must parse back to a dict with all old keys plus the new ones, else ValueError and nothing is written.

    A testlist whose CONFIG is COMPUTED (CONFIG = build("kind", OVERRIDES), e.g. the css_ofdm_audiomodem mesh lists)
    has no literal CONFIG to rewrite.  If it has a literal OVERRIDES = {...} dict the edit goes there instead: only the
    top-level scalar keys whose value differs from the computed CONFIG are written; a change to anything structured
    (steps, group, tags, ...) is refused, because that lives in the template the file calls.
    """
    with _REWRITE_LOCK:
        if dict_name == "CONFIG" and _uses_overrides(file_path):
            _update_overrides(file_path, updates)
        else:
            _update_config_in_file(file_path, updates, dict_name)


OVERRIDES_NAME = "OVERRIDES"
_MISSING = object()


def _uses_overrides(file_path):
    """CONFIG is computed (no literal CONFIG dict) and the file has a literal OVERRIDES dict to take edits."""
    with open(file_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=file_path)
    return _find_config_dict(tree, "CONFIG") is None and _find_config_dict(tree, OVERRIDES_NAME) is not None


def _is_scalar(v):
    return v is None or isinstance(v, (str, int, float, bool))


def _same_value(a, b):
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def _update_overrides(file_path, updates):
    """Write the scalar keys of `updates` that differ from the computed CONFIG into the file's OVERRIDES dict."""
    import test_runner                       # lazy: avoids an import cycle at load time
    current = test_runner.load_config_from_path(file_path)
    if current is None:
        raise ValueError(f"CONFIG in {file_path} is computed and could not be evaluated, so the edit cannot be "
                         f"compared against it; nothing written")
    changed, refused = {}, []
    for k, v in updates.items():
        old = current.get(k, _MISSING)
        if old is not _MISSING and _same_value(old, v):
            continue
        if _is_scalar(v) and (old is _MISSING or _is_scalar(old)):
            changed[k] = v
        else:
            refused.append(k)
    if refused:
        raise ValueError(f"{os.path.basename(file_path)} builds its CONFIG from a template: only top-level scalar keys "
                         f"can be edited here (they are saved in {OVERRIDES_NAME}). Changed but not saveable: "
                         f"{sorted(refused)} -- edit the template the file calls, or Flatten it. Nothing written.")
    if changed:
        _update_config_in_file(file_path, changed, OVERRIDES_NAME)


def _update_config_in_file(file_path, updates, dict_name):
    with open(file_path, "r", encoding="utf-8") as f:
        src = f.read()
    lines = src.splitlines(keepends=True)
    line_start = [0]
    for line in lines:
        line_start.append(line_start[-1] + len(line))

    def offset(lineno, col):
        line = lines[lineno - 1]
        return line_start[lineno - 1] + len(line.encode("utf-8")[:col].decode("utf-8", "ignore"))

    def line_indent(lineno):
        return re.match(r"[ \t]*", lines[lineno - 1]).group(0)

    tree = ast.parse(src, filename=file_path)
    config = _find_config_dict(tree, dict_name)
    if config is None:
        raise ValueError(f"No top-level {dict_name} = {{...}} dict found in {file_path}")
    before = [k.value for k in config.keys if isinstance(k, ast.Constant)]

    edits = []   # (start, end, text), applied back to front
    present = set()
    for k, v in zip(config.keys, config.values):
        if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value in updates:
            present.add(k.value)
            text = _py_repr(updates[k.value], line_indent(k.lineno))
            edits.append((offset(v.lineno, v.col_offset), offset(v.end_lineno, v.end_col_offset), text))

    missing = [k for k in updates if k not in present]
    if missing:
        close = offset(config.end_lineno, config.end_col_offset) - 1   # the "}"
        indent = next((line_indent(k.lineno) for k in config.keys
                       if k is not None and not lines[k.lineno - 1][:k.col_offset].strip()), "    ")
        if config.values:
            last_end = offset(config.values[-1].end_lineno, config.values[-1].end_col_offset)
            if "," not in src[last_end:close]:
                edits.append((last_end, last_end, ","))
        added = "".join(f'{indent}"{k}": {_py_repr(updates[k], indent)},\n' for k in missing)
        brace_line = config.end_lineno
        if not lines[brace_line - 1][:config.end_col_offset - 1].strip():
            at = line_start[brace_line - 1]           # "}" on its own line
            edits.append((at, at, added))
        else:
            edits.append((close, close, "\n" + added))   # "...]}" style

    out = src
    for _, (start, end, text) in sorted(enumerate(edits), key=lambda e: (e[1][0], e[1][1], e[0]),
                                        reverse=True):
        out = out[:start] + text + out[end:]

    try:
        check = _find_config_dict(ast.parse(out, filename=file_path), dict_name)
    except SyntaxError as e:
        raise ValueError(f"not saved: the rewritten {os.path.basename(file_path)} "
                         f"would not parse ({e.msg}, line {e.lineno})") from e
    after = [k.value for k in check.keys if isinstance(k, ast.Constant)] if check else []
    if check is None or set(before) | set(updates) != set(after):
        raise ValueError(f"not saved: the rewritten {os.path.basename(file_path)} "
                         f"lost its {dict_name} keys")

    _write_atomic(file_path, out)


def _py_repr(val, base_indent="    "):
    """Value -> Python source syntax (structural, not json.dumps post-processing)."""
    def render(v, indent):
        pad = indent + "    "
        if isinstance(v, bool) or v is None:
            return repr(v)                      # True / False / None
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, str):
            return json.dumps(v)                # double-quoted, escaped
        if isinstance(v, dict):
            if not v:
                return "{}"
            items = [f'{pad}{json.dumps(str(k))}: {render(x, pad)}' for k, x in v.items()]
            return "{\n" + ",\n".join(items) + f"\n{indent}}}"
        if isinstance(v, (list, tuple)):
            if not v:
                return "[]"
            items = [f"{pad}{render(x, pad)}" for x in v]
            return "[\n" + ",\n".join(items) + f"\n{indent}]"
        return json.dumps(v)

    return render(val, base_indent)


def _update_scalars_only(pyfile_path, kwargs):
    """Legacy regex scalar updater (quoted string values only); fallback when no repaired_config."""
    with open(pyfile_path, "r", encoding="utf-8") as f:
        content = f.read()
    for key, new_val in kwargs.items():
        if new_val is not None and isinstance(new_val, str):
            pattern     = rf"(['\"]{{key}}['\"]\s*:\s*)(['\"].*?['\"])"
            replacement = rf'\1"{new_val}"'
            content     = re.sub(
                rf"(['\"{key}['\"]\s*:\s*)(['\"].*?['\"])",
                replacement, content
            )
    with open(pyfile_path, "w", encoding="utf-8") as f:
        f.write(content)