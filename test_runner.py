import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)
import os
import sys
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# per-host local bytecode cache, the same dir app.py sets; never the shared tree
import tempfile
sys.pycache_prefix = (os.environ.get("RUNNER_PYCACHE")
                      or os.path.join(tempfile.gettempdir(), "testrunner-pycache"))
import time
import re
import json
import shutil
import threading
import datetime
import glob
import importlib
from collections import defaultdict
from html import escape as html_escape
import reporthelper
import proccheck
import appstate
from appstate import progress_state
from dbhelper import db
import stepplan
import cascade
import grouphelper
import runsession
import drafthelper
import apphelpers
import dispatchhelper
import buildhelper
import projecthelper
import hostflags
import resultstore
import errorlog
import apphelpers as testid

import testsrcpaths
TESTSRC_HELPERDIR = testsrcpaths.PYHELPERS
TESTSRC_BASEDIR = testsrcpaths.TESTSRC_BASE + os.sep
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
import storagepaths
# OCR/screenshot output: COMPILE_LOGS_ROOT/<run_id>/ (shared with qemuhelpers.ocrlogdir)
COMPILE_LOGS_ROOT = os.path.join(testsrcpaths.TESTSRC_BASE, "compile_logs")
TESTSRC_ROOT = testsrcpaths.SOURCEDIR
# max directory depth below TESTSRC_ROOT to search for __testparent__.py
PROJECT_SCAN_MAX_DEPTH = 3

failed_loads = []
import importlib.util

root_parent = os.path.dirname(TESTSRC_ROOT)
if root_parent not in sys.path:
    sys.path.insert(0, root_parent)
    
context = {
    "sock": None,
    "abort": False
}

TESTLIST_PREFIXES = ("__testlist__")

# message line starting with this marker turns a passing step into WARN (cf. "ARTIFACT:" in reporthelper.py)
WARN_MARKER = "TESTRUNNER_WARN:"


def _has_warn_marker(text):
    if not text:
        return False
    return any(line.strip().startswith(WARN_MARKER) for line in text.splitlines())


class TestrunnerTimer:
    start_times = {}
    stop_times = {}

    @classmethod
    def set_start(cls, test_name, ts):
        cls.start_times[test_name] = ts

    @classmethod
    def set_stop(cls, test_name, ts):
        cls.stop_times[test_name] = ts

    @classmethod
    def get_start(cls, test_name):
        return cls.start_times.get(test_name)

    @classmethod
    def get_stop(cls, test_name):
        return cls.stop_times.get(test_name)


def load_testfile_from_path(fpath):
    global failed_loads
    rel = os.path.relpath(fpath, TESTSRC_ROOT)
    modname = os.path.splitext(rel)[0].replace(os.sep, ".")
    try:
        spec = importlib.util.spec_from_file_location(modname, fpath)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        print(f"IMPORT ERROR: {modname}: {e}")
        failed_loads.append({"module": modname, "error": str(e)})
        if modname in sys.modules:
            del sys.modules[modname]
        return None


def load_config_from_path(fpath):
    """Exec a testlist file in isolation -> its CONFIG dict, or None.
    Registry is snapshotted and restored around the exec.
    """
    if not fpath or not os.path.exists(fpath):
        return None

    modname = "_configprobe_%s" % abs(hash(fpath))
    with apphelpers.registry_lock:
        saved_registry = dict(apphelpers.testfile_registry)
        try:
            spec = importlib.util.spec_from_file_location(modname, fpath)
            if not (spec and spec.loader):
                return None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[modname] = mod
            spec.loader.exec_module(mod)
            cfg = getattr(mod, "CONFIG", None)
            return cfg if isinstance(cfg, dict) else None
        except Exception as e:
            print(f"[load_config_from_path] load error for {fpath}: {e}")
            return None
        finally:
            sys.modules.pop(modname, None)
            apphelpers.testfile_registry.clear()
            apphelpers.testfile_registry.update(saved_registry)


# last reload_tests() result: (signature, frozenset of module names, {path: (mtime_ns, size)}, racy paths).
# signature is the scan tuple other caches key on. Racy paths had an mtime too close to the scan to trust
# and are loaded again on the next reload, since a same-size rewrite in that window keeps the same stat.
_last_load = None
# a file whose mtime is within this many ns of the scan start is racy
_RACY_NS = 3_000_000_000


def _scan_testlists():
    """Registered container dirs -> ([(project_dir, [testlist fnames])], signature).
    Dirs come from the container registry (projecthelper; filled by POST /api/v1/containers/scan), so no sourcedir walk
    per call. With nothing registered yet, TESTSRC_ROOT is walked once and the registry seeded from it.
    signature = every .py file's (path, mtime, size) per project dir.
    """
    project_dirs = projecthelper.registered_dirs()
    if project_dirs is None:
        project_dirs, _orphans = projecthelper.find_container_dirs(TESTSRC_ROOT, PROJECT_SCAN_MAX_DEPTH)
        projecthelper.seed(project_dirs)
    # a registered dir that lost its stub (deleted, moved) is skipped until the next scan drops it
    project_dirs = sorted(d for d in project_dirs
                          if os.path.isfile(os.path.join(d, apphelpers.TESTPARENT_FILE)))
    return _scan_dirs(project_dirs)


def _scan_dirs(project_dirs):
    """Container dirs -> ([(project_dir, [fnames])], signature of their .py files)."""
    projects, signature = [], []
    for project_dir in project_dirs:
        try:
            entries = os.scandir(project_dir)
        except OSError:
            continue
        with entries:
            files = [e for e in entries if e.is_file(follow_symlinks=False)]
        for e in files:
            if e.name.endswith(".py"):
                try:
                    st = e.stat(follow_symlinks=False)
                    signature.append((e.path, st.st_mtime_ns, st.st_size))
                except OSError:
                    signature.append((e.path, None, None))
        projects.append((project_dir, sorted(e.name for e in files)))
    return projects, tuple(sorted(signature))


def ensure_loaded():
    """Reload unless the registry is the one the last reload built. No disk scan when it is."""
    with apphelpers.registry_lock:
        if _last_load is not None and _last_load[1] == frozenset(apphelpers.testfile_registry):
            return
    reload_tests()


def _expected_modules(projects):
    """{modname: abs path} of every testlist file in the scanned project dirs, first path wins per modname."""
    out = {}
    for project_dir, fnames in projects:
        for fname in fnames:
            if fname == "__init__.py" or not (fname.startswith(TESTLIST_PREFIXES) and fname.endswith(".py")):
                continue
            fpath = os.path.join(project_dir, fname)
            modname = os.path.relpath(fpath, TESTSRC_ROOT).replace(os.sep, ".")[:-3]
            out.setdefault(modname, os.path.abspath(fpath))
    return out


def _load_into_registry(modname, fpath):
    load_testfile_from_path(fpath)
    if modname in apphelpers.testfile_registry:
        apphelpers.testfile_registry[modname]["__full_path__"] = fpath


def reload_tests(force=False, local=False):
    """Bring testfile_registry up to date with disk.
    A worker linked to the manager takes the manager's registry snapshot instead (_fed_reload) and scans nothing;
    local=True or force=True always scans this host's view of the tree.
    Only the testlists that need it are exec'd again: a testlist whose own file changed, every testlist in a dir where
    any other .py changed, such as __testparent__.py or __testplan__.py, and a testlist missing from the registry.
    Entries whose file is gone are dropped. force=True rebuilds every testlist from scratch."""
    global failed_loads, _last_load, _fed_rev
    if not force and not local and _fed_reload():
        return
    scan_start = time.time_ns()
    projects, signature = _scan_testlists()
    files = {path: (mtime, size) for path, mtime, size in signature}
    racy = frozenset(path for path, (mtime, _size) in files.items()
                     if mtime is None or mtime >= scan_start - _RACY_NS)

    with apphelpers.registry_lock:
        registry = apphelpers.testfile_registry
        if (not force and _last_load is not None and not _last_load[3]
                and _last_load[0] == signature and _last_load[1] == frozenset(registry)):
            return

        if TESTSRC_ROOT not in sys.path:
            sys.path.insert(0, TESTSRC_ROOT)
        expected = _expected_modules(projects)

        if force or _last_load is None:
            failed_loads.clear()
            apphelpers.clear_registries()
            for modname, fpath in expected.items():
                _load_into_registry(modname, fpath)
        else:
            old_files = _last_load[2]
            changed = {p for p in old_files.keys() | files.keys() if old_files.get(p) != files.get(p)}
            changed |= _last_load[3]
            dirty_dirs = {os.path.dirname(p) for p in changed
                          if not os.path.basename(p).startswith(TESTLIST_PREFIXES)}
            failed = {f["module"] for f in failed_loads}
            reload_mods = {m for m, fpath in expected.items()
                           if fpath in changed or os.path.dirname(fpath) in dirty_dirs
                           or (m not in registry and m not in failed)}
            drop = (registry.keys() - expected.keys()) | reload_mods
            if changed or drop:
                apphelpers._parent_cache.clear()
                stepplan.clear_plan_cache()
            for modname in drop:
                registry.pop(modname, None)
            failed_loads[:] = [f for f in failed_loads if f["module"] not in drop]
            for modname in sorted(reload_mods):
                _load_into_registry(modname, expected[modname])

        _last_load = (signature, frozenset(registry), files, racy)
        _fed_rev = None


def _same_stat(a, b):
    """Stat pairs equal to the microsecond: an SMB client reports mtime in 100 ns steps, the manager's mount in ns."""
    if a is None or b is None or a[0] is None or b[0] is None:
        return a == b
    return a[0] // 1000 == b[0] // 1000 and a[1] == b[1]


def refresh_for_run(module_name):
    """Run start: bring the run's own container dir up to date from this host's disk, whatever the rest of the registry
    came from. The run's container key, its slot and build inputs, and the {tool} tokens its siblings declare all come
    from these entries, so a testlist or __testparent__.py edited a moment ago is what the run uses."""
    global _last_load
    with apphelpers.registry_lock:
        entry = apphelpers.testfile_registry.get(module_name) or {}
        load = _last_load
    fpath = entry.get("__full_path__")
    if not fpath or load is None:
        return
    project_dir = os.path.dirname(fpath)
    scan_start = time.time_ns()
    projects, signature = _scan_dirs([project_dir])
    files = {p: (m, s) for p, m, s in signature}
    racy = frozenset(p for p, (m, _s) in files.items() if m is None or m >= scan_start - _RACY_NS)
    with apphelpers.registry_lock:
        load = _last_load
        registry = apphelpers.testfile_registry
        old = {p: v for p, v in load[2].items() if os.path.dirname(p) == project_dir}
        changed = {p for p in old.keys() | files.keys() if not _same_stat(old.get(p), files.get(p))}
        changed |= {p for p in load[3] if os.path.dirname(p) == project_dir}
        expected = _expected_modules(projects)
        in_dir = {m for m, e in registry.items()
                  if e.get("__full_path__") and os.path.dirname(e["__full_path__"]) == project_dir}
        dir_dirty = any(not os.path.basename(p).startswith(TESTLIST_PREFIXES) for p in changed)
        failed = {f["module"] for f in failed_loads}
        reload_mods = {m for m, p in expected.items()
                       if dir_dirty or p in changed or (m not in registry and m not in failed)}
        drop = (in_dir - expected.keys()) | reload_mods
        if drop or changed:
            apphelpers._parent_cache.clear()
            stepplan.clear_plan_cache()
        for m in drop:
            registry.pop(m, None)
        failed_loads[:] = [f for f in failed_loads if f["module"] not in drop]
        for m in sorted(reload_mods):
            _load_into_registry(m, expected[m])
        merged = {p: v for p, v in load[2].items() if os.path.dirname(p) != project_dir}
        merged.update(files)
        _last_load = (tuple(sorted((p, m, s) for p, (m, s) in merged.items())), frozenset(registry), merged,
                      frozenset(p for p in load[3] if os.path.dirname(p) != project_dir) | racy)
    if reload_mods or drop:
        print(f"registry: run start reloaded {len(reload_mods)} testlist(s) in {_rel(project_dir)} from disk")


# ---------------------------------------------------------------- registry feed
# The manager serves its registry as plain data (GET /api/v1/registry/snapshot) and names its revision in every hub
# sync reply. A worker installs that snapshot instead of exec'ing ~1000 testlists over its NFS/SMB mount, and fetches
# again only when the revision changes. A run still execs its own testlist from disk (run_testfile).
# RUNNER_REGISTRY_FEED=0 turns the feed off on a host.

FEED_ON = os.environ.get("RUNNER_REGISTRY_FEED", "1") != "0"
FEED_TIMEOUT = 15        # seconds one snapshot fetch may take
REV_SCAN_EVERY = 5       # manager: seconds between the background rescans that keep registry_rev() current
_fed_rev = None          # revision of the installed snapshot; None once a local scan replaced it
_rev_cache = [None, None]            # [_last_load the revision was computed for, revision]
_rev_scan = {"at": 0.0, "busy": False}
_rev_lock = threading.Lock()
feed_state = {"last_take": None, "last_error": None}   # GET /api/v1/registry/feed


def _rel(path):
    """Absolute path under TESTSRC_ROOT -> "/"-separated relative path, the form a snapshot carries."""
    return os.path.relpath(path, TESTSRC_ROOT).replace(os.sep, "/")


def _local(rel):
    return os.path.join(TESTSRC_ROOT, *rel.split("/"))


def _rev_of(load):
    """(revision, entries with relative paths, relative signature) of the registry `load` describes."""
    import hashlib
    with apphelpers.registry_lock:
        entries = {m: dict(e, __full_path__=_rel(e["__full_path__"])) if e.get("__full_path__") else dict(e)
                   for m, e in apphelpers.testfile_registry.items()}
        failed = sorted(f["module"] for f in failed_loads)
    sig = [(_rel(p), m, s) for p, m, s in load[0]]
    blob = json.dumps([sig, entries, failed], sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16], entries, sig


def registry_rev():
    """Revision of this host's registry for hub sync replies; never blocks. A rescan runs in the background at most
    every REV_SCAN_EVERY seconds, so a testlist edit reaches workers a few seconds later. None until the first load."""
    now = time.monotonic()
    with _rev_lock:
        if not _rev_scan["busy"] and now - _rev_scan["at"] >= REV_SCAN_EVERY:
            _rev_scan.update(busy=True, at=now)
            threading.Thread(target=_rev_rescan, daemon=True, name="registry-rev").start()
        load = _last_load
        if load is None:
            return None
        if _rev_cache[0] is load:
            return _rev_cache[1]
    rev = _rev_of(load)[0]
    with _rev_lock:
        _rev_cache[:] = [load, rev]
    return rev


def _rev_rescan():
    try:
        reload_tests(local=True)
    except Exception as e:
        print(f"registry feed: rescan failed: {type(e).__name__}: {e}")
    finally:
        with _rev_lock:
            _rev_scan["busy"] = False


def registry_snapshot():
    """This host's registry as plain data with paths relative to TESTSRC_ROOT (GET /api/v1/registry/snapshot)."""
    reload_tests(local=True)
    load = _last_load
    rev, entries, sig = _rev_of(load)
    with _rev_lock:
        _rev_cache[:] = [load, rev]
    with apphelpers.registry_lock:
        failed = [dict(f) for f in failed_loads]
    return {"rev": rev, "entries": entries, "signature": sig,
            "racy": sorted(_rel(p) for p in load[3]), "failed": failed}


def _install_snapshot(snap):
    """Make a fetched snapshot this host's registry, with paths mapped onto this host's mount of the tree.
    _last_load is set from the manager's stat values, so a later local scan reloads whatever this host sees differently."""
    global _last_load, _fed_rev
    entries = {m: dict(e, __full_path__=_local(e["__full_path__"])) if e.get("__full_path__") else dict(e)
               for m, e in snap["entries"].items()}
    signature = tuple(sorted((_local(p), m, s) for p, m, s in snap["signature"]))
    files = {p: (m, s) for p, m, s in signature}
    with apphelpers.registry_lock:
        if TESTSRC_ROOT not in sys.path:
            sys.path.insert(0, TESTSRC_ROOT)
        apphelpers.clear_registries()
        apphelpers.testfile_registry.update(entries)
        failed_loads[:] = [dict(f) for f in snap.get("failed") or []]
        _last_load = (signature, frozenset(apphelpers.testfile_registry), files,
                      frozenset(_local(p) for p in snap.get("racy") or []))
        _fed_rev = snap["rev"]


def _fetch_snapshot(base):
    """GET <base>/api/v1/registry/snapshot -> snapshot dict, or None."""
    import gzip
    import urllib.request
    import authz
    req = urllib.request.Request(base.rstrip("/") + "/api/v1/registry/snapshot",
                                 headers=authz.internal_headers({"Accept-Encoding": "gzip"}))
    try:
        with urllib.request.urlopen(req, timeout=FEED_TIMEOUT) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        snap = json.loads(raw.decode("utf-8"))["data"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        feed_state["last_error"] = {"base": base, "error": f"{type(e).__name__}: {e}", "at": time.time()}
        print(f"registry feed: {base}: {type(e).__name__}: {e}")
        return None
    if not (isinstance(snap, dict) and snap.get("rev") and isinstance(snap.get("entries"), dict)
            and isinstance(snap.get("signature"), list)):
        print(f"registry feed: {base}: malformed snapshot")
        return None
    return snap


def _take_from(base, why):
    t0 = time.monotonic()
    snap = _fetch_snapshot(base)
    if snap is None:
        return False
    try:
        _install_snapshot(snap)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        print(f"registry feed: {base}: bad snapshot: {type(e).__name__}: {e}")
        return False
    secs = round(time.monotonic() - t0, 2)
    feed_state["last_take"] = {"base": base, "why": why, "seconds": secs, "at": time.time(),
                               "rev": snap["rev"], "testlists": len(snap["entries"])}
    print(f"registry feed: {len(snap['entries'])} testlists from {base} ({why}) in {secs:.1f}s, rev {snap['rev']}")
    return True


def _fed_reload():
    """Worker side of reload_tests(): True when the registry now matches the manager's revision, False to scan locally.
    Feeds only while this host is not the manager and its last hub sync is fresh and named a revision."""
    if not FEED_ON:
        return False
    import clusterhub
    client = clusterhub.CLIENT
    if clusterhub.HUB.active or not client.manager_host() or not client.base:
        return False
    rev, base = client.registry_rev, client.base
    if not rev:
        return False
    with apphelpers.registry_lock:
        if _fed_rev == rev and _last_load is not None and _last_load[1] == frozenset(apphelpers.testfile_registry):
            return True
    return _take_from(base, "revision changed")


def initial_load():
    """Startup load. A worker takes the snapshot from the manager named in the lease beacon, the one cluster file it
    reads anyway at join; the lease holder itself, or a host the manager does not answer, scans the tree."""
    if FEED_ON:
        try:
            import clusterhelper
            import clusterhub
            lease = clusterhelper._read(clusterhelper.LEASE_FILE) or {}
            if lease.get("host") and lease.get("expires", 0) > time.time() \
                    and hostflags._host_key(lease["host"]) != hostflags._host_key(clusterhelper.me()):
                for base in clusterhub.CLIENT._candidates(lease):
                    if _take_from(base, f"startup, manager {lease['host']}"):
                        return
        except Exception as e:
            print(f"registry feed: startup fetch failed: {type(e).__name__}: {e}")
    reload_tests(local=True)


def feed_status():
    """Where this host's registry came from: the manager's snapshot (fed) or its own scan."""
    import clusterhub
    with apphelpers.registry_lock:
        fed = _fed_rev is not None and _last_load is not None \
              and _last_load[1] == frozenset(apphelpers.testfile_registry)
        count = len(apphelpers.testfile_registry)
    return {"enabled": FEED_ON, "fed": fed, "fed_rev": _fed_rev, "manager_rev": clusterhub.CLIENT.registry_rev,
            "is_manager": clusterhub.HUB.active, "testlists": count, **feed_state}


# ---------------------------------------------------------------- handover digest
# The hub hashes a testlist's files the moment it hands the item to a node (not while it waits in the queue); the node
# hashes the same files on its own mount before step 0 and refuses the run when they still differ after DIGEST_WAIT.
# Files: the testlist itself plus every other .py in its container dir that is not a testlist (__testparent__.py,
# __testplan__.py, helper modules), the same set whose change makes reload_tests() reload the dir.

DIGEST_WAIT = 30         # seconds a node polls its mount for the manager's file contents before refusing
DIGEST_POLL = 1.0


def _digest_at(rel):
    """{"rel", "sha", "files": {name: sha}} of the testlist at `rel` (relative to TESTSRC_ROOT) on this host's mount."""
    import hashlib
    fpath = _local(rel)
    d, own = os.path.dirname(fpath), os.path.basename(fpath)
    names = {own}
    try:
        with os.scandir(d) as it:
            names |= {e.name for e in it if e.name.endswith(".py") and not e.name.startswith(TESTLIST_PREFIXES)
                      and e.is_file(follow_symlinks=False)}
    except OSError:
        pass
    files = {}
    for n in sorted(names):
        try:
            with open(os.path.join(d, n), "rb") as f:
                files[n] = hashlib.sha256(f.read()).hexdigest()[:16]
        except OSError:
            files[n] = "missing"
    whole = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {"rel": rel, "sha": whole, "files": files}


def testlist_digest(test_id):
    """Handover digest of a registered testlist (manager side), or None when it is not registered here."""
    with apphelpers.registry_lock:
        modname = testid.resolve(test_id, apphelpers.testfile_registry.keys()) or test_id
        fpath = (apphelpers.testfile_registry.get(modname) or {}).get("__full_path__")
    return _digest_at(_rel(fpath)) if fpath else None


def verify_digest(want, cap=DIGEST_WAIT, poll=DIGEST_POLL):
    """Node side: (True, None) once this host's files hash as the manager's did at handover, else (False, why)
    after `cap` seconds. A lagging NFS/SMB client cache usually catches up within a few seconds."""
    deadline = time.monotonic() + cap
    while True:
        got = _digest_at(want["rel"])
        if got["sha"] == want["sha"]:
            return True, None
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(poll, left))
    theirs = want.get("files") or {}
    diff = sorted(n for n in set(theirs) | set(got["files"]) if theirs.get(n) != got["files"].get(n))
    return False, (f"testlist files differ from the manager's at handover after {cap:g}s: "
                   f"{', '.join(diff) or want['rel']} in {os.path.dirname(want['rel'])}")


import clusterhub as _clusterhub
_clusterhub.REGISTRY_REV = registry_rev
_clusterhub.ITEM_DIGEST = testlist_digest


def run_registered_test(name, registry, context):
    for test_func in registry:
        if test_func.test_description == name:
            info = getattr(test_func, "test_info", "")
            try:
                if context.get("abort"):
                    return (name, "FAIL", "red", "Aborted due to previous failure", "", 0.00, info)

                print(f"Running {name}")
                start_time = time.time()
                result = test_func(context)
                duration = time.time() - start_time
                log_output = ""
                stdout_output = ""
                
                if isinstance(result, tuple):
                    success = result[0]
                    log_output = result[1]
                    stdout_output = result[2] if len(result) == 3 else ""
                else:
                    success = result

                if context.get("abort") is True:
                    status = "FAIL"
                    color = "red"
                else:
                    if success:
                        if _has_warn_marker(log_output):
                            status = "WARN"
                            color = "warn"
                        else:
                            status = "PASS"
                            color = "green"
                    else:
                        status = "FAIL"
                        color = "red"

            except Exception as e:
                status = "ERROR"
                log_output = str(e)
                stdout_output = ""
                color = "gray"
                duration = 0.00

            return (name, status, color, log_output, stdout_output, duration, info)

    return (name, "NOT FOUND", "gray", "No matching test found", "", 0.00, "")


def run_testfile(module_name, state=None, options=None):
    """Run one testlist. options (all optional), from POST /api/v1/runs: interactive, source (lkg|draft), mode, on_fault, suspend_timeout (minutes), suspend_timeout_action (see runsession.RunSession)."""
    global failed_loads
    failed_loads.clear()
    
    all_tests = []
    test_descriptions = []
    context = {"sock": None, "abort": False, "abort_sticky": False}
    appstate.live_context.publish(context, module_name)

    with apphelpers.registry_lock:
        meta = apphelpers.testfile_registry.get(module_name)
        if not meta:
            # a testlist added since the last reload; scan this host's tree, the manager's snapshot may predate it
            reload_tests(local=True)
            meta = apphelpers.testfile_registry.get(module_name)
        if not meta:
            print(f"ERROR: {module_name} not found in testfile_registry")
            if state:
                state.step, state.test_name = "Error", "No registry entry"
            return []

        full_path = meta.get("__full_path__")
        if not full_path:
            print(f"ERROR: no __full_path__ for {module_name}")
            return []

        # The step registries are cleared so a legacy testlist runs only its own functions. Every other
        # testfile_registry entry is put back afterwards: a registry holding only this module makes the next
        # page or API call do a full reload of every testlist under registry_lock, about 4 s with ~1000 testlists.
        saved_registry = dict(apphelpers.testfile_registry)
        apphelpers.clear_registries()
        mod = load_testfile_from_path(full_path)
        if module_name in apphelpers.testfile_registry:
            apphelpers.testfile_registry[module_name]["__full_path__"] = os.path.abspath(full_path)
            # the entry the exec just registered, not the one read before it: container key and tool flags match this file
            meta = apphelpers.testfile_registry[module_name]
        for other, entry in saved_registry.items():
            if other != module_name:
                apphelpers.testfile_registry.setdefault(other, entry)

    session = None
    container_key = testid.container_id(meta.get("id"), meta.get("system"))
    build_override = (options or {}).get("build_override")
    # "Build A"/"Build B" on a build_tool: slot input (buildhelper.set_build_input) merged onto CONFIG; result registered into the slot on pass
    build_input_slot = (options or {}).get("build_input_slot")
    # One cell of the container's cascade (cascade.py): CONFIG keys swapped
    # and steps skipped before anything else sees the config.
    cascade_cell = None
    build_attr = None
    if mod and hasattr(mod, "CONFIG") and "steps" in mod.CONFIG:
        config = mod.CONFIG
        try:
            config, cascade_cell = cascade.apply(config, cascade.parent_for(full_path),
                                                 (options or {}).get("cell"),
                                                 container_dir=os.path.dirname(os.path.abspath(full_path)))
        except (cascade.CascadeError, apphelpers.ParentError) as e:
            print(f"ERROR: {module_name}: {e}")
            if state:
                state.step, state.test_name = "Error", str(e)
            return []
        if (options or {}).get("group"):
            # distributed test group member (grouphelper.py): its CONFIG morph and {group_*} tokens
            try:
                config = grouphelper.apply_member(config, options["group"])
            except (ValueError, KeyError) as e:
                print(f"ERROR: {module_name}: group member: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
        if not build_input_slot:
            # a release list builds as PARENT["release_slot"], e.g. the combined slot, unless "Build <slot>"
            # picked one. A pinned build does not change that: the list builds its own 86Box
            build_input_slot = buildhelper.release_slot(container_key, config)
        if build_input_slot:
            all_inputs = buildhelper.get_build_inputs(container_key)
            try:
                stacked = buildhelper.apply_slot_stack(config, container_key, build_input_slot, all_inputs)
            except buildhelper.BuildError as e:
                print(f"ERROR: {module_name}: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
            config = stacked or buildhelper.apply_build_input(config, build_input_slot,
                                                              all_inputs.get(build_input_slot) or {})
        override_build = None
        if build_override:
            try:
                config, override_build = buildhelper.apply_override(config, build_override)
            except buildhelper.BuildError as e:
                print(f"ERROR: {module_name}: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
        dispatch = dispatchhelper.load_step_dispatch(testsrcpaths.PYHELPERS)
        try:
            plan = (stepplan.load_plan(os.path.dirname(os.path.abspath(full_path)))
                    if stepplan.has_references(config) else None)
            session = runsession.RunSession(
                run_id=getattr(state, "run_id", "") or module_name,
                module=module_name, full_path=full_path, config=config,
                raw_steps=config.get("steps") or [], plan=plan,
                dispatch=dispatch, context=context,
                interactive=bool((options or {}).get("interactive", True)),
                source=("lkg" if cascade_cell and not cascade.is_vm_matrix(config)
                        else (options or {}).get("source")
                        or ("draft" if (options or {}).get("interactive", True)
                            and drafthelper.is_active(full_path) else "lkg")),
                mode=(options or {}).get("mode"),
                on_fault=(options or {}).get("on_fault"),
                suspend_timeout=(options or {}).get("suspend_timeout"),
                suspend_timeout_action=(options or {}).get("suspend_timeout_action"),
                jitter=bool((options or {}).get("jitter")),
            )
        except (stepplan.PlanError, ValueError) as e:
            print(f"ERROR: {module_name}: {e}")
            if state:
                state.step, state.test_name = "Error", str(e)
            return []
        if cascade_cell and not cascade.is_vm_matrix(config):
            session.follows_draft = False
        if cascade.is_vm_matrix(config) and config.get("_vm_overrides"):
            print(f"[vmconfig] {module_name} cell {cascade_cell}: test box_cfg overrides "
                  f"{', '.join(config['_vm_overrides'])}")
        if override_build is not None:
            try:
                buildhelper.check_referenced(session.config, override_build, session.plan)
            except buildhelper.BuildError as e:
                print(f"ERROR: {module_name}: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
        # tool registry: bind {tool token}s to the newest registered output, else refuse
        declared = {n: m for m, info in apphelpers.testfile_registry.items()
                    if info.get("tool_build")
                    and testid.container_id(info.get("id"), info.get("system")) == container_key
                    for n in info.get("tool_outputs") or []}
        try:
            session.config, _tools_used = buildhelper.apply_tools(
                container_key, session.config, session.plan or session.raw_steps, declared)
        except buildhelper.BuildError as e:
            print(f"ERROR: {module_name}: {e}")
            if state:
                state.step, state.test_name = "Error", str(e)
            return []
        # build / tool runs write only inside their own container (projecthelper.outside_writes)
        if meta.get("is_tool") or meta.get("tool_build"):
            try:
                buildhelper.check_build_scope(os.path.dirname(os.path.abspath(full_path)),
                                              session.config)
            except buildhelper.BuildError as e:
                print(f"ERROR: {module_name}: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
        try:
            build_attr = buildhelper.attribute(container_key, session.config, build_override)
            if build_input_slot:
                build_attr = dict(build_attr or {}, slot=build_input_slot)
            # what the build the run uses needs on this host, from the build store, beside CONFIG["prereqs"];
            # a build or tool run makes its output rather than running it
            if build_attr and not (meta.get("is_tool") or meta.get("tool_build")):
                built = buildhelper.run_prereqs(build_attr)
                if built:
                    session.config = dict(session.config, _build_prereqs=built)
        except Exception as e:
            print(f"[buildhelper] attribution failed for {module_name}: {e}")
            errorlog.log("start", f"build attribution failed: {type(e).__name__}: {e}",
                         run_id=getattr(state, "run_id", None), test_id=module_name, level="warn",
                         batch_id=(options or {}).get("batch_id"))
        runsession.sessions.add(session)
    else:
        if build_override:
            print(f"ERROR: {module_name}: A/B build override needs a CONFIG-steps testlist")
            if state:
                state.step, state.test_name = "Error", "build override unsupported"
            return []
        for registry in apphelpers.registry_map.values():
            for f in registry:
                desc = getattr(f, "test_description", None)
                if desc and f not in all_tests:
                    all_tests.append(f)
                    test_descriptions.append(desc)

    config = mod.CONFIG if (mod and hasattr(mod, "CONFIG")) else {}
    if mod and hasattr(mod, "CONFIG"):
        if state:
            # container name: registry entry from __testparent__.py
            reg = apphelpers.testfile_registry.get(module_name) or meta or {}
            state.testid = reg.get("id", "")
            state.testtype = config.get("function", "")
            state.testname = module_name

    if session is not None:
        if not session.plan:
            print(f"FINISHED: No tests found after loading {module_name}")
            if state:
                state.step = "Done"
                state.test_name = "No tests found"
            return []
        print(f"Found {len(session.plan)} steps to run for {module_name}.")
        audit = None
        if (options or {}).get("audit"):
            # audit mode (pyhelpers/runaudit.py): observe what this run launches; off for normal runs
            import runaudit
            try:
                audit = runaudit.AuditSession(getattr(state, "run_id", "") or module_name, module_name).start()
            except runaudit.AuditBusy as e:
                print(f"ERROR: {module_name}: {e}")
                if state:
                    state.step, state.test_name = "Error", str(e)
                return []
        try:
            results = session.run()
        finally:
            if audit is not None:
                audit.stop()
    else:
        if not all_tests:
            print(f"FINISHED: No tests found after loading {module_name}")
            if state:
                state.step = "Done"
                state.test_name = "No tests found"
            return []
        print(f"Found {len(all_tests)} tests to run for {module_name}.")
        continue_on_failure = bool(config.get("continue_on_failure", False))
        results = run_tests(test_descriptions, all_tests, context, module_name, continue_on_failure)

    if state:
        state.step, state.step_name = "Finishing", "stopping recorders"
    for recorder in (context.get("_gif_recorders") or []):
        try:
            if recorder.running:
                ok, msg = recorder.stop(reason="testlist ended")
                print(f"[gifcapture] {msg}")
        except Exception as e:
            print(f"[gifcapture] failed to stop recorder: {type(e).__name__}: {e}")

    # abandon: no report / result.json / DB row, run files removed; stop keeps them
    if session is not None and session.stop_kind == "abandon":
        abandoned_id = getattr(state, "run_id", "") or ""
        if abandoned_id:
            shutil.rmtree(os.path.join(storagepaths.path("testlistruns"), abandoned_id), ignore_errors=True)
        print(f"[abandon] {module_name}: run discarded, no report written")
        if state:
            state.step = "Done"
            state.test_name = ""
        return results

    def get_start(name):
        ts = session.get_start(name) if session is not None else None
        if ts is None:
            ts = TestrunnerTimer.get_start(name)
        return ts if ts is not None else time.time()

    def get_stop(name):
        ts = session.get_stop(name) if session is not None else None
        if ts is None:
            ts = TestrunnerTimer.get_stop(name)
        if ts is not None:
            return ts
        dur = next((d for n, s, c, o, out, d, info in results if n == name), 0.0)
        return get_start(name) + dur

    total_suite_duration = round(sum(r[5] for r in results), 2)
    run_id = getattr(state, "run_id", "") or resultstore.new_run_id(module_name)
    subdir_path = os.path.join(storagepaths.path("testlistruns"), run_id)
    os.makedirs(subdir_path, exist_ok=True)
    if session is not None and locals().get("audit") is not None:
        try:
            _audit_status = "failed" if any((r[1] or "").upper() in ("FAIL", "ERROR") for r in results) else "passed"
            audit.write(os.path.join(subdir_path, "audit_manifest.json"), _audit_status)
            print(f"[audit] manifest written: {subdir_path}/audit_manifest.json ({_audit_status})")
        except Exception as e:
            print(f"[audit] could not write manifest: {type(e).__name__}: {e}")

    if state:
        state.step_name = "process cleanup check"
    _pc = proccheck.finish(run_id, module_name, subdir_path)
    if _pc and _pc["leftover"] and _pc["mode"] in ("warn", "task"):
        _pc_text = proccheck.summary(_pc)
        if _pc["mode"] == "task":
            _nid = proccheck.create_task_note(_pc, module_name, scope=container_key)
            _pc_text += f"\n\ntask note: /api/v1/notes/{_nid}" if _nid else "\n\ntask note could not be created"
        _pc_title = f"{len(_pc['leftover'])} process(es) left running"
        if session is not None:
            session._log_manual("process_cleanup", _pc_title, _pc_text, status="WARN")
        else:
            results.append((f"{len(results) + 1}_process_cleanup: {_pc_title} (manual)", "WARN", "warn",
                            _pc_text, "", 0.0, ""))

    slug = testid.slug_for(module_name, apphelpers.testfile_registry.keys())
    report_path = os.path.join(subdir_path, f"{slug}.html")

    if session is not None:
        try:
            import json
            with open(os.path.join(subdir_path, "session.json"), "w", encoding="utf-8") as f:
                json.dump(session.snapshot(), f, indent=2, default=str)
        except Exception as e:
            print(f"[session] could not write session.json: {e}")
    # reports/<run_id>/result.json -> report.sqlite via resultstore.ingest (local now; deferred: queue manager, options["defer_ingest"])
    passed = not any((r[1] or "").upper() in ("FAIL", "ERROR") for r in results)
    if state:
        state.step_name = "capturing build output"
    tool_builds = None
    if meta.get("is_tool") and passed and session is not None:
        try:
            tool_builds = {"variant": config.get("function", ""),
                           "slot": build_input_slot,
                           "captured": buildhelper.capture_from_run(module_name, session.config, container_key)}
        except Exception as e:
            print(f"[buildhelper] capturing build output failed for {module_name}: {e}")
            errorlog.log("ingest", f"capturing build output failed: {type(e).__name__}: {e}",
                         run_id=run_id, test_id=module_name, batch_id=(options or {}).get("batch_id"))
    tool_registry = None
    if meta.get("tool_build") and passed and session is not None:
        try:
            tool_registry = {"variant": config.get("function", ""),
                             "captured": buildhelper.capture_tools_from_run(module_name, session.config, container_key)}
        except Exception as e:
            print(f"[buildhelper] capturing tool output failed for {module_name}: {e}")
            errorlog.log("ingest", f"capturing tool output failed: {type(e).__name__}: {e}",
                         run_id=run_id, test_id=module_name, batch_id=(options or {}).get("batch_id"))
    # build objects linked via API (container + md5), not copied
    build_links = {c["orig_path"]: (container_key, c["md5"])
                   for grp in (tool_builds, tool_registry)
                   for c in ((grp or {}).get("captured") or [])}
    if state:
        state.step_name = "writing report"
    reporthelper.generate_report(
        results=results,
        report_path=report_path,
        report_dir=storagepaths.path("reports_scratch"),
        compile_logs_dir=(os.path.join(COMPILE_LOGS_ROOT, state.run_id)
                          if getattr(state, "run_id", "") else None),
        testlist_name=module_name,
        build_banner=((f"<p><strong>VM config {html_escape(cascade_cell)}</strong>"
                       f" ({html_escape((config.get('vm_config_info') or {}).get('function') or '')})"
                       + (f"; test box_cfg overrides {html_escape(', '.join(config.get('_vm_overrides') or []))}"
                          if config.get('_vm_overrides') else "") + "</p>"
                       if cascade_cell and cascade.is_vm_matrix(config) else
                       f"<p><strong>cell {html_escape(cascade_cell)}</strong> of cascade "
                       f"{html_escape(config.get('cascade', ''))}</p>" if cascade_cell else "")
                      + (buildhelper.report_banner_html(build_attr) or "")
                      + (f"<p>Ran on <strong>{html_escape(resultstore.host_tag())}</strong>"
                         + (f" &middot; {html_escape(hostflags.arch_type())}" if hostflags.arch_type() else "")
                         + (f" &middot; flags {html_escape(', '.join(hostflags.host_flags()))}" if hostflags.host_flags() else "")
                         + (f" &middot; drove release node <strong>{html_escape(config['release_node'])}</strong>"
                            if isinstance(config.get("release_node"), str) and config["release_node"] else "")
                         + "</p>")),
        build_links=build_links,
    )

    raw_types = meta.get("types", {})
    if isinstance(raw_types, dict):
        test_types = ", ".join(raw_types.keys())
    elif isinstance(raw_types, list):
        test_types = ", ".join(raw_types)
    else:
        test_types = str(raw_types)

    config_testparentname = meta.get("id") or module_name

    defer_ingest = bool((options or {}).get("defer_ingest"))
    # report metadata: REPORT_TAG k=v tags + A/B pin
    report_tags = reporthelper.collect_tags(results)
    if build_attr and build_attr.get("slot"):
        report_tags.setdefault("pin", build_attr["slot"])
    # cell (cascade or VM config) of this run
    if cascade_cell:
        report_tags.setdefault("cell", cascade_cell)
    # release node this run drove: the test time is spent there, not on the host that ran the steps
    if isinstance(config.get("release_node"), str) and config["release_node"]:
        report_tags.setdefault("release_node", config["release_node"])
    resultstore.write_result(run_id, {
        "test_id": module_name,
        "testparentname": config_testparentname,
        "test_types": test_types,
        # "/" separators on every host (URL path)
        "report_rel_path": os.path.relpath(report_path, os.path.dirname(subdir_path)).replace(os.sep, "/"),
        "total_duration": total_suite_duration,
        "results": [{"name": n, "status": st, "color": c, "output": o, "stdout": out,
                     "duration": d, "start_time": get_start(n), "stop_time": get_stop(n)}
                    for n, st, c, o, out, d, info in results],
        "container_key": container_key,
        "build_attr": build_attr,
        "tool_builds": tool_builds,
        "tool_registry": tool_registry,
        "cascade_cell": cascade_cell,
        "vm_config": config.get("vm_config_info") if cascade_cell else None,
        "tags": report_tags,
    }, defer=defer_ingest)
    if not defer_ingest:
        if state:
            state.step_name = "ingesting results"
        resultstore.ingest(run_id)

    if state:
        state.step = "Done"
        state.test_name = ""

    return results


def _pause_flag(v):
    """pause_on value (bool or hand-edited string) -> bool."""
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _live_emu_instances(context):
    """Context values that look like running emulator instances (duck-typed on .process)."""
    live = []
    for key, val in (context or {}).items():
        proc = getattr(val, "process", None)
        if proc is not None and proc.poll() is None:
            live.append(val)
    return live


def _run_pause_step(test_name, context, info=""):
    """pause_on step: wait until every launched emulator exits, then mark this and all later steps SKIPPED."""
    start = time.time()
    instances = _live_emu_instances(context)

    if not instances:
        msg = "pause_on step reached with no running instance to wait for -- skipping"
        print(f"[pause] {msg}")
        context["abort"] = True
        context["abort_sticky"] = True
        return (test_name, "SKIPPED", "gray", msg, "", time.time() - start, info)

    names = ", ".join(getattr(i, "name", "instance") for i in instances)
    print(f"[pause] waiting for you to close: {names}")
    progress_state.step_name = f"PAUSED -- close {names} to continue"

    heartbeat = time.time()
    while any(getattr(i, "process", None) and i.process.poll() is None for i in instances):
        time.sleep(1)
        if time.time() - heartbeat > 30:
            print(f"[pause] still waiting on: {names}")
            heartbeat = time.time()

    duration = time.time() - start
    msg = f"paused for manual review ({duration:.1f}s) -- resumed after {names} closed"
    print(f"[pause] {msg}")
    context["abort"] = True
    context["abort_sticky"] = True
    return (test_name, "SKIPPED", "gray", msg, "", duration, info)


TEARDOWN_ACTION = "run.terminate_all"
GIF_STOP_ACTION = "test_stop_gif_capture"


def run_tests(test_descriptions, registry, context, module_name, continue_on_failure=False):
    results = []
    seen_names = set()
    unique_tests = []

    for test_func in registry:
        if hasattr(test_func, "test_description"):
            test_name = test_func.test_description
            if test_name in test_descriptions and test_name not in seen_names:
                unique_tests.append(test_func)
                seen_names.add(test_name)


    total = len(unique_tests)
    if total == 0:
        progress_state.step = "0/0"
        progress_state.testname = ""
        progress_state.step_name = "No tests found"
        return []

    def _publish(entry):
        results.append(entry)
        progress_state.live_results.append(entry)

    progress_state.live_results = []
    for index, test_func in enumerate(unique_tests, start=1):
        test_name = getattr(test_func, "test_description", test_func.__name__)
        test_info = getattr(test_func, "test_info", "")
        progress_state.step = f"{index}/{total}"
        progress_state.step_name = test_name
        progress_state.testname = module_name
        progress_state.testid = progress_state.testid or test_name
        progress_state.testtype = progress_state.testtype or getattr(test_func, "testtype", "")

        if context.get("abort"):
            if dispatchhelper.canonical(getattr(test_func, "action", None)) == TEARDOWN_ACTION and not context.get("abort_sticky"):
                context["abort"] = False
                result = run_registered_test(test_name, [test_func], context)
                context["abort"] = True
                if result:
                    _publish(result)
                continue

            if getattr(test_func, "action", None) == GIF_STOP_ACTION:
                context["abort"] = False
                result = run_registered_test(test_name, [test_func], context)
                context["abort"] = True
                if result:
                    _publish(result)
                continue

            _publish((test_name, "SKIPPED", "gray", "Skipped", "", 0.00, test_info))
            continue

        if getattr(test_func, "pause_on", False):
            _publish(_run_pause_step(test_name, context, test_info))
            continue

        result = run_registered_test(test_name, [test_func], context)
        if result:
            _publish(result)

        if continue_on_failure and context.get("abort") and not context.get("abort_sticky"):
            context["abort"] = False

    # The run stays active through run_testfile's wrap-up; _execute sets "Done" when it ends.
    progress_state.step = "Finishing"
    progress_state.step_name = ""
    return results
