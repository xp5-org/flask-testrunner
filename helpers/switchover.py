"""Graceful manager switchover while tests run: move the manager lease to another host without stopping or losing a run.

The manager holds no state a successor cannot rebuild: batches/*.json is on the shared mount, and each node's heartbeat says what it
runs. What lives only in the manager's memory is drained or handed over: done records it acked but has not folded in, stop and control
requests not yet delivered, and items handed over but not confirmed.

Phases, driven from the Instances page through /api/v1/cluster/switchover; the record lives on the manager:
  checking   the manager asks the target to check itself: POST <target>/cluster/switchover/prepare.  The target checks its role,
             clock, write access to cluster/ and its code, then asks every node POST <node>/cluster/switchover/probe; the node
             calls the target back at its advertised URLs and acks with the URL that answered.  So both directions are tested:
             target to node, which the manager needs for stops and live views, and node to target, which the hub sync needs.
  ready      every check passed, warnings allowed; not_ready otherwise.  A report older than READY_TTL needs a new check.
  handing    the user confirmed.  The hub freezes: no item handed out, no done record acked, so nodes keep theirs and resend
             them to the new manager.  The cluster loop runs one more manager pass to fold in acked done records and write
             the batches, then hand_over() makes the target the preferred manager, writes the lease to it and POSTs
             <target>/cluster/switchover/take with the undelivered stops and controls.  The old hub answers every sync with
             moved_to, so nodes join the target at once instead of after SYNC_FAILS misses.
  done       the target answered as the active manager within TAKE_WAIT.
  failed     it did not: the old manager writes the lease back to itself, restores the preferred manager and unfreezes.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import authz
import clusterhub
import hostflags

READY_TTL = 120        # s a ready report stays valid for a confirm
PROBE_TIMEOUT = 4      # s per HTTP probe, in either direction
PREPARE_TIMEOUT = 60   # s the manager waits for the target's whole check
TAKE_WAIT = 45         # s after the handover for the target to answer as manager before the old one takes the lease back
TAKE_GUARD = 120       # s after a take the new manager never hands the lease on to a stale preferred manager
PROTOCOL = 1

HUB = clusterhub.HUB
_lock = threading.RLock()
_rec = None            # manager side: the switchover in progress or last finished
_take = None           # target side: {"id", "from", "at", "stops", "controls", "record"} until the first confirmed lease pass
_took_at = 0.0         # monotonic() of the last take on this host


class SwitchError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _ch():
    import clusterhelper
    return clusterhelper


def _http(method, url, body=None, timeout=PROBE_TIMEOUT):
    """(data, None) or (None, error text); error text starts with 'HTTP 404' for an app.py without the route."""
    req = urllib.request.Request(url, method=method, headers=authz.internal_headers({"Content-Type": "application/json"}),
                                 data=json.dumps(body, default=str).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")).get("data"), None
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read())["error"]["message"]
        except Exception:
            msg = e.reason
        return None, f"HTTP {e.code} {msg}"
    except (OSError, ValueError) as e:
        return None, f"{type(e).__name__}: {getattr(e, 'reason', e)}"


def _urls(host, hb):
    """Every address `host` may answer on, pinned or advertised first."""
    ch = _ch()
    out = []
    url, _src = ch.host_url(host, hb)
    for u in [url, (hb or {}).get("public_url")] + list((hb or {}).get("api_candidates") or []):
        if u and u.rstrip("/") not in out:
            out.append(u.rstrip("/"))
    return out


def _pick(urls, want_host):
    """First of urls whose /api/v1/ping answers as want_host: (url, rtt_ms, None) or (None, None, why)."""
    errs = []
    for u in urls:
        t = time.monotonic()
        got, e = _http("GET", f"{u}/api/v1/ping")
        if e:
            errs.append(f"{u}: {e}")
            continue
        if hostflags._host_key(str((got or {}).get("host"))) != hostflags._host_key(want_host):
            errs.append(f"{u} answers as {(got or {}).get('host')}")
            continue
        return u, round((time.monotonic() - t) * 1000), None
    return None, None, "; ".join(errs) or "no address known"


def _save(rec):
    global _rec
    with _lock:
        _rec = rec


def _brief(rec):
    if not rec:
        return None
    out = dict(rec)
    if out.get("state") == "ready" and time.time() - (out.get("checked_at") or 0) > READY_TTL:
        out["state"], out["detail"] = "stale", f"checked more than {READY_TTL}s ago: check again before confirming"
    return out


# ---------------------------------------------------------------- manager side

def status():
    with _lock:
        return _brief(_rec) or {"state": "idle"}


def start(target, by=None):
    """Begin a switchover to `target`: checks run in the background, GET status() shows them."""
    ch = _ch()
    if not HUB.active:
        raise SwitchError("this host is not the manager", 409)
    with _lock:
        if _rec and _rec.get("state") in ("checking", "handing"):
            raise SwitchError(f"a switchover to {_rec['target']} is already {_rec['state']}", 409)
        workers = ch.live_workers()
        hb = ch._find_worker(target or "", workers)
        if not hb:
            raise SwitchError(f"{target} is not a live node", 404)
        target = hb["host"]
        if hostflags._host_key(target) == hostflags._host_key(ch.me()):
            raise SwitchError(f"{target} is already the manager")
        if not hb.get("manager_eligible"):
            raise SwitchError(f"{target} has no MANAGER role")
        if clusterhub.TIME_ERR in (hb.get("node_flags") or []):
            raise SwitchError(f"{target}'s clock is off by {hb.get('age')}s: fix it first")
        rec = {"id": uuid.uuid4().hex[:12], "state": "checking", "from": ch.me(), "target": target, "by": by,
               "started_at": time.time(), "checked_at": None, "report": None, "detail": "target is checking itself and the nodes",
               "busy": [h for h, w in sorted(workers.items()) if w.get("state") != "idle"]}
        _save(rec)
    threading.Thread(target=_check, args=(rec["id"], target, hb), daemon=True, name="switchover-check").start()
    return status()


def _node_list(target):
    ch = _ch()
    nodes = []
    for h, hb in sorted(ch.live_workers().items()):
        if hostflags._host_key(h) == hostflags._host_key(target):
            continue
        nodes.append({"host": h, "kind": "node", "urls": _urls(h, hb), "busy": hb.get("state") != "idle"})
    try:
        import releasenode_hub
        for n in releasenode_hub.list_nodes():
            if n.get("live") and n.get("url"):
                nodes.append({"host": n["host"], "kind": "release", "urls": [n["url"].rstrip("/")],
                              "manager_url": n.get("manager_url"), "busy": bool(n.get("running"))})
    except Exception as e:
        print(f"switchover: release nodes not listed: {type(e).__name__}: {e}")
    return nodes


def _check(sid, target, hb):
    ch = _ch()
    url, rtt, why = _pick(_urls(target, hb), target)
    if not url:
        return _finish_check(sid, None, f"the manager cannot reach {target}: {why}")
    body = {"id": sid, "from": ch.me(), "from_fp": _fp(), "server_time": time.time(), "nodes": _node_list(target),
            "protocol": PROTOCOL}
    got, e = _http("POST", f"{url}/api/v1/cluster/switchover/prepare", body, timeout=PREPARE_TIMEOUT)
    if e:
        hint = " (its app.py predates switchover: restart it)" if e.startswith("HTTP 404") else ""
        return _finish_check(sid, None, f"{target} at {url}: {e}{hint}")
    got["target_url"], got["manager_to_target_ms"] = url, rtt
    _finish_check(sid, got, None)


def _finish_check(sid, report, error):
    with _lock:
        if not _rec or _rec["id"] != sid or _rec["state"] != "checking":
            return
        rec = dict(_rec, checked_at=time.time(), report=report)
        if error:
            rec.update(state="not_ready", detail=error)
        elif report.get("ready"):
            warns = sum(1 for c in report.get("checks", []) if c.get("level") == "warn") + \
                sum(1 for n in report.get("nodes", []) if n.get("level") == "warn")
            rec.update(state="ready", detail=f"{rec['target']} and every node answered" + (f"; {warns} warning(s)" if warns else ""))
        else:
            rec.update(state="not_ready", detail=report.get("summary") or "a check failed")
        _save(rec)


def confirm(sid, by=None):
    """The user's yes: freeze the hub; the cluster loop does the rest on its next manager pass (hand_over)."""
    with _lock:
        rec = _brief(_rec)
        if not rec or rec.get("id") != sid:
            raise SwitchError("no such switchover: start a check first", 404)
        if rec["state"] != "ready":
            raise SwitchError(f"switchover is {rec['state']}: {rec.get('detail')}", 409)
        if not HUB.active:
            raise SwitchError("this host is no longer the manager", 409)
        _save(dict(_rec, state="handing", confirmed_by=by, confirmed_at=time.time(), detail="draining the hub"))
        HUB.freeze(True)
    _ch()._wake.set()
    return status()


def cancel(by=None):
    with _lock:
        if not _rec or _rec.get("state") not in ("checking", "ready", "not_ready"):
            raise SwitchError(f"nothing to cancel ({(_rec or {}).get('state', 'idle')})", 409)
        _save(dict(_rec, state="cancelled", detail=f"cancelled by {by or 'user'}", finished_at=time.time()))
    return status()


def handing():
    with _lock:
        return bool(_rec and _rec.get("state") == "handing")


def hand_over(lease):
    """Cluster loop thread, right after a frozen manager pass: write the lease to the target and tell it to take over. True if done."""
    ch = _ch()
    with _lock:
        rec = dict(_rec)
    rep = rec.get("report") or {}
    target, url = rec["target"], rep.get("target_url")
    now = time.time()
    settings = hostflags.load_settings(fresh=True)
    prev_pm = settings.get("preferred_manager")
    try:
        hostflags.save_settings(dict(settings, preferred_manager=target))
        req = hostflags.load_settings_request()
        if req:
            hostflags.shared_write_json(hostflags.SETTINGS_REQUEST_FILE, dict(req, preferred_manager=target))
        beacon = rep.get("beacon") or {}
        ch._write(ch.LEASE_FILE, {"host": target, "expires": now + ch.LEASE_TTL, "since": now - 2 * ch.TICK,
                                  "handed_over_by": ch.me(), "switchover": rec["id"],
                                  "api_candidates": beacon.get("api_candidates") or [url],
                                  "public_url": beacon.get("public_url"), "server_time": now, "tick": ch.TICK})
    except OSError as e:
        HUB.freeze(False)
        _save(dict(rec, state="failed", detail=f"could not write the lease or settings: {e}", finished_at=time.time()))
        return False
    with HUB.lock:
        stops = {h: dict(s) for h, s in HUB.stops.items() if s}
        controls = {h: list(c) for h, c in HUB.controls.items() if c}
        HUB.stops.clear()
        HUB.controls.clear()
    moved = {"host": target, "api_candidates": [url] + [u for u in beacon.get("api_candidates") or [] if u != url],
             "switchover": rec["id"]}
    HUB.set_active(False, moved_to=moved)
    clusterhub.CLIENT.redirect = ({"host": target, "api_candidates": moved["api_candidates"]}, time.monotonic() + 90)
    HUB.freeze(False)
    lease.claimed = False
    rec.update(state="handing", handed_at=time.time(), prev_preferred=prev_pm,
               detail=f"lease written to {target}; waiting for it to answer as manager")
    _save(rec)
    take_body = {"id": rec["id"], "from": ch.me(), "stops": stops, "controls": controls, "record": rec}
    _, e = _http("POST", f"{url}/api/v1/cluster/switchover/take", take_body, timeout=10)
    if e:
        print(f"switchover: take call to {target} failed ({e}); it still finds the lease, the stops and controls follow once it answers")
    print(f"cluster: manager switchover {ch.me()} -> {target} ({rec['id']})")
    threading.Thread(target=_watch, args=(rec["id"], target, url, prev_pm, stops, controls, None if not e else take_body),
                     daemon=True, name="switchover-watch").start()
    return True


def _watch(sid, target, url, prev_pm, stops, controls, resend=None):
    """Done once the target answers as the active manager; else take the lease back.  resend: the take call failed, so the
    target claimed through the lease file without our stops and controls; send them again now that it is the hub."""
    ch = _ch()
    end = time.monotonic() + TAKE_WAIT
    while time.monotonic() < end:
        got, _e = _http("GET", f"{url}/api/v1/cluster/hub/state")
        if got and got.get("active"):
            if resend:
                _, e = _http("POST", f"{url}/api/v1/cluster/switchover/take", resend, timeout=10)
                if e:
                    print(f"switchover: {target} took over but did not take the undelivered stops/controls: {e}")
            with _lock:
                if _rec and _rec["id"] == sid:
                    _save(dict(_rec, state="done", finished_at=time.time(),
                               took_s=round(time.time() - _rec["handed_at"], 1), new_epoch=got.get("epoch"),
                               detail=f"{target} is the manager"))
            return
        time.sleep(1)
    now = time.time()
    try:
        settings = hostflags.load_settings(fresh=True)
        hostflags.save_settings(dict(settings, preferred_manager=prev_pm))
        ch._write(ch.LEASE_FILE, {"host": ch.me(), "expires": now + ch.LEASE_TTL, "since": now - 2 * ch.TICK,
                                  "switchover_rollback": sid, **ch._beacon()})
    except OSError as e:
        print(f"switchover: rollback write failed: {e}")
    _http("POST", f"{url}/api/v1/cluster/switchover/abort", {"id": sid}, timeout=5)
    with HUB.lock:
        for h, s in stops.items():
            HUB.stops.setdefault(h, {}).update(s)
        for h, c in controls.items():
            HUB.controls.setdefault(h, []).extend(c)
    with _lock:
        if _rec and _rec["id"] == sid:
            _save(dict(_rec, state="failed", finished_at=time.time(),
                       detail=f"{target} did not answer as manager within {TAKE_WAIT}s: lease taken back by {ch.me()}"))
    ch._wake.set()


def _fp():
    try:
        import errorlog
        return errorlog.fingerprint()
    except Exception:
        return None


# ---------------------------------------------------------------- target side

def _code_gap(theirs, mine, disk, me):
    """Why a node whose runner code differs from the target's is a warning, and which side to reload."""
    if disk and theirs == disk:
        fix = f"it runs the code on disk; {me} is behind, so reload {me}"
    elif disk and mine == disk:
        fix = "reload this node so it runs the code on disk"
    else:
        fix = "reload whichever runner is behind the code on disk"
    return (f"acked, but its runner code {theirs} differs from {me}'s {mine}; nodes on different versions may disagree "
            f"on queue and sync data after the switch: {fix}")


def prepare(body):
    """Target: check this host can be the manager and that every node and this host reach each other."""
    ch = _ch()
    checks = []

    def check(name, ok, detail, level=None):
        checks.append({"name": name, "ok": bool(ok), "level": level or ("ok" if ok else "fail"), "detail": detail})

    check("role", hostflags.is_manager_capable(), f"role {hostflags.role_of()}")
    sent = body.get("server_time")
    if isinstance(sent, (int, float)):
        off = time.time() - sent
        check("clock", abs(off) <= clusterhub.CLOCK_TOL, f"{off:+.1f}s against {body.get('from')}")
    probe = os.path.join(ch.CLUSTER_DIR, f".switchover_probe_{ch.me()}.json")
    try:
        tok = uuid.uuid4().hex
        ch._write(probe, {"token": tok})
        okw = (ch._read(probe) or {}).get("token") == tok
        os.remove(probe)
        check("cluster dir", okw, f"wrote and read back {probe}" if okw else f"{probe} read back differs")
    except OSError as e:
        check("cluster dir", False, f"{ch.CLUSTER_DIR}: {e}")
    mine, disk = _fp(), None
    try:
        import errorlog
        disk = errorlog.current_fingerprint()
    except Exception:
        pass
    if disk and mine and disk != mine:
        check("code", False, f"{ch.me()}'s runner started on code {mine}, but the code on disk is now {disk}, so as manager it "
              f"would plan and sync with the old code. Reload {ch.me()} with POST /reload, then check again", "warn")
    else:
        same = mine == body.get("from_fp")
        check("code", True, f"running {mine}" + ("" if same else f"; the manager {body.get('from')} runs {body.get('from_fp')}, "
              f"a different testrunnerapp version, so the two may disagree on queue and sync data. Reload the one that is "
              f"behind the code on disk"), "ok" if same else "warn")
    if HUB.active:
        check("lease", False, "this host already holds the lease")
    beacon = ch._beacon()
    cands = list(dict.fromkeys(u for u in [beacon.get("public_url")] + list(beacon.get("api_candidates") or []) if u))
    check("addresses", bool(cands), ", ".join(cands) or "no LAN address to advertise")

    def one(n):
        t = time.monotonic()
        if n.get("kind") == "release":
            import releasenode_hub
            try:
                got = releasenode_hub.call(n["host"], "GET", "", timeout=PROBE_TIMEOUT)
            except Exception as e:
                return {"host": n["host"], "kind": "release", "ok": False, "level": "fail",
                        "detail": f"{ch.me()} cannot reach it: {e}"}
            out = {"host": n["host"], "kind": "release", "ok": True, "level": "ok", "via": n["urls"][0],
                   "rtt_ms": round((time.monotonic() - t) * 1000), "detail": f"agent v{(got or {}).get('version')}"}
            mu = (got or {}).get("manager_url") or n.get("manager_url") or ""
            mhost = mu.split("//")[-1].split("/")[0].rsplit(":", 1)[0]
            if "follow_manager" in ((got or {}).get("capabilities") or []):
                out["detail"] += "; follows the new manager on its next heartbeat"
            elif not mhost or not any(f"//{mhost}:" in c or c.endswith(f"//{mhost}") for c in cands):
                out.update(level="warn", detail=out["detail"] + f", started with --manager {mu or 'not reported'}. After the "
                           f"switch it keeps heartbeating there and refuses deploy downloads from {ch.me()}. Restart it with "
                           f"--manager pointing at {ch.me()}, or update it to agent v5, which follows the manager on its own")
            return out
        last = None
        for u in n["urls"]:
            got, e = _http("POST", f"{u}/api/v1/cluster/switchover/probe",
                           {"id": body.get("id"), "target": ch.me(), "candidates": cands})
            if e and e.startswith("HTTP 404"):
                return {"host": n["host"], "kind": "node", "ok": True, "level": "warn", "via": u,
                        "detail": "reachable, but its app.py predates switchover so it cannot ack; it follows the lease file "
                                  "after a few missed syncs"}
            if e:
                last = f"{u}: {e}"
                continue
            if not got.get("ok"):
                return {"host": n["host"], "kind": "node", "ok": False, "level": "fail", "via": u,
                        "detail": f"{ch.me()} reaches it, but it cannot reach {ch.me()}: {got.get('detail')}"}
            same = got.get("code_fp") == mine
            return {"host": n["host"], "kind": "node", "ok": True, "level": "ok" if same else "warn", "via": u,
                    "back_via": got.get("via"), "rtt_ms": round((time.monotonic() - t) * 1000), "back_ms": got.get("rtt_ms"),
                    "busy": n.get("busy"),
                    "detail": "acked" if same else _code_gap(got.get("code_fp"), mine, disk, ch.me())}
        return {"host": n["host"], "kind": "node", "ok": False, "level": "fail",
                "detail": f"{ch.me()} cannot reach it: {last or 'no address known'}"}

    nodes = list(ThreadPoolExecutor(max_workers=16).map(one, body.get("nodes") or []))
    bad = [c["name"] for c in checks if c["level"] == "fail"] + [n["host"] for n in nodes if n["level"] == "fail"]
    return {"host": ch.me(), "ready": not bad, "summary": ("failed: " + ", ".join(bad)) if bad else "ready",
            "checks": checks, "nodes": nodes, "beacon": {"public_url": beacon.get("public_url"),
                                                         "api_candidates": beacon.get("api_candidates")},
            "protocol": PROTOCOL, "at": time.time()}


def probe(body):
    """Node: call the target back at its advertised addresses; the ack names the one that answered."""
    ch = _ch()
    target = clusterhub.safe(body.get("target"), "target")
    url, rtt, why = _pick([str(u).rstrip("/") for u in body.get("candidates") or []], target)
    return {"ok": bool(url), "host": ch.me(), "via": url, "rtt_ms": rtt, "detail": why, "code_fp": _fp(),
            "time": time.time(), "protocol": PROTOCOL}


def take(body):
    """Target: the old manager wrote the lease to us; the next lease pass confirms it without waiting a tick."""
    global _take, _took_at
    ch = _ch()
    with _lock:
        _take = {"id": body.get("id"), "from": body.get("from"), "at": time.monotonic(),
                 "stops": body.get("stops") or {}, "controls": body.get("controls") or {}, "record": body.get("record")}
        _took_at = time.monotonic()
    ch._wake.set()
    return {"ok": True, "host": ch.me()}


def abort(body):
    global _take
    with _lock:
        if _take and _take.get("id") == body.get("id"):
            _take = None
    return {"ok": True}


def taking():
    """Target: a take is pending; the lease is ours even if this host's NFS view of the lease file still shows the old manager."""
    with _lock:
        return bool(_take and time.monotonic() - _take["at"] < TAKE_WAIT)


def guard():
    """True shortly after a take: a stale preferred_manager read must not hand the lease straight back."""
    return time.monotonic() - _took_at < TAKE_GUARD


def took():
    """Target, once its lease pass confirmed: hand the old manager's undelivered stops and controls to the hub."""
    global _take
    with _lock:
        t, _take = _take, None
    if not t:
        return
    with HUB.lock:
        for h, s in (t.get("stops") or {}).items():
            HUB.stops.setdefault(h, {}).update(s)
        for h, c in (t.get("controls") or {}).items():
            HUB.controls.setdefault(h, []).extend(c)
    rec = t.get("record") or {}
    _save(dict(rec, state="done", finished_at=time.time(), detail=f"{_ch().me()} took over from {t.get('from')}"))
