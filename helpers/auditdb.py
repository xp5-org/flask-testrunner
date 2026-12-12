"""User action audit db: cluster/auditlogs/<host>.sqlite, one writer per file, on the shared mount.

Time index: ts and done_ts are epoch seconds (time.time()), the same as report.sqlite start_time/created_at
and archive.db archived_at, so a log viewer can merge them on one axis.

Write ahead: a mutating request gets its row committed before its route runs, and the request
is refused with 503 if that commit fails. The route's own disk writes does not exist without the audit row
already on the backing fs. After the route the row is updated with status and done_ts. A row left
started means the node died, or reloaded itself, while the action ran: its outcome is unknown.

Durability: journal_mode DELETE and synchronous FULL. a commit returns after fsync of the journal and the db.

Rows with parent_id came from a runner calling another runner on behalf of the request with that audit id
(header X-Audit-Parent); the parent row lives in the calling host's db.
"""

import json
import os
import sqlite3
import threading
import time
import uuid

import hostflags

AUDIT_DIR = os.path.join(hostflags.CLUSTER_DIR, "auditlogs")
PARENT_HEADER = "X-Audit-Parent"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id          TEXT PRIMARY KEY,
    ts          REAL NOT NULL,
    done_ts     REAL,
    state       TEXT NOT NULL,
    logged_by   TEXT,
    parent_id   TEXT,
    who         TEXT,
    kind        TEXT,
    user        TEXT,
    token_id    TEXT,
    ip          TEXT,
    role        TEXT,
    method      TEXT,
    path        TEXT,
    query       TEXT,
    action      TEXT,
    category    TEXT,
    allowed     INTEGER,
    reason      TEXT,
    status      INTEGER,
    review      TEXT,
    approval    TEXT,
    actor_json  TEXT,
    ids_json    TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE INDEX IF NOT EXISTS audit_who_ts ON audit(who, ts);
CREATE INDEX IF NOT EXISTS audit_state ON audit(state) WHERE state = 'started';
"""

_COLS = ("id", "ts", "done_ts", "state", "logged_by", "parent_id", "who", "kind", "user", "token_id", "ip", "role",
         "method", "path", "query", "action", "category", "allowed", "reason", "status", "review", "approval",
         "actor_json", "ids_json")

_lock = threading.Lock()
_conn = {"c": None, "path": None}


class AuditUnavailable(Exception):
    """The audit row could not be committed; the action must not run."""


def db_path(host):
    return os.path.join(AUDIT_DIR, f"{host}.sqlite")


def _open(path):
    hostflags.shared_makedirs(AUDIT_DIR)
    new = not os.path.exists(path)
    c = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("PRAGMA synchronous=FULL")
    c.executescript(_SCHEMA)
    if new:
        try:
            os.chmod(path, 0o666)
        except OSError:
            pass
    return c


def _write(host, sql, params):
    """One committed statement on this host's db. Raises AuditUnavailable. Caller holds no lock."""
    path = db_path(host)
    with _lock:
        for attempt in (0, 1):
            try:
                if _conn["c"] is None or _conn["path"] != path:
                    _conn["c"], _conn["path"] = _open(path), path
                c = _conn["c"]
                c.execute("BEGIN IMMEDIATE")
                try:
                    cur = c.execute(sql, params)
                    c.execute("COMMIT")
                except BaseException:
                    try:
                        c.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                return cur.rowcount
            except (sqlite3.Error, OSError) as e:
                try:
                    if _conn["c"] is not None:
                        _conn["c"].close()
                except sqlite3.Error:
                    pass
                _conn["c"] = None
                if attempt:
                    raise AuditUnavailable(f"{type(e).__name__}: {e}") from e


def _row(host, entry, state, done_ts=None):
    a = entry.get("actor") or {}
    ids = {k: entry[k] for k in ("run_id", "batch_id", "group_id", "build_id") if entry.get(k) is not None}
    return {
        "id": entry.get("id") or uuid.uuid4().hex[:12], "ts": entry.get("ts") or time.time(), "done_ts": done_ts,
        "state": state, "logged_by": host, "parent_id": entry.get("parent_id"),
        "who": a.get("who"), "kind": a.get("kind"), "user": a.get("user"), "token_id": a.get("token_id"),
        "ip": a.get("ip"), "role": a.get("role"),
        "method": entry.get("method"), "path": entry.get("path"), "query": entry.get("query"),
        "action": entry.get("action"), "category": entry.get("category"),
        "allowed": None if entry.get("allowed") is None else int(bool(entry.get("allowed"))),
        "reason": entry.get("reason"), "status": entry.get("status"), "review": entry.get("review"),
        "approval": entry.get("approval"),
        "actor_json": json.dumps(a, sort_keys=True, default=str), "ids_json": json.dumps(ids) if ids else None,
    }


def begin(host, entry):
    """Commit a "started" row before the action runs. Raises AuditUnavailable: refuse the request."""
    r = _row(host, entry, "started")
    _write(host, f"INSERT INTO audit ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
           [r[k] for k in _COLS])
    return r["id"]


def finish(host, entry_id, status, reason=None, ids=None):
    """Mark a started row done. Never raises: the action already ran and its intent is on disk."""
    try:
        _write(host, "UPDATE audit SET state='done', done_ts=?, status=?, reason=COALESCE(?, reason), "
                     "ids_json=COALESCE(?, ids_json) WHERE id=?",
               (time.time(), status, reason, json.dumps(ids) if ids else None, entry_id))
        return True
    except AuditUnavailable as e:
        print(f"[auditdb] finish {entry_id} failed: {e}", flush=True)
        return False


def insert_done(host, entry):
    """A complete row: a denied request (nothing ran). Returns False on failure, never raises."""
    r = _row(host, entry, "done", done_ts=time.time())
    try:
        _write(host, f"INSERT INTO audit ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
               [r[k] for k in _COLS])
        return True
    except AuditUnavailable as e:
        print(f"[auditdb] write failed: {e}", flush=True)
        return False


def _to_entry(row):
    e = dict(row)
    e["actor"] = json.loads(e.pop("actor_json") or "{}")
    e.update(json.loads(e.pop("ids_json") or "{}"))
    if e.get("allowed") is not None:
        e["allowed"] = bool(e["allowed"])
    for k in [k for k, v in e.items() if v is None]:
        del e[k]
    return e


def read_all(since=None, until=None, limit=None):
    """Rows from every host's db, newest first, as entry dicts. A db that can't be read is reported."""
    out, errors = [], []
    try:
        names = sorted(n for n in os.listdir(AUDIT_DIR) if n.endswith(".sqlite"))
    except OSError:
        names = []
    where, params = [], []
    if since is not None:
        where.append("ts > ?")
        params.append(float(since))
    if until is not None:
        where.append("ts <= ?")
        params.append(float(until))
    sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    for n in names:
        try:
            c = sqlite3.connect(f"file:{os.path.join(AUDIT_DIR, n)}?mode=ro", uri=True, timeout=10)
            c.row_factory = sqlite3.Row
            try:
                out.extend(_to_entry(r) for r in c.execute(sql, params))
            finally:
                c.close()
        except sqlite3.Error as e:
            errors.append(f"{n}: {e}")
    return out, errors
