"""Check a filesystem for a write location and move a location's data there; nothing is ever deleted.

check(key, target): can this host write there, with room, working sqlite locks, a read-write mount.
move(key, target):  copy, verify the copy, switch storage_paths.json, rename the old copy to <old>.moved_<stamp>.
  sqlite  sqlite backup API into <target>.moving, integrity_check and per-table row counts, then rename into place.
  dir     another filesystem: copy the tree to <target>.moving_<stamp>, compare every file's size and sha256,
          rename into place. Same filesystem: rename, which moves without copying; for the run reports, whose old
          root is the reports folder that holds the new one, each run folder is renamed into it.
Live keys only, on the manager, with no result waiting to merge and the hub frozen for the move. Runs may be in
flight: their run folders stay where they are and a later sweep moves them, and the old path of a moved database or
folder becomes a symlink to the new one, so a host still on old code keeps using the same data. Restart keys, cluster
and build_store, take a new path at the next restart and have no data move here.

CLI: python3 helpers/storagemove.py check KEY PATH | move KEY PATH [--verify size] [--offline] | defaults [--offline]
--offline skips the cluster checks, for when no runner is up.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import storagepaths  # noqa: E402

PROBE_BYTES = 1 << 20
SIZE_SCAN_S = 20.0


class MoveError(Exception):
    pass


# ---------------------------------------------------------------- filesystem facts

def _nearest_existing(p):
    p = os.path.abspath(p)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def _mount_of(p):
    """(mount point, fstype, options) from /proc/mounts for the filesystem holding p; Nones off Linux."""
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            rows = [ln.split() for ln in f]
    except OSError:
        return None, None, None
    real = os.path.realpath(p)
    best = None
    for r in rows:
        if len(r) < 4:
            continue
        mp = r[1].replace("\\040", " ")
        if real == mp or real.startswith(mp.rstrip("/") + "/"):
            if best is None or len(mp) > len(best[0]):
                best = (mp, r[2], r[3].split(","))
    return best or (None, None, None)


def _dev(p):
    try:
        return os.stat(_nearest_existing(p)).st_dev
    except OSError:
        return None


def size_of(p, budget_s=None):
    """(bytes, files, complete) under p; stops at budget_s seconds with complete False."""
    if os.path.isfile(p):
        return os.path.getsize(p), 1, True
    total = files = 0
    t0 = time.monotonic()
    stack = [p]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        try:
                            total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
                        files += 1
        except OSError:
            continue
        if budget_s and time.monotonic() - t0 > budget_s:
            return total, files, False
    return total, files, True


def _sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------- check

def _row(name, ok, detail):
    return {"check": name, "ok": ok, "detail": detail}


def _source_items(key, src):
    """What a move of key from src would carry: the run folders for the nested reports case, else src itself."""
    if key == "testlistruns" and os.path.isdir(src) and _is_legacy_reports_root(key, src):
        return [os.path.join(src, n) for n in sorted(os.listdir(src))
                if n not in storagepaths.RESERVED_IN_REPORTS and ".moved_" not in n and ".moving" not in n
                and not n.startswith(".") and os.path.isdir(os.path.join(src, n))]
    return [src] if os.path.exists(src) else []


def _is_legacy_reports_root(key, src):
    return key == "testlistruns" and os.path.normpath(src) == os.path.normpath(storagepaths.path("reports_scratch"))


def check(key, target, scan_budget_s=SIZE_SCAN_S):
    """Checks for target as key's new place on this host: {"ok", "rows": [{"check", "ok", "detail"}], facts}.
    ok None in a row is a note, not a failure."""
    if key not in storagepaths.KEYS:
        raise MoveError(f"unknown key {key!r}; keys: {', '.join(storagepaths.KEYS)}")
    spec = storagepaths.KEYS[key]
    target = storagepaths.absolute(target)
    src = storagepaths.path(key)
    rows = []
    base = _nearest_existing(os.path.dirname(target) if spec["kind"] != "dir" else target)
    rows.append(_row("location", True, f"{target}; nearest existing folder {base}"))
    same = os.path.normpath(target) == os.path.normpath(src)
    sweep = same and key == "testlistruns" and bool(sweep_items())
    if sweep:
        src = storagepaths.legacy_path("testlistruns")
        rows.append(_row("sweep", None, f"{len(sweep_items())} run folders are still at {src}; they move into {target}"))
    elif same:
        rows.append(_row("not the current place", False, f"{key} already uses {src}"))

    mp, fstype, opts = _mount_of(base)
    if mp:
        ro = "ro" in (opts or [])
        rows.append(_row("mounted read-write", not ro, f"{mp} {fstype} {'ro' if ro else 'rw'}"))
        if fstype in ("vfat", "exfat", "msdos"):
            rows.append(_row("filesystem", None, f"{fstype}: no unix permissions, 4 GiB file limit on vfat"))
    else:
        rows.append(_row("mounted read-write", None, "no /proc/mounts on this host"))

    # write probe: write, fsync, rename, read back, then remove only the probe files it made
    probe_dir = os.path.join(base, f".storagecheck_{storagepaths.hostname()}_{os.getpid()}")
    made_target = False
    try:
        os.makedirs(probe_dir)
        data = os.urandom(PROBE_BYTES)
        a, b = os.path.join(probe_dir, "a"), os.path.join(probe_dir, "b")
        t0 = time.monotonic()
        with open(a, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.rename(a, b)
        with open(b, "rb") as f:
            back = f.read()
        ms = (time.monotonic() - t0) * 1000
        rows.append(_row("write, fsync, rename, read back", back == data,
                         f"1 MiB in {ms:.0f} ms" if back == data else "read back differs"))
        if spec["kind"] == "sqlite":
            dbp = os.path.join(probe_dir, "probe.sqlite")
            c = sqlite3.connect(dbp, timeout=5)
            try:
                c.execute("BEGIN IMMEDIATE")
                c.execute("CREATE TABLE t (v TEXT)")
                c.execute("INSERT INTO t VALUES ('x')")
                c.commit()
                c2 = sqlite3.connect(dbp, timeout=5)
                n = c2.execute("SELECT count(*) FROM t").fetchone()[0]
                c2.close()
                rows.append(_row("sqlite locking", n == 1, "BEGIN IMMEDIATE, commit, second reader"))
            finally:
                c.close()
    except OSError as e:
        rows.append(_row("write, fsync, rename, read back", False, f"{type(e).__name__}: {e}"))
    except sqlite3.Error as e:
        rows.append(_row("sqlite locking", False, f"{type(e).__name__}: {e}"))
    finally:
        for n in ("a", "b", "probe.sqlite", "probe.sqlite-journal"):
            try:
                os.remove(os.path.join(probe_dir, n))
            except OSError:
                pass
        try:
            os.rmdir(probe_dir)
        except OSError:
            pass

    # what is at the target now
    if spec["kind"] == "dir":
        if os.path.isdir(target):
            entries = [n for n in os.listdir(target) if not n.startswith(".storagecheck_")]
            nested = sweep or (os.path.normpath(os.path.dirname(target)) == os.path.normpath(src)
                               and _is_legacy_reports_root(key, src))
            rows.append(_row("target empty", not entries or nested,
                             "empty" if not entries else
                             f"{len(entries)} entries; run folders already there are kept and skipped" if nested
                             else f"{len(entries)} entries already there"))
        elif os.path.exists(target):
            rows.append(_row("target empty", False, "a file is in the way"))
        if not same and not sweep and os.path.normpath(target).startswith(os.path.normpath(src) + os.sep) \
                and not _is_legacy_reports_root(key, src):
            rows.append(_row("not inside the current place", False, f"{target} is inside {src}"))
    elif os.path.exists(target) and not same:
        rows.append(_row("target free", False, f"{target} exists"))

    # room for the data
    items = _source_items(key, src)
    total = files = 0
    complete = True
    t0 = time.monotonic()
    for it in items:
        left = max(0.5, scan_budget_s - (time.monotonic() - t0)) if scan_budget_s else None
        b, n, done = size_of(it, left)
        total, files, complete = total + b, files + n, complete and done
        if not done:
            break
    same_fs = _dev(src) is not None and _dev(src) == _dev(base)
    try:
        free = shutil.disk_usage(base).free
    except OSError:
        free = None
    need = 0 if (same_fs and spec["kind"] == "dir") else int(total * 1.05)
    est = "" if complete else " so far; the scan stopped at its time limit"
    if free is None:
        rows.append(_row("free space", None, "unknown"))
    else:
        rows.append(_row("free space", free >= need,
                         f"{free / 2**30:.1f} GiB free, needs {need / 2**30:.2f} GiB; "
                         f"data {total / 2**30:.2f} GiB in {files} files{est}"))
    method = ("rename each run folder into the new folder" if _is_legacy_reports_root(key, src) and same_fs
              else "rename, same filesystem" if same_fs and spec["kind"] == "dir"
              else "sqlite backup, verify, rename old" if spec["kind"] == "sqlite"
              else "copy, verify sha256, rename old")
    rows.append(_row("method", None, method))
    if not spec["live"]:
        rows.append(_row("restart key", None, "takes effect when every runner restarts; no data move here"))
    ok = all(r["ok"] is not False for r in rows)
    return {"ok": ok, "key": key, "target": target, "source": src, "same_fs": same_fs, "method": method,
            "bytes": total, "files": files, "size_complete": complete, "host": storagepaths.hostname(),
            "rows": rows}


# ---------------------------------------------------------------- cluster gate

def cluster_gate(allow_stale=False):
    """Rows saying whether the cluster lets a move run now; raises nothing."""
    rows = []
    try:
        import clusterhelper
        import resultstore
        mgr = clusterhelper.manager_host()
        rows.append(_row("on the manager", mgr in (None, clusterhelper.me()),
                         f"manager {mgr}, this host {clusterhelper.me()}"))
        pend = resultstore.pending()
        rows.append(_row("no results waiting to merge", not pend, f"{len(pend)} pending" if pend else "none"))
        idle, why = clusterhelper.cluster_idle()
        live = live_run_ids()
        rows.append(_row("runs in flight", None, "none" if idle else
                         f"{why}; {len(live)} live run folders stay in place until a later sweep"))
        stale = [h["host"] for h in clusterhelper.activity().get("hosts", []) if h.get("stale_code")]
        rows.append(_row("hosts on old code", None if stale else True,
                         ("old code on " + ", ".join(stale) + ": the old paths become symlinks to the new places, "
                          "so they keep using the same data; reload them, then sweep") if stale else "none"))
    except Exception as e:
        rows.append(_row("cluster state", False, f"{type(e).__name__}: {e}"))
    return rows


# ---------------------------------------------------------------- move

def _stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def _rel_for_config(target):
    """A target under the app root is stored relative, so hosts that mount the share elsewhere agree."""
    root = storagepaths.APP_ROOT
    if os.path.normpath(target).startswith(os.path.normpath(root) + os.sep):
        return os.path.relpath(target, root).replace(os.sep, "/")
    return target


def live_run_ids():
    """Run ids live on any host now, from the cluster heartbeats."""
    import clusterhelper
    ids = set()
    for h in clusterhelper.activity().get("hosts", []):
        for L in (h.get("lives") or []) + [h.get("live") or {}]:
            if isinstance(L, dict) and L.get("run_id"):
                ids.add(L["run_id"])
    return ids


def sweep_items():
    """Run folders still at the legacy reports root while testlistruns is somewhere else."""
    legacy = storagepaths.legacy_path("testlistruns")
    if os.path.normpath(storagepaths.path("testlistruns")) == os.path.normpath(legacy) or not os.path.isdir(legacy):
        return []
    return _source_items("testlistruns", legacy)


def _compat_link(old, new, log):
    """A relative symlink at the old path to the new place, for processes still on the old paths."""
    try:
        os.symlink(os.path.relpath(new, os.path.dirname(old)), old)
        log(f"{old} is now a symlink to {new}")
    except OSError as e:
        log(f"no symlink at {old}: {e}")


def _keep_old(p, log):
    old = f"{p}.moved_{_stamp()}"
    os.rename(p, old)
    log(f"old copy kept as {old}")
    return old


def _move_sqlite(src, dst, log):
    if not os.path.isfile(src):
        raise MoveError(f"{src} does not exist")
    for suffix in ("-journal", "-wal"):
        if os.path.exists(src + suffix):
            raise MoveError(f"{src}{suffix} exists: a write is in progress or was cut off; try again when it is gone")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".moving"
    if os.path.exists(tmp):
        raise MoveError(f"{tmp} is left from an earlier move; rename it away first")
    st0 = os.stat(src)
    log(f"sqlite backup {src} -> {tmp}, {st0.st_size / 2**20:.1f} MiB")
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d, pages=4096)
        d.commit()
        log("verify: integrity_check and row counts")
        res = d.execute("PRAGMA integrity_check").fetchone()[0]
        if res != "ok":
            raise MoveError(f"integrity_check on the copy: {res}")
        tables = [r[0] for r in s.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for t in tables:
            a = s.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            b = d.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            if a != b:
                raise MoveError(f"table {t}: {a} rows in the source, {b} in the copy")
        log(f"{len(tables)} tables match")
    finally:
        s.close()
        d.close()
    with open(tmp, "rb") as f:
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, st0.st_mode & 0o7777)
    except OSError as e:
        log(f"could not copy the mode {oct(st0.st_mode & 0o7777)}: {e}")
    st1 = os.stat(src)
    if (st1.st_mtime_ns, st1.st_size) != (st0.st_mtime_ns, st0.st_size):
        aborted = f"{tmp}.aborted_{_stamp()}"
        os.rename(tmp, aborted)
        raise MoveError(f"{src} changed during the copy; the copy is kept as {aborted}, nothing switched")
    os.replace(tmp, dst)
    _fsync_dir(os.path.dirname(dst))

    def finish():
        st2 = os.stat(src)
        if (st2.st_mtime_ns, st2.st_size) != (st0.st_mtime_ns, st0.st_size):
            log(f"WARNING {src} was written after the copy; that write is only in the kept old copy")
        old = _keep_old(src, log)
        _compat_link(src, dst, log)
        return old
    return finish


def _copy_tree_verified(src, dst_tmp, verify, log, progress):
    files = []
    for root, dirs, names in os.walk(src):
        rel = os.path.relpath(root, src)
        os.makedirs(os.path.join(dst_tmp, rel), exist_ok=True)
        for n in names:
            files.append(os.path.normpath(os.path.join(rel, n)))
    log(f"copy {len(files)} files {src} -> {dst_tmp}")
    for i, rel in enumerate(files, 1):
        a, b = os.path.join(src, rel), os.path.join(dst_tmp, rel)
        if os.path.islink(a):
            os.symlink(os.readlink(a), b)
        else:
            shutil.copy2(a, b)
        if i % 200 == 0:
            progress(f"copied {i}/{len(files)}")
    log(f"verify {verify} of {len(files)} files")
    for i, rel in enumerate(files, 1):
        a, b = os.path.join(src, rel), os.path.join(dst_tmp, rel)
        if os.path.islink(a):
            continue
        if os.path.getsize(a) != os.path.getsize(b):
            raise MoveError(f"size differs: {rel}")
        if verify == "sha256" and _sha256(a) != _sha256(b):
            raise MoveError(f"sha256 differs: {rel}")
        if i % 200 == 0:
            progress(f"verified {i}/{len(files)}")


RECENT_S = 120


def _move_dir(key, src, dst, verify, log, progress, skip=(), recent_s=RECENT_S):
    if not os.path.isdir(src):
        raise MoveError(f"{src} does not exist")
    nested = _is_legacy_reports_root(key, src) or (key == "testlistruns"
                                                    and src == storagepaths.legacy_path("testlistruns"))
    same_fs = _dev(src) == _dev(dst)
    if nested and same_fs:
        os.makedirs(dst, exist_ok=True)
        try:
            os.chmod(dst, os.stat(src).st_mode & 0o7777)
        except OSError:
            pass
        items = _source_items(key, src)
        log(f"rename {len(items)} run folders into {dst}")
        skipped, live = [], []
        now = time.time()
        for i, it in enumerate(items, 1):
            name = os.path.basename(it)
            to = os.path.join(dst, name)
            if os.path.normpath(it) == os.path.normpath(dst):
                continue
            if name in skip or now - os.path.getmtime(it) < recent_s:
                live.append(name)
                continue
            if os.path.exists(to):
                skipped.append(name)
                continue
            os.rename(it, to)
            if i % 200 == 0:
                progress(f"renamed {i}/{len(items)}")
        if live:
            log(f"{len(live)} run folders of live or just-written runs left in place for a later sweep: "
                + ", ".join(live[:20]))
        if skipped:
            log(f"{len(skipped)} left in place, a folder of that name is already in the new place: "
                + ", ".join(skipped[:20]))
        return lambda: None
    if os.path.isdir(dst):
        if os.listdir(dst):
            raise MoveError(f"{dst} is not empty")
        os.rmdir(dst)
    elif os.path.exists(dst):
        raise MoveError(f"{dst} exists and is not a folder")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if same_fs and not nested:
        log(f"rename {src} -> {dst}, same filesystem")
        os.rename(src, dst)
        return lambda: _compat_link(src, dst, log)
    if nested:
        raise MoveError("the run reports root holds the scratch folder; across filesystems move it to a folder "
                        "outside the reports folder")
    tmp = f"{dst}.moving_{_stamp()}"
    _copy_tree_verified(src, tmp, verify, log, progress)
    os.rename(tmp, dst)
    _fsync_dir(os.path.dirname(dst))
    return lambda: (_keep_old(src, log), _compat_link(src, dst, log))[0]


def move(key, target, verify="sha256", offline=False, allow_stale=False, log=print, progress=None):
    """Move key's data to target and switch to it. Returns {"key", "from", "to", "old_kept"}; raises MoveError."""
    progress = progress or (lambda m: None)
    spec = storagepaths.KEYS.get(key)
    if not spec:
        raise MoveError(f"unknown key {key!r}")
    if not spec["live"]:
        raise MoveError(f"{key} takes a new path at the next restart and has no data move here; set the path, "
                        "move the folder by hand with every runner stopped, then restart them")
    if verify not in ("sha256", "size"):
        raise MoveError("verify is sha256 or size")
    target = storagepaths.absolute(target)
    # a full size scan only matters when the data is copied; a same-filesystem folder move renames
    same_fs_dir = spec["kind"] == "dir" and _dev(storagepaths.path(key)) == _dev(target)
    chk = check(key, target, scan_budget_s=SIZE_SCAN_S if same_fs_dir else None)
    bad = [r for r in chk["rows"] if r["ok"] is False]
    if bad:
        raise MoveError("; ".join(f"{r['check']}: {r['detail']}" for r in bad))
    gate = [] if offline else cluster_gate(allow_stale)
    bad = [r for r in gate if r["ok"] is False]
    if bad:
        raise MoveError("; ".join(f"{r['check']}: {r['detail']}" for r in bad))
    src = chk["source"]
    hub = None
    if not offline:
        import clusterhub
        hub = clusterhub.HUB
        hub.freeze(True)
        log("hub frozen: no item handed out until the move ends")
    try:
        skip = set() if offline else live_run_ids()
        if spec["kind"] == "sqlite":
            finish = _move_sqlite(src, target, log)
        else:
            finish = _move_dir(key, src, target, verify, log, progress, skip=skip,
                               recent_s=0 if offline else RECENT_S)
        if storagepaths.configured(key)[0] != _rel_for_config(target):
            storagepaths.save({key: _rel_for_config(target)},
                              note={"key": key, "from": src, "to": target, "method": chk["method"]})
            log(f"storage_paths.json: {key} = {_rel_for_config(target)}")
        old = finish()
    finally:
        if hub is not None:
            hub.freeze(False)
            log("hub unfrozen")
    return {"key": key, "from": src, "to": target, "old_kept": old, "method": chk["method"]}


def default_plan():
    """Live keys whose place is not their default, in move order: databases first, then folders; plus a sweep of
    run folders still at the legacy reports root."""
    out = []
    if sweep_items():
        p = storagepaths.path("testlistruns")
        out.append({"key": "testlistruns", "from": storagepaths.legacy_path("testlistruns"), "to": p, "sweep": True})
    for k, spec in storagepaths.KEYS.items():
        if spec["live"] and storagepaths.path(k) != storagepaths.absolute(spec["default"]):
            out.append({"key": k, "from": storagepaths.path(k), "to": storagepaths.absolute(spec["default"])})
    return out


# ---------------------------------------------------------------- background job, one at a time per process

_job = {"state": "idle"}
_job_lock = threading.Lock()


def job():
    with _job_lock:
        return json.loads(json.dumps(_job))


def _record_job():
    try:
        import hostflags
        d = os.path.join(hostflags.CLUSTER_DIR, "storage_moves")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{_job['id']}.json"), "w", encoding="utf-8") as f:
            json.dump(_job, f, indent=1)
    except Exception:
        pass


def start_job(moves, verify="sha256", allow_stale=False):
    """Run [{"key", "to"}] in order in a thread; the first failure stops the rest. Returns the job."""
    with _job_lock:
        if _job.get("state") == "running":
            raise MoveError("a move is already running")
        _job.clear()
        _job.update(id=_stamp(), state="running", started_at=time.time(), moves=moves, done=[],
                    log=[], progress="", verify=verify)

    def log(msg):
        with _job_lock:
            _job["log"].append(f"{time.strftime('%H:%M:%S')} {msg}")

    def progress(msg):
        with _job_lock:
            _job["progress"] = msg

    def run():
        try:
            for m in moves:
                log(f"== {m['key']} -> {m['to']}")
                res = move(m["key"], m["to"], verify=verify, allow_stale=allow_stale, log=log, progress=progress)
                with _job_lock:
                    _job["done"].append(res)
            with _job_lock:
                _job["state"] = "done"
        except Exception as e:
            log(f"stopped: {e}")
            if not isinstance(e, MoveError):
                log(traceback.format_exc()[-1500:])
            with _job_lock:
                _job.update(state="failed", error=str(e))
        finally:
            with _job_lock:
                _job["finished_at"] = time.time()
                _job["progress"] = ""
                _record_job()

    threading.Thread(target=run, daemon=True, name="storagemove").start()
    return job()


# ---------------------------------------------------------------- CLI

def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("key")
    c.add_argument("path")
    m = sub.add_parser("move")
    m.add_argument("key")
    m.add_argument("path")
    for p in (m, sub.add_parser("defaults")):
        p.add_argument("--verify", default="sha256", choices=("sha256", "size"))
        p.add_argument("--offline", action="store_true")
        p.add_argument("--allow-stale", action="store_true")
        p.add_argument("--dry-run", action="store_true")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        print(json.dumps(storagepaths.state(), indent=1))
        return 0
    if a.cmd == "check":
        r = check(a.key, a.path)
        for row in r["rows"]:
            print(f"{'ok ' if row['ok'] else 'BAD' if row['ok'] is False else ' - '} {row['check']}: {row['detail']}")
        return 0 if r["ok"] else 1
    moves = ([{"key": a.key, "to": a.path}] if a.cmd == "move"
             else [{"key": p["key"], "to": p["to"]} for p in default_plan()])
    for mv in moves:
        print(f"{mv['key']}: {storagepaths.path(mv['key'])} -> {storagepaths.absolute(mv['to'])}")
        if a.dry_run:
            continue
        print(move(mv["key"], mv["to"], verify=a.verify, offline=a.offline, allow_stale=a.allow_stale))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
