"""HTTP transport for a runner whose view of the shared NFS mount is unreliable (Windows NFS client: stale directory listings, failed renames).
Such a host sets RUNNER_CLUSTER_URL=http://<reliable host>:<port> and stops touching cluster/ and results_pending/ itself:
its heartbeat, inbox claim, stop check, done record and result.json go to that host's /api/v1/cluster/worker/* routes (proxy_* below),
which do the same file operations on a host with a sound mount. The manager and every other host are unchanged and keep reading the same files.
Heartbeats are stamped with the proxy's clock, so a wrong worker clock cannot flip the host to TIME_ERR.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

import authz
import hostflags

TIMEOUT = 10   # seconds per call
URL_CACHE = os.path.join(os.path.expanduser("~"), ".testrunner_cluster_url")   # last URL a call succeeded on (local disk)


def url():
    """Proxy base URL if this host uses HTTP transport, else None."""
    u = os.environ.get("RUNNER_CLUSTER_URL", "").strip().rstrip("/")
    return u or None


def enabled():
    return url() is not None


def call(path, payload):
    """POST JSON to the proxy; returns its "data". Raises OSError on a network or server error."""
    base = url()
    req = urllib.request.Request(
        f"{base}/api/v1/cluster/worker/{path}", data=json.dumps(payload, default=str).encode("utf-8"),
        headers=authz.internal_headers({"Content-Type": "application/json"}), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))["data"]
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8"))["error"]["message"]
        except Exception:
            msg = e.reason
        raise OSError(f"{base} {path}: HTTP {e.code}: {msg}")
    except (urllib.error.URLError, ValueError, KeyError) as e:
        raise OSError(f"{base} {path}: {e}")


def heartbeat(hb):
    return call("heartbeat", hb)


def claim(host, ready, stop_key, controls=False):
    """{"item": the next inbox item or None, "stop": True if a stop for stop_key was pending, "controls": filed pause/resume/stop requests}."""
    return call("claim", {"host": host, "ready": bool(ready), "stop_key": stop_key,
                          "controls": bool(controls)})


def done(host, key, record):
    return call("done", {"host": host, "key": key, "record": record})


def result(run_id, payload, defer):
    return call("result", {"run_id": run_id, "payload": payload, "defer": bool(defer)})


# ---- proxy side (runs on the reliable host, called from apiv1) ----

_SAFE = re.compile(r"[A-Za-z0-9._-]+")


def _safe(name, what):
    """Names become path components: refuse anything that could leave cluster/."""
    if not isinstance(name, str) or not _SAFE.fullmatch(name) or name.startswith(".."):
        raise ValueError(f"bad {what}: {name!r}")
    return name


def proxy_heartbeat(hb):
    import clusterhelper
    host = _safe(hb.get("host"), "host")
    if not host or hb.get("timestamp") is None:
        raise ValueError("heartbeat needs host and timestamp")
    hb["worker_timestamp"] = hb["timestamp"]
    hb["timestamp"] = time.time()
    hb["via"] = "http"
    clusterhelper._write(os.path.join(clusterhelper.WORKERS_DIR, f"{host}.json"), hb)
    return {"ok": True}


def proxy_claim(host, ready, stop_key, controls=False):
    import clusterhelper
    host = _safe(host, "host")
    out = {"item": None, "stop": False, "controls": []}
    if controls:
        out["controls"] = clusterhelper.take_controls(host)
    if stop_key:
        stop = os.path.join(clusterhelper.STOP_DIR, host, _safe(stop_key, "stop_key") + ".json")
        if os.path.exists(stop):
            clusterhelper._remove(stop)
            out["stop"] = True
    if ready:
        inbox = os.path.join(clusterhelper.INBOX_DIR, host)
        for name in clusterhelper._json_files(inbox):
            path = os.path.join(inbox, name)
            item = clusterhelper._read(path)
            clusterhelper._remove(path)
            if item:
                out["item"] = item
                break
    return out


def proxy_done(host, key, record):
    import clusterhelper
    clusterhelper._write(os.path.join(clusterhelper.DONE_DIR, _safe(host, "host"), _safe(key, "key") + ".json"), record)
    return {"ok": True}


def proxy_result(run_id, payload, defer):
    import resultstore
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    resultstore.store_result(_safe(run_id, "run_id"), payload, defer)
    return {"ok": True}
