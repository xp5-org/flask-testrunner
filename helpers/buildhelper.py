"""Build objects: what a tool (is_tool) testlist produced, from which git commit, and which build each run used. Tables in report.sqlite:

  build_object      one row per registered build output. Written when a passing tool run's CONFIG names "build_output" and "build_repo", or by hand from the container page's build tracker.
                    Output is copied to BUILD_STORE/<container>/<md5>/ (every build writes the same path). store_path = "<container>/<md5>/<filename>"
                    (older rows "<md5>/<filename>"), relative to BUILD_STORE and resolved per host (_row); snapshots are 0777.
                    Carries platform (ELF/PE/Mach-O magic, else "any") and slot list (A or B).
  container_ab_pin  user override: exact build for slot A/B on one platform, per lane. Without a pin a slot resolves to the NEWEST build in its list that runs on the host.
                    PARENT["ab_follow_latest"]: the container never pins -- pins are ignored and refused, every slot runs its newest build.
                    PARENT["ab_borrow"] = {slot: owner container}: an unpinned slot with no builds of its own resolves the way the
                    owner's slot of the same name does, pin or newest, so runs get the owner's frozen snapshot, never its build tree.
                    Unpinned, it takes the newest of that slot and every owner stack that lays it, e.g. D = A + B + C for C.
                    The owner must share a project with the container.
                    PARENT["build_keep"] = N: after each registration, snapshots of builds older than the newest N of their
                    slot, lane and platform are deleted, unless pinned anywhere, shared by a kept build or superseded less than
                    PRUNE_GRACE_S ago. The rows stay and show store_exists false.
  run_build         one row per report: build used, how chosen (slot A/B or NULL), md5 of the file actually used (plain runs are matched by md5).
                    cell is the cascade or VM config cell the run took, NULL for none, so one matrix testlist keeps a
                    result per cell, slot and target.

CONFIG keys (tool testlists):
  build_output      config key (or list) whose resolved value is the produced file, e.g. "box_binary"
  build_repo        git working tree it was built from, tokens ok, e.g. "{boxsrc_dir}"
  build_target      "<platform>_<arch>", such as linux_i586 or macos_universal, stored in build_object.target. Slot
                    resolution only offers a run the builds that serve its target, see target_matches, and pins are
                    kept per target. Rows without one match every arch of their platform.
  build_slot_fixed  every build of this testlist joins that slot, whatever slot the run was launched for, so
                    two products can share one lane: A = one product, B = the other.
  build_buttons     "ab": one Build <slot> button per container slot. "single": one Build button, launched as
                    build_slot_fixed when set, else a plain run. Unset = "single" with build_slot_fixed, else "ab".
                    See build_button_slot.

CONFIG keys (consumers):
  ab_target     the target an A/B run of this testlist wants, else PARENT["ab_targets"][platform], else the
                running host's own, else DEFAULT_ARCH. run_build.target records the target of the build used, and
                the container page files the run under it.

runtime_prereqs   JSON {"method", "prereqs": [...], "packages": {soname: deb}} on each build_object row: what a host must have
                  to RUN the output, in toolaudit's "<kind>:<name>" form. Taken on the build host when the build is captured:
                  an ELF lists its NEEDED shared libraries as lib: entries, minus the C library, with the Debian package
                  each came from there; a system install lists docker:<component>, the packages docker/pkgs/<component>.apt
                  gives the image. Rows from before the column are filled in from their snapshot on first use.
                  A run takes the prereqs of the build(s) attribute() finds it using, beside CONFIG["prereqs"]
                  (run_prereqs, CONFIG["_build_prereqs"]).

System installs (source="system"): the row names a COMMAND ("86box", "qemu-system-i386", absolute path); nothing copied or hashed;
store_path is resolved per host (PATH lookup).

A variant consumes a build through the same config key: an A/B run overrides CONFIG[<build_output key>] with the snapshot path;
a variant without that key is refused.
"""

import copy
import dispatchhelper
import hashlib
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from dbhelper import db

BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# build snapshots: storage_paths.json key build_store, else env BUILD_STORE, else testsrc/build_store beside the app dir
BUILD_STORE = __import__("storagepaths").path("build_store")
SLOTS       = ("A", "B")        # default; a container widens it with PARENT["build_slots"]
_SLOT_RE    = re.compile(r"^[A-Z][A-Z0-9]{0,3}$")
MAX_SLOTS   = 12


# pseudo-slot "HOST": newest build of each lane for the running host; POST /runs {"build": "HOST"}, resolved by override_for()
HOST_SLOT = "HOST"


_PARENT_DIRS = {}            # container id -> its directory, found on disk by _container_dir_on_disk


def _container_dir_on_disk(container):
    """The directory under the source dir whose __testparent__.py makes container id `container`, or None.
    run_testfile leaves only the module it ran in the test registry, so after a local run the registry knows
    no other container; build registration at merge time must not depend on it."""
    import apphelpers
    import testsrcpaths
    hit = _PARENT_DIRS.get(container)
    if hit and os.path.isfile(os.path.join(hit, apphelpers.TESTPARENT_FILE)):
        return hit
    root = testsrcpaths.SOURCEDIR
    try:
        tops = sorted(os.listdir(root))
    except OSError:
        return None
    for depth in (1, 2):
        for top in tops:
            base = os.path.join(root, top)
            if not os.path.isdir(base):
                continue
            try:
                dirs = [base] if depth == 1 else [os.path.join(base, d) for d in sorted(os.listdir(base))]
            except OSError:
                continue
            for d in dirs:
                if not os.path.isfile(os.path.join(d, apphelpers.TESTPARENT_FILE)):
                    continue
                p = apphelpers.load_parent(d) or {}
                if p.get("name") and p.get("archtype"):
                    _PARENT_DIRS[apphelpers.container_id(p["name"], p["archtype"])] = d
            if container in _PARENT_DIRS:
                return _PARENT_DIRS[container]
    return None


def _parent(container):
    """The container's PARENT dict; {} if unknown or unreadable. The test registry first, else the source dir."""
    if not container:
        return {}
    try:
        import apiv1, apphelpers
        _, dirpath = apiv1._container_dir(container)
        dirpath = dirpath or _container_dir_on_disk(container)
        return (apphelpers.load_parent(dirpath) if dirpath else None) or {}
    except Exception:
        return {}


def container_slots(container):
    """Container build slots: PARENT["build_slots"] (e.g. ["A", "B", "C"]) if valid, else SLOTS."""
    return parse_slots(_parent(container).get("build_slots")) or SLOTS


def slot_labels(container):
    """{{slot: nickname}} from PARENT["slot_labels"], only for slots the container still has."""
    raw = _parent(container).get("slot_labels")
    if not isinstance(raw, dict):
        return {}
    slots = set(container_slots(container))
    return {s: v for s, v in raw.items() if s in slots and isinstance(v, str) and v.strip()}


def slot_label(container, slot):
    """Nickname for one slot, or '' if it has none."""
    if not slot:
        return ""
    return slot_labels(container).get(slot, "")


def follows_latest(container):
    """PARENT["ab_follow_latest"]: every slot always runs its newest build; pins are ignored and refused."""
    return bool(_parent(container).get("ab_follow_latest"))


def parse_dependencies(raw, container=None):
    """PARENT["depends_on"] as a list of {"container", "slots", "lanes", "tools"}; ValueError when malformed.
    One dict or a list of dicts. slots + lanes: the dependant's slot of that name takes the parent's slot, the
    same resolution as ab_borrow, for those lanes only. tools: tool tokens taken from the parent's registry."""
    if raw in (None, [], {}):
        return []
    items = [raw] if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("depends_on must be a dict or a list of dicts")
    out, seen = [], set()
    for d in items:
        if not isinstance(d, dict):
            raise ValueError("each depends_on entry must be a dict")
        unknown = set(d) - {"container", "slots", "lanes", "tools"}
        if unknown:
            raise ValueError(f"depends_on: unknown keys {', '.join(sorted(unknown))}")
        owner = d.get("container")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("depends_on entry needs a container id, such as 86box-remote-monitor--i386")
        owner = owner.strip()
        if owner == container:
            raise ValueError("a container can't depend on itself")
        if owner in seen:
            raise ValueError(f"depends_on names {owner} twice")
        seen.add(owner)
        lists = {}
        for k in ("slots", "lanes", "tools"):
            v = d.get(k) or []
            if isinstance(v, str):
                v = [x for x in re.split(r"[,\s]+", v) if x]
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                raise ValueError(f"depends_on {owner}: {k} must be a list of names")
            lists[k] = list(dict.fromkeys(x.strip() for x in v))
        lists["slots"] = [x.upper() for x in lists["slots"]]
        lists["tools"] = [x.strip("{}") for x in lists["tools"]]
        if bool(lists["slots"]) != bool(lists["lanes"]):
            raise ValueError(f"depends_on {owner}: slots and lanes go together, such as "
                             f"slots [\"C\"] with lanes [\"box_binary\"]")
        if not lists["slots"] and not lists["tools"]:
            raise ValueError(f"depends_on {owner}: name the slots and lanes or the tools it takes")
        out.append({"container": owner, **lists})
    return out


def dependencies(container):
    """The container's parents, PARENT["depends_on"] parsed; [] when unset or malformed (logged)."""
    try:
        return parse_dependencies(_parent(container).get("depends_on"), container)
    except ValueError as e:
        print(f"[buildhelper] {container} depends_on ignored: {e}")
        return []


def dependency_allows(container, owner, output_key=None, token=None):
    """True when a depends_on entry of the container lets it take the owner's lane output_key, or tool token."""
    for d in dependencies(container):
        if d["container"] != owner:
            continue
        if output_key is not None and output_key in d["lanes"]:
            return True
        if token is not None and token in d["tools"]:
            return True
    return False


def dependants(container):
    """[{"container", "slots", "lanes", "tools"}] of every container whose depends_on names this one."""
    import apphelpers
    with apphelpers.registry_lock:
        cids = sorted({apphelpers.container_id(i.get("id"), i.get("system"))
                       for i in apphelpers.testfile_registry.values() if i.get("id")})
    out = []
    for cid in cids:
        if cid == container:
            continue
        for d in dependencies(cid):
            if d["container"] == container:
                out.append({**d, "container": cid})
    return out


def borrowed_slots(container, output_key=None):
    """{slot: owner}: PARENT["ab_borrow"] slots whose owner shares a project, then depends_on slots, which win, for
    the lane output_key; with no output_key, depends_on slots of any of their lanes. Only the container's own slots."""
    raw = _parent(container).get("ab_borrow")
    slots = set(container_slots(container))
    out = {}
    if isinstance(raw, dict):
        import projecthelper
        out = {s: o for s, o in raw.items()
               if s in slots and isinstance(o, str) and o and o != container
               and projecthelper.shares_project(container, o)}
    for d in dependencies(container):
        if output_key is None or output_key in d["lanes"]:
            for s in d["slots"]:
                if s in slots:
                    out[s] = d["container"]
    return out


def parse_slots(value):
    """Validated tuple of slot names, or None if `value` isn't a usable list."""
    if not isinstance(value, (list, tuple)) or not value or len(value) > MAX_SLOTS:
        return None
    out = tuple(str(v).strip().upper() for v in value)
    if len(set(out)) != len(out) or not all(_SLOT_RE.match(v) for v in out):
        return None
    return out

# CONFIG key -> (start action, that action's explicit binary param)
IMPLICIT_KEYS = {
    "qemu_binary": ("qemu.start_emu", "qemu_binary"),
    "box_binary":  ("86box.start_emu", "binary"),
}

# lane = output_key (emulator); display names, container page order
KEY_LABELS = {
    "qemu_binary": "QEMU",
    "box_binary":  "86Box",
    "release_zip_win":     "Release Win",
    "release_zip_linux":   "Release Linux",
    "release_zip_macos":   "Release macOS",
    "release_zip_freebsd": "Release FreeBSD",
    "modem_zip":           "Modem",
}

# Offered by the container page's "+ system install" picker.
SYSTEM_PRESETS = (
    {"label": "86Box (system)", "command": "86box", "output_key": "box_binary"},
    {"label": "QEMU i386 (system)", "command": "qemu-system-i386", "output_key": "qemu_binary"},
    {"label": "QEMU x86_64 (system)", "command": "qemu-system-x86_64", "output_key": "qemu_binary"},
    {"label": "QEMU m68k (system)", "command": "qemu-system-m68k", "output_key": "qemu_binary"},
    {"label": "QEMU ppc (system)", "command": "qemu-system-ppc", "output_key": "qemu_binary"},
    {"label": "QEMU sparc (system)", "command": "qemu-system-sparc", "output_key": "qemu_binary"},
)

# Batch orderings offered next to the A & B selectors.
#   interleave: v1/A, v1/B, v2/A, v2/B ...  (each variant doubled up)
#   grouped:    every variant on A, then every variant on B
#   a / b:      one slot only
AB_ORDERS = ("interleave", "grouped", "a", "b")

# Structured Build Input keys (the rest of a slot's overrides stay free-form).
# A build_tool that honours them passes them to prepare_build_src.sh:
#   build_mode      asis: copy the source dir as it sits (dirty tree and all)
#                   pull: fetch build_ref from build_remote and hard-reset onto it
#   build_src_kind  git | dir (dir = plain tree, no .git; asis only)
#   build_src_path  the source dir on the NAS mount
#   build_remote    URL or path pulled from (pull only)
#   build_ref       branch/tag/sha pulled (pull only)
#   build_workdir   where the slot's git dir is saved (overrides the testlist's
#                   slot_config; pull only in the UI)
BUILD_MODES = ("asis", "pull")
SRC_KINDS = ("git", "dir")
SOURCE_INPUT_KEYS = ("build_mode", "build_src_kind", "build_src_path",
                     "build_remote", "build_ref", "build_workdir")

# What a build runs on. "any" = not a native executable (disk image, ISO,
# ROM...), usable by every host.
PLATFORMS = ("linux", "windows", "macos", "freebsd", "opensolaris", "any")

# host platforms, in container-page status column order
RUN_PLATFORMS = ("linux", "windows", "macos", "freebsd", "opensolaris", "unknown")

# Build target = "<platform>_<arch>": linux_x86_64, linux_i586, macos_arm64, macos_universal, freebsd_x86_64,
# windows_x86_64.  A build testlist declares it as CONFIG["build_target"]; a zip or script cannot be sniffed for it.
# A build with no target matches every arch of its platform, so containers that never set one see no change.
# An arch of "universal" matches every arch of its platform.  A consumer asks for one with CONFIG["ab_target"],
# else PARENT["ab_targets"] = {platform: target}, else this host's own target when it is the host that runs it,
# else DEFAULT_ARCH for that platform.
_TARGET_RE = re.compile(r"^([a-z]+)_([a-z0-9_]+)$")
DEFAULT_ARCH = {"linux": "x86_64", "windows": "x86_64", "freebsd": "x86_64", "opensolaris": "x86_64",
                "macos": "arm64"}
_ARCH_ALIASES = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64", "arm64e": "arm64"}

# ELF EI_OSABI (byte 7): FreeBSD/Solaris branded; SYSV(0)/GNU(3) = linux
_ELFOSABI_FREEBSD = 9
_ELFOSABI_SOLARIS = 6

_TOKEN_RE = re.compile(r"\{[^}]+\}")
_schema_lock = threading.Lock()
_schema_ready = False

# (path, size, mtime_ns) -> md5
_md5_cache = {}


class BuildError(Exception):
    """A build can't be registered, selected, or used for a run."""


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
        try:
            _migrate(conn.cursor())
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        _schema_ready = True


def _add_column(cur, table, coldef):
    """ADD COLUMN unless present; any other failure (locked db, ...) must surface, not leave the column missing."""
    cols = [r[1] for r in cur.execute(f"PRAGMA table_info({table})")]
    if cols and coldef.split()[0] not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {coldef}")


def _migrate(cur):
    """Create or upgrade the build tables from any earlier schema, an empty database included."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS build_object (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            container     TEXT NOT NULL,
            test_id       TEXT,
            variant       TEXT,
            report_id     INTEGER,
            created_at    REAL,
            source        TEXT,
            output_key    TEXT,
            orig_path     TEXT,
            store_path    TEXT,
            filename      TEXT,
            file_size     INTEGER,
            md5           TEXT,
            sha256        TEXT,
            repo_path     TEXT,
            git_sha       TEXT,
            git_branch    TEXT,
            git_dirty     INTEGER,
            git_subject   TEXT,
            label         TEXT,
            hidden        INTEGER DEFAULT 0
        )
    """)
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_build_object_container
                   ON build_object (container, id)""")
    _add_column(cur, "build_object", "num INTEGER")
    # num: the per-container build number users see; id stays the global internal key
    # Rows still NULL (first migration, or inserted by a pre-per-project process) take the next free
    # number in id order; COUNT(*) would collide with already-numbered later rows on the unique index.
    for (rid,) in cur.execute("SELECT id FROM build_object WHERE num IS NULL ORDER BY id").fetchall():
        cur.execute("""
            UPDATE build_object SET num = (
                SELECT COALESCE(MAX(o.num), 0) + 1 FROM build_object o
                WHERE o.container = build_object.container)
            WHERE id = ?""", (rid,))
    cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_build_object_num
                   ON build_object (container, num)""")
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_build_object_md5
                   ON build_object (md5)""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS container_ab (
            container  TEXT NOT NULL,
            slot       TEXT NOT NULL,
            build_id   INTEGER,
            PRIMARY KEY (container, slot)
        )
    """)
    pin_ddl = """
        CREATE TABLE IF NOT EXISTS container_ab_pin (
            container  TEXT NOT NULL,
            slot       TEXT NOT NULL,
            platform   TEXT NOT NULL,
            output_key TEXT NOT NULL DEFAULT '',
            build_id   INTEGER NOT NULL,
            PRIMARY KEY (container, slot, platform, output_key)
        )
    """
    cur.execute(pin_ddl)
    if "output_key" not in [r[1] for r in cur.execute("PRAGMA table_info(container_ab_pin)")]:
        cur.execute("ALTER TABLE container_ab_pin RENAME TO container_ab_pin_old")
        cur.execute(pin_ddl)
        cur.execute("""INSERT OR IGNORE INTO container_ab_pin
                         (container, slot, platform, output_key, build_id)
                       SELECT p.container, p.slot, p.platform,
                              COALESCE(bo.output_key, ''), p.build_id
                       FROM container_ab_pin_old p
                       LEFT JOIN build_object bo ON bo.id = p.build_id""")
        cur.execute("DROP TABLE container_ab_pin_old")
    for col in ("platform TEXT", "slot TEXT", "git_layers TEXT", "runtime_prereqs TEXT", "target TEXT"):
        _add_column(cur, "build_object", col)
    cur.execute("UPDATE build_object SET store_path = md5 || '/' || filename "
                "WHERE md5 IS NOT NULL AND filename IS NOT NULL "
                "AND source IS NOT 'system' "
                "AND (store_path IS NULL OR store_path NOT LIKE '%' || md5 || '/' || filename)")
    for r in cur.execute("SELECT id, store_path, orig_path FROM build_object "
                         "WHERE platform IS NULL").fetchall():
        plat = detect_platform(_store_abs(r[1])) or detect_platform(r[2])
        if plat:
            cur.execute("UPDATE build_object SET platform = ? WHERE id = ?",
                        (plat, r[0]))
    for r in cur.execute("SELECT slot, build_id FROM container_ab").fetchall():
        cur.execute("UPDATE build_object SET slot = ? WHERE id = ? AND slot IS NULL",
                    (r[0], r[1]))
    cur.execute("DELETE FROM container_ab")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS container_build_input (
            container  TEXT NOT NULL,
            slot       TEXT NOT NULL,
            overrides  TEXT,
            PRIMARY KEY (container, slot)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS run_build (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id   INTEGER NOT NULL,
            container   TEXT,
            test_id     TEXT,
            slot        TEXT,
            output_key  TEXT,
            path_used   TEXT,
            md5         TEXT,
            build_id    INTEGER
        )
    """)
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_run_build_container
                   ON run_build (container, report_id)""")
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_run_build_report
                   ON run_build (report_id)""")
    _add_column(cur, "run_build", "platform TEXT")
    _add_column(cur, "run_build", "target TEXT")
    had_cell = "cell" in [r[1] for r in cur.execute("PRAGMA table_info(run_build)")]
    _add_column(cur, "run_build", "cell TEXT")
    if not had_cell and cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report'").fetchone():
        # rows from before the column take the cell their report was tagged with
        cur.execute("""
            UPDATE run_build SET cell = (
                SELECT json_extract(r.tags, '$.cell') FROM report r
                WHERE r.id = run_build.report_id AND r.tags IS NOT NULL AND json_valid(r.tags))
            WHERE cell IS NULL
        """)
    # latest_slot_runs: newest report per (test, slot, platform) without a scan
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_run_build_latest
                   ON run_build (container, test_id, slot, platform, report_id)""")
    cur.execute("""
        UPDATE run_build SET platform = (
            SELECT bo.platform FROM build_object bo
            WHERE bo.id = run_build.build_id AND bo.platform != 'any')
        WHERE platform IS NULL AND build_id IS NOT NULL
    """)
    cur.execute("""
        UPDATE run_build SET platform = (
            SELECT bo.platform FROM build_object bo
            WHERE bo.report_id = run_build.report_id AND bo.platform != 'any'
            ORDER BY bo.id LIMIT 1)
        WHERE platform IS NULL
    """)
    # tool registry: one row per tool_build artifact (e.g. SERTEST.EXE, floppy image)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tool_object (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            container   TEXT NOT NULL,
            name        TEXT NOT NULL,
            test_id     TEXT,
            variant     TEXT,
            report_id   INTEGER,
            created_at  REAL,
            orig_path   TEXT,
            store_path  TEXT,
            filename    TEXT,
            file_size   INTEGER,
            md5         TEXT,
            src_hash    TEXT,
            src_paths   TEXT,
            label       TEXT,
            hidden      INTEGER DEFAULT 0
        )
    """)
    cur.execute("""CREATE INDEX IF NOT EXISTS ix_tool_object_container
                   ON tool_object (container, name, id)""")
    _add_column(cur, "report", "total_duration REAL")


def resolve_value(value, config):
    """CONFIG value with {tokens} resolved against CONFIG; None if any is unresolved."""
    if value is None:
        return None
    resolved = db._resolve_config(str(value), config)
    return None if _TOKEN_RE.search(resolved) else resolved


def file_hashes(path, want_sha256=False):
    """(md5, sha256-or-None) of a file, md5 cached by size+mtime."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns)
    if not want_sha256 and key in _md5_cache:
        return _md5_cache[key], None
    md5 = hashlib.md5()
    sha = hashlib.sha256() if want_sha256 else None
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            md5.update(chunk)
            if sha:
                sha.update(chunk)
    _md5_cache[key] = md5.hexdigest()
    return md5.hexdigest(), (sha.hexdigest() if sha else None)


_GIT = (shutil.which("git")
        or next((p for p in (r"C:\msys64\usr\bin\git.exe",
                             r"C:\msys64\ucrt64\bin\git.exe")
                 if os.path.isfile(p)), None))


def _git(repo, *args):
    if not _GIT:
        return None
    try:
        r = subprocess.run([_GIT, "-c", "safe.directory=*", "-C", repo, *args],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _compose_layers(repo):
    """The layers compose_build_src.sh recorded in repo's git dir, or None for an ordinary checkout."""
    gitdir = _git(repo, "rev-parse", "--absolute-git-dir")
    path = gitdir and os.path.join(gitdir, "compose_layers.json")
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def git_info(repo):
    """{sha, branch, dirty, subject} of a working tree, or {} if not one.

    A composed tree, a base slot plus a branch slot of the same fork, reports the branch layer's
    sha and subject, a branch of "base + branch" and dirty when any layer is, and git_layers with each
    layer as JSON.
    """
    if not repo or not os.path.isdir(repo):
        return {}
    sha = _git(repo, "rev-parse", "HEAD")
    if not sha:
        return {}
    comp = _compose_layers(repo)
    if comp:
        gits = [l for l in comp.get("layers", []) if l.get("sha")]
        top = next((l for l in gits if l.get("role") == "branch"), gits[-1] if gits else None)
        if top:
            return {
                "git_sha":     top["sha"],
                "git_branch":  " + ".join(f"{l.get('slot')}:{l.get('branch')}" for l in gits),
                "git_dirty":   1 if any(l.get("dirty") for l in gits) else 0,
                "git_subject": _git(top.get("path") or repo, "log", "-1", "--format=%s", top["sha"]),
                "git_layers":  json.dumps(comp),
            }
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    return {
        "git_sha":     sha,
        "git_branch":  _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "git_dirty":   1 if status else 0,
        "git_subject": _git(repo, "log", "-1", "--format=%s"),
    }


def host_platform():
    """The platform this runner process is on, in PLATFORMS' vocabulary."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("freebsd"):
        return "freebsd"
    if sys.platform.startswith(("sunos", "solaris")):
        return "opensolaris"
    return "linux"


def detect_platform(path):
    """Platform a build output runs on, from its first bytes (native executables only; else "any"); None if unreadable."""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except (OSError, TypeError):
        return None
    if head[:4] == b"\x7fELF":
        if len(head) > 7 and head[7] == _ELFOSABI_FREEBSD:
            return "freebsd"
        if len(head) > 7 and head[7] == _ELFOSABI_SOLARIS:
            return "opensolaris"
        return "linux"
    if head[:2] == b"MZ":
        return "windows"
    if head[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",
                b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe"):
        return "macos"
    return "any"


def runs_on(build, platform):
    return (build or {}).get("platform") in (platform, "any")


def normalize_target(value):
    """A build target as stored, or None for an empty value; BuildError when malformed or of an unknown platform."""
    if value in (None, ""):
        return None
    t = str(value).strip().lower()
    m = _TARGET_RE.match(t)
    if not m or m.group(1) not in PLATFORMS or m.group(1) == "any":
        raise BuildError(f"build target {value!r} must be <platform>_<arch>, platform one of "
                         f"{', '.join(p for p in PLATFORMS if p != 'any')}, such as linux_x86_64")
    return f"{m.group(1)}_{_ARCH_ALIASES.get(m.group(2), m.group(2))}"


def target_platform(target):
    """The platform part of a target, or None."""
    m = _TARGET_RE.match(target or "")
    return m.group(1) if m else None


def host_target():
    """This runner's own target, such as linux_x86_64."""
    import platform as _platform
    arch = (_platform.machine() or "").lower()
    return f"{host_platform()}_{_ARCH_ALIASES.get(arch, arch) or DEFAULT_ARCH.get(host_platform(), 'x86_64')}"


def wanted_target(container, platform, target=None):
    """The target a run on `platform` asks for: the consumer's own, PARENT["ab_targets"], this host's, else DEFAULT_ARCH."""
    if target:
        return normalize_target(target)
    per = _parent(container).get("ab_targets")
    if isinstance(per, dict) and per.get(platform):
        return normalize_target(per[platform])
    if platform == host_platform():
        return host_target()
    return f"{platform}_{DEFAULT_ARCH.get(platform, 'x86_64')}"


def target_matches(build_target, want):
    """True when a build of `build_target` serves a run that wants `want`. Either one unset matches."""
    if not build_target or not want or build_target == want:
        return True
    return (build_target.endswith("_universal")
            and target_platform(build_target) == target_platform(want))


def _split_platform(value):
    """(platform, target) from a pin key, which is a platform or a target."""
    plat = target_platform(value)
    return (plat, value) if plat else (value, None)


def store_rel_error(rel):
    """Why `rel` is not a valid store_path, or None.  A stored build/tool lives ONLY under BUILD_STORE (the NAS),
    as "<container>/<md5>/<filename>": never an absolute path, a drive letter (R: is the Windows builder's ramdisk,
    gone on reboot), a backslash path or one that climbs out with "..".  orig_path keeps where it was built."""
    if not rel or not isinstance(rel, str):
        return "empty store path"
    if os.path.isabs(rel) or rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel) or "\\" in rel:
        return f"store path {rel!r} is not relative to the build store"
    if any(p in ("", ".", "..") for p in rel.split("/")):
        return f"store path {rel!r} leaves the build store"
    root, full = _store_realpaths(rel)
    if os.path.commonpath([root, full]) != root:
        return f"store path {rel!r} resolves outside the build store ({full})"
    return None


_store_real_cache = {}      # (BUILD_STORE, rel) -> (realpath of the store, realpath of rel in it)


def _store_realpaths(rel):
    """Memoized realpaths for store_rel_error: store entries are content-addressed and never re-pointed, and an
    uncached realpath is one lstat per path component on the NAS, for every build row of every page."""
    key = (BUILD_STORE, rel)
    hit = _store_real_cache.get(key)
    if hit is None:
        root = os.path.realpath(BUILD_STORE)
        hit = (root, os.path.realpath(os.path.join(root, *rel.split("/"))))
        if len(_store_real_cache) > 20000:
            _store_real_cache.clear()
        _store_real_cache[key] = hit
    return hit


def _store_abs(rel):
    """store_path as this host opens it.  Anything outside BUILD_STORE resolves to None (never opened)."""
    if not rel or store_rel_error(rel):
        return None
    return os.path.join(BUILD_STORE, *rel.split("/"))


def _chmod_777(path):
    try:
        os.chmod(path, 0o777)
    except OSError:
        pass


def store_subdir(container):
    """Container's directory name under BUILD_STORE (safe on every OS); None/empty = old flat layout."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", container or "").strip("-.") or None


def _snapshot(path, md5, container=None):
    """Copy a build output into the content-addressed store once per md5 per container -> store_path "<container>/<md5>/<filename>"."""
    name = os.path.basename(path)
    sub = store_subdir(container)
    rel = "/".join(p for p in (sub, md5, name) if p)
    dest_dir = os.path.join(BUILD_STORE, *rel.split("/")[:-1])
    dest = os.path.join(dest_dir, name)
    if not os.path.exists(dest):
        os.makedirs(dest_dir, exist_ok=True)
        for d in (os.path.join(BUILD_STORE, sub) if sub else None, dest_dir):
            if d:
                _chmod_777(d)
        tmp = dest + ".partial"
        shutil.copyfile(path, tmp)
        _chmod_777(tmp)
        os.replace(tmp, dest)
    return rel


def _output_keys(config):
    keys = config.get("build_output")
    if not keys:
        return []
    return [keys] if isinstance(keys, str) else [k for k in keys if k]


def _check_slot(slot, container=None):
    if slot is None:
        return
    allowed = container_slots(container)
    if slot not in allowed:
        raise BuildError(f"slot must be one of {', '.join(allowed)}")


def capture_build(path, output_key, repo=None, platform=None, container=None):
    """Host-side half of registering a build: hash, snapshot into BUILD_STORE, read git state -> JSON-able dict for _insert_captured() (resultstore)."""
    if not path or not os.path.isfile(path):
        raise BuildError(f"build output not found: {path}")
    if platform is not None and platform not in PLATFORMS:
        raise BuildError(f"platform must be one of {', '.join(PLATFORMS)}")
    md5, sha256 = file_hashes(path, want_sha256=True)
    return {"output_key": output_key, "orig_path": path,
            "store_path": _snapshot(path, md5, container),
            "filename": os.path.basename(path), "file_size": os.path.getsize(path),
            "md5": md5, "sha256": sha256, "repo_path": repo,
            "platform": platform or detect_platform(path),
            "runtime_prereqs": json.dumps(file_runtime_prereqs(path)), **git_info(repo)}


def _insert_build(container, *, path, output_key, source, repo=None,
                  test_id=None, variant=None, report_id=None, label=None,
                  platform=None, slot=None):
    _check_slot(slot, container)
    return _insert_captured(container, capture_build(path, output_key, repo, platform, container),
                            source=source, test_id=test_id, variant=variant,
                            report_id=report_id, label=label, slot=slot)


def _insert_captured(container, cap, *, source, test_id=None, variant=None,
                     report_id=None, label=None, slot=None):
    _check_slot(slot, container)
    err = store_rel_error(cap.get("store_path"))
    if err:
        raise BuildError(f"refusing to register {cap.get('filename')!r} (built at {cap.get('orig_path')}): {err}")
    ensure_schema()
    conn = _connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO build_object
            (container, test_id, variant, report_id, created_at, source,
             output_key, orig_path, store_path, filename, file_size, md5,
             sha256, repo_path, git_sha, git_branch, git_dirty, git_subject,
             label, platform, slot, git_layers, runtime_prereqs, target, num)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                (SELECT COALESCE(MAX(num), 0) + 1 FROM build_object WHERE container = ?))
    """, (container, test_id, variant, report_id, time.time(), source,
          cap["output_key"], cap["orig_path"], cap["store_path"], cap["filename"],
          cap["file_size"], cap["md5"], cap["sha256"], cap.get("repo_path"),
          cap.get("git_sha"), cap.get("git_branch"), cap.get("git_dirty"),
          cap.get("git_subject"), label, cap["platform"], slot, cap.get("git_layers"),
          cap.get("runtime_prereqs"), cap.get("target"), container))
    build_id = cur.lastrowid
    conn.commit()
    conn.close()
    return build_id


def register_from_run(container, test_id, variant, report_id, config, slot=None):
    """Register what a finished, passing tool run produced -> new build ids.
    slot: for a "Build A"/"Build B" run (get_build_inputs/set_build_input); the new build joins that slot's list.
    """
    return insert_captured_from_run(container, test_id, variant, report_id,
                                    capture_from_run(test_id, config, container), slot=slot)


def capture_from_run(test_id, config, container=None):
    """capture_build() for every build_output of a finished tool run (host-side half).
    CONFIG["build_platform"] (one of PLATFORMS) overrides magic-byte detection, for outputs that are not native
    executables but still belong to one OS (a release zip): without it they register as "any" and their pins
    land under whichever platform the pinning UI ran on.
    CONFIG["build_target"], such as linux_i586, is stored on each build and sets the platform when build_platform
    is unset. CONFIG["build_slot_fixed"] puts every build of this testlist into that slot, whatever slot the
    run was launched for: one product per slot, such as A = Qt and B = c89."""
    repo = resolve_value(config.get("build_repo"), config)
    platform = config.get("build_platform") or None
    try:
        target = normalize_target(resolve_value(config.get("build_target"), config))
    except BuildError as e:
        print(f"[buildhelper] {test_id}: {e}; nothing registered")
        return []
    if target and platform and target_platform(target) != platform:
        print(f"[buildhelper] {test_id}: build_target {target} is not a {platform} target; nothing registered")
        return []
    platform = platform or target_platform(target)
    fixed = str(config.get("build_slot_fixed") or "").strip().upper() or None
    caps = []
    for key in _output_keys(config):
        path = resolve_value(config.get(key), config)
        if not path:
            print(f"[buildhelper] {test_id}: build_output {key!r} does not resolve")
            continue
        try:
            cap = capture_build(path, key, repo, platform=platform, container=container)
        except (BuildError, OSError) as e:
            print(f"[buildhelper] {test_id}: could not register {key}: {e}")
            continue
        cap["target"], cap["slot_fixed"] = target, fixed
        caps.append(cap)
    return caps


BUILD_BUTTON_MODES = ("ab", "single")


def build_button_slot(config):
    """CONFIG["build_buttons"] of a build tool -> None for one Build button per slot, or the slot its one Build
    button launches: build_slot_fixed, or "" for a plain run. Unset means "single" when build_slot_fixed is set,
    since every build lands in that slot anyway."""
    config = config or {}
    fixed = str(config.get("build_slot_fixed") or "").strip().upper()
    mode = str(config.get("build_buttons") or "").strip().lower() or ("single" if fixed else "ab")
    if mode not in BUILD_BUTTON_MODES:
        print(f"[buildhelper] build_buttons {mode!r} is not one of {BUILD_BUTTON_MODES}; using 'ab'")
        mode = "ab"
    return fixed if mode == "single" else None


def _default_run_slot(container):
    """A build tracker without ab_testing has one plain Build button (no "Build A"): its builds join the first slot's list so slot A follows the newest build."""
    try:
        import apiv1, apphelpers
        _, dirpath = apiv1._container_dir(container)
        parent = (apphelpers.load_parent(dirpath) if dirpath else None) or {}
    except Exception:
        return None
    if parent.get("build_tracker") and not parent.get("ab_testing"):
        return container_slots(container)[0]
    return None


def check_new_build(build_id):
    """Is the build just registered the one its slot now resolves to? -> warning text, or None.
    New build -> pinned/current? -> no: a pin or a missing stored file is holding the slot on something else.
    """
    b = get_build(build_id)
    if not b or not b.get("slot") or not b.get("platform") or b.get("hidden"):
        return None
    platform = host_platform() if b["platform"] == "any" else b["platform"]
    st = slot_state(b["container"], platform, b.get("output_key"), target=b.get("target")).get(b["slot"])
    if not st or (st["build"] and st["build"]["id"] == b["id"]):
        return None
    cur = st["build"]
    why = st["warning"] or "the slot resolves to another build"
    return (f"new build #{b['num']} ({platform}) is NOT slot {b['slot']}'s current build; "
            f"slot resolves to {('#' + str(cur['num'])) if cur else 'nothing'} -- {why}")


def insert_captured_from_run(container, test_id, variant, report_id, caps, slot=None):
    """DB half of register_from_run: file capture_from_run()'s output -> new build ids."""
    ids = []
    default = _default_run_slot(container)
    for cap in caps:
        fixed = cap.get("slot_fixed")
        if fixed and slot and fixed != slot:
            print(f"[buildhelper] {test_id}: launched as Build {slot}, registered into slot {fixed} "
                  f"because the testlist sets build_slot_fixed")
        try:
            ids.append(_insert_captured(container, cap, source="run", test_id=test_id,
                                        variant=variant, report_id=report_id,
                                        slot=fixed or slot or default or None))
        except BuildError as e:
            print(f"[buildhelper] {test_id}: could not register {cap.get('output_key')}: {e}")
    if ids:
        try:
            removed = prune_store(container)
            if removed:
                print(f"[buildhelper] {container}: build_keep removed {len(removed)} old snapshot(s)")
        except Exception as e:
            print(f"[buildhelper] {container}: prune failed: {e}")
    for bid in ids:
        w = check_new_build(bid)
        if w:
            print(f"[buildhelper] WARNING {container}: {w}")
            try:
                import errorlog
                errorlog.log("build", w, test_id=test_id, level="warn")
            except Exception:
                pass
    return ids


PRUNE_GRACE_S = 6 * 3600


def prune_store(container, keep=None, now=None):
    """Delete snapshot files of builds beyond the newest `keep` per slot, lane and platform. `keep` defaults to
    PARENT["build_keep"]; without one nothing is deleted. Spared: builds pinned in any container, snapshots shared with a kept build, and builds whose
    next newer build is younger than PRUNE_GRACE_S, since a run queued before that may still start on them.
    Returns the removed store paths."""
    keep = _parent(container).get("build_keep") if keep is None else keep
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 1:
        return []
    now = time.time() if now is None else now
    ensure_schema()
    conn = _connect()
    rows = [dict(r) for r in conn.execute(
        "SELECT id, slot, output_key, platform, store_path, created_at, source FROM build_object "
        "WHERE container = ? ORDER BY id DESC", (container,)).fetchall()]
    pinned = {r[0] for r in conn.execute("SELECT build_id FROM container_ab_pin").fetchall()}
    conn.close()
    groups, kept, doomed = {}, set(), []
    for r in rows:
        if r["source"] == "system" or not r["store_path"]:
            continue
        g = groups.setdefault((r["slot"], r["output_key"], r["platform"]), [])
        successor = g[-1] if g else None
        g.append(r)
        if (len(g) <= keep or r["id"] in pinned
                or (successor and now - (successor["created_at"] or now) < PRUNE_GRACE_S)):
            kept.add(r["store_path"])
        else:
            doomed.append(r["store_path"])
    removed = []
    for rel in dict.fromkeys(doomed):
        if rel in kept or store_rel_error(rel):
            continue
        full = _store_abs(rel)
        if not full or not os.path.isfile(full):
            continue
        os.remove(full)
        removed.append(full)
        try:
            os.rmdir(os.path.dirname(full))
        except OSError:
            pass
    return removed


def get_build_inputs(container):
    """{"A": {CONFIG key: value}, "B": {...}}: overrides merged onto a build_tool's CONFIG for "Build A"/"Build B" (e.g. target_branch); {} if none."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute(
        "SELECT slot, overrides FROM container_build_input WHERE container = ?",
        (container,)).fetchall()
    conn.close()
    picked = {r["slot"]: (json.loads(r["overrides"]) if r["overrides"] else {}) for r in rows}
    return {s: picked.get(s, {}) for s in container_slots(container)}


def _validate_source_input(overrides):
    """Drop blank source keys; refuse combinations prepare_build_src.sh can't honour."""
    out = {k: v for k, v in overrides.items()
           if not (k in SOURCE_INPUT_KEYS and (v is None or str(v).strip() == ""))}
    mode = out.get("build_mode")
    kind = out.get("build_src_kind")
    if mode is not None and mode not in BUILD_MODES:
        raise BuildError(f"build_mode must be one of {', '.join(BUILD_MODES)}")
    if kind is not None and kind not in SRC_KINDS:
        raise BuildError(f"build_src_kind must be one of {', '.join(SRC_KINDS)}")
    if kind == "dir" and mode == "pull":
        raise BuildError("a plain (non-git) source dir can only be built as-is, not pulled")
    return out


def apply_build_input(config, slot, overrides):
    """CONFIG for a "Build <slot>" run: testlist CONFIG < its "slot_config" < the slot's stored inputs < build_slot (for {build_slot} tokens)."""
    return {**config, **(config.get("slot_config") or {}), **(overrides or {}),
            "build_slot": slot}


SLOTSTACK_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slotstack_compose.sh")


def slot_stacks(container):
    """{slot: stack} from PARENT["slot_stacks"]: a slot built from branches of the same fork laid over a base slot.

    PARENT = {..., "build_slots": ["A", "B", "C", "D"],
              "slot_stacks": {"C": {"base": "A", "fork_base": "origin/master",
                                    "glue": "{projbasedir}{projdir}/prereqs/ab_glue/C_on_A.patch",
                                    "workdir": "..."},
                              "D": {"base": "A", "layers": ["B", "C"], "fork_base": "origin/master",
                                    "glue": ["{projbasedir}{projdir}/prereqs/ab_glue/C_on_A.patch"]}}}

    "Build C" of any build_tool then builds C's changes over fork_base on top of A's tree, as it sits, plus the
    optional glue patch, in a composed tree of its own; testlists need nothing for it. "layers" names the branch
    slots laid on the base in order, each one's own checkout; without it the only layer is the slot itself. A slot
    with layers needs no checkout of its own. glue is one patch or a list, applied after the layers. workdir
    defaults to <dir>/<base><layers>/<name> when the slot's build_workdir is <dir>/<slot>/<name>, e.g. AC or ABC.
    """
    raw = _parent(container).get("slot_stacks")
    if not isinstance(raw, dict):
        return {}
    slots = container_slots(container)
    out = {}
    for slot, st in raw.items():
        if not (isinstance(st, dict) and slot in slots and st.get("base") in slots and st.get("base") != slot
                and st.get("fork_base")):
            continue
        layers = st.get("layers") or [slot]
        if not isinstance(layers, list) or any(l not in slots or l == st["base"] for l in layers):
            continue
        out[slot] = {**st, "layers": list(layers)}
    return out


def stack_glue(st):
    """A stack's glue patches as a list, unresolved."""
    g = st.get("glue")
    return [x for x in (g if isinstance(g, list) else [g]) if x]


def stack_host_dir(work, host):
    """work with the building host in its parent dir name: GIT_SRC_DIR/ABC/86Box -> GIT_SRC_DIR/ABC@host/86Box.
    Tree paths are share paths with forward slashes on every host, so this uses posixpath: on a Windows node
    os.path would join with a backslash and the manager, which composes for Windows, would make one dir whose name
    holds the backslashes.
    Each host composes and builds in its own tree, so a compose on one host never rewrites files another host's
    build is reading, and each host's incremental build keeps its own object files."""
    host = re.sub(r"[^A-Za-z0-9._<>-]", "_", host or "local")
    parent, name = posixpath.split(work.rstrip("/"))
    return posixpath.join(f"{parent}@{host}", name)


def apply_slot_stack(config, container, slot, inputs, host=None):
    """CONFIG for "Build <slot>" when PARENT["slot_stacks"] stacks that slot, else None.

    config is the testlist CONFIG before apply_build_input; inputs is get_build_inputs(container). The result builds
    in the composed tree, as-is and in place, and carries "_slot_stack" for runsession to compose before step 1.
    The tree is the building host's own, see stack_host_dir; host defaults to this host.
    """
    st = slot_stacks(container).get(slot)
    if not st:
        return None
    base = st["base"]
    base_cfg = apply_build_input(config, base, inputs.get(base) or {})
    slot_cfg = apply_build_input(config, slot, inputs.get(slot) or {})
    base_tree = resolve_value(base_cfg.get("build_workdir"), base_cfg)
    slot_tree = resolve_value(slot_cfg.get("build_workdir"), slot_cfg)
    layers = []
    for layer in st["layers"]:
        lcfg = apply_build_input(config, layer, inputs.get(layer) or {})
        layers.append({"slot": layer, "tree": resolve_value(lcfg.get("build_workdir"), lcfg)})
    if not base_tree or not slot_tree or not all(l["tree"] for l in layers):
        raise BuildError(f"slot {slot} is stacked on {base}, but the testlist has no build_workdir for every layer")
    work = resolve_value(st.get("workdir"), slot_cfg) if st.get("workdir") else None
    tag = base + "".join(l["slot"] for l in layers)
    if not work:
        parent, name = posixpath.split(slot_tree.rstrip("/"))
        work = (posixpath.join(posixpath.dirname(parent), tag, name)
                if posixpath.basename(parent) == slot else f"{slot_tree.rstrip('/')}.stack-{tag}")
    if host is None:
        import clusterhelper
        host = clusterhelper.me()
    work = stack_host_dir(work, host)
    glue = [g for g in (resolve_value(x, slot_cfg) for x in stack_glue(st)) if g]
    return {**slot_cfg, "build_workdir": work, "build_mode": "asis", "build_src_kind": "git",
            "build_src_path": work, "build_remote": "", "build_ref": "",
            "_slot_stack": {"container": container, "base_slot": base, "base_tree": base_tree, "slot": slot,
                            "branch_tree": layers[-1]["tree"], "layers": layers,
                            "fork_base": st["fork_base"], "glue": glue, "workdir": work}}


def release_slot(container, config):
    """The slot a plain run of a release list builds as: PARENT["release_slot"] when the testlist's build_output is
    one of PARENT["release_lanes"], else None. "Build <slot>" on the same list still picks its own slot."""
    parent = _parent(container)
    slot = parent.get("release_slot")
    lanes = set(parent.get("release_lanes") or [])
    if not slot or slot not in container_slots(container) or not config.get("build_tool"):
        return None
    out = config.get("build_output")
    keys = out if isinstance(out, list) else [out]
    return slot if lanes.intersection(k for k in keys if k) else None


_MASTER_CACHE = {}          # fork url -> (time, sha) of its master, from git ls-remote
_MASTER_TTL = 600


_REFRESHING = set()         # cache keys with a background refresh in flight
_refresh_lock = threading.Lock()


def _refresh_later(key, fn, *args):
    """Run fn(*args) on a daemon thread unless a refresh of key is already running."""
    with _refresh_lock:
        if key in _REFRESHING:
            return
        _REFRESHING.add(key)

    def run():
        try:
            fn(*args)
        except Exception as e:
            print(f"[buildhelper] refresh {key}: {type(e).__name__}: {e}")
        finally:
            with _refresh_lock:
                _REFRESHING.discard(key)
    threading.Thread(target=run, daemon=True, name="git-refresh").start()


def _fork_master(url, ref="master"):
    """The fork's current master sha, from git ls-remote cached for _MASTER_TTL seconds; None when unreachable.
    An expired entry is returned as it is while a background ls-remote replaces it."""
    if not url or not _GIT:
        return None
    hit = _MASTER_CACHE.get((url, ref))
    if hit and time.time() - hit[0] < _MASTER_TTL:
        return hit[1]
    if hit:
        _refresh_later(("master", url, ref), _fork_master_now, url, ref)
        return hit[1]
    return _fork_master_now(url, ref)


def _fork_master_now(url, ref):
    sha = None
    try:
        r = subprocess.run([_GIT, "ls-remote", url, f"refs/heads/{ref}"], capture_output=True, text=True,
                           timeout=8, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if r.returncode == 0 and r.stdout.strip():
            sha = r.stdout.split()[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    _MASTER_CACHE[(url, ref)] = (time.time(), sha)
    return sha


_SLOT_GIT_CACHE = {}        # workdir -> (time, stamp, info)
_SLOT_GIT_TTL = 30


def _git_stamp(wd):
    """mtimes of the checkout's .git/index and HEAD: a commit, checkout or add changes them, an edit does not."""
    out = []
    for name in ("index", "HEAD"):
        try:
            out.append(os.stat(os.path.join(wd, ".git", name)).st_mtime_ns)
        except OSError:
            out.append(None)
    return tuple(out)


def _slot_git_info(wd):
    """Branch, head, change count, fork and master base of a slot checkout. Cached for _SLOT_GIT_TTL seconds or
    until the stamp moves: git status walks the whole work tree, thousands of NAS round trips per slot.
    Past the TTL with the same stamp, the cached info is returned while a background git status replaces it."""
    if not wd:
        return {"git": False}
    stamp = _git_stamp(wd)
    hit = _SLOT_GIT_CACHE.get(wd)
    if hit and hit[1] == stamp:
        if time.time() - hit[0] >= _SLOT_GIT_TTL:
            _refresh_later(("slot_git", wd), _slot_git_now, wd, stamp)
        return hit[2]
    return _slot_git_now(wd, stamp)


def _slot_git_now(wd, stamp):
    head = _git(wd, "rev-parse", "HEAD")
    info = {"git": bool(head)}
    if head:
        status = _git(wd, "status", "--porcelain") or ""
        info.update({
            "branch": _git(wd, "rev-parse", "--abbrev-ref", "HEAD"),
            "head": head,
            "changes": len([l for l in status.splitlines() if l.strip()]),
            "fork": _git(wd, "config", "--get", "remote.origin.url"),
            "base": _git(wd, "merge-base", "HEAD", "origin/master"),
        })
    _SLOT_GIT_CACHE[wd] = (time.time(), stamp, info)
    return info


def slot_map(container, tool_configs):
    """How the container's slots relate: one row per slot with its label, source dir, branch, the slot it is stacked on
    and the composed dir it builds in, and its master base; plus whether every slot is a checkout of one fork and sits
    on that fork's current master.

    latest: the newest build registered in the slot, by build number, or None:
    {"num", "ref", "output_key", "platform", "target", "git_sha", "git_dirty", "created_at"}.

    A slot's base is the merge base of its HEAD and its own origin/master. "on" = that is the fork's master now,
    "behind" = an older master, with the count when the newer commit is in that checkout, "stale" = the checkout has
    not fetched the current master, "none" = no git checkout.
    """
    labels, stacks = slot_labels(container), slot_stacks(container)
    inputs = get_build_inputs(container)
    rows = []
    for slot in container_slots(container):
        wd, is_git = slot_workdir(container, slot, tool_configs)
        info = _slot_git_info(wd)
        row = {"slot": slot, "label": labels.get(slot, ""), "dir": wd, "git": info["git"],
               "stacked_on": (stacks.get(slot) or {}).get("base"), "builds_in": None,
               "stacked_by": sorted(s for s, st in stacks.items() if st.get("base") == slot)}
        if row["stacked_on"]:
            for _label, cfg in tool_configs:
                try:
                    st = apply_slot_stack(cfg, container, slot, inputs, host="<host>")
                except BuildError:
                    st = None
                if st:
                    row["builds_in"] = st["_slot_stack"]["workdir"]
                    row["fork_base"] = st["_slot_stack"]["fork_base"]
                    break
        if row["git"]:
            row.update({k: v for k, v in info.items() if k != "git"})
        rows.append(row)
    newest = {}
    for bld in list_builds(container, limit=100000):
        if bld.get("slot") and bld.get("num") is not None and bld["num"] > (newest.get(bld["slot"]) or {}).get("num", -1):
            newest[bld["slot"]] = bld
    for row in rows:
        bld = newest.get(row["slot"])
        row["latest"] = bld and {"num": bld["num"], "ref": bld.get("ref"), "output_key": bld.get("output_key"),
                                 "platform": bld.get("platform"), "target": bld.get("target") or "",
                                 "git_sha": bld.get("git_sha") or "", "git_dirty": bool(bld.get("git_dirty")),
                                 "created_at": bld.get("created_at")}
    forks = {r.get("fork") for r in rows if r["git"]}
    fork = next(iter(forks)) if len(forks) == 1 else None
    master = _fork_master(fork) if fork else None
    for r in rows:
        if not r["git"]:
            r["master_state"] = "none"
        elif not master or not r.get("base"):
            r["master_state"] = "unknown"
        elif r["base"] == master:
            r["master_state"] = "on"
        elif _git(r["dir"], "cat-file", "-e", f"{master}^{{commit}}") is not None:
            r["master_state"] = "behind"
            r["behind"] = int(_git(r["dir"], "rev-list", "--count", f"{r['base']}..{master}") or 0)
        else:
            r["master_state"] = "stale"
    git_rows = [r for r in rows if r["git"]]
    return {"fork": fork, "same_fork": bool(git_rows) and len(forks) == 1, "master": master,
            "all_on_master": bool(git_rows) and all(r["master_state"] == "on" for r in git_rows),
            "slots": rows}


def _compose_on_manager(container, stack):
    """POST the stack to the manager's /slots/compose, for a Windows node, which never runs git on the share."""
    import urllib.request
    import authz
    try:
        import clusterhelper
        mgr = clusterhelper.manager_host()
        url = clusterhelper.host_url(mgr)[0] if mgr else None
    except Exception as e:
        return False, f"no manager to compose on: {type(e).__name__}: {e}"
    if not url:
        return False, f"no URL for the manager {mgr!r} to compose slot {stack.get('slot')} on"
    req = urllib.request.Request(f"{url.rstrip('/')}/api/v1/containers/{container}/slots/compose",
                                 data=json.dumps({"stack": stack}).encode(), method="POST",
                                 headers=authz.internal_headers({"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=660) as r:
            data = (json.load(r) or {}).get("data") or {}
    except Exception as e:
        return False, f"compose on the manager {mgr} at {url} failed: {type(e).__name__}: {e}"
    return bool(data.get("ok")), f"composed on the manager {data.get('host') or mgr}\n{data.get('output', '')}"


def compose_slot_stack(stack, remote=None, container=None):
    """Run slotstack_compose.sh for apply_slot_stack's "_slot_stack" -> (ok, output).

    remote None = compose on the manager when this host is Windows, since Windows runs no git on the share; the
    composed tree is on the share, so the Windows build copies it to its RAM disk as from any other tree."""
    if remote is None:
        remote = sys.platform.startswith("win")
    if remote:
        return _compose_on_manager(container or stack.get("container"), stack)
    layers = stack.get("layers") or [{"slot": stack["slot"], "tree": stack["branch_tree"]}]
    glue = stack.get("glue") or []
    glue = glue if isinstance(glue, list) else [glue]
    args = [f"{l['slot']}={l['tree']}" for l in layers] + [f"glue={g}" for g in glue if g]
    bash = "bash"
    if sys.platform.startswith("win"):
        bash = os.environ.get("WINDOWS_BASH_BIN") or r"C:\msys64\usr\bin\bash.exe"
    cmd = [bash, SLOTSTACK_SCRIPT, stack["base_slot"], stack["base_tree"], stack["fork_base"], stack["workdir"], *args]
    env = dict(os.environ)
    if sys.platform.startswith("win"):
        env.setdefault("MSYSTEM", "UCRT64")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{' '.join(cmd)}: {e}"
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def slot_workdir(container, slot, tool_configs):
    """(path, is_git): the slot's git dir (stored override, else slot_config) and whether a git tree is there."""
    over = get_build_inputs(container).get(slot) or {}
    for _label, cfg in tool_configs:
        merged = apply_build_input(cfg, slot, over)
        path = resolve_value(merged.get("build_workdir"), merged)
        if path:
            return path, os.path.isdir(os.path.join(path, ".git"))
    return None, False


def set_build_input(container, slot, overrides):
    _check_slot(slot, container)
    if slot is None:
        raise BuildError(f"slot must be one of {', '.join(container_slots(container))}")
    if not isinstance(overrides, dict):
        raise BuildError("overrides must be a CONFIG key/value object")
    overrides = _validate_source_input(overrides)
    ensure_schema()
    conn = _connect()
    conn.execute("""INSERT OR REPLACE INTO container_build_input (container, slot, overrides)
                    VALUES (?,?,?)""",
                 (container, slot, json.dumps(overrides)))
    conn.commit()
    conn.close()
    return get_build_inputs(container)


def register_manual(container, path, output_key, repo=None, label=None,
                    platform=None, slot=None):
    """Register a build made outside the runner (tracker). platform None = detect."""
    if not output_key:
        raise BuildError("output_key is required: it is the CONFIG key variants read the build from")
    path = os.path.abspath(os.path.expanduser(path or ""))
    repo = os.path.abspath(os.path.expanduser(repo)) if repo else None
    return _insert_build(container, path=path, output_key=output_key,
                         source="manual", repo=repo, label=label or None,
                         platform=platform or None, slot=slot or None)


def resolve_system(command):
    """System build command as this host runs it (existing absolute path, else PATH lookup); None if not installed."""
    if not command:
        return None
    if os.path.isabs(command) or re.match(r"^[A-Za-z]:[\\/]", command):
        return command if os.path.isfile(command) else None
    return shutil.which(command)


def register_system(container, command, output_key, label=None,
                    platform="any", slot=None):
    """Register the installed emulator package as a build row (by command, resolved per host); platform narrows to one OS."""
    command = (command or "").strip()
    if not command:
        raise BuildError("command is required, e.g. 86box or qemu-system-i386")
    if not output_key:
        raise BuildError("output_key is required: it is the CONFIG key variants read the build from")
    platform = platform or "any"
    if platform not in PLATFORMS:
        raise BuildError(f"platform must be one of {', '.join(PLATFORMS)}")
    _check_slot(slot, container)
    ensure_schema()
    conn = _connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO build_object
            (container, created_at, source, output_key, orig_path, filename,
             label, platform, slot, runtime_prereqs, num)
        VALUES (?,?,?,?,?,?,?,?,?,?,
                (SELECT COALESCE(MAX(num), 0) + 1 FROM build_object WHERE container = ?))
    """, (container, time.time(), "system", output_key, command,
          re.split(r"[\\/]", command)[-1], label or f"system {command}",
          platform, slot or None, json.dumps(system_runtime_prereqs(command)), container))
    build_id = cur.lastrowid
    conn.commit()
    conn.close()
    return build_id


def is_system(build):
    return (build or {}).get("source") == "system"


# -- runtime prereqs: what a host needs to run a build ---------------------------------------------

# Shared libraries every glibc host has with libc itself: not listed.
_LIBC_SONAMES = re.compile(r"^(libc|libm|libdl|librt|libpthread|libutil|libresolv|libmvec)\.so\.\d+$|^ld-linux.*\.so\.\d+$")
DOCKER_PKGS = os.path.join(os.environ.get("TESTSRC") or "/testsrc", "docker", "pkgs")
# a system command and the docker component whose package list installs it; a command not here
# carries no runtime prereqs
DOCKER_COMPONENT_FOR = {"86box": "86box", "86Box": "86box", "dosbox": "dosbox", "dosbox-x": "dosbox",
                        "x64sc": "vice", "hatari": "hatari", "pcsx2": "pcsx2", "xemu": "xemu",
                        "BasiliskII": "basilisk", "linapple": "linapple"}


def elf_needed(path):
    """DT_NEEDED sonames of an ELF file, in order; None when it is not an ELF with a dynamic section."""
    import struct
    try:
        with open(path, "rb") as f:
            ident = f.read(16)
            if ident[:4] != b"\x7fELF":
                return None
            is64, end = ident[4] == 2, "<" if ident[5] == 1 else ">"
            f.seek(0)
            hdr = f.read(64 if is64 else 52)
            if is64:
                shoff, = struct.unpack_from(end + "Q", hdr, 0x28)
                shentsize, shnum = struct.unpack_from(end + "HH", hdr, 0x3A)
            else:
                shoff, = struct.unpack_from(end + "I", hdr, 0x20)
                shentsize, shnum = struct.unpack_from(end + "HH", hdr, 0x2E)
            secs = []
            for i in range(shnum):
                f.seek(shoff + i * shentsize)
                b = f.read(shentsize)
                if is64:
                    _n, typ, _fl, _a, off, size, link, _i, _al, entsz = struct.unpack_from(end + "IIQQQQIIQQ", b)
                else:
                    _n, typ, _fl, _a, off, size, link, _i, _al, entsz = struct.unpack_from(end + "IIIIIIIIII", b)
                secs.append((typ, off, size, link, entsz))
            dyn = next((x for x in secs if x[0] == 6), None)          # SHT_DYNAMIC
            if not dyn or dyn[3] >= len(secs):
                return None
            f.seek(secs[dyn[3]][1])
            strtab = f.read(secs[dyn[3]][2])
            f.seek(dyn[1])
            raw = f.read(dyn[2])
    except (OSError, struct.error):
        return None
    out, step = [], 16 if is64 else 8
    for k in range(0, len(raw) - step + 1, step):
        tag, val = struct.unpack_from(end + ("qQ" if is64 else "iI"), raw, k)
        if tag == 0:
            break
        if tag == 1:                                                     # DT_NEEDED
            name = strtab[val:strtab.index(b"\0", val)].decode("utf-8", "replace")
            if name not in out:
                out.append(name)
    return out


# ldconfig -p flags of the library a binary of this ELF e_machine loads: x86-64, AArch64, or plain libc6 for i386
_LDCONFIG_ABI = {62: lambda f: "x86-64" in f, 183: lambda f: "AArch64" in f, 3: lambda f: f == "libc6"}


def _elf_machine(path):
    import struct
    try:
        with open(path, "rb") as f:
            h = f.read(20)
        return struct.unpack_from("<H" if h[5] == 1 else ">H", h, 18)[0] if h[:4] == b"\x7fELF" else None
    except (OSError, IndexError, struct.error):
        return None


def _deb_of(soname, machine=None):
    """The Debian package that installed soname on THIS host for the binary's ABI, through ldconfig and dpkg -S;
    None if unknown."""
    try:
        ld = shutil.which("ldconfig") or "/sbin/ldconfig"
        out = subprocess.run([ld, "-p"], capture_output=True, text=True, timeout=30).stdout
        want = _LDCONFIG_ABI.get(machine, lambda f: True)
        path = None
        for ln in out.splitlines():
            parts = ln.strip().split(" ")
            m = re.search(r"\(([^)]*)\)", ln)
            if parts and parts[0] == soname and "=>" in ln and m and want(m.group(1)):
                path = ln.split("=>")[-1].strip()
                break
        if not path or not shutil.which("dpkg"):
            return None
        for p in (path, os.path.realpath(path)):
            r = subprocess.run(["dpkg", "-S", p], capture_output=True, text=True, timeout=30)
            if r.returncode == 0 and ":" in r.stdout:
                return r.stdout.split(":")[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def file_runtime_prereqs(path):
    """{"method", "prereqs", "packages"} for one build output file. An ELF: lib:<soname> for each NEEDED library but
    the C library's, with the package each came from on this host. Anything else, a Mach-O app or a Windows .exe
    that carries its libraries, or a data file: none."""
    needed = elf_needed(path)
    if needed is None:
        return {"method": "none", "prereqs": [], "packages": {}}
    libs = [n for n in needed if not _LIBC_SONAMES.match(n)]
    pk, machine = {}, _elf_machine(path)
    for n in libs:
        deb = _deb_of(n, machine)
        if deb:
            pk[n] = deb
    return {"method": "elf", "prereqs": [f"lib:{n}" for n in libs], "packages": pk}


def system_runtime_prereqs(command):
    """A system install's prereqs: docker:<component>, the package list the image installs it with."""
    name = re.split(r"[\\/]", command or "")[-1]
    comp = DOCKER_COMPONENT_FOR.get(name)
    if not comp and name.startswith("qemu-system-"):
        comp = "qemu"
    if comp and os.path.isfile(os.path.join(DOCKER_PKGS, f"{comp}.apt")):
        return {"method": "docker", "prereqs": [f"docker:{comp}"], "packages": {}}
    return {"method": "none", "prereqs": [], "packages": {}}


def build_runtime_prereqs(build):
    """A build row's runtime prereqs; a row from before the column is filled in from its snapshot, and saved."""
    raw = (build or {}).get("runtime_prereqs")
    if raw:
        try:
            return json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            pass
    if is_system(build):
        rp = system_runtime_prereqs(build.get("orig_path"))
    elif build.get("store_path") and os.path.isfile(build["store_path"]):
        rp = file_runtime_prereqs(build["store_path"])
    else:
        return {"method": "none", "prereqs": [], "packages": {}}
    if build.get("id"):
        try:
            ensure_schema()
            conn = _connect()
            conn.execute("UPDATE build_object SET runtime_prereqs = ? WHERE id = ? AND runtime_prereqs IS NULL",
                         (json.dumps(rp), build["id"]))
            conn.commit()
            conn.close()
        except sqlite3.Error:
            pass
    return rp


def run_prereqs(attr):
    """What the builds a run uses (attribute()) need on its host: {"prereqs", "packages", "from"}, or None.
    A lane matched to no registered build takes them from the file it runs."""
    if not attr:
        return None
    pre, pk, frm = [], {}, []
    for a in (attr.get("builds") or [attr]):
        b = get_build(a["build_id"]) if a.get("build_id") else None
        if b:
            rp, what = build_runtime_prereqs(b), f"{b['container']}@{b['num']} {a.get('output_key')}"
        elif a.get("path_used") and os.path.isfile(a["path_used"]):
            rp, what = file_runtime_prereqs(a["path_used"]), f"{a['path_used']} (not registered)"
        else:
            continue
        for e in rp.get("prereqs") or []:
            if e not in pre:
                pre.append(e)
        pk.update(rp.get("packages") or {})
        frm.append(f"{what}: {len(rp.get('prereqs') or [])} {rp.get('method')}")
    return {"prereqs": pre, "packages": pk, "from": frm} if pre else None


def _row(r):
    d = dict(r)
    if isinstance(d.get("runtime_prereqs"), str):
        try:
            d["runtime_prereqs"] = json.loads(d["runtime_prereqs"])
        except ValueError:
            d["runtime_prereqs"] = None
    d["ref"] = f"{d['container']}@{d['num']}"      # unambiguous across projects; num alone within d["container"]
    if d.get("source") == "system":
        d["store_rel"] = None
        d["store_path"] = resolve_system(d.get("orig_path"))
        d["store_exists"] = bool(d["store_path"])
        return d
    d["store_rel"] = d.get("store_path")
    d["store_path"] = _store_abs(d.get("store_path"))
    d["store_exists"] = bool(d.get("store_path") and os.path.exists(d["store_path"]))
    d["download_url"] = f"/api/v1/containers/{d['container']}/builds/{d['num']}/download"
    return d


def download_url(container, md5):
    """API download URL for a build/tool output by content hash (valid before the DB row exists)."""
    return f"/api/v1/containers/{container}/builds/by-md5/{md5}/download"


def find_stored(container, md5):
    """Absolute path of the snapshot in `container` with this md5 (build, else tool output), or None; falls back to the container's store dir."""
    ensure_schema()
    conn = _connect()
    try:
        for table in ("build_object", "tool_object"):
            r = conn.execute(f"SELECT store_path FROM {table} WHERE container = ? "
                             "AND md5 = ? AND store_path IS NOT NULL ORDER BY id DESC",
                             (container, md5)).fetchone()
            full = _store_abs(r[0]) if r else None
            if full and os.path.isfile(full):
                return full
    finally:
        conn.close()
    sub = store_subdir(container)
    d = os.path.join(BUILD_STORE, sub, md5) if sub else None
    if d and os.path.isdir(d):
        names = [n for n in os.listdir(d) if not n.endswith(".partial")]
        if names:
            return os.path.join(d, names[0])
    return None


def stored_ref(path):
    """(container, md5, filename) if `path` is in the store's <container>/<md5>/<filename> layout, else None."""
    if not path:
        return None
    ap = os.path.abspath(path)
    root = os.path.abspath(BUILD_STORE).rstrip("/\\")
    if not ap.startswith(root + os.sep):
        return None
    parts = os.path.relpath(ap, root).replace(os.sep, "/").split("/")
    if len(parts) == 3 and re.fullmatch(r"[0-9a-f]{32}", parts[1]):
        return parts[0], parts[1], parts[2]
    return None


_build_by_id = {"stamp": None, "rows": {}}     # build_object rows by id, kept until report.sqlite is written


def get_build(build_id):
    import dbhelper
    stamp = dbhelper.db_stamp()
    memo = _build_by_id
    if memo["stamp"] != stamp or stamp is None:
        memo = {"stamp": stamp, "rows": {}}
        globals()["_build_by_id"] = memo
    if build_id not in memo["rows"]:
        ensure_schema()
        conn = _connect()
        r = conn.execute("SELECT * FROM build_object WHERE id = ?", (build_id,)).fetchone()
        conn.close()
        memo["rows"][build_id] = dict(r) if r else None
    r = memo["rows"][build_id]
    return _row(r) if r else None


def get_build_ref(container, ref):
    """Build named by `ref` as `container` sees it: N (or "N") is that container's own build number;
    "owner@N" is build N of another container, borrowable if it shares a project. None if there is none."""
    owner, num = container, ref
    if isinstance(ref, str):
        owner, sep, num = ref.strip().rpartition("@")
        if not sep:
            owner = container
    try:
        num = int(num)
    except (TypeError, ValueError):
        return None
    ensure_schema()
    conn = _connect()
    r = conn.execute("SELECT * FROM build_object WHERE container = ? AND num = ?",
                     (owner or container, num)).fetchone()
    conn.close()
    return _row(r) if r else None


def list_builds(container, limit=25, include_hidden=False):
    ensure_schema()
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM build_object WHERE container = ? "
        + ("" if include_hidden else "AND COALESCE(hidden,0) = 0 ")
        + "ORDER BY id DESC LIMIT ?", (container, int(limit))).fetchall()
    conn.close()
    return [_row(r) for r in rows]


def output_keys_for(container):
    """Lanes: output_keys of the container's own builds plus those of builds it borrows through a pin or PARENT["ab_borrow"]."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute("SELECT DISTINCT output_key FROM build_object "
                        "WHERE container = ? AND output_key IS NOT NULL "
                        "UNION SELECT DISTINCT b.output_key FROM container_ab_pin p "
                        "JOIN build_object b ON b.id = p.build_id "
                        "WHERE p.container = ? AND b.container != ? AND b.output_key IS NOT NULL",
                        (container, container, container)).fetchall()
    keys = [r[0] for r in rows]
    for d in dependencies(container):
        for k in d["lanes"]:
            if k not in keys:
                keys.append(k)
    raw = _parent(container).get("ab_borrow")
    ab_owners = set(raw.values()) if isinstance(raw, dict) else set()
    for owner in set(borrowed_slots(container).values()) & ab_owners:
        for r in conn.execute("SELECT DISTINCT output_key FROM build_object WHERE container = ? "
                              "AND output_key IS NOT NULL", (owner,)).fetchall():
            if r[0] not in keys:
                keys.append(r[0])
    conn.close()
    return keys


def build_visible(container, build):
    """A container may pin, run and download its own builds and those of containers it shares a project with."""
    if not build:
        return False
    if build["container"] == container:
        return True
    import projecthelper
    return (projecthelper.shares_project(container, build["container"])
            or dependency_allows(container, build["container"], output_key=build.get("output_key")))


_UNSET = object()


def update_build(build_id, container, *, label=None, hidden=None,
                 slot=_UNSET, platform=None):
    """slot "A"/"B" moves the build to that list, None removes it from both. platform corrects a wrong detection."""
    ensure_schema()
    b = get_build_ref(container, build_id)
    if not b or b["container"] != container:
        raise BuildError(f"build #{build_id} is not in {container}")
    build_id = b["id"]
    sets, args = [], []
    if label is not None:
        sets.append("label = ?")
        args.append(label.strip() or None)
    if hidden is not None:
        sets.append("hidden = ?")
        args.append(1 if hidden else 0)
    if slot is not _UNSET:
        _check_slot(slot, container)
        sets.append("slot = ?")
        args.append(slot)
    if platform is not None:
        if platform not in PLATFORMS:
            raise BuildError(f"platform must be one of {', '.join(PLATFORMS)}")
        sets.append("platform = ?")
        args.append(platform)
    if sets:
        conn = _connect()
        conn.execute(f"UPDATE build_object SET {', '.join(sets)} WHERE id = ?",
                     (*args, build_id))
        if hidden or platform is not None:
            # every pin to it, borrowed ones in other containers too
            conn.execute("DELETE FROM container_ab_pin WHERE build_id = ?", (build_id,))
        conn.commit()
        conn.close()
    return get_build(build_id)


def lane_label(key):
    """Human name for a lane (build output_key), shown next to the slot."""
    return KEY_LABELS.get(key, key or "?")


def lanes(container):
    """Container lanes: every output_key a build is registered under, KEY_LABELS order then alphabetical."""
    order = list(KEY_LABELS)
    return sorted(output_keys_for(container),
                  key=lambda k: (order.index(k) if k in order else len(order), k))


def consumed_keys(config, steps, candidates):
    """Which of `candidates` (lanes) a variant runs: keys its expanded steps reference as {key} or fall back to (IMPLICIT_KEYS)."""
    out = []
    for key in candidates or []:
        if _implicitly_consumed(key, steps):
            out.append(key)
            continue
        if key not in (config or {}):
            continue
        hay = json.dumps({"steps": steps,
                          "config": {k: v for k, v in config.items() if k not in (key, "steps")}},
                         default=str)
        if "{" + key + "}" in hay:
            out.append(key)
    return out


def variant_lanes(container, cfg, full_path):
    """Lanes (build output_keys) a variant consumes, from its steps with container-plan templates expanded."""
    import stepplan
    steps = cfg.get("steps") or []
    try:
        if full_path and cfg.get("vm_matrix") and not cfg.get("_vm_boot_steps"):
            # the vm_boot use only has steps once a cell is applied: judge by the default cell
            import vmconfig
            cfg, _ = vmconfig.apply(cfg, os.path.dirname(os.path.abspath(full_path)))
        if full_path and stepplan.has_references(cfg):
            steps, _ = stepplan.expand_steps(
                cfg, stepplan.load_plan(os.path.dirname(os.path.abspath(full_path))),
                strict=False)
    except Exception as e:
        print(f"[buildhelper] {full_path}: plan expansion failed: {e}")
    return consumed_keys(cfg, steps, lanes(container))


def _visible_rows(container):
    """The container's unhidden build_object rows, newest first; one query per container until report.sqlite is
    next written."""
    import containercache, dbhelper

    def load():
        ensure_schema()
        conn = _connect()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM build_object WHERE container = ? AND COALESCE(hidden,0) = 0 ORDER BY id DESC",
                (container,))]
        finally:
            conn.close()
    return containercache.get(container, "build_rows", dbhelper.db_stamp(), load)


def slot_candidates(container, slot, platform, output_key=None, target=None):
    """The slot's list as seen by one platform, one lane and one target, newest first."""
    return [_row(r) for r in _visible_rows(container)
            if r["slot"] == slot and r["platform"] in (platform, "any")
            and (not output_key or r["output_key"] == output_key)
            and target_matches(r["target"], target)]


def slot_state(container, platform=None, output_key=None, _borrow=True, target=None):
    """How each slot of ONE lane resolves on a platform (default: this host):
    {"A": {"build": build | None, "pinned": bool, "newest": build | None, "borrowed": owner | None, "revoked": bool, "warning": str | None, "follow_latest": bool}, "B": {...}}
    follow_latest: PARENT["ab_follow_latest"] -- stored pins are ignored, the slot is always its newest build.
    warning: the slot needs maintenance -- its newest registered build (or its pin) has no stored file, so it resolves to something older (or nothing).
    borrowed: the pinned build belongs to that project peer. revoked: a borrowed pin whose owner no longer shares a project (ignored).
    PARENT["ab_borrow"] slot, unpinned and without own builds: build = the newest of the owner's slot of that name and the
    owner's stacks that lay that slot, unless the owner pins that slot; borrowed = owner, from_slot = the owner slot it came from.
    target: only builds that serve it count, target_matches; a pin is stored under its build's target, else its platform.
    """
    platform = platform or host_platform()
    ensure_schema()
    conn = _connect()
    follow = follows_latest(container)
    keys = [k for k in (target, f"{platform}_universal" if target else None, platform) if k]
    pins = {}
    if not follow:
        rows = conn.execute(
            "SELECT slot, platform, build_id FROM container_ab_pin WHERE container = ? AND output_key = ? "
            f"AND platform IN ({','.join('?' * len(keys))})",
            (container, output_key or "", *keys)).fetchall()
        by_key = {(r["slot"], r["platform"]): r["build_id"] for r in rows}
        for s in container_slots(container):
            for k in keys:
                b = get_build(by_key[(s, k)]) if (s, k) in by_key else None
                if b and target_matches(b.get("target"), target):
                    pins[s] = b["id"]
                    break
    conn.close()
    out = {}
    borrow = borrowed_slots(container, output_key or "") if _borrow else {}
    for s in container_slots(container):
        cands = slot_candidates(container, s, platform, output_key, target)
        newest = next((b for b in cands if b["store_exists"] or is_system(b)), None)
        pinned = get_build(pins[s]) if pins.get(s) else None
        # borrowed pin whose owner no longer shares a project: ignored until re-pinned
        revoked = bool(pinned) and not build_visible(container, pinned)
        if revoked:
            pinned = None
        borrowed = pinned["container"] if pinned and pinned["container"] != container else None
        warning = None
        if pinned and not (pinned["store_exists"] or is_system(pinned)):
            warning = (f"pinned build #{pinned['num']} has no stored file; "
                       f"re-register or re-pin it")
        elif (pinned and not borrowed and newest and newest["id"] > pinned["id"]):
            warning = (f"STALE PIN: pinned #{pinned['num']} but newer build #{newest['num']} "
                       f"exists, so new builds are not being used -- Use newest to unpin")
        elif not pinned and cands and cands[0] is not newest:
            skipped = next(i for i, b in enumerate(cands) if b is newest) if newest else len(cands)
            warning = (f"newest build #{cands[0]['num']} has no stored file ({skipped} newer "
                       f"build(s) skipped); slot resolves to "
                       + (f"older #{newest['num']}" if newest else "nothing")
                       + " -- the build store needs maintenance")
        from_slot = None
        if not pinned and not cands and s in borrow:
            # the owner's own resolution only: borrowing does not chain
            peer, from_slot = _borrowed_peer(borrow[s], s, platform, output_key, target)
            newest, borrowed, warning = peer.get("build"), borrow[s], peer.get("warning")
        out[s] = {"build": pinned or newest, "pinned": bool(pinned), "newest": newest,
                  "borrowed": borrowed, "revoked": revoked, "warning": warning,
                  "follow_latest": follow, "from_slot": from_slot}
    return out


def _borrowed_peer(owner, slot, platform, output_key, target=None):
    """(state, owner slot) a borrowed slot resolves to: the owner's slot of that name, or the newest build of an owner
    stack that lays that slot as one of its layers, such as D = A + B + C for slot C. A pin on the owner's slot of
    that name wins, so the owner can still hold its borrowers on one build. A stack's base slot is not followed:
    every stack holds its base, and a borrower of A wants A alone."""
    peers = slot_state(owner, platform, output_key, _borrow=False, target=target)
    own = peers.get(slot) or {}
    if own.get("pinned"):
        return own, slot
    best, best_slot = own, slot
    for t, st in slot_stacks(owner).items():
        if t == slot or slot not in st["layers"]:
            continue
        cand = peers.get(t) or {}
        b = cand.get("build")
        if b and (not best.get("build") or b["id"] > best["build"]["id"]):
            best, best_slot = cand, t
    return best, best_slot


def lane_state(container, platform=None, target=None):
    """{lane: slot_state(...)} for every lane of the container."""
    return {k: slot_state(container, platform, k, target=target) for k in lanes(container)}


def get_ab(container, platform=None, output_key=None, target=None):
    """{"A": build-or-None, "B": build-or-None} for one lane on `platform` and `target`."""
    return {s: st["build"] for s, st in slot_state(container, platform, output_key, target=target).items()}


def set_ab(container, slot, build_id, platform=None, output_key=None):
    """Pin a build to a slot (per lane, under the build's output_key and platform; "any" builds use the asking platform). build_id None unpins (output_key None: every lane of that slot on that platform). Pins are independent of the lists.
    The build may belong to a container this one shares a project with: a borrowed pin, read-only here (only its owner relabels, hides or rebuilds it).
    A container with PARENT["ab_follow_latest"] refuses pins (unpinning still works).
    A build with a target is pinned under that target, so linux_x86_64 and linux_i586 hold separate pins.
    `platform` may name a target: unpinning a platform removes its target pins too, unpinning a target only that one.
    """
    _check_slot(slot, container)
    platform, ptarget = _split_platform(platform) if platform else (None, None)
    if build_id not in (None, "", 0) and follows_latest(container):
        raise BuildError(f"{container} always runs the newest build (ab_follow_latest is on); "
                         f"turn it off in the container settings to pin a build")
    if slot is None:
        raise BuildError(f"slot must be one of {', '.join(container_slots(container))}")
    ensure_schema()
    conn = _connect()
    if build_id in (None, "", 0):
        plat = platform or host_platform()
        where = "platform = ?" if ptarget else "(platform = ? OR platform LIKE ? ESCAPE '\\')"
        conn.execute("DELETE FROM container_ab_pin WHERE container = ? AND slot = ? AND " + where
                     + (" AND output_key = ?" if output_key else ""),
                     (container, slot, *((ptarget,) if ptarget else (plat, plat + "\\_%")),
                      *([output_key] if output_key else [])))
    else:
        b = get_build_ref(container, build_id)
        if not b:
            conn.close()
            raise BuildError(f"build {build_id} is not in {container}")
        # borrowed pin: another container's build, allowed between project members (projecthelper)
        if not build_visible(container, b):
            conn.close()
            raise BuildError(f"build {b['ref']} belongs to {b['container']}; add {container} "
                             f"and {b['container']} to one project to borrow it")
        if not b.get("platform"):
            conn.close()
            raise BuildError(f"build #{b['num']} has no known platform (snapshot unreadable); "
                             f"set its platform before pinning it")
        pin_platform = b.get("target") or ((platform or host_platform()) if b["platform"] == "any"
                                           else b["platform"])
        conn.execute("INSERT OR REPLACE INTO container_ab_pin "
                     "(container, slot, platform, output_key, build_id) VALUES (?,?,?,?,?)",
                     (container, slot, pin_platform, b["output_key"] or "", b["id"]))
    conn.commit()
    conn.close()
    return lane_state(container, platform, target=ptarget)


def list_pins(container):
    """Every pin row of a container, all platforms and lanes: [{slot, platform, output_key, build_id}]."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute("SELECT slot, platform, output_key, build_id FROM container_ab_pin "
                        "WHERE container = ? ORDER BY output_key, slot, platform",
                        (container,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def unpin_all(container):
    ensure_schema()
    conn = _connect()
    conn.execute("DELETE FROM container_ab_pin WHERE container = ?", (container,))
    conn.commit()
    conn.close()


def host_build(container, platform, output_key, target=None):
    """Newest registered build of one lane that `platform` can execute and that serves `target`, or None."""
    for b in list_builds(container, limit=500):
        if (b.get("output_key") == output_key and runs_on(b, platform)
                and target_matches(b.get("target"), target)):
            return b
    return None


def override_for(container, slot=None, build_id=None, platform=None, keys=None,
                 local=True, target=None):
    """Run option for "use build X": {"slot", "builds": {output_key: build_id}, "build_id": first}.
    keys: lanes the variant consumes (consumed_keys); slot resolved per lane at launch. platform: host that will RUN it (default: this one).
    local=False: another host plans it, so system installs are not checked against this host's PATH.
    target: the consumer's CONFIG["ab_target"]; wanted_target fills it in. An explicit build_id is taken as given.
    """
    platform = platform or host_platform()
    want = wanted_target(container, platform, target)
    if build_id is None:
        if slot != HOST_SLOT and slot not in container_slots(container):
            raise BuildError(f"build slot must be one of "
                             f"{', '.join(container_slots(container) + (HOST_SLOT,))}")
        if not keys:
            raise BuildError(f"variant runs none of {container}'s tracked builds "
                             f"({', '.join(lanes(container)) or 'none registered'})")
        builds = []
        for key in keys:
            build = (host_build(container, platform, key, want) if slot == HOST_SLOT
                     else get_ab(container, platform, key, target=want).get(slot))
            if not build and slot == HOST_SLOT:
                raise BuildError(f"no {want} {lane_label(key)} ({key}) build registered for "
                                 f"{container} -- run its build testlist on a {platform} host")
            if not build:
                raise BuildError(f"no {want} {lane_label(key)} ({key}) build in slot "
                                 f"{slot} for {container} -- build or add one into slot "
                                 f"{slot}, or pin one")
            builds.append(build)
    else:
        build = get_build_ref(container, build_id)
        if not build_visible(container, build):
            raise BuildError(f"build {build_id} is not in {container} or a project it shares")
        builds = [build]
    for build in builds:
        _check_runs_here(build, platform)
        if not build["store_exists"] and (local or not is_system(build)):
            raise BuildError(_missing_msg(build))
    return {"slot": slot, "builds": {b["output_key"]: b["id"] for b in builds},
            "build_id": builds[0]["id"]}


def _override_builds(override):
    """Builds an override names (old items carry only build_id)."""
    ids = list((override.get("builds") or {}).values()) or [override["build_id"]]
    out = []
    for bid in ids:
        build = get_build(bid)
        if not build:
            raise BuildError(f"build {bid} no longer exists")
        out.append(build)
    return out


def _missing_msg(build):
    if is_system(build):
        return (f"build #{build['num']}: system command {build.get('orig_path')!r} "
                f"is not installed on this {host_platform()} host")
    return f"build #{build['num']} snapshot is missing: {build['store_path']}"


def _check_runs_here(build, platform=None):
    """Refuse a build this host can't execute (e.g. Linux ELF on Windows)."""
    platform = platform or host_platform()
    if not runs_on(build, platform):
        raise BuildError(f"build #{build['num']} is a {build.get('platform') or 'unknown-platform'} "
                         f"build; this runner is {platform}")


def check_variant_accepts(config, override):
    """Refuse an A/B run the variant can't honour. Returns the builds."""
    builds = _override_builds(override)
    for build in builds:
        key = build["output_key"]
        if key not in (config or {}) and key not in IMPLICIT_KEYS:
            raise BuildError(
                f"variant has no CONFIG[{key!r}] to point at build #{build['num']}; "
                f"it can't be A/B run with this build")
    return builds


def apply_override(config, override):
    """CONFIG copy with each build's key pointed at its snapshot -> (config, builds)."""
    builds = check_variant_accepts(config, override)
    new = dict(config)
    for build in builds:
        _check_runs_here(build)
        if not build["store_exists"]:
            raise BuildError(_missing_msg(build))
        new[build["output_key"]] = build["store_path"]
    return new, builds


def _implicitly_consumed(key, steps):
    """True if some start step falls back to CONFIG[key] (IMPLICIT_KEYS)."""
    action, param = IMPLICIT_KEYS.get(key, (None, None))
    if not action:
        return False
    return any(isinstance(st, dict) and dispatchhelper.canonical(st.get("action")) == action
               and not (st.get("param") or {}).get(param)
               for st in (steps or []))


def check_referenced(config, builds, plan_steps):
    """Refuse a variant that has the key but never references {key} in the steps it will run (templates expanded)."""
    for build in (builds if isinstance(builds, list) else [builds]):
        key = build["output_key"]
        if not consumed_keys(config, plan_steps, [key]):
            raise BuildError(
                f"no step references {{{key}}}; overriding it for build "
                f"#{build['num']} would not change what runs")


def _build_attr(build, slot):
    md5 = build["md5"]
    if is_system(build) and build["store_path"]:
        try:
            md5, _ = file_hashes(build["store_path"])
        except OSError:
            md5 = None
    return {"slot": slot, "output_key": build["output_key"],
            "lane": lane_label(build["output_key"]),
            "path_used": build["store_path"], "md5": md5, "build_id": build["id"],
            "target": build.get("target")}


def attribute(container, config, override=None):
    """Build(s) a run is about to use: dict for record_run() (first build; "builds" one per lane), or None."""
    if override:
        attrs = [_build_attr(b, override.get("slot")) for b in _override_builds(override)]
        return {**attrs[0], "builds": attrs}
    for key in output_keys_for(container):
        if key not in config:
            continue
        path = resolve_value(config.get(key), config)
        if not path or not os.path.isfile(path):
            continue
        try:
            md5, _ = file_hashes(path)
        except OSError:
            continue
        ensure_schema()
        conn = _connect()
        r = conn.execute("SELECT id, target FROM build_object WHERE md5 = ? "
                         "ORDER BY (container = ?) DESC, id DESC LIMIT 1",
                         (md5, container)).fetchone()
        conn.close()
        return {"slot": None, "output_key": key, "lane": lane_label(key),
                "path_used": path, "md5": md5, "build_id": r["id"] if r else None,
                "target": r["target"] if r else None}
    return None


def slot_text(attr):
    """"A · QEMU" -- the slot with the lane(s) it ran, for reports/batches."""
    if not attr or not attr.get("slot"):
        return ""
    lanes_ = [a.get("lane") or lane_label(a.get("output_key"))
              for a in (attr.get("builds") or [attr])]
    return f"{attr['slot']} · {' + '.join(lanes_)}"


def record_run(report_id, container, test_id, attr, platform=None, cell=None):
    """platform: host that RAN it, default this host; cell: the cascade or VM config cell it ran. One row per lane."""
    if not attr or not report_id:
        return
    ensure_schema()
    conn = _connect()
    for a in (attr.get("builds") or [attr]):
        conn.execute("""INSERT INTO run_build
                          (report_id, container, test_id, slot, output_key,
                           path_used, md5, build_id, platform, target, cell)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                     (report_id, container, test_id, attr.get("slot"),
                      a.get("output_key"), a.get("path_used"),
                      a.get("md5"), a.get("build_id"), platform or host_platform(),
                      a.get("target"), cell or None))
    conn.commit()
    conn.close()


def report_slots(test_id):
    """{report_id: "A"|"B"} for every slot run of one testlist (module name); plain runs omitted."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute("SELECT DISTINCT report_id, slot FROM run_build "
                        "WHERE test_id = ? AND slot IS NOT NULL", (test_id,)).fetchall()
    conn.close()
    return {r["report_id"]: r["slot"] for r in rows}


def report_platforms(test_id):
    """{report_id: platform} for every report of one testlist with a recorded host platform (run_build.platform)."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute("SELECT DISTINCT report_id, platform FROM run_build "
                        "WHERE test_id = ? AND platform IS NOT NULL", (test_id,)).fetchall()
    conn.close()
    return {r["report_id"]: r["platform"] for r in rows}


def report_banner_html(attr):
    """Build header for the HTML report -- one line per lane -- or ''."""
    if not attr:
        return ""
    from markupsafe import escape
    lines = []
    for a in (attr.get("builds") or [attr]):
        b = get_build(a["build_id"]) if a.get("build_id") else None
        bits = []
        lane = a.get("lane") or lane_label(a.get("output_key"))
        if attr.get("slot"):
            nickname = slot_label(b["container"], attr["slot"]) if b else ""
            bits.append(f"<strong>slot {escape(attr['slot'])} &middot; {escape(lane)}</strong>"
                        + (f" &ldquo;{escape(nickname)}&rdquo;" if nickname else ""))
        else:
            bits.append(f"<strong>{escape(lane)}</strong>")
        if b:
            bits.append(f"build #{b['num']}")
            if is_system(b):
                bits.append(f"system install <code>{escape(b.get('orig_path') or '')}</code>")
            if b.get("git_sha"):
                bits.append(f"{escape(b.get('git_branch') or '?')} @ "
                            f"<code>{escape(b['git_sha'][:12])}</code>"
                            + (" <em>(dirty tree)</em>" if b.get("git_dirty") else ""))
            if b.get("label"):
                bits.append(f"&ldquo;{escape(b['label'])}&rdquo;")
        else:
            bits.append("<em>unregistered build</em>")
        bits.append(f"md5 <code>{escape(a.get('md5') or '?')}</code>")
        bits.append(f"<code>{escape(a.get('path_used') or '')}</code>")
        lines.append('<p class="build-banner" style="background:#eef4fb;border:1px solid '
                     '#c3dcf5;padding:6px 10px;">Build: ' + " &middot; ".join(bits) + "</p>")
    return "".join(lines)


_STATUS_SQL = """
    CASE
      WHEN SUM(tr.status IN ('FAIL','ERROR')) > 0 THEN 'FAIL'
      WHEN SUM(tr.status = 'WARN') > 0 THEN 'WARN'
      WHEN SUM(tr.status IN ('SKIP','SKIPPED')) > 0 THEN 'SKIP'
      ELSE 'PASS'
    END
"""


def container_runs(container, limit=500):
    """Every attributed report of a container, newest first, with its build."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute(f"""
        SELECT rb.report_id, rb.test_id, rb.slot, rb.md5, rb.path_used,
               rb.build_id, r.path AS report_path, r.total_duration AS duration,
               {_STATUS_SQL} AS status,
               MIN(tr.start_time) AS started,
               bo.git_sha, bo.git_branch, bo.git_dirty, bo.label, bo.filename
        FROM run_build rb
        JOIN report r        ON r.id = rb.report_id
        JOIN test_result tr  ON tr.report_id = rb.report_id
        LEFT JOIN build_object bo ON bo.id = rb.build_id
        WHERE rb.container = ?
        GROUP BY rb.id
        ORDER BY rb.report_id DESC
        LIMIT ?
    """, (container, int(limit))).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def report_slots(container):
    """{report_id: "A"/"B"/...} for every report of the container that ran against a pinned slot."""
    ensure_schema()
    conn = _connect()
    rows = conn.execute("SELECT report_id, slot FROM run_build WHERE container = ? AND slot IS NOT NULL AND slot != ''",
                        (container,)).fetchall()
    conn.close()
    return {r[0]: str(r[1]).upper() for r in rows}


def grouped_runs(container, group_by, labels=None):
    """Runs bucketed by git commit or build md5, newest first. labels: test_id -> variant name."""
    if group_by not in ("commit", "md5"):
        raise BuildError("group_by must be 'commit' or 'md5'")
    labels = labels or {}
    groups = {}
    order = []
    for run in container_runs(container):
        run["variant"] = labels.get(run["test_id"], run["test_id"].rsplit(".", 1)[-1])
        run["timestamp"] = os.path.dirname(run["report_path"] or "")
        if group_by == "commit":
            key = (run["git_sha"] or "") + ("+dirty" if run["git_dirty"] else "")
            key = key or "unregistered"
        else:
            key = run["md5"] or "unknown"
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "key": key, "git_sha": run["git_sha"], "git_branch": run["git_branch"],
                "git_dirty": run["git_dirty"], "md5s": [], "labels": [],
                "runs": [], "counts": {},
            }
            order.append(key)
        if run["md5"] and run["md5"] not in g["md5s"]:
            g["md5s"].append(run["md5"])
        if run["label"] and run["label"] not in g["labels"]:
            g["labels"].append(run["label"])
        g["runs"].append(run)
        g["counts"][run["status"]] = g["counts"].get(run["status"], 0) + 1
    return [groups[k] for k in order]


_slot_runs_cache = {}  # container -> (db_stamp, result)


def dependency_staleness(container):
    """{test_id: {slot: {"lane", "owner", "ran", "now"}}}: tests whose newest run of a slot used a depends_on parent's
    build older than the one that slot resolves to now, for the run's platform and target. Lanes outside the
    depends_on entries are left out."""
    deps = dependencies(container)
    if not deps:
        return {}
    taken = {(d["container"], k) for d in deps for k in d["lanes"]}
    ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute("""
            SELECT rb.test_id, rb.slot, rb.output_key, rb.build_id, rb.platform, rb.target
            FROM (SELECT test_id, slot, output_key, MAX(report_id) AS newest FROM run_build
                  WHERE container = ? AND slot IS NOT NULL AND build_id IS NOT NULL
                  GROUP BY test_id, slot, output_key) l
            JOIN run_build rb ON rb.container = ? AND rb.test_id = l.test_id AND rb.slot = l.slot
                             AND rb.output_key = l.output_key AND rb.report_id = l.newest""",
            (container, container)).fetchall()
    finally:
        conn.close()
    states, out, ran_by_id = {}, {}, {}
    for r in rows:
        if r["build_id"] not in ran_by_id:
            ran_by_id[r["build_id"]] = get_build(r["build_id"])
        ran = ran_by_id[r["build_id"]]
        if not ran or (ran["container"], r["output_key"]) not in taken:
            continue
        key = (r["platform"] or host_platform(), r["output_key"], r["target"])
        if key not in states:
            states[key] = slot_state(container, key[0], key[1], target=key[2])
        now = (states[key].get(r["slot"]) or {}).get("build")
        if now and now["id"] > ran["id"]:
            out.setdefault(r["test_id"], {})[r["slot"]] = {
                "lane": r["output_key"], "owner": ran["container"], "ran": ran["ref"], "now": now["ref"]}
    return out


def dependency_view(container, platform=None):
    """The container page's dependency links: {"parents": [entry + "resolved": [{lane, slot, build}]],
    "children": [entry + "tests", "passed", "failed", "other", "stale"]}. resolved is for `platform`, default this
    host; a child's counts are over each test's newest A/B run, any slot."""
    parents = []
    for d in dependencies(container):
        resolved = []
        for lane in d["lanes"]:
            st = slot_state(container, platform, lane)
            for slot in d["slots"]:
                b = (st.get(slot) or {}).get("build")
                resolved.append({"lane": lane, "slot": slot, "build": b["ref"] if b else None,
                                 "from_slot": (st.get(slot) or {}).get("from_slot")})
        parents.append({**d, "resolved": resolved})
    children = []
    for d in dependants(container):
        runs, _ = latest_slot_runs(d["container"])
        counts = {"passed": 0, "failed": 0, "other": 0}
        for slots in runs.values():
            latest = max((sr["latest"] for sr in slots.values() if sr.get("latest")),
                         key=lambda r: r["report_id"], default=None)
            st = (latest or {}).get("status")
            counts["passed" if st == "PASS" else "failed" if st in ("FAIL", "ERROR") else "other"] += 1
        children.append({**d, "tests": len(runs), **counts, "stale": len(dependency_staleness(d["container"]))})
    return {"parents": parents, "children": children}


def latest_slot_runs(container):
    """_latest_slot_runs, reused until report.sqlite is next written."""
    import dbhelper
    stamp = dbhelper.db_stamp()
    hit = _slot_runs_cache.get(container)
    if not hit or hit[0] != stamp or stamp is None:
        hit = _slot_runs_cache[container] = (stamp, _latest_slot_runs(container))
    return copy.deepcopy(hit[1])


def _latest_slot_runs(container):
    """Each A/B slot's newest run of every test with its report -> (runs, platforms):
      runs       {test_id: {slot: {"latest": run, "by_platform": {platform: run},
                                   "by_cell": {cell: {"latest": run, "by_platform": {platform: run}}}}}}
                 run = {"status", "report_path", "report_id"}; no platform = "unknown"; no cell = "".
                 latest and by_platform are the newest over every cell.
                 A run of a build with a target is filed under that target, such as linux_i586, instead of its platform;
                 a run of the same test with no target recorded folds into that target's line.
      platforms  platforms and targets seen, RUN_PLATFORMS order, a platform's targets after it
    """
    ensure_schema()
    conn = _connect()
    rows = conn.execute(f"""
        SELECT rb.test_id, rb.slot, l.col AS platform, l.cl AS cell,
               rb.report_id, r.path AS report_path, {_STATUS_SQL} AS status
        FROM (SELECT test_id, slot, COALESCE(target, platform, 'unknown') AS col, COALESCE(cell, '') AS cl,
                     MAX(report_id) AS newest
              FROM run_build WHERE container = ? AND slot IS NOT NULL
              GROUP BY test_id, slot, col, cl) l
        JOIN run_build rb   ON rb.container = ? AND rb.test_id = l.test_id AND rb.slot = l.slot
                           AND COALESCE(rb.target, rb.platform, 'unknown') = l.col
                           AND COALESCE(rb.cell, '') = l.cl AND rb.report_id = l.newest
        JOIN report r       ON r.id = rb.report_id
        JOIN test_result tr ON tr.report_id = rb.report_id
        GROUP BY rb.id
    """, (container, container)).fetchall()
    conn.close()

    def put(entry, plat, run):
        cur = entry["by_platform"].get(plat)
        if cur is None or run["report_id"] > cur["report_id"]:
            entry["by_platform"][plat] = run
        if entry["latest"] is None or run["report_id"] > entry["latest"]["report_id"]:
            entry["latest"] = run

    runs, seen = {}, set()
    for r in rows:
        run = {"status": r["status"], "report_path": r["report_path"], "report_id": r["report_id"]}
        slot = runs.setdefault(r["test_id"], {}).setdefault(
            r["slot"], {"latest": None, "by_platform": {}, "by_cell": {}})
        put(slot, r["platform"], run)
        put(slot["by_cell"].setdefault(r["cell"], {"latest": None, "by_platform": {}}), r["platform"], run)

    def fold_bare(entry):
        # a run with no target recorded and one with the test's target, same system: one line, the newest
        bp = entry["by_platform"]
        for bare in [p for p in bp if target_platform(p) is None]:
            tgts = [t for t in bp if target_platform(t) == bare]
            if tgts:
                keep = max(tgts, key=lambda t: bp[t]["report_id"])
                if bp[bare]["report_id"] > bp[keep]["report_id"]:
                    bp[keep] = bp[bare]
                del bp[bare]

    for slots in runs.values():
        for entry in slots.values():
            fold_bare(entry)
            for cell in entry["by_cell"].values():
                fold_bare(cell)
            seen.update(entry["by_platform"])

    def order(p):
        plat = target_platform(p) or p
        return (RUN_PLATFORMS.index(plat) if plat in RUN_PLATFORMS else len(RUN_PLATFORMS), p != plat, p)
    return runs, sorted(seen, key=order)


# tool registry: guest-side programs (SERTEST.EXE, floppy image) built by tool_build testlists
# tool_build CONFIG keys:
#   tool_outputs  {token: path} -- each produced file, registered under its
#                 token, e.g. {"sertest_exe": "{sertest_out}/SERTEST.EXE",
#                 "sertest_144m_floppy": "{sertest_out}/sertest_144m.img"}
#   tool_sources  [path, ...] -- the source files (or dirs) the outputs are
#                 built from; their combined hash is recorded with each output.
# consumer: {token} in a step param -> newest registered output (snapshot in BUILD_STORE); refused if a tool_sources file changed since

def _testsrc_root():
    return os.path.dirname(BUILD_STORE)


def _src_rel(path):
    """Source path as every host opens it (relative to the shared /testsrc mount when under it)."""
    ap = os.path.abspath(path)
    for root in (_testsrc_root().rstrip("/\\"), "/testsrc"):
        if ap.startswith(root + os.sep):
            return os.path.relpath(ap, root).replace(os.sep, "/")
    return ap


def _src_abs(rel):
    if os.path.isabs(rel) or re.match(r"^[A-Za-z]:[\\/]", rel):
        return rel
    return os.path.join(_testsrc_root(), *rel.split("/"))


def source_hash(rels):
    """sha256 over (path, content hash) of every source file in sorted order (directories expanded); None if a source is missing."""
    files = []
    for rel in rels:
        ap = _src_abs(rel)
        if os.path.isdir(ap):
            # each file named as Linux spells it, /testsrc/<rel>/<sub>: the same hash on every host, whatever
            # root and separator this one opens the share with
            base = rel.replace("\\", "/").rstrip("/") if _src_abs(rel) == rel else "/testsrc/" + rel.strip("/")
            files += [(base + "/" + os.path.relpath(os.path.join(dp, fn), ap).replace(os.sep, "/"),
                       os.path.join(dp, fn)) for dp, _d, fns in os.walk(ap) for fn in fns]
        elif os.path.isfile(ap):
            files.append((rel, ap))
        else:
            return None
    h = hashlib.sha256()
    for name, full in sorted(files):
        h.update(name.encode() + b"\0" + _file_sha256(full))
    return h.hexdigest()


_SOURCE_HASH_TTL = 15
_source_hash_recent_cache = {}  # tuple of source paths -> (time, hash)


def _source_hash_recent(rels):
    """source_hash for display, reused for _SOURCE_HASH_TTL seconds: each tool row walks and stats its sources on the
    NAS, and the container page lists every tool on every load. Registration and runs call source_hash directly."""
    key = tuple(rels)
    hit = _source_hash_recent_cache.get(key)
    if hit and time.time() - hit[0] < _SOURCE_HASH_TTL:
        return hit[1]
    cur = source_hash(rels)
    _source_hash_recent_cache[key] = (time.time(), cur)
    return cur


# per-file content hash keyed on (size, mtime)
_file_hash_cache = {}
_file_hash_lock = threading.Lock()


def _file_sha256(full):
    st = os.stat(full)
    key = (st.st_size, st.st_mtime_ns)
    with _file_hash_lock:
        hit = _file_hash_cache.get(full)
    if hit and hit[0] == key:
        return hit[1]
    d = hashlib.sha256()
    with open(full, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            d.update(chunk)
    digest = d.digest()
    with _file_hash_lock:
        _file_hash_cache[full] = (key, digest)
    return digest


def _tool_outputs(config):
    out = (config or {}).get("tool_outputs")
    return out if isinstance(out, dict) else {}


def capture_tools_from_run(test_id, config, container=None):
    """Host-side half of registering a tool_build run's outputs: snapshot each into BUILD_STORE, hash sources -> JSON-able dicts for insert_captured_tools()."""
    srcs = [_src_rel(v) for v in (resolve_value(x, config) for x in
                                  (config.get("tool_sources") or [])) if v]
    src_hash = source_hash(srcs) if srcs else None
    caps = []
    for name, raw in _tool_outputs(config).items():
        path = resolve_value(raw, config)
        if not path or not os.path.isfile(path):
            print(f"[buildhelper] {test_id}: tool output {name!r} not found: {path}")
            continue
        md5, _ = file_hashes(path)
        caps.append({"name": name, "orig_path": path,
                     "store_path": _snapshot(path, md5, container),
                     "filename": os.path.basename(path),
                     "file_size": os.path.getsize(path), "md5": md5,
                     "src_hash": src_hash, "src_paths": srcs})
    return caps


def insert_captured_tools(container, test_id, variant, report_id, caps):
    ensure_schema()
    conn = _connect()
    ids = []
    for c in caps:
        err = store_rel_error(c.get("store_path"))
        if err:
            print(f"[buildhelper] {test_id}: refusing to register tool {c.get('name')!r} "
                  f"(built at {c.get('orig_path')}): {err}")
            continue
        cur = conn.execute("""
            INSERT INTO tool_object
                (container, name, test_id, variant, report_id, created_at,
                 orig_path, store_path, filename, file_size, md5, src_hash, src_paths)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (container, c["name"], test_id, variant, report_id, time.time(),
              c["orig_path"], c["store_path"], c["filename"], c["file_size"],
              c["md5"], c["src_hash"], json.dumps(c.get("src_paths") or [])))
        ids.append(cur.lastrowid)
    conn.commit()
    conn.close()
    return ids


def _tool_row(r, stale=True):
    """stale=False leaves d["stale"] unset: hashing walks the row's sources on the NAS."""
    d = dict(r)
    d["src_paths"] = json.loads(d.get("src_paths") or "[]")
    d["store_rel"] = d.get("store_path")
    d["store_path"] = _store_abs(d.get("store_path"))
    d["store_exists"] = bool(d["store_path"] and os.path.exists(d["store_path"]))
    d["download_url"] = f"/api/v1/containers/{d['container']}/tools/{d['id']}/download"
    if stale:
        _set_tool_stale(d, source_hash)
    return d


def _set_tool_stale(d, hasher):
    """stale: a source changed since build; None: nothing recorded or unreadable."""
    cur = hasher(d["src_paths"]) if d["src_paths"] else None
    d["stale"] = None if (cur is None or not d.get("src_hash")) else cur != d["src_hash"]


def list_tools(container, name=None, limit=50, include_hidden=False, stale=True):
    """Registered tool outputs, newest first. stale=False skips the source hash per row."""
    ensure_schema()
    conn = _connect()
    q = "SELECT * FROM tool_object WHERE container = ? "
    args = [container]
    if name:
        q += "AND name = ? "
        args.append(name)
    if not include_hidden:
        q += "AND COALESCE(hidden,0) = 0 "
    rows = conn.execute(q + "ORDER BY id DESC LIMIT ?", (*args, int(limit))).fetchall()
    conn.close()
    return [_tool_row(r, stale) for r in rows]


def tool_registry(container, declared=None):
    """One entry per tool token: newest output (None if never built) for the container page. declared: {token: building testlist module}.
    Borrowed tokens (projecthelper.tool_refs) carry "owner": the newest output in that container's registry.
    """
    import projecthelper
    declared = declared or {}
    latest = {}
    for t in list_tools(container, limit=500, stale=False):
        latest.setdefault(t["name"], t)
    for t in latest.values():
        _set_tool_stale(t, _source_hash_recent)
    names = list(latest) + [n for n in declared if n not in latest]
    out = [{"name": n, "latest": latest.get(n), "builder": declared.get(n)} for n in names]
    for name, owner in projecthelper.tool_refs(container).items():
        if name in latest or name in declared:
            continue
        got = list_tools(owner, name=name, limit=1, stale=False)
        for t in got:
            _set_tool_stale(t, _source_hash_recent)
        out.append({"name": name, "latest": got[0] if got else None, "builder": None,
                    "owner": owner, "shared": projecthelper.may_borrow(container, owner, token=name)})
    return sorted(out, key=lambda e: e["name"])


def update_tool(tool_id, container, *, label=None, hidden=None):
    ensure_schema()
    conn = _connect()
    if label is not None:
        conn.execute("UPDATE tool_object SET label = ? WHERE id = ? AND container = ?",
                     (label.strip() or None, tool_id, container))
    if hidden is not None:
        conn.execute("UPDATE tool_object SET hidden = ? WHERE id = ? AND container = ?",
                     (1 if hidden else 0, tool_id, container))
    conn.commit()
    conn.close()


def tools_referenced(config, steps, names):
    hay = json.dumps({"steps": steps, "config": {k: v for k, v in (config or {}).items()
                                                  if k not in names and k != "steps"}},
                     default=str)
    return [n for n in names if "{" + n + "}" in hay]


def apply_tools(container, config, steps, declared=None):
    """CONFIG copy with every referenced {tool token} bound to its newest output. Refuses a token never built, with missing snapshot, or changed source.
    declared: {token: building testlist module}. Returns (config, [tool rows used]).
    A token the container doesn't build itself but borrows (projecthelper.tool_refs) binds to the owner's newest output, under the same refusals.
    """
    import projecthelper
    declared = declared or {}
    # tool_build {token}s are PRODUCED, not consumed: left to its CONFIG
    own = set(_tool_outputs(config))
    local = set(declared) | {t["name"] for t in list_tools(container, limit=500)}
    refs = projecthelper.tool_refs(container)
    names = (local | set(refs)) - own
    used = tools_referenced(config, steps, sorted(names))
    new, rows = dict(config), []
    for name in used:
        owner = refs.get(name) if name not in local else None
        if owner:
            if not projecthelper.may_borrow(container, owner, token=name):
                raise BuildError(f"tool {{{name}}} is borrowed from {owner}, which no longer "
                                 f"shares a project with {container} nor is in its depends_on")
            run_hint = f" Rebuild it in {owner}."
        else:
            builder = declared.get(name)
            run_hint = f" Run the {builder} testlist." if builder else ""
        got = list_tools(owner or container, name=name, limit=1)
        if not got:
            raise BuildError(f"tool {{{name}}} has not been built yet"
                             f"{' in ' + owner if owner else ''}.{run_hint}")
        t = got[0]
        if not t["store_exists"]:
            raise BuildError(f"tool {{{name}}}: snapshot #{t['id']} is missing "
                             f"({t['store_rel']}).{run_hint}")
        if t["stale"]:
            raise BuildError(f"tool {{{name}}} is STALE: its source changed since "
                             f"build #{t['id']} was made.{run_hint}")
        new[name] = t["store_path"]
        rows.append(t)
    return new, rows


# ---------------------------------------------------------------- staleness (GET /api/v1/objects/status)
# state: current | stale | missing | unknown, judged on the host that answers (paths are that host's view)

STATUS_TTL = 15
_PORCELAIN_RE = re.compile(r"^[ MTADRCU?!]{1,2}\s(.+)$")
# repo -> (checked at, head sha, [tracked files with uncommitted changes])
_tree_cache = {}
_tree_lock = threading.Lock()


def _tree_changes(repo):
    """(HEAD sha, [tracked paths with uncommitted changes]) of a git working tree, cached STATUS_TTL s; (None, None) if unreadable."""
    now = time.time()
    with _tree_lock:
        hit = _tree_cache.get(repo)
    if hit and now - hit[0] < STATUS_TTL:
        return hit[1], hit[2]
    head = _git(repo, "rev-parse", "HEAD") if repo and os.path.isdir(repo) else None
    status = _git(repo, "status", "--porcelain", "--untracked-files=no") if head else None
    # "XY path" per line; _git() strips the output, so the first line may have lost its leading space
    changed = None if status is None else [m.group(1).split(" -> ")[-1].strip('"')
                                           for m in map(_PORCELAIN_RE.match, status.splitlines()) if m]
    with _tree_lock:
        _tree_cache[repo] = (now, head, changed)
    return head, changed


def _status(state, why, **extra):
    return {"state": state, "why": why, **extra}


def build_status(build):
    """Is a registered build still what its source would produce?
    stale: the repo's HEAD moved since the build, a tracked file with uncommitted changes was modified after it,
    or the build's output path now holds a different file. Dirty-tree builds (most of them) are judged by those mtimes.
    """
    if is_system(build):
        if build["store_path"]:
            return _status("current", f"{build['orig_path']} is installed here ({build['store_path']})")
        return _status("missing", f"{build['orig_path']} is not installed on this {host_platform()} host")
    if not build["store_exists"]:
        return _status("missing", f"snapshot is missing: {build['store_path']}")
    repo, sha = build.get("repo_path"), build.get("git_sha")
    if repo and sha:
        head, changed = _tree_changes(repo)
        if head is None:
            return _status("unknown", f"can't read the git tree {repo} from this host")
        if head != sha:
            ahead = _git(repo, "rev-list", "--count", f"{sha}..{head}")
            return _status("stale", f"{repo} is at {head[:10]}"
                           + (f" ({ahead} commits later)" if ahead and ahead != "0" else "")
                           + f"; build #{build['num']} was made from {sha[:10]}", head=head)
        edited = []
        for rel in changed or []:
            try:
                if os.path.getmtime(os.path.join(repo, rel)) > (build.get("created_at") or 0):
                    edited.append(rel)
            except OSError:
                edited.append(rel)
        if edited:
            return _status("stale", f"{len(edited)} file(s) in {repo} changed after build "
                           f"#{build['num']}: " + ", ".join(edited[:5])
                           + (" …" if len(edited) > 5 else ""), edited=edited)
    orig = build.get("orig_path")
    if orig and os.path.isfile(orig):
        try:
            md5, _ = file_hashes(orig)
        except OSError:
            md5 = None
        if md5 and md5 != build.get("md5"):
            return _status("stale", f"{orig} now holds a different build than #{build['num']} "
                           f"(rebuilt since)")
        if md5:
            return _status("current", "source unchanged since the build; output still matches"
                           if repo and sha else f"{orig} still matches")
    if repo and sha:
        return _status("current", "source unchanged since the build")
    return _status("unknown", "no source tree or output path recorded to compare against")


def get_tool(tool_id):
    ensure_schema()
    conn = _connect()
    r = conn.execute("SELECT * FROM tool_object WHERE id = ?", (tool_id,)).fetchone()
    conn.close()
    return _tool_row(r) if r else None


def tool_status(tool):
    if not tool["store_exists"]:
        return _status("missing", f"snapshot is missing: {tool['store_rel']}")
    if tool["stale"] is None:
        return _status("unknown", "no tool_sources hash recorded, or a source is unreadable")
    if tool["stale"]:
        return _status("stale", f"a tool_sources file changed since tool #{tool['id']} was built")
    return _status("current", f"tool_sources unchanged since tool #{tool['id']}")


def system_status(command):
    path = resolve_system(command)
    if path:
        return _status("current", f"{command} is installed here ({path})")
    return _status("missing", f"{command} is not installed on this {host_platform()} host")


def build_write_paths(config):
    """[(key, path)] a build or tool run writes its product to: build_output key(s), build_workdir, tool_outputs. Unresolvable values left out."""
    out = []
    bo = (config or {}).get("build_output")
    for key in ([bo] if isinstance(bo, str) else list(bo or [])):
        out.append((key, resolve_value(config.get(key), config)))
    out.append(("build_workdir", resolve_value((config or {}).get("build_workdir"), config)))
    for name, raw in _tool_outputs(config).items():
        out.append((f"tool_outputs[{name}]", resolve_value(raw, config)))
    return [(k, p) for k, p in out if p]


def check_build_scope(container_dir, config):
    """Refuse a build that would write under /testsrc outside its own container (projecthelper.outside_writes)."""
    import projecthelper
    bad = projecthelper.outside_writes(container_dir, build_write_paths(config))
    if bad:
        raise BuildError(
            "this build writes outside its container: "
            + "; ".join(f"{k} = {p}" for k, p in bad)
            + f". A container builds only under {container_dir} (or a host-local path outside "
              f"/testsrc). To use another container's build, borrow it with a pin; its owner rebuilds it.")
