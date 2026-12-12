import sys, os
import re
import functools
import importlib.util
import os
import inspect
import threading
from markupsafe import escape, Markup
_step_counter = 0

testfile_registry = {}
registry_map = {}

# guards testfile_registry: reload_tests() writers and iterating readers hold it
registry_lock = threading.RLock()


import testsrcpaths


def parse_since(raw):
    """Epoch seconds from a ?since= value: epoch number, ISO 8601 (naive = host local time) or 20261119_101752.
    None when empty or unreadable. The compact form is tried first: float() takes "_" as a digit separator,
    so float("20261119_101752") is 20261119101752.0 and would match nothing."""
    import datetime as _dt
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", raw)
        if m:
            return _dt.datetime(*map(int, m.groups())).timestamp()
        if re.fullmatch(r"\d+(\.\d+)?", raw):
            return float(raw)
        return _dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
helperdir = testsrcpaths.PYHELPERS
TESTSRC_BASE = testsrcpaths.TESTSRC_BASE

TESTPARENT_FILE = "__testparent__.py"
REQUIRED_PARENT_KEYS = ("name", "archtype", "platform")

OPTIONAL_PARENT_KEYS = ("description", "batch_run_all", "batch_run_failed", "batch_run_tools", "view",
                        "build_tracker", "ab_testing", "tool_registry", "status_by_platform", "status_hide_unreported",
                        "host_arch_gating", "distributed_batch", "batch_presets",
                        "cascades", "build_slots", "slot_labels", "vm_registry", "demo_playlists", "ab_follow_latest",
                        "collapsed_sections", "shown_sections", "home_tiles", "home_cards",
                        "activity_thumbnails", "depends_on")
# "depends_on": [{"container": parent id, "slots": [...], "lanes": [...], "tools": [...]}] -- the parent containers
# this one takes builds and tool outputs from; see buildhelper.parse_dependencies.
# "activity_thumbnails": True shows the generated activity charts as thumbnails on the container page.
# "shown_sections": [section key, ...] -- the home-page row shows only the testlists in these
# container-page groups (see page_sections()); missing/empty = all. The container page is unaffected.

# Custom Batch Preview buttons beside the all-hosts one (distributed_batch):
# [{"label": "docker only", "archs": ["LINUX_VIRT"], "enabled": True}, ...]
MAX_BATCH_PRESETS = 2


# Home-page (index) row filter: PARENT["shown_sections"] picks which of a container's testlists get a
# button on its index row, by the container-page group each one is listed in. The container page
# itself always shows everything. Keys match test_detail.html's data-sec ids.
PAGE_SECTIONS = (
    ("tests-plain", "Tests"),
    ("services", "Services"),
    ("tools-build", "Build Tools"),
    ("tools-host", "Host Tools"),
    ("tools-test", "Test Tools"),
    ("tests-vm", "VM Configs (testlists)"),
    ("demos", "Play demo playlists (shown ones)"),
)


def page_sections(parent):
    """[{"key", "label"}] selectable for the index row: PAGE_SECTIONS plus one "rg:<name>" per PARENT run group
    (and "rg:" for vm_matrix tests in no group)."""
    out = [{"key": k, "label": l} for k, l in PAGE_SECTIONS]
    for name, g in run_groups(parent).items():
        out.append({"key": f"rg:{name}", "label": f"Run group: {g.get('label') or name}"})
    out.append({"key": "rg:", "label": "Run group: Tests (vm_matrix) in no group"})
    return out


def test_page_sections(info, parent, slug=None):
    """Container-page section keys a registry entry appears in (same split as test_detail.html):
    one test table/card group, plus its run-group table if it has a vm_matrix, plus "demos" if a
    shown demo playlist lists it (slug = its test id)."""
    info = info or {}
    if info.get("service"):
        keys = ["services"]
    elif info.get("is_tool"):
        keys = ["tools-build" if info.get("build_tool") else "tools-test" if info.get("tool_build") else "tools-host"]
    elif info.get("vm_config"):
        keys = ["tests-vm"]
    else:
        keys = ["tests-plain"]
        if info.get("vm_matrix"):
            keys.append("rg:" + (info.get("run_group") or ""))
    if slug:
        for pl in (parent or {}).get("demo_playlists") or []:
            if isinstance(pl, dict) and pl.get("shown", True) and slug in (pl.get("tests") or []):
                keys.append("demos")
                break
    return keys


def front_shown(info, parent, slug=None):
    """False when the container's PARENT shown_sections is set and lists none of this test's sections."""
    shown = (parent or {}).get("shown_sections") or []
    return not shown or any(k in shown for k in test_page_sections(info, parent, slug))


# Home-page tile mode, opt-in per container: PARENT["home_tiles"] = True draws the container's testlists
# on the index as a grid of small status squares instead of one button each, and only the testlists named
# by PARENT["home_cards"] keep a full pass/fail button. "home_cards" is a list of substrings matched against
# the testlist id; unset means DEFAULT_HOME_CARDS, the build and play release lists.
DEFAULT_HOME_CARDS = ("build_release", "build-release", "play_release", "play-release", "release_smoke")


def home_tiles(parent):
    return bool((parent or {}).get("home_tiles"))


def home_card(slug, parent):
    """True when a testlist keeps its pass/fail button on a tiled home-page row."""
    pats = [str(x).lower() for x in ((parent or {}).get("home_cards") or DEFAULT_HOME_CARDS)]
    s = str(slug or "").lower()
    return any(p and p in s for p in pats)


def run_groups(parent):
    """PARENT["run_groups"] as {name: group} in declared order; {} if none.
    A testlist joins one with CONFIG["run_group"]; without it, the group marked "default": True.
    Group: "label", "description", "batch" (default True; False excludes from Run Tests / Run Failed / RUN ALL), "watched" (default False; True: POST /runs with no host goes to the manager).
    """
    raw = (parent or {}).get("run_groups")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}


def run_group_of(config, parent):
    """(name, group dict) a testlist is in; ("", {}) if its container has no run groups. Raises ParentError for an unknown run_group."""
    groups = run_groups(parent)
    name = (config or {}).get("run_group") or ""
    if not groups:
        if name:
            raise ParentError(f"CONFIG run_group {name!r}, but the container's PARENT "
                              f"defines no 'run_groups'")
        return "", {}
    if not name:
        name = next((k for k, g in groups.items() if g.get("default")), "")
        return name, groups.get(name, {})
    if name not in groups:
        raise ParentError(f"CONFIG run_group {name!r} is not in this container's "
                          f"PARENT['run_groups'] (known: {', '.join(groups)})")
    return name, groups[name]


def batch_presets(parent):
    """Enabled batch presets [(index, preset)]; index is the one dist-preview's "preset" takes."""
    raw = (parent or {}).get("batch_presets")
    if not isinstance(raw, list):
        return []
    return [(n, p) for n, p in enumerate(raw[:MAX_BATCH_PRESETS])
            if isinstance(p, dict) and p.get("enabled", True) and p.get("archs")]

# container page layouts: cards | table
CONTAINER_VIEWS = ("cards", "table")
DEFAULT_CONTAINER_VIEW = "cards"

_parent_cache = {}


class ParentError(Exception):
    """A testlist's parent declaration is missing, malformed, or mismatched."""


def load_parent(dirpath):
    """PARENT dict from a directory's __testparent__.py; None if no stub."""
    path = os.path.join(dirpath, TESTPARENT_FILE)
    if path in _parent_cache:
        return _parent_cache[path]

    parent = None
    if os.path.exists(path):
        modname = "_testparent_%s" % abs(hash(path))
        try:
            spec = importlib.util.spec_from_file_location(modname, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            parent = getattr(mod, "PARENT", None)
        except Exception as e:
            raise ParentError(f"{path} failed to load: {e}")
        finally:
            sys.modules.pop(modname, None)

        if not isinstance(parent, dict):
            raise ParentError(f"{path} defines no PARENT dict")
        missing = [k for k in REQUIRED_PARENT_KEYS if not parent.get(k)]
        if missing:
            raise ParentError(f"{path} PARENT is missing {', '.join(missing)}")

    _parent_cache[path] = parent
    return parent


def parent_view(parent):
    """Container page layout from its PARENT stub; unset/unrecognised -> card view."""
    view = str((parent or {}).get("view") or "").strip().lower()
    return view if view in CONTAINER_VIEWS else DEFAULT_CONTAINER_VIEW


def resolve_parent(config, module_file):
    """Bind a testlist to the container declared in its own directory (child's parent name must equal the stub's)."""
    dirpath = os.path.dirname(os.path.abspath(module_file))
    parent = load_parent(dirpath)
    if parent is None:
        raise ParentError(
            f"{dirpath} has no {TESTPARENT_FILE}. Every testlist belongs to a "
            f"container; create the stub declaring this directory's name, "
            f"archtype and platform.")

    declared = config.get("parent")
    if not declared:
        raise ParentError(
            f"CONFIG has no 'parent'. Declare it as the container this test "
            f"belongs to: \"parent\": \"{parent['name']}\".")
    if declared != parent["name"]:
        raise ParentError(
            f"CONFIG parent {declared!r} does not match {dirpath}/"
            f"{TESTPARENT_FILE}, which declares {parent['name']!r}.")

    if not config.get("function"):
        raise ParentError(
            "CONFIG has no 'function'. It is this test's button label under "
            "its parent (e.g. build, run, dosbox, 86box).")
    return parent


_URL_RE = re.compile(r'(https?://[^\s<>"]+)')
_URL_TRAILING_PUNCT = '.,;:!?)]}\'"'


def _linkify_line(text):
    """Escape one line, http(s) URLs -> links; plain str."""
    parts = _URL_RE.split(text)
    html_parts = []
    for part in parts:
        if not _URL_RE.match(part):
            html_parts.append(str(escape(part)))
            continue
        url = part.rstrip(_URL_TRAILING_PUNCT)
        trailing = part[len(url):]
        html_parts.append(
            f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(url)}</a>'
            f'{escape(trailing)}'
        )
    return "".join(html_parts)


def linkify(text):
    """Escape text, http(s) URLs -> links (container descriptions)."""
    if not text:
        return Markup("")
    return Markup(_linkify_line(str(text)))


def render_description(text):
    """__testparent__.py description -> basic markdown: blank-line paragraphs, newline = line break, "- " bullet list; rest escaped, URLs linkified."""
    if not text:
        return Markup("")

    html_parts = []
    list_open = False
    para_lines = []

    def flush_para():
        if para_lines:
            html_parts.append(
                "<p>" + "<br>".join(_linkify_line(l) for l in para_lines) + "</p>"
            )
            para_lines.clear()

    for line in str(text).split("\n"):
        stripped = line.strip()
        if stripped.startswith("- "):
            flush_para()
            if not list_open:
                html_parts.append("<ul>")
                list_open = True
            html_parts.append(f"<li>{_linkify_line(stripped[2:])}</li>")
            continue
        if list_open:
            html_parts.append("</ul>")
            list_open = False
        if stripped == "":
            flush_para()
            continue
        para_lines.append(stripped)

    flush_para()
    if list_open:
        html_parts.append("</ul>")

    return Markup("".join(html_parts))


def safe_relpath(path, start=None):
    """os.path.relpath that never raises (falls back to the path on different Windows drives); forward slashes."""
    if start is None:
        start = TESTSRC_BASE
    try:
        rel = os.path.relpath(path, start)
    except ValueError:
        rel = os.path.abspath(path)
    return rel.replace(os.sep, "/")


def project_relpath(meta):
    """Directory of a registered testlist relative to /testsrc, e.g. {"__full_path__": "/testsrc/sourcedir/OWC_CLONETEST2/__testlist__..."} -> "sourcedir/OWC_CLONETEST2"; None if no __full_path__."""
    full_path = (meta or {}).get("__full_path__")
    if not full_path:
        return None
    return safe_relpath(os.path.dirname(full_path), TESTSRC_BASE)


def clear_registries():
    with registry_lock:
        for r in list(registry_map.values()):
            r[:] = []
        testfile_registry.clear()
        _parent_cache.clear()
        try:
            import stepplan
            stepplan.clear_plan_cache()
        except ImportError:
            pass


def _add_to_registry(registry, description, func):
    func.test_description = description
    if func not in registry:
        registry.append(func)
    return func


def _build_single_slot(config):
    """buildhelper.build_button_slot for the registry; None when buildhelper cannot load here."""
    if not config.get("build_tool"):
        return None
    try:
        import buildhelper
    except Exception:
        return None
    return buildhelper.build_button_slot(config)


def register_testfile(id, types, description=None, tags=None, system=None, platform=None,
                       batch_exclude=False, is_tool=False, build_tool=False,
                       avoid_manager=False, tool_build=False, tool_outputs=None,
                       vm_config=False, vm_id=None, vm_meta=None, vm_matrix=None,
                       run_group="", run_group_batch=True, watched=False, guest_hw_req=None,
                       release_node="", service=False, build_single_slot=None):
    def decorator(module):
        modname = module.__name__
        types_dict = {t: modname for t in types} if isinstance(types, list) else types

        with registry_lock:
            testfile_registry[modname] = {
                "id": id,
                "types": types_dict,
                "description": description,
                "tags": tags or [],
                "system": system,
                "platform": platform,
                "batch_exclude": bool(batch_exclude),
                # is_tool: build/deploy testlists, run via "Run Tools" only
                "is_tool": bool(is_tool),
                # build_tool (is_tool sub-kind): Build A/B slot input overrides; see buildhelper.py
                "build_tool": bool(build_tool),
                # build tool with one Build button: the slot it launches, "" = plain; None = Build <slot> per slot
                "build_single_slot": build_single_slot if build_tool else None,
                # tools avoid the manager host while other workers are live; a host pin wins
                "avoid_manager": bool(avoid_manager),
                # tool registry builds: tool_outputs tokens consumed by other testlists as {token}; see buildhelper.py
                "tool_build": bool(tool_build),
                "tool_outputs": sorted(tool_outputs) if isinstance(tool_outputs, dict) else [],
                # VM config testlist (vmconfig.py): consumers select via tags / vm_meta through vm_matrix
                "vm_config": bool(vm_config),
                "vm_id": vm_id if vm_config else None,
                "vm_meta": dict(vm_meta) if vm_config and isinstance(vm_meta, dict) else {},
                "vm_matrix": vm_matrix if isinstance(vm_matrix, dict) else None,
                # run group name (PARENT["run_groups"]), "" = none; "batch": False excludes from container batches
                "run_group": run_group or "",
                "run_group_batch": bool(run_group_batch),
                "watched": bool(watched),
                "guest_hw_req": guest_hw_req if isinstance(guest_hw_req, dict) else None,
                # release node the run drives, CONFIG["release_node"]; activity charts credit its test time there
                "release_node": release_node if isinstance(release_node, str) else "",
                # service testlist: deploys a long-running cluster service and leaves it up; see helpers/services.py
                "service": bool(service),
            }
        return module
    return decorator


def registry_warnings():
    """Provable identity collisions across the registry:
    - duplicate_parent: two directories declare the same container name+arch in __testparent__.py
    - duplicate_testtype: two files share testname+system+testtype
    """
    warnings = []
    by_container = {}
    with registry_lock:
        for modname, info in testfile_registry.items():
            path = project_relpath(info)
            if not path:
                continue
            by_container.setdefault((info["id"], info.get("system")), set()).add(path)
        for (name, system), paths in sorted(by_container.items(), key=lambda kv: str(kv[0])):
            if len(paths) > 1:
                warnings.append({
                    "kind": "duplicate_parent",
                    "testname": name,
                    "system": system,
                    "paths": sorted(paths),
                    "message": f"{name} declared by {len(paths)} directories: "
                               f"{', '.join(sorted(paths))}",
                })

        seen_variant = {}
        for modname, info in testfile_registry.items():
            for testtype in (info.get("types") or {}):
                key = (info["id"], info.get("system"), testtype)
                if key in seen_variant:
                    other = seen_variant[key]
                    warnings.append({
                        "kind": "duplicate_testtype",
                        "module": modname,
                        "conflicts_with": other,
                        "testname": info["id"],
                        "testtype": testtype,
                        "message": f"duplicate_testtype: {modname} "
                                   f"({project_relpath(info)}) and {other} both "
                                   f"use testtype '{testtype}' under "
                                   f"'{info['id']}', so their status history "
                                   f"collides. Give one a different CONFIG "
                                   f"\"function\".",
                    })
                else:
                    seen_variant[key] = modname

    return warnings


def register_test(test_type, desc):
    if test_type not in registry_map:
        registry_map[test_type] = []
    return lambda f: _add_to_registry(registry_map[test_type], desc, f)


def register_mytest(testtype, step_name):
    global _step_counter
    _step_counter += 1
    desc = f"{testtype} {_step_counter} - {step_name}"
    return register_test(testtype, desc)


def reset_step_counter():
    global _step_counter
    _step_counter = 0


def build_paths(tree, base_path, config, result=None):
    if result is None:
        result = {}

    rel_raw = tree.get("_rel", "")
    current_rel = rel_raw.format(**config)
    current_full_path = os.path.join(base_path, current_rel)

    for key, value in tree.items():
        if key == "_rel":
            continue
        
        if isinstance(value, dict):
            result[key] = os.path.join(current_full_path, value.get("_rel", "").format(**config))
            build_paths(value, current_full_path, config, result)
        else:
            formatted_val = value.format(**config)
            if key == "linker" and not formatted_val:
                formatted_val = config["projdir"] + "_linker.cfg"
            
            result[key] = os.path.join(current_full_path, formatted_val)

    return result


def init_test_env(config, module_name):
    parent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    
    from apphelpers import register_testfile

    paths = build_paths(config["structure"], config["projbasedir"], config)
    module = sys.modules[module_name]
    parent = resolve_parent(config, module.__file__)
    # archtype: __testparent__.py -> CONFIG (read by dispatch_functions via config.get("archtype"))
    config["archtype"] = parent["archtype"]
    group_name, group = run_group_of(config, parent)

    register_testfile(
        id=parent["name"],
        types=[config["function"]],
        # optional CONFIG key: description
        description=config.get("description"),
        # optional CONFIG key: tags (labels)
        tags=config.get("tags"),
        system=parent["archtype"].upper(),
        platform=parent["platform"],
        # manual-only: excluded from "run all" batching, still counted by "run failed"
        batch_exclude=config.get("batch_exclude", False) or group.get("batch") is False or bool(config.get("service")),
        is_tool=config.get("is_tool", False),
        build_tool=config.get("build_tool", False),
        avoid_manager=config.get("avoid_manager", False),
        tool_build=config.get("tool_build", False),
        tool_outputs=config.get("tool_outputs"),
        vm_config=config.get("vm_config", False),
        vm_id=config.get("vm_id"),
        vm_meta=config.get("vm_meta"),
        vm_matrix=config.get("vm_matrix"),
        run_group=group_name,
        run_group_batch=group.get("batch") is not False,
        watched=bool(config.get("watched", group.get("watched", False))),
        guest_hw_req=config.get("guest_hw_req"),
        release_node=config.get("release_node") or "",
        service=bool(config.get("service")),
        build_single_slot=_build_single_slot(config),
    )(module)
    reset_step_counter()
    return paths


def resolve_meta(data, context):
    if isinstance(data, str):
        try:
            resolved = data
            for _ in range(3):
                new_resolved = resolved.format(**context)
                if new_resolved == resolved:
                    break
                resolved = new_resolved
            return resolved
        except (KeyError, IndexError, ValueError):
            return data
    elif isinstance(data, list):
        return [resolve_meta(i, context) for i in data]
    elif isinstance(data, dict):
        return {k: resolve_meta(v, context) for k, v in data.items()}
    return data

def get_directory_state(base_path):
    files_found = []
    if not os.path.exists(base_path):
        return None
    
    for root, dirs, files in os.walk(base_path):
        for file in files:
            full_path = os.path.join(root, file)
            rel_path = os.path.relpath(full_path, base_path)
            files_found.append(rel_path)
    return files_found

def process_config(config_dict):
    resolved = resolve_meta(config_dict, config_dict)
    
    proj_path = os.path.join(resolved['projbasedir'], resolved['projdir'])
    
    print(f"Checking Path: {proj_path}")
    
    actual_files = get_directory_state(proj_path)
    
    return {
        "resolved_config": resolved,
        "actual_files": actual_files,
        "project_root": proj_path
    }


TESTLIST_MARKER = "__testlist__"
SEPARATOR = "."


def _kebab(text):
    """Slug form of a name; memoized for strings, container_id runs it over the whole registry per lookup."""
    if isinstance(text, str):
        return _kebab_str(text)
    return _kebab_uncached(text)


@functools.lru_cache(maxsize=16384)
def _kebab_str(text):
    return _kebab_uncached(text)


def _kebab_uncached(text):
    text = (text or "").strip().lower()
    text = re.sub(r"[\s_./]+", "-", text)
    text = re.sub(r"[^a-z0-9\-]", "", text)
    text = re.sub(r"-{2,}", "-", text)
    return text.strip("-")


def _split(modname):
    parts = modname.split(".")
    proj = parts[0] if len(parts) > 1 else ""
    leaf = parts[-1]
    if leaf.startswith(TESTLIST_MARKER):
        leaf = leaf[len(TESTLIST_MARKER):]
    return proj, leaf


def _candidates(modname):
    proj, leaf = _split(modname)
    if not proj:
        return [_kebab(leaf)]

    short = leaf
    prefix = proj.lower() + "_"
    if leaf.lower().startswith(prefix) and len(leaf) > len(prefix):
        short = leaf[len(prefix):]

    full = f"{_kebab(proj)}{SEPARATOR}{_kebab(leaf)}"
    if short == leaf:
        return [full]
    return [f"{_kebab(proj)}{SEPARATOR}{_kebab(short)}", full]


def build_index(modnames):
    modnames = sorted(modnames)
    wanted = {m: _candidates(m) for m in modnames}

    counts = {}
    for m in modnames:
        counts[wanted[m][0]] = counts.get(wanted[m][0], 0) + 1

    slug_to_mod, mod_to_slug = {}, {}
    for m in modnames:
        options = wanted[m]
        chosen = options[0] if counts[options[0]] == 1 else options[-1]
        base, n = chosen, 2
        while chosen in slug_to_mod:
            chosen = f"{base}-{n}"
            n += 1
        slug_to_mod[chosen] = m
        mod_to_slug[m] = chosen
    return slug_to_mod, mod_to_slug


def slug_for(modname, modnames):
    _, mod_to_slug = build_index(modnames)
    return mod_to_slug.get(modname, modname)


def resolve(test_id, modnames):
    modnames = list(modnames)
    if test_id in modnames:
        return test_id
    slug_to_mod, _ = build_index(modnames)
    return slug_to_mod.get(test_id)


def container_id(name, system):
    if isinstance(name, (str, type(None))) and isinstance(system, (str, type(None))):
        return _container_id_cached(name, system)
    return f"{_kebab(name)}--{_kebab(system)}"


@functools.lru_cache(maxsize=8192)
def _container_id_cached(name, system):
    return f"{_kebab(name)}--{_kebab(system)}"


def resolve_container(cid, registry):
    return sorted(m for m, info in registry.items()
                  if container_id(info.get("id"), info.get("system")) == cid)