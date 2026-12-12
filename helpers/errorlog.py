"""Cluster-wide append-only log of dispatch / queue errors on the shared mount.
cluster/errors/<host>.jsonl (+ <host>.1.jsonl after ROTATE_BYTES), one JSON object per line, one writer per host.
read() merges all hosts; GET /api/v1/cluster/errors serves it newest first (queue widget, errors page).
Entry: ts, host, manager, level (error|warn), phase (PHASES), reason, batch_id, run_id, test_id, label;
step failures add the first failing step's name, its first OUTPUT_CHARS of output, and "report".
Ack/clear: cluster/errors/acks/<host>.json {"acks": {id: {"acked": bool, "at": t}}, "cleared_before": t}; id = "<logged_by>@<ts>".
fingerprint(): hash of this runner's .py files at import, sent in every heartbeat; the manager logs a "version" warning for a
worker whose fingerprint differs (clusterhelper._Manager._check_versions).
"""

import hashlib
import json
import os
import threading
import time

import hostflags
import resultstore

ERRORS_DIR = os.path.join(hostflags.CLUSTER_DIR, "errors")
ACKS_DIR = os.path.join(ERRORS_DIR, "acks")
HELPERS_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(HELPERS_DIR)
ROTATE_BYTES = 1_000_000
OUTPUT_CHARS = 500
REASON_CHARS = 300
PHASES = ("plan", "dispatch", "claim", "start", "refused", "step_fail", "ingest",
          "merge", "timeout", "worker_lost", "version", "tick")

_lock = threading.Lock()


def _me():
    return resultstore.host_tag()


def short(text, n=REASON_CHARS):
    """At most n chars on one line (batch item `error`, widget rows)."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def log(phase, reason, *, level="error", batch_id=None, run_id=None, test_id=None,
        label=None, step=None, output=None, report=None, host=None, **extra):
    """Append one entry to this host's file; never raises."""
    try:
        try:
            import clusterhelper
            manager = clusterhelper.manager_host()
        except Exception:
            manager = None
        entry = {"ts": time.time(), "host": host or _me(), "logged_by": _me(),
                 "manager": manager, "level": level, "phase": phase,
                 "reason": short(reason), "batch_id": batch_id, "run_id": run_id,
                 "test_id": test_id, "label": label}
        if step is not None:
            entry["step"] = step
            entry["output"] = str(output or "")[:OUTPUT_CHARS]
        if report:
            entry["report"] = report
        entry.update({k: v for k, v in extra.items() if v is not None})
        line = json.dumps(entry, sort_keys=True, default=str) + "\n"
        path = os.path.join(ERRORS_DIR, f"{_me()}.jsonl")
        with _lock:
            hostflags.shared_makedirs(ERRORS_DIR)
            try:
                if os.path.getsize(path) > ROTATE_BYTES:
                    os.replace(path, os.path.join(ERRORS_DIR, f"{_me()}.1.jsonl"))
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
        print(f"[errorlog] {phase}: {entry['reason']}")
        return entry
    except Exception as e:
        print(f"[errorlog] could not log {phase} ({reason!r}): {type(e).__name__}: {e}")
        return None


# path -> ((mtime, size), [entries])
_cache = {}
_cache_lock = threading.Lock()


def _entries(path):
    try:
        st = os.stat(path)
    except OSError:
        return []
    sig = (st.st_mtime, st.st_size)
    with _cache_lock:
        hit = _cache.get(path)
        if hit and hit[0] == sig:
            return hit[1]
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        return []
    with _cache_lock:
        _cache[path] = (sig, out)
    return out


def entry_id(e):
    return f"{e.get('logged_by')}@{e.get('ts')!r}"


def _id_ts(eid):
    try:
        return float(eid.rsplit("@", 1)[1])
    except (IndexError, ValueError):
        return None


def ack_state():
    """Every host's ack file merged: ({entry id: acked bool}, cleared_before)."""
    latest, cleared = {}, 0.0
    try:
        names = [n for n in os.listdir(ACKS_DIR) if n.endswith(".json")]
    except OSError:
        names = []
    for n in names:
        try:
            with open(os.path.join(ACKS_DIR, n), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        cleared = max(cleared, float(d.get("cleared_before") or 0))
        for eid, a in (d.get("acks") or {}).items():
            if eid not in latest or (a.get("at") or 0) > (latest[eid].get("at") or 0):
                latest[eid] = a
    return {eid: bool(a.get("acked")) for eid, a in latest.items()}, cleared


def _update_acks(fn):
    """Read-modify-write this host's ack file; drops ids behind the clear mark."""
    path = os.path.join(ACKS_DIR, f"{_me()}.json")
    with _lock:
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("acks", {})
        d.setdefault("cleared_before", 0)
        fn(d)
        cleared = max(ack_state()[1], d["cleared_before"] or 0)
        d["acks"] = {k: v for k, v in d["acks"].items() if (_id_ts(k) or 0) > cleared}
        hostflags.shared_makedirs(ACKS_DIR)
        hostflags.shared_write_json(path, d)
    return d


def acknowledge(ids, acked=True):
    """Mark entries (by entry_id) acknowledged, or not. Returns how many."""
    now = time.time()
    ids = [i for i in ids or [] if isinstance(i, str) and _id_ts(i) is not None]
    def fn(d):
        for i in ids:
            d["acks"][i] = {"acked": bool(acked), "at": now}
    _update_acks(fn)
    return len(ids)


def clear(before=None):
    """Hide every entry (all hosts) at or before `before` (default now); logs untouched."""
    before = float(before or time.time())
    def fn(d):
        d["cleared_before"] = max(float(d.get("cleared_before") or 0), before)
    _update_acks(fn)
    return before


def read(since=None, host=None, test=None, level=None, batch_id=None, phase=None, limit=100,
         acked=None, cleared=False):
    """All hosts' entries newest first, each with "id" and "acked".
    host: exact (case-insensitive); test: substring of test_id/label; level/phase: exact or comma list; since: epoch s;
    acked: None both | False unacked | True acked; cleared: include entries behind the clear mark.
    """
    try:
        names = [n for n in os.listdir(ERRORS_DIR) if n.endswith(".jsonl")]
    except OSError:
        names = []
    acks, cleared_before = ack_state()
    levels = set(level.split(",")) if level else None
    phases = set(phase.split(",")) if phase else None
    test = (test or "").lower()
    out = []
    for n in names:
        for e in _entries(os.path.join(ERRORS_DIR, n)):
            if since and (e.get("ts") or 0) <= since:
                continue
            if not cleared and (e.get("ts") or 0) <= cleared_before:
                continue
            if host and str(e.get("host") or "").lower() != host.lower():
                continue
            if levels and e.get("level") not in levels:
                continue
            if phases and e.get("phase") not in phases:
                continue
            if batch_id and e.get("batch_id") != batch_id:
                continue
            if test and test not in f"{e.get('test_id') or ''} {e.get('label') or ''}".lower():
                continue
            eid = entry_id(e)
            is_acked = acks.get(eid, False)
            if acked is not None and is_acked != acked:
                continue
            d = dict(e, id=eid, acked=is_acked)
            if not d.get("report"):
                # no run report (refused / claim / group entries): link the run's report, else the batch report
                d["report"] = (report_url(d["run_id"]) if d.get("run_id") else None) or (
                    f"/batchreport/{d['batch_id']}" if d.get("batch_id") else None)
            out.append(d)
    out.sort(key=lambda e: e.get("ts") or 0, reverse=True)
    return out[:limit] if limit else out


def first_failure(results):
    """(step name, output) of the first FAIL/ERROR step, else None. results: run_testfile tuples or result.json dicts."""
    for r in results or []:
        if isinstance(r, dict):
            name, st, out, stdout = r.get("name"), r.get("status"), r.get("output"), r.get("stdout")
        else:
            name, st, out, stdout = r[0], r[1], r[3], (r[4] if len(r) > 4 else "")
        if (st or "").upper() in ("FAIL", "ERROR"):
            return name, str(out or stdout or "")
    return None


def failure_reason(results):
    """The short reason a batch item / run row shows for a failed run."""
    ff = first_failure(results)
    if not ff:
        return None
    first_line = next((l.strip() for l in ff[1].splitlines() if l.strip()), "")
    return short(f"step '{ff[0]}' failed" + (f": {first_line}" if first_line else ""))


def report_url(run_id):
    """/reports/<rel> of the run's HTML report from result.json; None if none."""
    try:
        rel = resultstore.load_result(run_id).get("report_rel_path")
    except Exception:
        return None
    return "/reports/" + rel.replace("\\", "/") if rel else None


def reason_from_report(run_id):
    """(short reason, step, output, report url) from reports/<run_id>/result.json; None if no result file or no failing step."""
    try:
        res = resultstore.load_result(run_id)
    except Exception:
        return None
    ff = first_failure(res.get("results"))
    if not ff:
        return None
    rel = res.get("report_rel_path")
    return (failure_reason(res.get("results")), ff[0], ff[1],
            "/reports/" + rel.replace("\\", "/") if rel else None)


def _fingerprint():
    """First 12 hex of sha1 over root + helpers/ .py files (name + bytes, line endings normalised)."""
    h = hashlib.sha1()
    try:
        files = {n: os.path.join(d, n) for d in (APP_DIR, HELPERS_DIR)
                 for n in os.listdir(d) if n.endswith(".py")}
    except OSError:
        return None
    for n in sorted(files):
        try:
            with open(files[n], "rb") as f:
                data = f.read().replace(b"\r\n", b"\n")
        except OSError:
            continue
        h.update(n.encode() + b"\0" + data + b"\0")
    return h.hexdigest()[:12]


FINGERPRINT = _fingerprint()
STARTED_AT = time.time()


def fingerprint():
    return FINGERPRINT


def current_fingerprint():
    """Hash of the code on disk now (differs from fingerprint() if files changed since start)."""
    return _fingerprint()
