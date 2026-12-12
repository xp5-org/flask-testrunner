"""Where testrunnerapp writes: one resolver for every write location, read from storage_paths.json at call time.

storage_paths.json, at the app root or at env TESTRUNNERAPP_STORAGE_FILE, holds
  {"paths": {key: path}, "hosts": {hostname: {key: path}}, "history": [...]}.
A relative path is taken from the app root of the host reading it, so one shared file serves hosts that mount the
share at different places; "hosts" overrides a key for one host. A key the file does not name uses its default,
or its legacy place while only that one exists, so an install that was never moved keeps working unchanged.
Live keys are re-read on every call, so a move takes effect cluster-wide without a restart; restart keys are read
once at import. Moves are storagemove.py.
"""
import json
import os
import socket
import threading
import time

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.environ.get("TESTRUNNERAPP_STORAGE_FILE") or os.path.join(APP_ROOT, "storage_paths.json")

# key -> kind file | sqlite | dir, default and legacy places relative to APP_ROOT, live = applies without restart
KEYS = {
    "report_db": {"label": "Report database", "kind": "sqlite", "live": True,
                  "default": "reports/report.sqlite", "legacy": "report.sqlite",
                  "desc": "report.sqlite: every run's steps, builds, containers and projects."},
    "archive_db": {"label": "Archive database", "kind": "sqlite", "live": True,
                   "default": "reports/archive.db", "legacy": "archive.db",
                   "desc": "archive.db: archived report rows."},
    "testlistruns": {"label": "Testlist run reports", "kind": "dir", "live": True,
                     "default": "reports/testlistruns", "legacy": "reports",
                     "desc": "One folder per run: HTML report, screenshots, result.json, audit files."},
    "testlistrun_archives": {"label": "Archived run reports", "kind": "dir", "live": True,
                             "default": "reports/testlistrun_archives", "legacy": "reports_archive",
                             "desc": "Run folders moved here by Archive reports."},
    "reports_scratch": {"label": "Reports scratch", "kind": "dir", "live": True,
                        "default": "reports", "legacy": None,
                        "desc": "Live instance captures, activity charts, launch scripts, output with no run."},
    "cluster": {"label": "Cluster state", "kind": "dir", "live": False,
                "default": "cluster", "legacy": None,
                "desc": "Leases, queue, heartbeats, settings, notes. Every host must see the same folder; "
                        "applies when every runner restarts."},
    "build_store": {"label": "Build store", "kind": "dir", "live": False,
                    "default": "../testsrc/build_store", "legacy": None, "env": "BUILD_STORE",
                    "desc": "Snapshots of registered builds and tool outputs. Applies when every runner restarts."},
}

# folders and files under the legacy run-report root that are not run folders
RESERVED_IN_REPORTS = {"live", "_activity", "testlistruns", "testlistrun_archives"}

# in-process {key: absolute path} that wins over everything; selftests patch it with mock.patch.dict
_overrides = {}

_lock = threading.Lock()
_cache = {"stamp": None, "data": None, "checked": 0.0}
_RECHECK_S = 2.0


def hostname():
    return socket.gethostname().split(".")[0] if os.name == "nt" else socket.gethostname()


def _read():
    """The config file, re-stat'ed at most every 2 s."""
    now = time.monotonic()
    with _lock:
        if _cache["data"] is not None and now - _cache["checked"] < _RECHECK_S:
            return _cache["data"]
        try:
            st = os.stat(CONFIG_FILE)
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp != _cache["stamp"] or _cache["data"] is None:
            data = {}
            if stamp is not None:
                try:
                    with open(CONFIG_FILE, encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    data = _cache["data"] or {}
            _cache.update(stamp=stamp, data=data if isinstance(data, dict) else {})
        _cache["checked"] = now
        return _cache["data"]


def invalidate():
    with _lock:
        _cache.update(stamp=None, data=None, checked=0.0)


def absolute(p):
    """A configured path made absolute against this host's app root."""
    p = os.path.expanduser(str(p))
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(APP_ROOT, p))


def configured(key, host=None):
    """(raw path, source) the file sets for key on host, or (None, None)."""
    data = _read()
    h = (data.get("hosts") or {}).get(host or hostname()) or {}
    if h.get(key):
        return h[key], "host"
    p = (data.get("paths") or {}).get(key)
    return (p, "file") if p else (None, None)


def _exists(key, p):
    return os.path.isfile(p) if KEYS[key]["kind"] != "dir" else os.path.isdir(p)


def resolve(key, host=None):
    """(absolute path, source) for key: host override, file, env, default, or legacy while only legacy exists."""
    spec = KEYS[key]
    if _overrides.get(key):
        return _overrides[key], "override"
    raw, src = configured(key, host)
    if raw:
        return absolute(raw), src
    if spec.get("env") and os.environ.get(spec["env"]):
        return absolute(os.environ[spec["env"]]), "env"
    default = absolute(spec["default"])
    if spec.get("legacy"):
        legacy = absolute(spec["legacy"])
        if key == "testlistruns":
            # the legacy root is the reports folder itself: default once the subfolder exists
            if not os.path.isdir(default) and os.path.isdir(legacy):
                return legacy, "legacy"
        elif not _exists(key, default) and _exists(key, legacy):
            return legacy, "legacy"
    return default, "default"


def path(key):
    """Absolute path of a write location on this host."""
    return resolve(key)[0]


def legacy_path(key):
    spec = KEYS[key]
    return absolute(spec["legacy"]) if spec.get("legacy") else None


def run_dir(run_id, must_exist=False):
    """A run's report folder; an existing one at the legacy root is found too, for runs written before a move."""
    p = os.path.join(path("testlistruns"), run_id)
    if os.path.isdir(p):
        return p
    if run_id and os.path.basename(run_id) not in RESERVED_IN_REPORTS:
        for alt in (legacy_path("testlistruns"), path("reports_scratch")):
            q = os.path.join(alt, run_id) if alt else None
            if q and os.path.isdir(q):
                return q
    return None if must_exist else p


def report_file(rel):
    """A file under the run reports by its path relative to them, with the same legacy fallback; None if missing."""
    rel = rel.replace("\\", "/").lstrip("/")
    for root in (path("testlistruns"), legacy_path("testlistruns"), path("reports_scratch")):
        if not root:
            continue
        full = os.path.realpath(os.path.join(root, rel))
        if full.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(full):
            return full
    return None


def save(paths=None, hosts=None, note=None):
    """Merge {key: path or None} into the file, atomically; None drops the key back to its default."""
    for k in list(paths or {}) + [k for h in (hosts or {}).values() for k in h]:
        if k not in KEYS:
            raise ValueError(f"unknown storage key {k!r}; keys: {', '.join(KEYS)}")
    with _lock:
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except ValueError as e:
            raise ValueError(f"{CONFIG_FILE} is not valid JSON, fix it by hand first: {e}")
        cur = data.setdefault("paths", {})
        for k, v in (paths or {}).items():
            if v:
                cur[k] = str(v)
            else:
                cur.pop(k, None)
        for h, kv in (hosts or {}).items():
            hk = data.setdefault("hosts", {}).setdefault(h, {})
            for k, v in kv.items():
                if v:
                    hk[k] = str(v)
                else:
                    hk.pop(k, None)
            if not hk:
                data["hosts"].pop(h, None)
        if note:
            data.setdefault("history", []).append({"at": time.time(), "host": hostname(), **note})
            data["history"] = data["history"][-50:]
        tmp = f"{CONFIG_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_FILE)
    invalidate()
    return data


def state():
    """Every key with its path on this host, source, kind and whether it is there."""
    data = _read()
    out = []
    for k, spec in KEYS.items():
        p, src = resolve(k)
        out.append({"key": k, "label": spec["label"], "desc": spec["desc"], "kind": spec["kind"],
                    "live": spec["live"], "path": p, "source": src, "configured": configured(k)[0],
                    "default": absolute(spec["default"]), "legacy": legacy_path(k),
                    "exists": os.path.exists(p),
                    "in_use": (_boot_paths.get(k) if not spec["live"] else p)})
    return {"host": hostname(), "app_root": APP_ROOT, "config_file": CONFIG_FILE,
            "hosts": data.get("hosts") or {}, "history": (data.get("history") or [])[-10:], "keys": out}


# restart keys: what this process read at import, so the page can show a pending change
_boot_paths = {k: path(k) for k, s in KEYS.items() if not s["live"]}
