"""Per-run result files merged into report.sqlite separately from the run.
Run host writes reports/<run_id>/result.json; ingest() files it into report.sqlite once (keyed by run_id).
defer=True: pointer in PENDING_DIR; pending() lists, ingest_pending() is the manager's merge loop.
"""

import datetime
import json
import os
import re
import secrets
import socket
import sqlite3
import time

import buildhelper
import hostflags
import storagepaths
from dbhelper import db

RESULT_FILE = "result.json"
SCHEMA_VERSION = 1

CLUSTER_DIR = hostflags.CLUSTER_DIR
PENDING_DIR = os.path.join(CLUSTER_DIR, "results_pending")


def host_tag():
    """This host's name, made safe for a directory name on every runner OS."""
    return re.sub(r"[^A-Za-z0-9.-]+", "-", socket.gethostname()).strip("-.") or "host"


def new_run_id(test_id):
    """<timestamp>_<host>_<test>_<4 hex>"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    tail = test_id.rsplit(".", 1)[-1]
    tail = tail[len("__testlist__"):] if tail.startswith("__testlist__") else tail
    return f"{ts}_{host_tag()}_{tail}_{secrets.token_hex(2)}"


def _atomic_write_json(path, payload):
    # reports/<run_id>/, cluster/results_pending/: read and cleaned by the manager
    hostflags.shared_write_json(path, payload)


def _ensure_schema(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingested_run'").fetchone():
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ingested_run (
            run_id      TEXT PRIMARY KEY,
            report_id   INTEGER,
            host        TEXT,
            state       TEXT,
            ingested_at REAL
        )
    """)


def write_result(run_id, payload, defer=False):
    """Write reports/<run_id>/result.json. defer=True: pointer in PENDING_DIR; else the caller ingests.
    A host on HTTP transport (clusterremote) posts it to the proxy host, which stores it (store_result)."""
    payload = {"schema": SCHEMA_VERSION, "run_id": run_id,
               "host": socket.gethostname(),
               "platform": buildhelper.host_platform(),
               "host_arch": hostflags.arch_type(),
               "host_flags": hostflags.host_flags(),
               "finished_at": time.time(), **payload}
    import clusterremote
    if clusterremote.enabled():
        if not defer:
            raise RuntimeError("HTTP transport needs defer_ingest (the manager merges the result)")
        err = None
        for attempt in range(5):
            try:
                clusterremote.result(run_id, payload, defer)
                return os.path.join(storagepaths.path("testlistruns"), run_id, RESULT_FILE)
            except OSError as e:
                err = e
                time.sleep(2 * (attempt + 1))
        raise err
    return store_result(run_id, payload, defer)


def store_result(run_id, payload, defer=False):
    """File an already-complete result payload (also what the proxy route calls)."""
    path = os.path.join(storagepaths.path("testlistruns"), run_id, RESULT_FILE)
    _atomic_write_json(path, payload)
    if defer:
        _atomic_write_json(os.path.join(PENDING_DIR, f"{run_id}.json"),
                           {"run_id": run_id, "host": payload["host"]})
    return path


def load_result(run_id):
    with open(os.path.join(storagepaths.run_dir(run_id), RESULT_FILE), encoding="utf-8") as f:
        return json.load(f)


def report_for_run(run_id):
    """(report_id, report rel path) once run_id is merged, else None."""
    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT i.report_id, r.path FROM ingested_run i "
            "LEFT JOIN report r ON r.id = i.report_id "
            "WHERE i.run_id = ? AND i.state = 'done'", (run_id,)).fetchone()
    finally:
        conn.close()
    return (row[0], row[1]) if row else None


def ingest(run_id):
    """result.json -> report.sqlite. Idempotent; returns report_id."""
    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    try:
        _ensure_schema(conn)
        row = conn.execute("SELECT report_id, state FROM ingested_run WHERE run_id = ?",
                           (run_id,)).fetchone()
        if row and row[1] == "done":
            return row[0]
        if row is None:
            try:
                conn.execute("INSERT INTO ingested_run (run_id, host, state) VALUES (?,?,?)",
                             (run_id, socket.gethostname(), "ingesting"))
                conn.commit()
            except sqlite3.IntegrityError:
                return None
    finally:
        conn.close()

    res = load_result(run_id)
    rows = res["results"]
    starts = {r["name"]: r.get("start_time") for r in rows}
    stops = {r["name"]: r.get("stop_time") for r in rows}
    report_id = db.populate_sqlite(
        test_id=res["test_id"],
        testparentname=res["testparentname"],
        test_types=res["test_types"],
        results=[(r["name"], r["status"], r["color"], r["output"], r["stdout"],
                  r["duration"]) for r in rows],
        html_report_path=os.path.join(os.path.dirname(storagepaths.run_dir(run_id)),
                                      *res["report_rel_path"].replace("\\", "/").split("/")),
        total_duration=res.get("total_duration") or 0.0,
        get_start=starts.get,
        get_stop=stops.get,
        host=res.get("host"),
        host_arch=res.get("host_arch"),
        host_flags=",".join(res.get("host_flags") or []) or None,
        tags=res.get("tags") or None,
    )
    try:
        buildhelper.record_run(report_id, res.get("container_key"), res["test_id"],
                               res.get("build_attr"), platform=res.get("platform"),
                               cell=res.get("cascade_cell"))
        tool = res.get("tool_builds")
        if tool and tool.get("captured"):
            new_ids = buildhelper.insert_captured_from_run(
                res.get("container_key"), res["test_id"], tool.get("variant", ""),
                report_id, tool["captured"], slot=tool.get("slot"))
            if new_ids:
                print(f"[buildhelper] registered build(s) {new_ids} for {res.get('container_key')}")
        tools = res.get("tool_registry")
        if tools and tools.get("captured"):
            ids = buildhelper.insert_captured_tools(
                res.get("container_key"), res["test_id"], tools.get("variant", ""),
                report_id, tools["captured"])
            if ids:
                print(f"[buildhelper] registered tool(s) {ids} for {res.get('container_key')}")
    except Exception as e:
        print(f"[buildhelper] build bookkeeping failed for {res['test_id']}: {e}")
        import errorlog
        errorlog.log("merge", f"build bookkeeping failed: {type(e).__name__}: {e}",
                     run_id=run_id, test_id=res["test_id"], host=res.get("host"), level="warn")

    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    try:
        conn.execute("UPDATE ingested_run SET report_id = ?, state = 'done', ingested_at = ? "
                     "WHERE run_id = ?", (report_id, time.time(), run_id))
        conn.commit()
    finally:
        conn.close()
    try:
        os.remove(os.path.join(PENDING_DIR, f"{run_id}.json"))
    except OSError:
        pass
    return report_id


def pending():
    """run_ids written with defer=True and not merged yet, oldest first."""
    try:
        names = sorted(os.listdir(PENDING_DIR))
    except OSError:
        return []
    return [n[:-5] for n in names if n.endswith(".json") and ".tmp." not in n]


def ingest_pending(limit=None):
    """Merge every pending result. Returns [(run_id, report_id|error str)]."""
    done = []
    for run_id in pending()[:limit]:
        try:
            done.append((run_id, ingest(run_id)))
        except Exception as e:
            done.append((run_id, f"{type(e).__name__}: {e}"))
    return done
