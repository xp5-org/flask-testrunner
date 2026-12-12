"""Per-container cache: each container id has its own store of computed values, kept while that container's own
stamps are unchanged. A testlist edit or a result in another container leaves it valid.

Stamps:
  files    the container dir's .py files as test_runner's last scan saw them: testlists, the parent stub and plans.
  results  MAX(report_id) and row count of the container's test_result rows, re-read only when report.sqlite changes.
The container index maps each id to its children and directory, rebuilt once per registry load.
"""

import os
import threading

_lock = threading.RLock()
_index = {"load": None, "size": -1, "by_cid": {}, "by_dir": {}}
_files = {}            # dir -> (load, files stamp)
_results = {}          # parent name -> (db stamp, results stamp)
_stores = {}           # cid -> {name: (key, value)}


def _load():
    import test_runner
    return test_runner._last_load


def _rebuild_index():
    """{cid: (children, dir)} of the live registry; read under registry_lock once per registry load."""
    import apphelpers
    load = _load()
    with apphelpers.registry_lock:
        size = len(apphelpers.testfile_registry)
        if _index["load"] is load and _index["size"] == size and load is not None:
            return _index["by_cid"]
        by_cid = {}
        for mod, info in apphelpers.testfile_registry.items():
            cid = apphelpers.container_id(info.get("id"), info.get("system"))
            by_cid.setdefault(cid, []).append((mod, info.get("__full_path__")))
    out, by_dir = {}, {}
    for cid, rows in by_cid.items():
        rows.sort()
        fp = rows[0][1]
        d = os.path.dirname(os.path.abspath(fp)) if fp else None
        out[cid] = (tuple(m for m, _ in rows), d)
        if d:
            by_dir[d] = cid
    with _lock:
        _index.update(load=load, size=size, by_cid=out, by_dir=by_dir)
    return out


def lookup(cid):
    """(children, dir) of a container id; (None, None) when unknown, (children, None) without a source path."""
    hit = _rebuild_index().get(cid)
    if not hit:
        return None, None
    return list(hit[0]), hit[1]


def container_of_dir(dirpath):
    """Container id of a source dir, or None."""
    _rebuild_index()
    return _index["by_dir"].get(os.path.abspath(dirpath)) if dirpath else None


def dir_stamp(dirpath):
    """A source dir's .py files with mtime and size from the last scan; None before the first load."""
    load = _load()
    if load is None or not dirpath:
        return None
    d = os.path.abspath(dirpath)
    with _lock:
        hit = _files.get(d)
        if hit and hit[0] is load:
            return hit[1]
    pre = d.rstrip(os.sep) + os.sep
    stamp = tuple(sorted((p, m, s) for p, (m, s) in load[2].items()
                         if p.startswith(pre) and os.sep not in p[len(pre):]))
    with _lock:
        _files[d] = (load, stamp)
    return stamp


def files_stamp(cid):
    """dir_stamp of the container's source dir."""
    return dir_stamp(lookup(cid)[1])


def results_stamp(parent_name):
    """Newest report id and row count of the parent's results, as a tuple; queried again only after report.sqlite
    is written."""
    import dbhelper
    dbs = dbhelper.db_stamp()
    with _lock:
        hit = _results.get(parent_name)
        if hit and hit[0] == dbs and dbs is not None:
            return hit[1]
    import sqlite3
    try:
        conn = sqlite3.connect(dbhelper.db.DB_PATH, timeout=30)
        try:
            row = conn.execute("SELECT MAX(report_id), COUNT(*) FROM test_result WHERE testparentname = ?",
                               (parent_name,)).fetchone()
        finally:
            conn.close()
        stamp = tuple(row) if row else None
    except sqlite3.Error:
        return ("err", dbs)
    with _lock:
        _results[parent_name] = (dbs, stamp)
    return stamp


def parent_name(cid):
    """The container's PARENT name as its results carry it, or None."""
    import apphelpers
    children, _d = lookup(cid)
    if not children:
        return None
    with apphelpers.registry_lock:
        return (apphelpers.testfile_registry.get(children[0]) or {}).get("id")


def stamp(cid, results=True):
    """The container's own cache key: files stamp, plus its results stamp unless results is False."""
    f = files_stamp(cid)
    if f is None:
        return None
    return (f, results_stamp(parent_name(cid))) if results else (f,)


def get(cid, name, key, build):
    """Value name of container cid, rebuilt by build() when key differs from the stored one; key None never caches."""
    with _lock:
        hit = _stores.get(cid, {}).get(name)
    if key is not None and hit and hit[0] == key:
        return hit[1]
    value = build()
    if key is not None:
        with _lock:
            _stores.setdefault(cid, {})[name] = (key, value)
    return value


def drop(cid=None, name=None):
    """Forget one value, one container's values, or everything."""
    with _lock:
        if cid is None:
            _stores.clear()
        elif name is None:
            _stores.pop(cid, None)
        else:
            _stores.get(cid, {}).pop(name, None)


def info():
    """Names stored per container: {cid: [names]}."""
    with _lock:
        return {cid: sorted(v) for cid, v in _stores.items()}
