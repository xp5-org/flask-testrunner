"""Container registry and projects. Tables in report.sqlite:

  container_dir       one row per container directory (a dir under sourcedir holding __testparent__.py).
                      reload_tests() reads testlists only from these directories, so it no longer walks
                      sourcedir on every call. A directory copied or git-cloned into sourcedir shows up after
                      the next scan (POST /api/v1/containers/scan, the homepage "Scan for new containers" button).
                      Empty table (fresh database) = reload walks sourcedir once and seeds it.
  project             a named group of containers that share registered objects.
  project_member      (project, container). Members may pin each other's builds (a borrowed pin: the
                      container_ab_pin row's build belongs to another container) and read each other's tool
                      outputs (container_tool_ref). Borrowed objects stay read-only: only the owner rebuilds them.
  container_tool_ref  {token} a container takes from another member's tool registry instead of building it.

Containers are named by container id ("86box-remote-monitor--i386"), the same key build_object and
tool_object use. A build or tool run may write only inside its own container directory or to a
host-local path outside /testsrc (outside_writes).
"""

import os
import re
import sqlite3
import threading
import time

from dbhelper import db
import apphelpers
import testsrcpaths

# directory depth below sourcedir searched for __testparent__.py
SCAN_MAX_DEPTH = 3
# never hold a container's __testparent__.py
_SKIP_DIRS = {".git", "__pycache__", "node_modules"}

_schema_lock = threading.Lock()
_schema_ready = False


class ProjectError(Exception):
    """A project, membership, or registry request can't be honoured."""


def _connect():
    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        import dbhelper
        if not dbhelper._may_write_schema():
            _schema_ready = True
            return
        conn = _connect()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS container_dir (
                rel_dir     TEXT PRIMARY KEY,
                container   TEXT,
                name        TEXT,
                archtype    TEXT,
                platform    TEXT,
                added_at    REAL,
                scanned_at  REAL,
                error       TEXT
            );
            CREATE TABLE IF NOT EXISTS project (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT NOT NULL UNIQUE,
                description TEXT,
                created_at  REAL
            );
            CREATE TABLE IF NOT EXISTS project_member (
                project_id  INTEGER NOT NULL,
                container   TEXT NOT NULL,
                added_at    REAL,
                PRIMARY KEY (project_id, container)
            );
            CREATE INDEX IF NOT EXISTS ix_project_member_container
                ON project_member (container);
            CREATE TABLE IF NOT EXISTS container_tool_ref (
                container        TEXT NOT NULL,
                token            TEXT NOT NULL,
                owner_container  TEXT NOT NULL,
                created_at       REAL,
                PRIMARY KEY (container, token)
            );
        """)
        conn.commit()
        conn.close()
        _schema_ready = True


# ---------------------------------------------------------------- registry

def _root():
    return testsrcpaths.SOURCEDIR


def _rel(path):
    return os.path.relpath(os.path.abspath(path), _root()).replace(os.sep, "/")


def _abs(rel):
    return os.path.join(_root(), *rel.split("/"))


def find_container_dirs(root=None, max_depth=SCAN_MAX_DEPTH):
    """Walk root -> (container dirs, orphan dirs), both absolute and sorted.
    A container dir holds __testparent__.py (its subdirs aren't searched); an orphan holds __testlist__*.py without one.
    """
    root = root or _root()
    found, orphans = [], []

    def walk(dirpath, depth):
        if os.path.isfile(os.path.join(dirpath, apphelpers.TESTPARENT_FILE)):
            found.append(dirpath)
            return
        try:
            entries = os.scandir(dirpath)
        except OSError:
            return
        with entries:
            entries = list(entries)
        if any(e.name.startswith("__testlist__") and e.name.endswith(".py")
               and e.is_file(follow_symlinks=False) for e in entries):
            orphans.append(dirpath)
        if depth >= max_depth:
            return
        for e in sorted(entries, key=lambda e: e.name):
            if e.name not in _SKIP_DIRS and e.is_dir(follow_symlinks=False):
                walk(e.path, depth + 1)

    try:
        top = sorted(e.path for e in os.scandir(root)
                     if e.is_dir(follow_symlinks=False) and e.name not in _SKIP_DIRS)
    except OSError:
        top = []
    for d in top:
        walk(d, 1)
    return sorted(found), sorted(orphans)


def _parent_info(dirpath):
    """({container, name, archtype, platform}, error) from a directory's __testparent__.py."""
    apphelpers._parent_cache.pop(os.path.join(dirpath, apphelpers.TESTPARENT_FILE), None)
    try:
        parent = apphelpers.load_parent(dirpath) or {}
    except apphelpers.ParentError as e:
        return {}, str(e)
    return {"container": apphelpers.container_id(parent["name"], parent["archtype"]),
            "name": parent["name"], "archtype": parent["archtype"],
            "platform": parent.get("platform")}, None


def _upsert(conn, dirpath, now, added_at=None):
    info, error = _parent_info(dirpath)
    conn.execute("""INSERT OR REPLACE INTO container_dir
                        (rel_dir, container, name, archtype, platform, added_at, scanned_at, error)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (_rel(dirpath), info.get("container"), info.get("name"), info.get("archtype"),
                  info.get("platform"), added_at or now, now, error))
    return {"dir": _rel(dirpath), "container": info.get("container"), "error": error}


def registered_dirs():
    """Registered container dirs (absolute) for reload_tests(); None when none are registered yet or the table can't be read."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            rows = conn.execute("SELECT rel_dir FROM container_dir ORDER BY rel_dir").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return [_abs(r[0]) for r in rows] or None


def list_registered():
    ensure_schema()
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM container_dir ORDER BY rel_dir")]
    finally:
        conn.close()


def seed(dirs):
    """First reload on an empty registry: register the dirs the walk found. No-op once seeded or if the DB can't be written."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            if conn.execute("SELECT 1 FROM container_dir LIMIT 1").fetchone():
                return False
            now = time.time()
            for d in dirs:
                _upsert(conn, d, now)
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"[projecthelper] container registry not seeded: {e}")
        return False
    return True


def register_dir(dirpath):
    """Register one new container dir (a clone just written). No-op on an unseeded registry (the next reload walks and finds it)."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            if not conn.execute("SELECT 1 FROM container_dir LIMIT 1").fetchone():
                return False
            _upsert(conn, os.path.abspath(dirpath), time.time())
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"[projecthelper] {dirpath} not registered: {e}")
        return False
    return True


def unregister_dir(dirpath):
    """Drop one dir from the registry (compose rollback)."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            conn.execute("DELETE FROM container_dir WHERE rel_dir = ?", (_rel(dirpath),))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def forget_container(container):
    """Drop a container's tool refs and project memberships (compose rollback)."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            conn.execute("DELETE FROM container_tool_ref WHERE container = ?", (container,))
            conn.execute("DELETE FROM project_member WHERE container = ?", (container,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def scan(root=None):
    """Find container dirs under sourcedir and sync the registry with them.
    -> {"added": [...], "removed": [...], "kept": n, "errors": [...], "orphans": [rel dirs], "took_ms": n}
    Refuses (nothing changed) when the walk finds no container at all while some are registered: an unmounted or unreadable sourcedir.
    """
    t0 = time.time()
    found, orphans = find_container_dirs(root)
    ensure_schema()
    conn = _connect()
    try:
        known = {r["rel_dir"]: dict(r) for r in conn.execute("SELECT * FROM container_dir")}
        if not found and known:
            raise ProjectError(f"no containers found under {root or _root()}, but {len(known)} "
                               f"are registered; is sourcedir mounted? Nothing was changed.")
        now = time.time()
        added, kept, errors, seen = [], 0, [], set()
        for d in found:
            rel = _rel(d)
            seen.add(rel)
            entry = _upsert(conn, d, now, added_at=(known.get(rel) or {}).get("added_at"))
            if rel in known:
                kept += 1
            else:
                added.append(entry)
            if entry["error"]:
                errors.append(entry)
        removed = [{"dir": rel, "container": row.get("container")}
                   for rel, row in sorted(known.items()) if rel not in seen]
        conn.executemany("DELETE FROM container_dir WHERE rel_dir = ?",
                         [(r["dir"],) for r in removed])
        conn.commit()
    finally:
        conn.close()
    return {"added": added, "removed": removed, "kept": kept, "errors": errors,
            "orphans": [_rel(d) for d in orphans],
            "took_ms": round(1000 * (time.time() - t0))}


# ---------------------------------------------------------------- projects

def _members(conn, pid):
    return [r[0] for r in conn.execute(
        "SELECT container FROM project_member WHERE project_id = ? ORDER BY container", (pid,))]


def _project(conn, row):
    d = dict(row)
    d["members"] = _members(conn, d["id"])
    return d


def list_projects():
    ensure_schema()
    conn = _connect()
    try:
        return [_project(conn, r) for r in conn.execute("SELECT * FROM project ORDER BY name")]
    finally:
        conn.close()


def get_project(pid):
    ensure_schema()
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
        return _project(conn, r) if r else None
    finally:
        conn.close()


def create_project(name, description=None, members=()):
    name = (name or "").strip()
    if not name:
        raise ProjectError("name is required")
    ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute("INSERT INTO project (name, description, created_at) VALUES (?,?,?)",
                           (name, (description or "").strip() or None, time.time()))
        pid = cur.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        raise ProjectError(f"a project named {name!r} already exists")
    finally:
        conn.close()
    if members:
        set_members(pid, add=members)
    return get_project(pid)


def update_project(pid, name=None, description=None):
    if not get_project(pid):
        raise ProjectError(f"no project {pid}")
    sets, args = [], []
    if name is not None:
        if not name.strip():
            raise ProjectError("name can't be blank")
        sets.append("name = ?")
        args.append(name.strip())
    if description is not None:
        sets.append("description = ?")
        args.append(description.strip() or None)
    if sets:
        conn = _connect()
        try:
            conn.execute(f"UPDATE project SET {', '.join(sets)} WHERE id = ?", (*args, pid))
            conn.commit()
        except sqlite3.IntegrityError:
            raise ProjectError(f"a project named {name.strip()!r} already exists")
        finally:
            conn.close()
    return get_project(pid)


def delete_project(pid):
    """Drop a project and its memberships. Borrowed pins and tool refs between its members stop resolving (shares_project)."""
    if not get_project(pid):
        raise ProjectError(f"no project {pid}")
    conn = _connect()
    try:
        conn.execute("DELETE FROM project_member WHERE project_id = ?", (pid,))
        conn.execute("DELETE FROM project WHERE id = ?", (pid,))
        conn.commit()
    finally:
        conn.close()


def set_members(pid, add=(), remove=()):
    if not get_project(pid):
        raise ProjectError(f"no project {pid}")
    now = time.time()
    conn = _connect()
    try:
        for c in add or ():
            conn.execute("INSERT OR IGNORE INTO project_member (project_id, container, added_at) "
                         "VALUES (?,?,?)", (pid, c, now))
        for c in remove or ():
            conn.execute("DELETE FROM project_member WHERE project_id = ? AND container = ?",
                         (pid, c))
        conn.commit()
    finally:
        conn.close()
    return get_project(pid)


def projects_of(container):
    ensure_schema()
    conn = _connect()
    try:
        return [_project(conn, r) for r in conn.execute(
            "SELECT p.* FROM project p JOIN project_member m ON m.project_id = p.id "
            "WHERE m.container = ? ORDER BY p.name", (container,))]
    finally:
        conn.close()


def shares_project(a, b):
    """True when containers a and b are members of one project (a container always shares with itself)."""
    if a == b:
        return True
    try:
        ensure_schema()
        conn = _connect()
        try:
            return conn.execute(
                "SELECT 1 FROM project_member m1 JOIN project_member m2 "
                "ON m1.project_id = m2.project_id WHERE m1.container = ? AND m2.container = ? "
                "LIMIT 1", (a, b)).fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------- borrowed tool outputs

def tool_refs(container):
    """{token: owner container} the container borrows instead of building: container_tool_ref rows, then the tools
    of PARENT["depends_on"], which win; {} if none (or no table yet)."""
    out = {}
    try:
        ensure_schema()
        conn = _connect()
        try:
            out = {r["token"]: r["owner_container"] for r in conn.execute(
                "SELECT token, owner_container FROM container_tool_ref WHERE container = ?",
                (container,))}
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    import buildhelper
    for d in buildhelper.dependencies(container):
        for token in d["tools"]:
            out[token] = d["container"]
    return out


def may_borrow(container, owner, token=None):
    """A project peer may take any tool of the owner; a depends_on parent only the tokens the entry names."""
    if shares_project(container, owner):
        return True
    import buildhelper
    return token is not None and buildhelper.dependency_allows(container, owner, token=token)


def set_tool_ref(container, token, owner):
    token = (token or "").strip().strip("{}")
    if not re.fullmatch(r"[A-Za-z0-9_]+", token or ""):
        raise ProjectError("token must be a tool output name, e.g. vgaplay_exe")
    if not owner or owner == container:
        raise ProjectError("owner must be another container")
    if not shares_project(container, owner):
        raise ProjectError(f"{container} and {owner} share no project; add both to one "
                           f"to borrow {owner}'s {{{token}}}")
    ensure_schema()
    conn = _connect()
    try:
        conn.execute("INSERT OR REPLACE INTO container_tool_ref "
                     "(container, token, owner_container, created_at) VALUES (?,?,?,?)",
                     (container, token, owner, time.time()))
        conn.commit()
    finally:
        conn.close()
    return tool_refs(container)


def remove_tool_ref(container, token):
    ensure_schema()
    conn = _connect()
    try:
        conn.execute("DELETE FROM container_tool_ref WHERE container = ? AND token = ?",
                     (container, (token or "").strip().strip("{}")))
        conn.commit()
    finally:
        conn.close()
    return tool_refs(container)


# ---------------------------------------------------------------- build scope guard

_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _under(path, root):
    root = root.rstrip("/\\")
    return path == root or path.startswith(root + os.sep)


def outside_writes(container_dir, paths):
    """[(key, path)] of `paths` a build would write under /testsrc but outside container_dir.
    Allowed: the container's own directory (relative paths resolve there) and host-local paths outside /testsrc
    (e.g. /var/tmp/reactos_build, C:/build_86box_winlocal). Everything else under /testsrc belongs to another container or is shared.
    """
    base = os.path.realpath(testsrcpaths.TESTSRC_BASE)
    own = os.path.realpath(container_dir)
    out = []
    for key, path in paths:
        if not path:
            continue
        p = str(path)
        if _DRIVE_RE.match(p) and os.name != "nt":
            continue
        if not os.path.isabs(p):
            p = os.path.join(own, p)
        rp = os.path.realpath(p)
        if _under(rp, base) and not _under(rp, own):
            out.append((key, path))
    return out
