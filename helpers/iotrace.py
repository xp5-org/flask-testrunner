"""Opt-in fs/sqlite op counter (RUNNER_IOTRACE=1, read at import; otherwise install() is a no-op).
Wraps os/shutil/open/sqlite3 on paths under RUNNER_IOTRACE_PREFIXES (os.pathsep separated).
Counts calls, wall time, bytes per (op, call site, thread).
A single open() reading more than RUNNER_IOTRACE_MAX_READ_MB (default 500; 0 disables) raises OSError.

    iotrace.reset()                 # at run start
    iotrace.dump(path)              # at run end: writes JSON, returns top rows
"""
import builtins
import json
import os
import shutil
import sqlite3
import sys
import sysconfig
import threading
import time

ENABLED = os.environ.get("RUNNER_IOTRACE") == "1"


def _default_prefixes():
    import testsrcpaths
    app = os.environ.get("TESTRUNNERAPP_ROOT") or os.path.join(
        os.path.dirname(testsrcpaths.TESTSRC_BASE), "testrunnerapp")
    return [testsrcpaths.TESTSRC_BASE, os.path.abspath(app)]


_env_prefixes = os.environ.get("RUNNER_IOTRACE_PREFIXES")
PREFIXES = tuple(os.path.normcase(os.path.abspath(p)) for p in
                 (_env_prefixes.split(os.pathsep) if _env_prefixes is not None
                  else _default_prefixes()) if p)
MAX_READ = int(float(os.environ.get("RUNNER_IOTRACE_MAX_READ_MB", "500")) * (1 << 20))

_stdlib = tuple(os.path.normcase(p) for p in {
    sysconfig.get_paths().get("stdlib", ""), sysconfig.get_paths().get("platstdlib", "")} if p)
_here = os.path.normcase(os.path.abspath(__file__))

_lock = threading.Lock()
_stats = {}          # (op, site, thread) -> [count, seconds]
_tls = threading.local()
_installed = False
_t0 = time.time()


def _wanted(arg):
    if isinstance(arg, int):
        return False
    try:
        p = os.fspath(arg)
    except TypeError:
        return False
    if isinstance(p, bytes):
        p = os.fsdecode(p)
    if not PREFIXES:
        return True
    try:
        return os.path.normcase(os.path.abspath(p)).startswith(PREFIXES)
    except (ValueError, OSError):
        return False


def _site():
    f = sys._getframe(2)
    while f is not None:
        fn = os.path.normcase(f.f_code.co_filename)
        if fn != _here and not fn.startswith(_stdlib):
            return f"{os.path.basename(fn)}:{f.f_lineno}"
        f = f.f_back
    return "?"


def _wrap(mod, name, op=None):
    orig = getattr(mod, name)
    op = op or f"{mod.__name__.split('.')[-1]}.{name}"

    def wrapper(*a, **kw):
        if getattr(_tls, "busy", False) or not a or not _wanted(a[0]):
            return orig(*a, **kw)
        _tls.busy = True
        site = _site()
        t = time.perf_counter()
        try:
            return orig(*a, **kw)
        finally:
            dt = time.perf_counter() - t
            _tls.busy = False
            key = (op, site, threading.current_thread().name)
            with _lock:
                row = _stats.setdefault(key, [0, 0.0, 0])
                row[0] += 1
                row[1] += dt
    wrapper.__name__ = getattr(orig, "__name__", name)
    wrapper.__wrapped__ = orig
    setattr(mod, name, wrapper)


def _add_bytes(op, site, n):
    key = (op, site, threading.current_thread().name)
    with _lock:
        _stats.setdefault(key, [0, 0.0, 0])[2] += n


class _CountingFile:
    """File proxy: counts bytes moved, enforces MAX_READ."""

    def __init__(self, f, path, site, mode):
        object.__setattr__(self, "_f", f)
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_site", site)
        object.__setattr__(self, "_read", 0)
        object.__setattr__(self, "_op", "read_bytes" if "r" in mode and "+" not in mode
                           else "write_bytes")

    def _count(self, n):
        n = n if isinstance(n, int) else len(n)
        _add_bytes(self._op, self._site, n)
        object.__setattr__(self, "_read", self._read + n)
        if MAX_READ and self._read > MAX_READ:
            msg = (f"[iotrace] {self._site} moved {self._read >> 20} MiB through "
                   f"{self._path!r} (limit {MAX_READ >> 20} MiB) -- aborting runaway I/O")
            print(msg, flush=True)
            raise OSError(msg)

    def read(self, *a):
        d = self._f.read(*a)
        self._count(len(d))
        return d

    def readline(self, *a):
        d = self._f.readline(*a)
        self._count(len(d))
        return d

    def readinto(self, b):
        n = self._f.readinto(b)
        self._count(n or 0)
        return n

    def write(self, d):
        n = self._f.write(d)
        self._count(n if isinstance(n, int) else len(d))
        return n

    def __iter__(self):
        for line in self._f:
            self._count(len(line))
            yield line

    def __enter__(self):
        self._f.__enter__()
        return self

    def __exit__(self, *a):
        return self._f.__exit__(*a)

    def __getattr__(self, name):
        return getattr(self._f, name)


def _wrap_open():
    orig = builtins.open

    def traced_open(file, mode="r", *a, **kw):
        if getattr(_tls, "busy", False) or not _wanted(file):
            return orig(file, mode, *a, **kw)
        _tls.busy = True
        site = _site()
        t = time.perf_counter()
        try:
            f = orig(file, mode, *a, **kw)
        finally:
            dt = time.perf_counter() - t
            _tls.busy = False
            with _lock:
                row = _stats.setdefault(("open", site, threading.current_thread().name), [0, 0.0, 0])
                row[0] += 1
                row[1] += dt
        return _CountingFile(f, os.fspath(file), site, mode)

    traced_open.__wrapped__ = orig
    builtins.open = traced_open


def install():
    global _installed
    if not ENABLED or _installed:
        return
    _installed = True
    for n in ("stat", "lstat", "listdir", "scandir", "replace", "rename", "remove",
              "unlink", "chmod", "makedirs", "mkdir", "utime"):
        _wrap(os, n)
    for n in ("exists", "isfile", "isdir", "getsize", "getmtime"):
        _wrap(os.path, n)
    _wrap_open()
    for n in ("copyfile", "copy", "copy2", "copytree", "move", "rmtree"):
        _wrap(shutil, n)
    _wrap(sqlite3, "connect")


def reset():
    global _t0
    with _lock:
        _stats.clear()
    _t0 = time.time()


def snapshot(top=60):
    with _lock:
        rows = [{"op": k[0], "site": k[1], "thread": k[2], "count": v[0],
                 "seconds": round(v[1], 4), "bytes": v[2]} for k, v in _stats.items()]
    rows.sort(key=lambda r: (r["seconds"], r["count"]), reverse=True)
    by_op = {}
    for r in rows:
        o = by_op.setdefault(r["op"], [0, 0.0])
        o[0] += r["count"]
        o[1] += r["seconds"]
    return {
        "elapsed": round(time.time() - _t0, 2),
        "total_ops": sum(r["count"] for r in rows),
        "total_seconds": round(sum(r["seconds"] for r in rows), 3),
        "by_op": {k: {"count": v[0], "seconds": round(v[1], 3)}
                  for k, v in sorted(by_op.items(), key=lambda kv: -kv[1][1])},
        "top": rows[:top],
        "top_bytes": sorted((r for r in rows if r["bytes"]), key=lambda r: -r["bytes"])[:top],
    }


def dump(path):
    """Write the snapshot to `path` (JSON) and return it. Never raises."""
    if not ENABLED:
        return None
    snap = snapshot()
    try:
        _tls.busy = True
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[iotrace] could not write {path}: {e}")
    finally:
        _tls.busy = False
    return snap
