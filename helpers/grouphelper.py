"""Distributed test groups: ONE testlist run as N morphed members on N distinct hosts, sequenced through the manager.

Built on the cluster queue (clusterhelper): a group is a batch of kind "group" whose items are the members, one per host.
What the plain queue lacks and this adds:
  gang start   the manager hands the members out only when ALL their hosts are free at once (else they wait, up to start_timeout)
  barriers     a member step arrives at a named barrier ("ready" = the setup barrier; its release is the "go"); when every member
               arrived the barrier releases and all members' blocked wait steps return together (server-side long poll)
  abort        a member failing, finishing early, a barrier/run/start timeout or a cancel aborts the group: waiting members
               fail at once (their teardown runs), members still running are stopped after abort_grace
  results      the group record keeps every member's status/run_id/report, merged on GET /groups/<id>

Testlist side (CONFIG["group"], all optional; POST /groups body overrides):
    "group": {"members": ["A", "B", "C"]                       # names, or {"A": {"cell": ..., "set": {...}, "host_flag": ..., "host": ...}}
              "host_flag": "LINUX_VIRT",                       # default tag group (a member may name its own)
              "ready_timeout": 300, "barrier_timeout": 300, "run_timeout": 3600, "start_timeout": 300, "abort_grace": 30}
Member morph = the existing mechanisms: "cell" (cascade / vm_matrix cell, cascade.apply) and "set" (CONFIG key replacement,
dict values merge) -- see apply_member(). Tokens: {group_id} {group_member} {group_index} {group_size} {group_names}.
Build slot: POST /groups "build": "A"|"B" fixes each member's build when the group is queued, resolved for the platform
of the host it is planned on, like a single Run A or Run B. The member keeps that platform if the gang start moves it,
runs on that build and records the slot, so a group's members file their results under the slot's column.

State: in the manager's memory (HTTP threads + the cluster loop share _lock), snapshotted to cluster/groups/<id>.json by the
manager only; a new manager loads the snapshot on first use. Members reach it over HTTP (call()), never through NFS.
Failure policy: "abort" only.
"""

import copy
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

import authz
import clusterhub
import errorlog
import hostflags

GROUPS_DIR = os.path.join(hostflags.CLUSTER_DIR, "groups")
READY = "ready"
FINAL = ("pass", "fail", "error", "refused", "lost", "cancelled")
TIMEOUTS = {"start_timeout": 300, "ready_timeout": 300, "barrier_timeout": 300,
            "run_timeout": 3600, "abort_grace": 30}
MAX_WAIT = 25        # longest server-side long poll (s)
NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")

_lock = threading.RLock()
_cond = threading.Condition(_lock)    # notified on every barrier release / abort
_groups = {}                          # id -> group record


# ---------------------------------------------------------------- definition

def parse_members(spec, body=None):
    """[{name, cell, set, flag, pin}] from CONFIG["group"] spec, overridden by body["members"] / body["size"]. ValueError if unusable."""
    spec, body = spec or {}, body or {}
    raw = body.get("members") if body.get("members") is not None else spec.get("members")
    if body.get("size") is not None:
        n = int(body["size"])
        raw = [chr(65 + i) for i in range(n)] if not isinstance(raw, dict) or len(raw) != n else raw
    if isinstance(raw, int):
        raw = [chr(65 + i) for i in range(raw)]
    if isinstance(raw, list):
        raw = {n: {} for n in raw}
    if not isinstance(raw, dict) or not raw:
        raise ValueError('no group members: set CONFIG["group"]["members"] (names or {name: spec}) or POST "members"/"size"')
    out = []
    for name, m in raw.items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f"bad member name {name!r} (letters, digits, _ . -)")
        m = m or {}
        if not isinstance(m, dict):
            raise ValueError(f"member {name}: a spec is an object")
        out.append({"name": name, "cell": m.get("cell"), "set": m.get("set") or {},
                    "flag": hostflags.normalize(m.get("host_flag")) if m.get("host_flag") else None,
                    "pin": m.get("host")})
    if len(out) < 2:
        raise ValueError("a group needs at least 2 members")
    return out


def timeouts_of(spec, body=None):
    out = dict(TIMEOUTS)
    for src in (spec or {}, body or {}):
        for k in TIMEOUTS:
            if src.get(k) is not None:
                out[k] = max(0.0, float(src[k]))
    return out


def place(members, workers, default_flag, hosts=None, free=None):
    """{member: host} giving every member its own live worker providing its flag; most constrained member first. None if impossible.
    free(host, hb) -> bool restricts to hosts that can start now (gang start); planned hosts win when still eligible."""
    import clusterhelper as ch
    pri = hostflags.load_priority()
    taken = {}

    def cands(m):
        flag = None if hosts else (m["flag"] or default_flag)     # hosts ticked by the user = any host, flag only steers "automatic"
        return [h for h, hb in workers.items()
                if h not in taken.values() and ch._is_worker_hb(hb) and ch._can_run(hb, flag)
                and (not hosts or h in hosts) and (not m.get("pin") or h == m["pin"])
                and (not m.get("build_platform") or ch._worker_platform(hb) == m["build_platform"])
                and (free is None or free(h, hb))]
    for _ in members:
        todo = [m for m in members if m["name"] not in taken]
        if not todo:
            break
        m = min(todo, key=lambda x: (len(cands(x)), x["name"]))
        c = cands(m)
        if not c:
            return None
        want = m.get("host")
        taken[m["name"]] = want if want in c else ch._free_first(c, {}, pri, ch.me())
    return taken


def apply_member(config, grp):
    """CONFIG for one member: its "set" overrides (CONFIG keys must exist; dict values merge) and the group tokens. Never mutates config."""
    import cascade
    out = dict(config)
    for key, val in (grp.get("set") or {}).items():
        if key not in config:
            raise ValueError(f"member {grp['member']} sets {key!r}, which CONFIG does not define")
        out[key] = cascade._merge(config[key], val) if isinstance(val, dict) and isinstance(config[key], dict) \
            else copy.deepcopy(val)
    out.update(group_id=grp["id"], group_member=grp["member"], group_index=grp["index"],
               group_size=len(grp["names"]), group_names=",".join(grp["names"]),
               _group={k: grp[k] for k in ("id", "member", "index", "names")})
    return out


# ---------------------------------------------------------------- manager-side state

def _path(gid):
    return os.path.join(GROUPS_DIR, f"{clusterhub.safe(gid, 'group id')}.json")


def _save(g):
    import clusterhelper as ch
    ch._write(_path(g["id"]), g)


def _get(gid, must=True):
    with _lock:
        g = _groups.get(gid)
        if g is None:
            import clusterhelper as ch
            g = ch._read(_path(gid))
            if g:
                _groups[gid] = g
        if g is None and must:
            raise KeyError(f"unknown group: {gid}")
        return g


def on_lease(active):
    """The manager lease came or went: forget cached records, so a host that manages again reads the newer snapshots."""
    with _lock:
        _groups.clear()
        _cond.notify_all()


def register(g):
    """Manager: take over a group record from a submit request (clusterhelper._requests)."""
    with _lock:
        if g["id"] not in _groups and _get(g["id"], must=False) is None:
            _groups[g["id"]] = g
            _save(g)


def new_record(gid, container, test_id, label, members, default_flag, timeouts, hosts, planned, slot=None):
    now = time.time()
    return {"id": gid, "container": container, "test_id": test_id, "label": label, "phase": "queued",
            "created_at": now, "started_at": None, "go_at": None, "finished_at": None, "slot": slot,
            "default_flag": default_flag, "hosts_allowed": hosts or None, "timeouts": timeouts,
            "on_failure": "abort", "abort": None, "barriers": {}, "outcome": None, "results": None,
            "members": [{"name": m["name"], "cell": m["cell"], "set": m["set"], "flag": m["flag"] or default_flag,
                         "pin": m.get("pin"), "host": planned[m["name"]], "idx": i, "state": "pending",
                         "build_platform": m.get("build_platform"), "build_id": m.get("build_id"),
                         "status": None, "run_id": None, "error": None, "last_seen": None}
                        for i, m in enumerate(members)]}


def _member(g, name):
    for m in g["members"]:
        if m["name"] == name:
            return m
    raise KeyError(f"group {g['id']} has no member {name!r}")


def _abort(g, reason, by="manager", now=None):
    """Caller holds _lock."""
    if g["phase"] in ("done", "aborted"):
        return
    now = now or time.time()
    g.update(phase="aborted", abort={"reason": reason, "by": by, "at": now})
    errorlog.log("group", f"{g['id']} aborted by {by}: {reason}", level="warn", batch_id=g["id"])
    _save(g)
    _cond.notify_all()


def _waiting_for(g, name):
    arrived = (g["barriers"].get(name) or {}).get("arrived") or {}
    return [m["name"] for m in g["members"] if m["name"] not in arrived]


def _peers(g, name):
    arrived = (g["barriers"].get(name) or {}).get("arrived") or {}
    return {m["name"]: {"host": m["host"], "data": (arrived.get(m["name"]) or {}).get("data") or {}}
            for m in g["members"]}


def _state(g, name):
    b = g["barriers"].get(name) or {}
    return "aborted" if g["phase"] == "aborted" else "released" if b.get("released_at") else "waiting"


def arrive(gid, member, barrier=READY, ok=True, data=None, error=None):
    """A member reached `barrier` (ok=False = it failed there: the group aborts). Releases the barrier when all arrived."""
    now = time.time()
    with _lock:
        g = _get(gid)
        _member(g, member)
        if g["phase"] in ("queued", "done"):
            raise ValueError(f"group {gid} is {g['phase']}: nobody can arrive")
        b = g["barriers"].setdefault(barrier, {"arrived": {}, "first_at": now, "released_at": None})
        if g["phase"] != "aborted":
            b["arrived"][member] = {"ok": bool(ok), "at": now, "data": data or {}, "error": error}
            if not ok:
                _abort(g, f"member {member} failed at barrier {barrier!r}: {error or 'no reason given'}", by=member, now=now)
            elif not _waiting_for(g, barrier) and not b["released_at"]:
                b["released_at"] = now
                if barrier == READY:
                    g.update(phase="go", go_at=now)
                _cond.notify_all()
            _save(g)
        return _reply(g, member, barrier)


def _reply(g, member, barrier):
    st = _state(g, barrier)
    return {"group": g["id"], "barrier": barrier, "state": st, "phase": g["phase"],
            "waiting_for": _waiting_for(g, barrier) if st == "waiting" else [],
            "abort": g["abort"], "peers": _peers(g, barrier) if st == "released" else None,
            "go_at": g["go_at"]}


def poll(gid, member, barrier=READY, wait=0):
    """State of `barrier`; with wait (s, max MAX_WAIT) blocks until it releases or the group aborts."""
    deadline = time.monotonic() + min(max(float(wait), 0), MAX_WAIT)
    with _cond:
        g = _get(gid)
        _member(g, member)["last_seen"] = time.time()
        while _state(g, barrier) == "waiting":
            left = deadline - time.monotonic()
            if left <= 0:
                break
            _cond.wait(left)
            if not clusterhub.HUB.active or clusterhub.HUB.frozen:
                break       # switchover: answer now, the member's next poll reaches the new manager
            g = _get(gid)
        return _reply(g, member, barrier)


def abort(gid, reason="aborted by request", by="api", stop_now=False):
    with _lock:
        g = _get(gid)
        _abort(g, reason, by=by)
        if stop_now:
            g["abort"]["stop_now"] = True
        _save(g)
        return status(gid)


def status(gid):
    with _lock:
        g = copy.deepcopy(_get(gid))
    now = time.time()
    g["elapsed"] = round((g["finished_at"] or now) - (g["started_at"] or g["created_at"]), 1)
    g["waiting"] = {n: _waiting_for(g, n) for n, b in g["barriers"].items() if not b.get("released_at")}
    return g


def listing(container=None, limit=20):
    import clusterhelper as ch
    names = ch._json_files(GROUPS_DIR)[-200:]
    out = []
    for n in reversed(names):
        g = _get(n[:-5], must=False)
        if g and (not container or g["container"] == container):
            row = {k: g[k] for k in ("id", "container", "test_id", "phase", "outcome", "created_at",
                                     "started_at", "finished_at")}
            row["slot"] = g.get("slot")
            row.update(members={m["name"]: {"host": m["host"], "state": m["state"], "status": m["status"]}
                                for m in g["members"]},
                       abort=(g["abort"] or {}).get("reason"))
            out.append(row)
            if len(out) >= limit:
                break
    return out


OPS = {"arrive": arrive, "poll": poll, "abort": abort, "status": status, "list": listing}


# ---------------------------------------------------------------- manager tick (called by clusterhelper._Manager)

def manage(b, workers, busy):
    """One pass over group batch `b` (its members are b["items"]): fold item states into the group, start it, apply timeouts and
    the abort policy, finish it. Returns True if the batch document changed."""
    import clusterhelper as ch
    g = _get(b["group_id"], must=False) if b.get("group_id") else None
    changed = False
    if g is None:
        for i in b["items"]:
            if i["state"] in ("pending", "assigned"):
                if i["state"] == "assigned":
                    ch._inbox_drop(i["host"], ch._item_key(b["batch_id"], i["idx"]))
                i["state"] = "cancelled"
                i["error"] = "group record missing"
                changed = True
        return changed
    now = time.time()
    to = g["timeouts"]
    with _lock:
        items = {i["idx"]: i for i in b["items"]}
        for m in g["members"]:
            i = items[m["idx"]]
            if (m["state"], m["status"], m["host"], m["run_id"]) != (i["state"], i["state"] if i["state"] in FINAL else None,
                                                                   i["host"], i.get("run_id")):
                m.update(state=i["state"], status=i["state"] if i["state"] in FINAL else None,
                         host=i["host"], run_id=i.get("run_id"), error=i.get("error"))
        if b.get("cancelled_at"):
            _abort(g, "cancelled", by="cancel", now=now)
        if g["phase"] == "queued":
            changed |= _start(b, g, items, workers, busy, now)
        if g["phase"] in ("setup", "go"):
            _watch(g, now)
        if g["phase"] == "aborted":
            changed |= _wind_down(b, g, items, now)
        if all(i["state"] in FINAL for i in b["items"]):
            if g["phase"] != "aborted":
                g["phase"] = "done"
            ok = all(i["state"] == "pass" for i in b["items"])
            g.update(finished_at=g["finished_at"] or now,
                     outcome="pass" if ok and g["phase"] == "done" else "fail",
                     results=[{"member": m["name"], "host": m["host"], "status": m["status"], "run_id": m["run_id"],
                               "error": m["error"], "report": errorlog.report_url(m["run_id"]) if m["run_id"] else None}
                              for m in g["members"]])
            _save(g)
            _cond.notify_all()
        elif changed or g["phase"] != g.get("_saved_phase"):
            g["_saved_phase"] = g["phase"]
            _save(g)
    return changed


def _free_host(h, hb, busy):
    import clusterhelper as ch
    return ch._free(h, hb, busy)


def _start(b, g, items, workers, busy, now):
    """Gang start: every member to its own free host in the same pass, or none."""
    import clusterhelper as ch
    plan = place(g["members"], workers, g["default_flag"], g["hosts_allowed"],
                 free=lambda h, hb: _free_host(h, hb, busy))
    if plan is None:
        if now - g["created_at"] > g["timeouts"]["start_timeout"]:
            _abort(g, f"not started: no {len(g['members'])} free hosts at once within "
                      f"{int(g['timeouts']['start_timeout'])}s", now=now)
        return False
    for m in g["members"]:
        i = items[m["idx"]]
        if plan[m["name"]] != i["host"]:
            i.update(moved_from=i["host"], host=plan[m["name"]])
        ch._inbox_put(i["host"], ch._item_key(b["batch_id"], i["idx"]),
                      {"batch_id": b["batch_id"], "idx": i["idx"], "test_id": i["test_id"],
                       "build_override": i.get("build_override"), "run_options": i.get("run_options")})
        i.update(state="assigned", assigned_at=now)
        busy.add(i["host"])
    g.update(phase="setup", started_at=now)
    return True


def _watch(g, now):
    """Timeouts, and the abort policy for members that fail or finish while others still need them."""
    to = g["timeouts"]
    for m in g["members"]:
        if m["status"] and m["status"] != "pass":
            _abort(g, f"member {m['name']} on {m['host']} {m['status']}: {m['error'] or 'no reason given'}", by=m["name"], now=now)
            return
    for name, bar in g["barriers"].items():
        if bar.get("released_at"):
            continue
        gone = [n for n in _waiting_for(g, name) if _member(g, n)["status"]]
        if gone:
            _abort(g, f"member {gone[0]} finished without reaching barrier {name!r}", by=gone[0], now=now)
            return
        limit, since = ((to["ready_timeout"], g["started_at"]) if name == READY
                        else (to["barrier_timeout"], bar["first_at"]))
        if now - since > limit:
            _abort(g, f"timeout: barrier {name!r} not reached by {', '.join(_waiting_for(g, name))} within {int(limit)}s", by="timeout", now=now)
            return
    if READY not in g["barriers"] and now - g["started_at"] > to["ready_timeout"]:
        _abort(g, f"timeout: no member reported ready within {int(to['ready_timeout'])}s", by="timeout", now=now)
    elif now - g["started_at"] > to["run_timeout"]:
        _abort(g, f"timeout: group still running after {int(to['run_timeout'])}s", by="timeout", now=now)


def _wind_down(b, g, items, now):
    """After an abort: members not started are dropped; running ones that did not stop on their own within abort_grace are stopped."""
    import clusterhelper as ch
    changed = False
    after = g["abort"]["at"] + (0 if g["abort"].get("stop_now") else g["timeouts"]["abort_grace"])
    for m in g["members"]:
        i = items[m["idx"]]
        key = ch._item_key(b["batch_id"], i["idx"])
        if i["state"] == "pending" or (i["state"] == "assigned" and ch._inbox_has(i["host"], key)):
            ch._inbox_drop(i["host"], key)
            i.update(state="cancelled", error=i.get("error") or f"group aborted: {g['abort']['reason']}")
            changed = True
        elif i["state"] in ("assigned", "running") and now >= after and not m.get("stop_sent"):
            m["stop_sent"] = True
            stop = {"requested_by": "group", "at": now}
            if not ch.push_stop(i["host"], key=key):
                if clusterhub.HUB.knows(i["host"]):
                    clusterhub.HUB.put_stop(i["host"], key, stop)
                else:
                    ch._write(os.path.join(ch.STOP_DIR, i["host"], key + ".json"), stop)
    return changed


# ---------------------------------------------------------------- calls (member steps, API)

def call(op, **kw):
    """Run a group operation on the manager: in-process if this host holds the lease, else over HTTP. Raises OSError if unreachable, ValueError/KeyError for a refused one."""
    if clusterhub.HUB.active and not clusterhub.HUB.frozen:
        return OPS[op](**kw)
    if clusterhub.HUB.active:
        raise OSError("manager switchover in progress")
    base = clusterhub.CLIENT.base
    if not base:
        raise OSError("not joined to a manager")
    req = urllib.request.Request(f"{base}/api/v1/groups/_rpc", data=json.dumps({"op": op, "args": kw}).encode(),
                                 headers=authz.internal_headers({"Content-Type": "application/json"}),
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=MAX_WAIT + 10) as r:
            return json.loads(r.read().decode())["data"]
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode())["error"]["message"]
        except Exception:
            msg = e.reason
        raise (KeyError if e.code == 404 else ValueError if e.code == 400 else OSError)(msg)
    except (urllib.error.URLError, ValueError, KeyError) as e:
        raise OSError(f"{base}: {e}")


# ---------------------------------------------------------------- submit

def submit(container, test_id, label, members, default_flag, timeouts, hosts=None, options=None, precheck=None,
           slot=None, resolve=None):
    """Queue a group -> (group_id, {member: planned host}). Raises ValueError when the live hosts cannot give every member its own.
    precheck, called with planned and workers, raises ValueError to refuse the plan before anything is queued, e.g. for
    a host the testlist's per-platform templates do not cover.
    slot with resolve(test_id, slot, platform) -> (build_override, None) | (None, reason): every member runs on that slot's
    build for its planned host's platform; a member with none refuses the group."""
    import clusterhelper as ch
    workers = {h: hb for h, hb in ch.live_workers().items() if ch._is_worker_hb(hb)}
    unheld = {h: hb for h, hb in workers.items() if not ch._held(h)}
    planned = place(members, unheld, default_flag, hosts) if unheld != workers else None   # held hosts only when needed
    planned = planned or place(members, workers, default_flag, hosts)
    if planned is None:
        have = {h: hb.get("flags") for h, hb in workers.items() if not hosts or h in hosts}
        raise ValueError(f"cannot place {len(members)} members ({', '.join(m['name'] + ':' + (m['flag'] or default_flag or 'any') for m in members)}) "
                         f"on distinct live hosts; live hosts and flags: {have}")
    if precheck:
        precheck(planned, workers)
    overrides = {}
    if slot:
        why = []
        for m in members:
            host = planned[m["name"]]
            plat = ch._worker_platform(workers[host])
            ov, reason = resolve(test_id, slot, plat)
            if not ov:
                why.append(f"member {m['name']} on {host}: {reason}")
                continue
            overrides[m["name"]] = ov
            m.update(build_platform=plat, build_id=ov.get("build_id"))
        if why:
            raise ValueError(f"no build {slot} for every member: " + "; ".join(why))
    gid = ch.new_batch_id(container, "group")
    g = new_record(gid, container, test_id, label, members, default_flag, timeouts, hosts, planned, slot=slot)
    names = [m["name"] for m in members]
    items = []
    for m in g["members"]:
        opts = {**(options or {}), "interactive": False,
                "group": {"id": gid, "member": m["name"], "index": m["idx"], "names": names, "set": m["set"]}}
        if m["cell"]:
            opts["cell"] = m["cell"]
        item = {"test_id": test_id, "label": f"{label} [{m['name']}]", "flag": None if hosts else (m["flag"] or None),
                "host": m["host"], "est": None, "run_options": opts, "pinned": True, "tries": 1,
                "group_member": m["name"]}
        ov = overrides.get(m["name"])
        if ov:
            import buildhelper
            keys = list(ov.get("builds") or {})
            text = buildhelper.slot_text({"slot": slot, "builds": [{"output_key": k} for k in keys]})
            item.update(slot=slot, build_override=ov, build_id=ov.get("build_id"), build_keys=keys,
                        build_platform=m["build_platform"], label=f"{label} [{m['name']}] [{text}]")
        items.append(item)
    ch._queue(container, {"items": items, "unplaced": []}, "group", mode="group", batch_id=gid,
              extra={"group": g})
    return gid, planned
