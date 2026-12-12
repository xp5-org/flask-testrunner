"""Dispatch log: one record per queued run, cluster-wide, on the shared mount.
cluster/queuelogs/<host>.jsonl (+ <host>.1.jsonl after ROTATE_BYTES); one writer per file; read() merges.

Lines (joined on read, newest wins):
  {"event": "item", batch_id, idx, ...}   batch item reached a final state
  {"event": "report", run_id, ts}         run result merged into report.sqlite

Record fields: batch_id, idx, kind (run|batch|dist), container, test_id, label, status, run_id,
queued_from, client_ip, forwarded_for, actor (authz.actor_summary), worker, manager, queued_at, assigned_at, started_at,
finished_at, report_landed_at, queue_wait_s, worker_s, landed_after_s.
"""

import json
import os
import threading
import time

import errorlog
import hostflags
import resultstore

LOG_DIR = os.path.join(hostflags.CLUSTER_DIR, "queuelogs")
ROTATE_BYTES = 2_000_000

_lock = threading.Lock()


def _me():
    return resultstore.host_tag()


def request_origin():
    """(client_ip, forwarded_for) of the current Flask request, else (None, None)."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return None, None
        return request.remote_addr, request.headers.get("X-Forwarded-For")
    except Exception:
        return None, None


def _append(entry):
    """Never raises: a log that can take down the manager loop is worse than none."""
    try:
        line = json.dumps(entry, sort_keys=True, default=str) + "\n"
        path = os.path.join(LOG_DIR, f"{_me()}.jsonl")
        with _lock:
            hostflags.shared_makedirs(LOG_DIR)
            try:
                if os.path.getsize(path) > ROTATE_BYTES:
                    os.replace(path, os.path.join(LOG_DIR, f"{_me()}.1.jsonl"))
            except OSError:
                pass
            new = not os.path.exists(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
            if new:
                try:
                    os.chmod(path, 0o666)
                except OSError:
                    pass
        return True
    except Exception as e:
        print(f"[queuelog] could not log {entry.get('event')}: {type(e).__name__}: {e}")
        return False


def record_item(batch, item):
    """Log one finished batch item (state in clusterhelper.FINAL)."""
    try:
        import clusterhelper
        manager = clusterhelper.manager_host()
    except Exception:
        manager = None
    _append({
        "event": "item", "logged_at": time.time(), "logged_by": _me(), "manager": manager,
        "batch_id": batch.get("batch_id"), "idx": item.get("idx"), "kind": batch.get("kind"),
        "container": batch.get("container"), "test_id": item.get("test_id"),
        "label": item.get("label"), "status": item.get("state"), "run_id": item.get("run_id"),
        "queued_from": batch.get("requested_by"), "client_ip": batch.get("client_ip"),
        "forwarded_for": batch.get("forwarded_for"), "actor": batch.get("actor"),
        "worker": item.get("host"), "moved_from": item.get("moved_from"),
        "queued_at": batch.get("requested_at") or batch.get("created_at"),
        "assigned_at": item.get("assigned_at"), "started_at": item.get("started_at"),
        "finished_at": item.get("finished_at"), "error": errorlog.short(item.get("error")) or None,
    })


def record_report(run_id):
    """Log that run_id's result was just merged into report.sqlite."""
    _append({"event": "report", "run_id": run_id, "ts": time.time(), "logged_by": _me()})


def _num(a, b):
    return round(b - a, 3) if a and b and b >= a else None


def read(since=None, host=None, test=None, status=None, batch_id=None, client_ip=None,
         queued_from=None, who=None, limit=100):
    """Records newest first (queued_at). host = worker; status: exact or comma list; test: substring of test_id/label; since: epoch s."""
    try:
        names = [n for n in os.listdir(LOG_DIR) if n.endswith(".jsonl")]
    except OSError:
        names = []
    lines = []
    for n in names:
        lines.extend(errorlog._entries(os.path.join(LOG_DIR, n)))
    lines.sort(key=lambda e: e.get("logged_at") or e.get("ts") or 0)
    items, landed = {}, {}
    for e in lines:
        if e.get("event") == "item":
            items[(e.get("batch_id"), e.get("idx"))] = e
        elif e.get("event") == "report" and e.get("run_id"):
            landed.setdefault(e["run_id"], e.get("ts"))
    statuses = set(status.split(",")) if status else None
    test = (test or "").lower()
    out = []
    for e in items.values():
        if since and (e.get("queued_at") or 0) <= since:
            continue
        if host and str(e.get("worker") or "").lower() != host.lower():
            continue
        if queued_from and str(e.get("queued_from") or "").lower() != queued_from.lower():
            continue
        if client_ip and e.get("client_ip") != client_ip:
            continue
        if who and who not in ((e.get("actor") or {}).get("who"), (e.get("actor") or {}).get("user")):
            continue
        if statuses and e.get("status") not in statuses:
            continue
        if batch_id and e.get("batch_id") != batch_id:
            continue
        if test and test not in f"{e.get('test_id') or ''} {e.get('label') or ''}".lower():
            continue
        r = {k: v for k, v in e.items() if k not in ("event", "logged_at", "logged_by")}
        r["report_landed_at"] = landed.get(e.get("run_id"))
        r["queue_wait_s"] = _num(e.get("queued_at"), e.get("started_at"))
        r["worker_s"] = _num(e.get("started_at"), e.get("finished_at"))
        r["landed_after_s"] = _num(e.get("queued_at"), r["report_landed_at"])
        out.append(r)
    out.sort(key=lambda r: r.get("queued_at") or 0, reverse=True)
    return out[:limit] if limit else out
