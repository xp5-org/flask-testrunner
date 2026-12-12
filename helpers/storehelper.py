"""The Store page's inventory: VM disks, media and program files, registered build and tool objects, and disk usage.

Stores, each a root on the shared mount:
    disks     /testsrc/images media items of kind hdd, plus /testsrc/kvm_images
    media     every other entry of /testsrc/images: floppies, ISOs, archives, installers, program folders
    builds    /testsrc/build_store, the files build_object and tool_object rows point at
Store objects are one shape across kinds: kind, store, name, rel_path, size, mtime, plus kind-specific fields.
"""

import importlib.util
import json
import os
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import time

import buildhelper
from dbhelper import db

HELPER_DIR = os.environ.get("TESTSRC_HELPERDIR", "/testsrc/pyhelpers")
TESTSRC = os.path.dirname(HELPER_DIR.rstrip("/"))
_APP_DIR = os.path.dirname(os.path.abspath(__file__)).rsplit(os.sep, 1)[0]
import storagepaths
IMAGES_ROOT = os.path.join(TESTSRC, "images")
KVM_ROOT = os.path.join(TESTSRC, "kvm_images")
SOURCEDIR = os.path.join(TESTSRC, "sourcedir")
_SRC_STATE = os.path.join(storagepaths.path("cluster"), "store_sourcedir_size.json")
_SRC_MAX_AGE = 12 * 3600

ROOTS = {"images": IMAGES_ROOT, "kvm_images": KVM_ROOT, "build_store": buildhelper.BUILD_STORE}
KINDS = ("disks", "media", "builds")

_CACHE_TTL = 60
_cache = {}
_cache_lock = threading.Lock()


class StoreError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _media_mod():
    """The project's mediahelpers, loaded fresh like the Disk Builder routes do."""
    path = os.path.join(HELPER_DIR, "mediahelpers.py")
    spec = importlib.util.spec_from_file_location("mediahelpers_store", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cached(key, fn, refresh=False):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not refresh and now - hit[0] < _CACHE_TTL:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


def _stat(path):
    try:
        return os.stat(path)
    except OSError:
        return None


def _tree_size(path):
    """(bytes, files) under a folder; program folders are small, so a walk is fine."""
    total = n = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            st = _stat(os.path.join(root, fn))
            if st:
                total += st.st_size
                n += 1
    return total, n


def _images_listing():
    """Every entry of /testsrc/images as store objects: indexed media items, unindexed disk files classified the
    same way, other files and program folders. hdd images get kind disks, the rest media."""
    try:
        mod = _media_mod()
        rows = {m["rel_path"]: m for m in mod.list_media()}
    except Exception:
        mod, rows = None, {}
    out = []
    for rel, m in rows.items():
        out.append({"kind": "disks" if m["kind"] == "hdd" else "media", "store": "images", "rel_path": rel,
                    "name": m.get("shortname") or m["filename"], "filename": m["filename"], "type": m["kind"],
                    "size": m.get("size_bytes") or 0, "mtime": m.get("mtime"), "missing": m.get("missing", False),
                    "media_id": m["id"], "description": m.get("description") or "",
                    "platform": m.get("platform") or ""})
    indexed_dirs = {rel.split("/", 1)[0] for rel in rows if "/" in rel}
    media_exts = getattr(mod, "_MEDIA_EXTS", ())
    if os.path.isdir(IMAGES_ROOT):
        for fn in sorted(os.listdir(IMAGES_ROOT), key=str.lower):
            ap = os.path.join(IMAGES_ROOT, fn)
            st = _stat(ap)
            if fn.startswith(".") or not st or fn in rows:
                continue
            o = {"kind": "media", "store": "images", "rel_path": fn, "name": fn, "filename": fn,
                 "mtime": st.st_mtime, "missing": False, "description": "", "unindexed": True,
                 "platform": mod.guess_platform(fn) if mod and hasattr(mod, "guess_platform") else ""}
            if os.path.isdir(ap):
                if fn in indexed_dirs:
                    continue
                o["size"], o["files"] = _tree_size(ap)
                o["type"] = "folder"
            else:
                o["size"] = st.st_size
                if mod and fn.lower().endswith(media_exts):
                    o["type"] = mod._classify(ap, st.st_size)
                    o["kind"] = "disks" if o["type"] == "hdd" else "media"
                else:
                    o["type"] = _file_type(fn)
                    o.pop("unindexed")
            out.append(o)
    return out


def disks():
    """hdd images of /testsrc/images, then every disk file of /testsrc/kvm_images."""
    out = [o for o in _images_listing() if o["kind"] == "disks"]
    if os.path.isdir(KVM_ROOT):
        for fn in sorted(os.listdir(KVM_ROOT)):
            ap = os.path.join(KVM_ROOT, fn)
            st = _stat(ap)
            if fn.startswith(".") or not st or not os.path.isfile(ap):
                continue
            out.append({"kind": "disks", "store": "kvm_images", "rel_path": fn, "name": fn, "filename": fn,
                        "type": os.path.splitext(fn)[1].lstrip(".").lower() or "file", "platform": "X86_64",
                        "size": st.st_size, "mtime": st.st_mtime, "missing": False, "description": ""})
    return out


def _file_type(fn):
    low = fn.lower()
    for ext in (".tar.gz", ".tar.xz", ".tar.bz2"):
        if low.endswith(ext):
            return ext.lstrip(".")
    return os.path.splitext(low)[1].lstrip(".") or "file"


def media():
    """Floppies, ISOs, archives, installers and program folders of /testsrc/images."""
    return [o for o in _images_listing() if o["kind"] == "media"]


def builds():
    """Every build_object and tool_object row, newest first, with whether its stored file is still there."""
    rows = []
    q_b = ("SELECT id, container, test_id, variant, report_id, output_key AS name, store_path, filename, file_size, md5, "
           "created_at, slot, num, platform, target, label, hidden, build_type, source FROM build_object")
    q_t = ("SELECT id, container, test_id, variant, report_id, name, store_path, filename, file_size, md5, created_at, "
           "label, hidden FROM tool_object")
    c = db._connect()
    c.row_factory = sqlite3.Row
    try:
        for kind, q in (("build", q_b), ("tool", q_t)):
            for r in c.execute(q):
                d = dict(r)
                sp = d.pop("store_path") or ""
                ap = sp if os.path.isabs(sp) else os.path.join(buildhelper.BUILD_STORE, sp)
                system = kind == "build" and buildhelper.is_system(d)
                d.update({"kind": "builds", "store": "build_store", "type": kind,
                          "rel_path": os.path.relpath(ap, buildhelper.BUILD_STORE) if sp else "",
                          "size": d.pop("file_size") or 0, "mtime": d["created_at"],
                          "hidden": bool(d.get("hidden")), "system": bool(system),
                          "_abs": ap if sp and not system else None,
                          "download": (None if system or not sp else
                                       f"/api/v1/containers/{d['container']}/builds/{d['num']}/download"
                                       if kind == "build" else
                                       f"/api/v1/containers/{d['container']}/tools/{d['id']}/download")})
                rows.append(d)
        live = {r[0]: r[1] for r in c.execute("SELECT id, path FROM report")}
    finally:
        c.close()
    archived = {}
    archive_db = storagepaths.path("archive_db")
    if os.path.isfile(archive_db):
        a = sqlite3.connect(f"file:{archive_db}?mode=ro", uri=True)
        try:
            archived = {r[0]: r[1] for r in a.execute("SELECT id, path FROM report")}
        except sqlite3.Error:
            pass
        finally:
            a.close()
    for d in rows:
        rid = d.get("report_id")
        d["report"] = (f"/reports/{live[rid]}" if rid in live else
                       f"/api/v1/store/archived-report/{archived[rid]}" if rid in archived else None)
    with ThreadPoolExecutor(16) as ex:
        present = list(ex.map(lambda d: d["_abs"] is None or os.path.isfile(d["_abs"]), rows))
    for d, ok in zip(rows, present):
        d["missing"] = not ok and not d["system"]
        del d["_abs"]
    rows.sort(key=lambda d: d.get("created_at") or 0, reverse=True)
    return rows


def _fs(path):
    try:
        u = shutil.disk_usage(path)
        return {"total": u.total, "used": u.used, "free": u.free}
    except OSError:
        return None


def usage(objects):
    """Per store: bytes its objects hold, object count, and the filesystem's total, used and free."""
    out = []
    for store, root in ROOTS.items():
        objs = [o for o in objects if o["store"] == store and not o.get("missing")]
        if store == "build_store":
            seen, held = set(), 0
            for o in objs:
                if o["rel_path"] and o["rel_path"] not in seen:
                    seen.add(o["rel_path"])
                    held += o["size"]
        else:
            held = sum(o["size"] for o in objs)
        out.append({"store": store, "path": root, "objects": len(objs), "bytes": held,
                    "fs": _fs(root) if os.path.isdir(root) else None})
    return out


# sourcedir is too big to size in a request: a du takes about an hour on NFS. A background pass counts one project
# at a time, and single projects can be rescanned on their own. Each result goes to _SRC_STATE at once, so the page
# reads the last sizes straight away. State: projects {name: {bytes, files, at}} kept across passes, plus the
# running pass's started, current, proc and host; finished is set when a pass ends.
_src_lock = threading.Lock()
_src_thread = None
_src_one_thread = None
_src_queue = []
_src_scanning = None
_src_ctrl = None  # "run", "pause" or "stop"; saved as the state's control so it outlives a reload
_SRC_PROC = f"{os.getpid()}-{time.time_ns()}"  # a reload re-execs in the same pid, so the pid alone can't tell


def _src_load():
    try:
        with open(_SRC_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return {}
    projs = st.get("projects") or {}
    for k, v in list(projs.items()):
        if not isinstance(v, dict):
            projs[k] = {"bytes": v, "files": None, "at": st.get("started")}
    for k, v in (st.pop("previous", None) or {}).items():
        projs.setdefault(k, {"bytes": v, "files": None, "at": None})
    st["projects"] = projs
    return st


def _src_save(state):
    tmp = f"{_SRC_STATE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, _SRC_STATE)
    except OSError:
        pass


def _src_update(fn):
    """Load, change and save the state under one lock, so the pass and single rescans never drop each other's sizes."""
    with _src_lock:
        st = _src_load()
        fn(st)
        _src_save(st)


class _SrcStopped(Exception):
    pass


def _src_gate():
    """Hold while the scan is paused; raise _SrcStopped once it is stopped."""
    while _src_ctrl == "pause":
        time.sleep(1)
    if _src_ctrl == "stop":
        raise _SrcStopped()


def _scan(path):
    """(bytes, files) of regular files under path, symlinks not followed; obeys pause and stop between folders."""
    total = n = 0
    stack = [path]
    while stack:
        _src_gate()
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
                        n += 1
                except OSError:
                    pass
    return total, n


def _src_names():
    try:
        return sorted(e.name for e in os.scandir(SOURCEDIR) if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def _src_record(name, size, files):
    def put(st):
        st.setdefault("projects", {})[name] = {"bytes": size, "files": files, "at": time.time()}
    _src_update(put)


def _src_pass():
    """One pass over every project. An unfinished pass is resumed: projects it already counted are skipped."""
    names = _src_names()
    old = _src_load()
    resume = bool(old.get("started")) and not old.get("finished")
    started = old["started"] if resume else time.time()
    done = {k for k, v in (old.get("projects") or {}).items() if resume and (v.get("at") or 0) >= started}
    todo = [n for n in names if n not in done]

    def begin(st):
        st.update({"started": started, "finished": None, "host": os.uname().nodename, "proc": _SRC_PROC,
                   "total_projects": len(names), "current": todo[0] if todo else None})
    _src_update(begin)
    for i, name in enumerate(todo):
        size, files = _scan(os.path.join(SOURCEDIR, name))
        nxt = todo[i + 1] if i + 1 < len(todo) else None

        def put(st, name=name, size=size, files=files, nxt=nxt):
            st.setdefault("projects", {})[name] = {"bytes": size, "files": files, "at": time.time()}
            st["current"] = nxt
        _src_update(put)

    def end(st):
        keep = set(names)
        st["projects"] = {k: v for k, v in st.get("projects", {}).items() if k in keep}
        st["finished"] = time.time()
        st["current"] = None
    _src_update(end)


def _src_run():
    global _src_thread
    try:
        _src_pass()
    except _SrcStopped:
        _src_update(lambda st: st.update({"current": None}))
    finally:
        with _src_lock:
            _src_thread = None


def _src_run_one():
    global _src_one_thread, _src_scanning
    while True:
        with _src_lock:
            if not _src_queue:
                _src_one_thread = None
                _src_scanning = None
                return
            _src_scanning = _src_queue.pop(0)
        name = _src_scanning
        try:
            size, files = _scan(os.path.join(SOURCEDIR, name))
            _src_record(name, size, files)
        except _SrcStopped:
            with _src_lock:
                _src_queue.clear()
        except Exception:
            pass


def _src_state(recount=False):
    """The saved state; starts a pass when none is running and the last one is missing, older than _SRC_MAX_AGE or
    recount is asked for. An unfinished pass restarts when this host's earlier process left it, or when it has not
    moved for an hour on another host."""
    global _src_thread, _src_ctrl
    st = _src_load()
    now = time.time()
    finished = st.get("finished")
    with _src_lock:
        if _src_ctrl is None:
            _src_ctrl = st.get("control") or "run"
        try:
            stalled = bool(st) and not finished and (
                now - os.path.getmtime(_SRC_STATE) > 3600 or not st.get("proc")
                or (st.get("host") == os.uname().nodename and st.get("proc") != _SRC_PROC and _src_thread is None))
        except OSError:
            stalled = True
        due = not st or stalled or (finished and (recount or now - finished > _SRC_MAX_AGE))
        running = _src_thread is not None
        if due and not running and _src_ctrl == "run":
            _src_thread = threading.Thread(target=_src_run, name="store-sourcedir-count", daemon=True)
            _src_thread.start()
            running = True
        queued = list(_src_queue)
        scanning = _src_scanning
    counting = running or (bool(st) and not finished and not stalled and _src_ctrl == "run")
    return st, counting, queued, scanning


def sourcedir_control(command):
    """start, pause or stop the sourcedir scan: the full pass and single rescans alike. pause holds the scan where it
    is; stop ends it and keeps it off, the 12 h pass included, until start; start resumes an unfinished pass or
    begins one when the last has finished."""
    global _src_ctrl, _src_thread
    if command not in ("start", "pause", "stop"):
        raise StoreError("command is start, pause or stop")
    ctrl = {"start": "run", "pause": "pause", "stop": "stop"}[command]
    _src_state()
    with _src_lock:
        _src_ctrl = ctrl
        if ctrl == "stop":
            _src_queue.clear()
    _src_update(lambda st: st.update({"control": ctrl}))
    if ctrl == "run":
        with _src_lock:
            if _src_thread is None:
                _src_thread = threading.Thread(target=_src_run, name="store-sourcedir-count", daemon=True)
                _src_thread.start()
    return sourcedir_usage()["count"]


def sourcedir_usage(recount=False):
    """The usage row for sourcedir from the last saved sizes, with how far the running pass is."""
    st, counting, _, _ = _src_state(recount)
    projects = st.get("projects") or {}
    started = st.get("started") or 0
    done = (sum(1 for p in projects.values() if (p.get("at") or 0) >= started) if not st.get("finished")
            else len(projects))
    return {"store": "sourcedir", "path": SOURCEDIR, "objects": st.get("total_projects") or len(projects),
            "bytes": sum(p.get("bytes") or 0 for p in projects.values()),
            "fs": _fs(SOURCEDIR) if os.path.isdir(SOURCEDIR) else None,
            "count": {"state": {"pause": "paused", "stop": "stopped"}.get(_src_ctrl)
                      or ("counting" if counting else ("done" if st.get("finished") else "none")),
                      "done": done, "of": st.get("total_projects"), "current": st.get("current"),
                      "finished": st.get("finished"), "started": st.get("started"), "host": st.get("host")}}


def sourcedir_projects():
    """Every project folder of sourcedir with its last size, file count and scan time; scanning and queued say
    which ones a single rescan or the running pass is on now."""
    st, counting, queued, scanning = _src_state()
    projects = st.get("projects") or {}
    current = st.get("current") if counting else None
    rows = []
    for name in _src_names():
        p = projects.get(name) or {}
        rows.append({"name": name, "bytes": p.get("bytes"), "files": p.get("files"), "at": p.get("at"),
                     "state": "scanning" if name in (scanning, current) else ("queued" if name in queued else None)})
    rows.sort(key=lambda r: r["bytes"] or 0, reverse=True)
    return {"projects": rows, "count": sourcedir_usage()["count"]}


def sourcedir_rescan(name):
    """Queue one project for a background rescan; one runs at a time beside the full pass."""
    global _src_one_thread
    if _src_ctrl == "stop":
        raise StoreError("the sourcedir scan is stopped; start it first")
    if not name or "/" in name or name.startswith(".") or not os.path.isdir(os.path.join(SOURCEDIR, name)):
        raise StoreError(f"no project folder {name!r} in {SOURCEDIR}", 404)
    with _src_lock:
        if name != _src_scanning and name not in _src_queue:
            _src_queue.append(name)
        if _src_one_thread is None:
            _src_one_thread = threading.Thread(target=_src_run_one, name="store-sourcedir-one", daemon=True)
            _src_one_thread.start()
        pos = _src_queue.index(name) + 1 if name in _src_queue else 0
    return {"name": name, "queued": pos}


def inventory(kind=None, refresh=False, recount=False):
    """{usage, objects} for one kind or all; listings are cached a minute, ?refresh=1 rereads."""
    if kind and kind not in KINDS:
        raise StoreError(f"kind is one of {', '.join(KINDS)}")
    fns = {"disks": disks, "media": media, "builds": builds}
    allobjs = {k: _cached(k, fns[k], refresh) for k in KINDS}
    flat = [o for k in KINDS for o in allobjs[k]]
    return {"usage": usage(flat) + [sourcedir_usage(recount)], "counts": {k: len(v) for k, v in allobjs.items()},
            "objects": allobjs[kind] if kind else flat}


def file_path(store, rel):
    """Absolute path of a file inside images or kvm_images; refuses anything outside the store root."""
    if store not in ("images", "kvm_images"):
        raise StoreError("store is images or kvm_images; build objects download through their container", 400)
    root = os.path.realpath(ROOTS[store])
    ap = os.path.realpath(os.path.join(root, rel or ""))
    if not ap.startswith(root + os.sep) or not os.path.isfile(ap):
        raise StoreError(f"no file {rel!r} in {store}", 404)
    return ap


def make_blueprint():
    from flask import Blueprint, jsonify, request, send_file

    bp = Blueprint("store_api", __name__, url_prefix="/api/v1")

    @bp.errorhandler(StoreError)
    def _store_error(e):
        code = {404: "not_found"}.get(e.status, "bad_request")
        return jsonify({"error": {"code": code, "message": str(e)}}), e.status

    @bp.route("/store")
    def store():
        """Store objects of ?kind=disks|media|builds, or all, plus per-store usage and filesystem free space."""
        a = request.args
        return jsonify({"data": inventory(a.get("kind") or None,
                                          refresh=(a.get("refresh") or "") in ("1", "true", "yes"),
                                          recount=(a.get("recount") or "") in ("1", "true", "yes"))})

    @bp.route("/store/sourcedir")
    def store_sourcedir():
        """Per-project sizes of /testsrc/sourcedir from the background count."""
        return jsonify({"data": sourcedir_projects()})

    @bp.route("/store/sourcedir/control", methods=["POST"])
    def store_sourcedir_control():
        """{"command": "start" | "pause" | "stop"} for the sourcedir scan."""
        return jsonify({"data": sourcedir_control((request.get_json(silent=True) or {}).get("command"))})

    @bp.route("/store/sourcedir/<name>/rescan", methods=["POST"])
    def store_sourcedir_rescan(name):
        """Rescan one sourcedir project in the background."""
        return jsonify({"data": sourcedir_rescan(name)})

    @bp.route("/store/archived-report/<path:rel>")
    def store_archived_report(rel):
        """Serve a file of an archived report from the archived run reports folder."""
        root = os.path.realpath(storagepaths.path("testlistrun_archives"))
        ap = os.path.realpath(os.path.join(root, rel))
        if not ap.startswith(root + os.sep) or not os.path.isfile(ap):
            raise StoreError("archived report file not found", 404)
        return send_file(ap)

    @bp.route("/store/file")
    def store_file():
        """Download one file of the images or kvm_images store: ?store=&path=."""
        ap = file_path(request.args.get("store"), request.args.get("path"))
        return send_file(ap, as_attachment=True, download_name=os.path.basename(ap))

    return bp
