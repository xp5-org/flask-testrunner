"""Cluster services: long-running processes a service testlist deploys onto a release node and leaves running.

A demo or playtest run starts its processes and stops them in teardown; a service run deploys a bundle and its assets,
launches it under the node agent's supervision, waits for its health check, and ends while the service keeps running.
The manager keeps the wanted state here, cluster/services.json; the live state comes from the node heartbeats.

  record      id, name, node, test_id, run_id, spec, iid (the agent instance), desired running|stopped, deploy stage
  status      deploying | deploy_failed | starting | running | degraded | restarting | crashed | exited | stopping |
              stopped | node_offline | missing
  faults      every crash the agent reports is appended to cluster/services/<id>/faults.jsonl with its log tail, and
              the full crash log is copied to cluster/services/<id>/crash-<iid>-<seq>.log, so it outlives the node

Only the manager writes services.json and runs deploys; the API on any other host forwards changes to it and reads the
file.  A manager switchover moves both: the old manager's deploy thread stops at its next stage once the lease is gone,
and the new manager reloads the file and resumes every deploy that had not finished, on_lease().  The agent keeps
bundles and assets by hash, so a resumed deploy picks up a half-fetched asset where it was.
"""

import json
import os
import re
import threading
import time

import clusterhub
import releasenode_hub as rn

BASE = __import__("storagepaths").path("cluster")
STORE = os.path.join(BASE, "services.json")
FAULT_DIR = os.path.join(BASE, "services")
ASSET_WAIT = 6 * 3600       # longest wait for a node to fetch the assets of one deploy
_SID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

_lock = threading.RLock()
_svcs = {}
_loaded = False
_mtime = None
_deploying = set()          # sids whose deploy thread runs in this process


class ServiceError(rn.HubError):
    pass


class _HandedOver(Exception):
    """This process lost the manager lease mid-deploy: the new manager resumes it."""


def _load():
    """The manager reads the file once per lease; any other host rereads it whenever it changed."""
    global _loaded, _mtime
    if _loaded and clusterhub.HUB.active:
        return
    try:
        mt = os.stat(STORE).st_mtime_ns
    except OSError:
        mt = None
    if _loaded and mt == _mtime:
        return
    try:
        with open(STORE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {} if mt is None else None
    if data is not None:
        _svcs.clear()
        _svcs.update(data)
    _loaded, _mtime = True, mt


def _manager_only():
    if not clusterhub.HUB.active:
        raise ServiceError("this host is not the manager: service changes go to the manager", 409)


def _save():
    if not clusterhub.HUB.active:
        raise _HandedOver()
    os.makedirs(BASE, exist_ok=True)
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_svcs, f, indent=1)
    os.replace(tmp, STORE)


def slug(name):
    s = re.sub(r"[^a-z0-9._-]+", "-", str(name or "").lower()).strip("-.")[:64]
    if not _SID.fullmatch(s or ""):
        raise ServiceError("service name needs letters or digits", 400)
    return s


def get(sid):
    with _lock:
        _load()
        s = _svcs.get(sid)
    if not s:
        raise ServiceError(f"no service {sid!r}", 404)
    return s


# ---- live view ----

def _node_view(host):
    return next((n for n in rn.list_nodes() if n["host"] == host), None)


def _instance(node, iid):
    return next((i for i in (node or {}).get("instances") or [] if i.get("id") == iid), None) if iid else None


def view(s, node=None):
    """Record plus status and liveness from the newest heartbeat of its node."""
    node = node if node is not None else _node_view(s["node"])
    inst = _instance(node, s.get("iid"))
    dep = s.get("deploy") or {}
    now = time.time()
    if dep.get("state") not in (None, "done", "failed"):
        status = "deploying"
    elif dep.get("state") == "failed" and not inst:
        status = "deploy_failed"
    elif not node or not node.get("live"):
        status = "node_offline"
    elif not inst:
        status = "missing"
    else:
        st = inst.get("state")
        status = {"backoff": "restarting", "crashed": "crashed", "exited": "exited", "stopped": "stopped",
                  "stopping": "stopped"}.get(st)
        if st == "running":
            status = {"starting": "starting", "failing": "degraded"}.get(inst.get("health_state"), "running")
        status = status or st or "missing"
        if s.get("desired") == "stopped" and status in ("running", "starting", "degraded", "restarting"):
            status = "stopping"         # the heartbeat has not caught up with the stop yet
    faults = (inst or {}).get("faults") or []
    host = (node or {}).get("url", "").split("//")[-1].split(":")[0]
    out = {k: s.get(k) for k in ("id", "name", "node", "test_id", "run_id", "container", "iid", "desired",
                                 "created", "updated", "deploy")}
    out.update({
        "kind": "service", "status": status,
        "endpoint": (s.get("spec") or {}).get("endpoint", "").replace("{node_ip}", host) or None,
        "liveness": {
            "node_live": bool(node and node.get("live")), "node_age_s": (node or {}).get("age"),
            "agent_version": (node or {}).get("version"),
            "pid": (inst or {}).get("pid"), "alive": (inst or {}).get("alive"),
            "health": (inst or {}).get("health_state"), "health_detail": (inst or {}).get("health_detail") or None,
            "health_ok_age_s": round(now - inst["health_ok_at"], 1) if (inst or {}).get("health_ok_at") else None,
            "uptime_s": round(now - inst["started"], 1) if inst and inst.get("state") == "running" else None,
            "restarts": (inst or {}).get("restarts", 0), "restart_policy": (inst or {}).get("restart"),
            "give_up": (inst or {}).get("give_up"),
        },
        "fault_count": s.get("fault_count", 0),
        "last_fault": {k: faults[-1].get(k) for k in ("seq", "at", "kind", "exit_code", "detail", "uptime_s")}
        if faults else s.get("last_fault"),
        "links": {"self": f"/api/v1/services/{s['id']}", "log": f"/api/v1/services/{s['id']}/log",
                  "faults": f"/api/v1/services/{s['id']}/faults", "instance": f"/api/v1/instances/service:{s['id']}"},
    })
    return out


def list_views():
    nodes = {n["host"]: n for n in rn.list_nodes()}
    with _lock:
        _load()
        svcs = list(_svcs.values())
    return [view(s, nodes.get(s["node"])) for s in sorted(svcs, key=lambda s: s["id"])]


# ---- heartbeat hook: fault ledger ----

def observe(host, info):
    """Called with every release-node heartbeat: append faults the agent reports that the ledger lacks.  Manager only."""
    if not clusterhub.HUB.active:
        return
    with _lock:
        _load()
        mine = [s for s in _svcs.values() if s.get("node") == host and s.get("iid")]
    if not mine:
        return
    insts = {i.get("id"): i for i in info.get("instances") or []}
    changed = False
    for s in mine:
        inst = insts.get(s["iid"])
        if not inst:
            continue
        seen = (s.get("fault_seen") or {}).get(s["iid"], 0)
        new = [f for f in inst.get("faults") or [] if f.get("seq", 0) > seen]
        if not new:
            continue
        d = os.path.join(FAULT_DIR, s["id"])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "faults.jsonl"), "a", encoding="utf-8") as f:
            for flt in new:
                f.write(json.dumps(dict(flt, iid=s["iid"], node=host, service=s["id"],
                                        recorded=time.time())) + "\n")
        with _lock:
            s.setdefault("fault_seen", {})[s["iid"]] = max(f.get("seq", 0) for f in new)
            s["fault_count"] = s.get("fault_count", 0) + len(new)
            s["last_fault"] = {k: new[-1].get(k) for k in ("seq", "at", "kind", "exit_code", "detail", "uptime_s")}
        changed = True
        for flt in new:
            if flt.get("log"):
                threading.Thread(target=_copy_crash_log, args=(s["id"], host, s["iid"], flt), daemon=True).start()
    if changed:
        with _lock:
            _save()


def _copy_crash_log(sid, host, iid, flt):
    try:
        text = rn.call(host, "GET", f"/instances/{iid}/log?tail=20000&file={flt['log'][:-4]}", timeout=60)["log"]
    except Exception as e:
        text = f"(crash log not fetched from {host}: {e})\n--- tail from the heartbeat ---\n{flt.get('tail', '')}"
    with open(os.path.join(FAULT_DIR, sid, f"crash-{iid}-{flt['seq']}.log"), "w", encoding="utf-8") as f:
        f.write(text)


def faults(sid, limit=50):
    get(sid)
    rows = []
    try:
        with open(os.path.join(FAULT_DIR, sid, "faults.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except OSError:
        pass
    rows = rows[-int(limit):]
    for r in rows:
        p = os.path.join(FAULT_DIR, sid, f"crash-{r.get('iid')}-{r.get('seq')}.log")
        r["crash_log"] = f"/api/v1/services/{sid}/faults/{r.get('iid')}-{r.get('seq')}/log" if os.path.exists(p) else None
    return rows


def crash_log(sid, ref):
    get(sid)
    if not re.fullmatch(r"[A-Za-z0-9._-]+-\d+", ref):
        raise ServiceError("bad fault ref", 400)
    try:
        with open(os.path.join(FAULT_DIR, sid, f"crash-{ref}.log"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        raise ServiceError("no saved crash log", 404)


# ---- deploy ----

def _resolve_bundle(b, buildhelper):
    """{container, output_key, build: "latest" | num} -> build row with a download_url."""
    container, key, build = b.get("container"), b.get("output_key"), str(b.get("build") or "latest")
    if not container or not key:
        raise ServiceError("bundle needs container and output_key", 400)
    if build == "latest":
        rows = [r for r in buildhelper.list_builds(container, 500) if r.get("output_key") == key and r.get("store_exists")]
        row = rows[0] if rows else None
    else:
        row = buildhelper.get_build_ref(container, build)
    if not row or row.get("output_key") != key:
        raise ServiceError(f"no stored {key} build {build} in {container}", 404)
    if not row.get("store_exists"):
        raise ServiceError(f"build {row.get('num')} is missing from the build store", 410)
    return row


def _resolve_asset(a, buildhelper):
    """{container, tool: token name} -> newest stored tool output, or {container, output_key, build} -> build row."""
    if a.get("tool"):
        rows = [r for r in buildhelper.list_tools(a["container"], name=a["tool"], limit=20) if r.get("store_exists")]
        if not rows:
            raise ServiceError(f"no stored tool output {a['tool']} in {a.get('container')}", 404)
        return dict(rows[0], ref=a["tool"])
    return dict(_resolve_bundle(a, buildhelper), ref=a.get("ref") or a.get("output_key"))


def up(spec, buildhelper, base_url):
    """Create or replace a service and deploy it in the background; returns its view at once."""
    _manager_only()
    for k in ("name", "node", "bundle"):
        if not spec.get(k):
            raise ServiceError(f"{k} is required", 400)
    sid = slug(spec["name"])
    node = rn.get(spec["node"])
    if spec.get("health") and not str(spec["health"].get("url", "")).startswith("http"):
        raise ServiceError("health needs an http url", 400)
    bundle = _resolve_bundle(spec["bundle"], buildhelper)
    assets = [_resolve_asset(a, buildhelper) for a in spec.get("assets") or []]
    now = time.time()
    with _lock:
        _load()
        old = _svcs.get(sid)
        if old and (old.get("deploy") or {}).get("state") not in (None, "done", "failed"):
            raise ServiceError(f"service {sid} is already deploying", 409)
        s = dict(old or {}, id=sid, created=(old or {}).get("created", now))
        s.update(name=spec["name"], node=spec["node"], test_id=spec.get("test_id"), run_id=spec.get("run_id"),
                 container=spec["bundle"]["container"], spec=spec, desired="running", updated=now,
                 deploy={"state": "bundle", "detail": f"{bundle['filename']} build {bundle['num']}", "started": now,
                         "build": {k: bundle.get(k) for k in ("num", "filename", "sha256", "output_key")}})
        _svcs[sid] = s
        _save()
    base = (node.get("manager_url") or base_url).rstrip("/")
    _start_deploy(sid, bundle, assets, base)
    return view(s)


def _start_deploy(sid, bundle, assets, base):
    with _lock:
        if sid in _deploying:
            return
        _deploying.add(sid)
    threading.Thread(target=_deploy, args=(sid, bundle, assets, base), daemon=True, name=f"deploy-{sid}").start()


def on_lease(active):
    """The manager lease came or went: drop the cached records; a new manager resumes the deploys that had not finished."""
    global _loaded
    with _lock:
        _loaded = False
        _load()
        if not active:
            return
        todo = [s for s in _svcs.values()
                if (s.get("deploy") or {}).get("state") in ("bundle", "assets", "launch") and s["id"] not in _deploying]
    for s in todo:
        threading.Thread(target=_resume, args=(s["id"],), daemon=True, name=f"resume-{s['id']}").start()


def _resume(sid):
    """Wait until the node's agent heartbeats to this manager, so it accepts our download URLs, then deploy again."""
    import buildhelper
    s = _svcs.get(sid)
    if not s:
        return
    me = (rn.manager_for_agent() or {}).get("manager")
    end = time.time() + 120
    base = None
    while time.time() < end and clusterhub.HUB.active:
        try:
            n = rn.get(s["node"])
        except rn.HubError:
            n = {}
        url = (n.get("manager_url") or "").rstrip("/")
        if url:
            try:
                import urllib.request
                with urllib.request.urlopen(f"{url}/api/v1/ping", timeout=5) as r:
                    if json.loads(r.read())["data"]["host"] == me:
                        base = url
                        break
            except Exception:
                pass
        time.sleep(5)
    if not clusterhub.HUB.active:
        return
    try:
        if not base:
            raise ServiceError(f"{s['node']}'s agent still heartbeats to another manager; update it to v5 or point "
                               f"its --manager here, then run the service testlist again")
        bundle = _resolve_bundle(s["spec"]["bundle"], buildhelper)
        assets = [_resolve_asset(a, buildhelper) for a in s["spec"].get("assets") or []]
        _stage(sid, detail=f"resumed by {me} after a manager switchover")
    except _HandedOver:
        return
    except Exception as e:
        try:
            _stage(sid, state="failed", detail=f"resume after switchover: {e}", finished=time.time())
        except _HandedOver:
            pass
        return
    _start_deploy(sid, bundle, assets, base)


def _stage(sid, **kw):
    with _lock:
        s = _svcs[sid]
        s["deploy"] = dict(s.get("deploy") or {}, **kw)
        s["updated"] = time.time()
        _save()


def _deploy(sid, bundle, assets, base):
    s = _svcs[sid]
    spec, host = s["spec"], s["node"]
    try:
        b = rn.call(host, "POST", "/bundles", {
            "url": base + bundle["download_url"], "sha256": bundle["sha256"], "filename": bundle["filename"],
            "label": f"{bundle['container']}@{bundle['num']}", "exe": spec["bundle"].get("exe", "")}, timeout=1800)
        keys = {}
        for a in assets:
            _stage(sid, state="assets", detail=f"fetching {a['filename']}")
            body = {"url": base + a["download_url"], "filename": a["filename"]}
            body["sha256" if a.get("sha256") else "md5"] = a.get("sha256") or a["md5"]
            got = rn.call(host, "POST", "/assets", body)
            end = time.time() + ASSET_WAIT
            while got.get("state") != "ready":
                if got.get("state") == "failed":
                    raise ServiceError(f"asset {a['filename']}: {got.get('error')}")
                if time.time() > end:
                    raise ServiceError(f"asset {a['filename']} not fetched within {ASSET_WAIT // 3600} h")
                pct = f"{100 * got['bytes'] / got['total']:.0f}%" if got.get("total") else f"{got.get('bytes', 0) >> 20} MiB"
                _stage(sid, detail=f"fetching {a['filename']}: {got.get('state')} {pct}")
                time.sleep(5)
                got = next((x for x in rn.call(host, "GET", "/assets") if x.get("key") == got["key"]), got)
            keys[a["ref"]] = got["key"]
        args = [_asset_refs(str(x), keys) for x in spec.get("args") or []]
        if not clusterhub.HUB.active:
            raise _HandedOver()
        _stage(sid, state="launch", detail="replacing the old instance" if s.get("iid") else "launching")
        _retire(host, s.get("iid"))
        made = rn.call(host, "POST", "/instances", {
            "bundle": b["id"], "args": args, "name": sid, "env": spec.get("env") or {},
            "restart": spec.get("restart", "on-failure"), "max_restarts": spec.get("max_restarts", 5),
            "health": spec.get("health"), "service": sid})
        actor, item_test = rn.batch_actor(s.get("run_id"))
        rn.note_origin(host, made, rn.make_origin(actor, f"service {sid}", item_test or s.get("test_id"), s.get("run_id")))
        with _lock:
            s["iid"] = made[0]["id"]
            s.setdefault("fault_seen", {})[s["iid"]] = 0
        _stage(sid, state="done", detail=f"instance {s['iid']} on {host}", finished=time.time())
    except _HandedOver:
        print(f"services: {sid} deploy left to the new manager")
    except Exception as e:
        try:
            _stage(sid, state="failed", detail=str(e), finished=time.time())
        except _HandedOver:
            pass
    finally:
        with _lock:
            _deploying.discard(sid)


def _asset_refs(arg, keys):
    """{asset:<tool token>} -> {asset:<agent key>}, which the agent expands to the file path."""
    return re.sub(r"\{asset:([^}]+)\}", lambda m: "{asset:%s}" % keys.get(m.group(1), m.group(1)), arg)


def _retire(host, iid):
    if not iid:
        return
    for path, method in ((f"/instances/{iid}/stop", "POST"), (f"/instances/{iid}", "DELETE")):
        try:
            rn.call(host, method, path, timeout=60)
        except rn.HubError as e:
            if e.status != 404:
                raise


# ---- control ----

def action(sid, what):
    _manager_only()
    s = get(sid)
    if not s.get("iid"):
        raise ServiceError("service has no instance yet", 409)
    if what not in ("stop", "start", "restart"):
        raise ServiceError("action is stop, start or restart", 404)
    rn.call(s["node"], "POST", f"/instances/{s['iid']}/{'restart' if what == 'start' else what}", timeout=60)
    with _lock:
        s["desired"] = "stopped" if what == "stop" else "running"
        s["updated"] = time.time()
        _save()
    return view(s)


def remove(sid):
    _manager_only()
    s = get(sid)
    if (s.get("deploy") or {}).get("state") not in (None, "done", "failed"):
        raise ServiceError("wait for the deploy to finish", 409)
    _retire(s["node"], s.get("iid"))
    with _lock:
        _svcs.pop(sid, None)
        _save()
    return {"removed": sid}


def log(sid, tail=200, file="run"):
    s = get(sid)
    if not s.get("iid"):
        raise ServiceError("service has no instance yet", 409)
    return rn.call(s["node"], "GET", f"/instances/{s['iid']}/log?tail={int(tail)}&file={file}", timeout=60)["log"]


def instance_rows():
    """Services as /api/v1/instances rows."""
    out = []
    for v in list_views():
        out.append({"id": f"service:{v['id']}", "kind": "service", "label": v["name"], "pid": v["liveness"]["pid"],
                    "source": "service", "run_id": v.get("run_id"), "host": v["node"], "status": v["status"],
                    "liveness": v["liveness"], "endpoint": v["endpoint"], "fault_count": v["fault_count"],
                    "last_fault": v["last_fault"], "capabilities": ["tty"],
                    "detail": {"test_id": v.get("test_id"), "service": v["links"]["self"]}})
    return out
