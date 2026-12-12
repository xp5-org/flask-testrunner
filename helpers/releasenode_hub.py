"""Manager side of the RELEASE nodes (see releasenode.py): a registry fed by their heartbeats, and a proxy that forwards
deploy / start / stop / launch to the node's own API.  Release nodes are kept apart from clusterhelper's workers on purpose:
the scheduler never sees them, so no test item can ever be planned onto one.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request

STALE_AFTER = 20      # no heartbeat for this long = node offline
FORGET_AFTER = 7 * 86400
DEFAULT_CONTAINER = "css-ofdm-audiomodem--i386"
TOKEN = os.environ.get("RELEASE_NODE_TOKEN", "")
STORE = os.path.join(__import__("storagepaths").path("cluster"), "release_nodes.json")
BANNER = "RELEASE NODE - not a full node: runs release bundles only, never test items"

# build platform -> output_key of the BUILD testlist's zip
OUTPUT_KEYS = {"linux": "release_zip_linux", "macos": "release_zip_macos", "windows": "release_zip_win",
               "freebsd": "release_zip_freebsd"}
# extra zips a node of that platform may run when a build number is given explicitly (c89 nuklear GUI)
EXTRA_KEYS = {"linux": ("release_zip_nuklear",), "macos": ("release_zip_nuklear_macos",)}

_lock = threading.Lock()
_nodes = {}
_loaded = False
ORIGINS = os.path.join(os.path.dirname(STORE), "release_node_origins.json")
_origins = {}       # "<host>/<iid>" -> who started that instance and from which testlist run
_origins_loaded = False


def _origins_load():
    global _origins_loaded
    if not _origins_loaded:
        _origins_loaded = True
        try:
            with open(ORIGINS, encoding="utf-8") as f:
                _origins.update(json.load(f))
        except (OSError, ValueError):
            pass


def _origins_save():
    try:
        tmp = ORIGINS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_origins, f)
        os.replace(tmp, ORIGINS)
    except OSError:
        pass


def batch_actor(run_id):
    """(actor, test_id) of the queued batch item a run belongs to, or (None, None)."""
    if not run_id:
        return None, None
    try:
        import clusterhelper as ch
        for b in ch._running_batches():
            for i in b.get("items") or []:
                if i.get("run_id") == run_id:
                    return b.get("actor"), i.get("test_id")
    except Exception as e:      # origin is display only; never fail a launch over it
        print(f"releasenode_hub.batch_actor {run_id}: {type(e).__name__}: {e}")
    return None, None


def make_origin(actor, via, test_id=None, run_id=None):
    """Origin record kept beside a launched instance: who, token, testlist and run."""
    a = actor or {}
    return {"who": a.get("who"), "user": a.get("user"), "kind": a.get("kind"), "token_id": a.get("token_id"),
            "ip": a.get("ip"), "via": via, "test_id": test_id, "run_id": run_id, "at": time.time()}


def note_origin(host, made, origin):
    """Remember the origin of each instance a launch returned."""
    with _lock:
        _origins_load()
        for r in made or []:
            if isinstance(r, dict) and r.get("id"):
                _origins[f"{host}/{r['id']}"] = origin
        _origins_save()


_run_launches = {}  # run_id -> [(host, iid)] launched through this runner for that run; stopped when the run ends


def note_run_launch(run_id, host, made):
    """Remember the instances a run launched, in this process: the run's own runner stops them when the run ends."""
    with _lock:
        lst = _run_launches.setdefault(run_id, [])
        lst.extend((host, r["id"]) for r in made or [] if isinstance(r, dict) and r.get("id"))


def stop_run_launches(run_id):
    """Stop every instance run_id launched that is still up. Returns one line per instance."""
    with _lock:
        todo = _run_launches.pop(run_id, [])
    lines = []
    for host, iid in todo:
        try:
            call(host, "POST", f"/instances/{iid}/stop", timeout=60)
            lines.append(f"stopped {host}/{iid}")
        except Exception as e:
            lines.append(f"stop {host}/{iid} failed: {type(e).__name__}: {e}")
    return lines


class HubError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _load():
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(STORE, encoding="utf-8") as f:
            _nodes.update(json.load(f))
    except (OSError, ValueError):
        pass


def _save():
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_nodes, f)
        os.replace(tmp, STORE)
    except OSError:
        pass        # registry also rebuilds itself from the next heartbeats


def heartbeat(info, remote_addr, token=""):
    if TOKEN and token != TOKEN:
        raise HubError("bad token", 401)
    host = str(info.get("host") or "")
    if not host or info.get("role") != "RELEASE" or info.get("full_node"):
        raise HubError("not a release node heartbeat", 400)
    # the URL the node advertises may be a container/VPN address: keep the source address as a fallback
    info["seen_from"] = remote_addr
    info["received"] = time.time()
    with _lock:
        _load()
        _nodes[host] = info
        _origins_load()
        ids = {f"{host}/{i.get('id')}" for i in info.get("instances") or []}
        gone = [k for k in _origins if k.startswith(host + "/") and k not in ids]
        for k in gone:
            _origins.pop(k)
        if gone:
            _origins_save()
        for h in [h for h, n in _nodes.items() if time.time() - n.get("received", 0) > FORGET_AFTER]:
            _nodes.pop(h)
        _save()
    try:
        import services
        services.observe(host, info)
    except Exception as e:      # the fault ledger must never refuse a heartbeat
        print(f"services.observe {host}: {type(e).__name__}: {e}")
    return manager_for_agent()


def manager_for_agent():
    """Heartbeat reply: the manager's name, and its URL only when this host is not it, so an agent v5 follows a switchover."""
    import clusterhelper as ch
    import clusterhub
    if clusterhub.HUB.active:
        return {"ok": True, "manager": ch.me(), "manager_url": None}
    mgr = ch.manager_host()
    url = ch.host_url(mgr)[0] if mgr else None
    return {"ok": True, "manager": mgr, "manager_url": url}


def _view(n):
    age = time.time() - n.get("received", 0)
    return {"host": n["host"], "role": "RELEASE", "full_node": False, "banner": BANNER, "live": age < STALE_AFTER,
            "age": round(age, 1), "platform": n.get("platform"), "os": n.get("os"), "url": n.get("url"),
            "version": n.get("version"), "capabilities": n.get("capabilities"),
            "bundles": n.get("bundles", []), "assets": n.get("assets", []),
            "instances": [dict(i, origin=_origins.get(f"{n['host']}/{i.get('id')}")) for i in n.get("instances", [])],
            "manager_url": n.get("manager_url"),
            "running": sum(1 for i in n.get("instances", []) if i.get("state") == "running")}


def list_nodes():
    with _lock:
        _load()
        _origins_load()
        return sorted((_view(n) for n in _nodes.values()), key=lambda v: v["host"])


def get(host):
    with _lock:
        _load()
        n = _nodes.get(host)
    if not n:
        raise HubError(f"no release node {host!r}", 404)
    return n


def forget(host):
    with _lock:
        _load()
        if _nodes.pop(host, None) is None:
            raise HubError(f"no release node {host!r}", 404)
        _save()


def call(host, method, path, body=None, timeout=300):
    """Forward to the node's API; returns its "data"."""
    n = get(host)
    # No staleness refusal: a node busy unzipping can miss heartbeats yet still answer; an unreachable one fails below with a clear message.
    last = None
    for base in dict.fromkeys([n.get("url"), f"http://{n['seen_from']}:{(n.get('url') or ':8090').rsplit(':', 1)[-1]}"]):
        if not base:
            continue
        req = urllib.request.Request(
            f"{base}/api/v1/release-node{path}", method=method, headers={"Content-Type": "application/json", "X-Release-Token": TOKEN},
            data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())["data"]
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read())["error"]["message"]
            except Exception:
                msg = e.reason
            raise HubError(f"{host}: {msg}", e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
    raise HubError(f"{host} unreachable on its advertised address ({last}); is its firewall open on the node port?", 502)


def resolve_bundle(container, platform, build, buildhelper, ab_pins):
    """Pick the registered build to deploy on a node of `platform`.
    build: "A" / "B" (the pinned build of that lane), a build num, or "latest" (newest visible build of the platform's zip)."""
    key = OUTPUT_KEYS.get(platform)
    if not key:
        raise HubError(f"no release zip for platform {platform!r}", 400)
    build = str(build or "A").strip()
    if build.upper() in ("A", "B"):
        num = ((ab_pins or {}).get(key) or {}).get(build.upper())
        if not num:
            raise HubError(f"Build {build.upper()} is not pinned for {key}; use build=latest or a build number", 409)
        row = buildhelper.get_build_ref(container, str(num))
    elif build == "latest":
        rows = [r for r in buildhelper.list_builds(container, 200) if r.get("output_key") == key and r.get("store_exists")]
        if not rows:
            raise HubError(f"no stored {key} build in {container}", 404)
        row = rows[0]
    else:
        row = buildhelper.get_build_ref(container, build)
    if not row:
        raise HubError(f"build {build} not found in {container}", 404)
    c89 = row.get("output_key") == "modem_zip" and row.get("platform") == platform   # the c89 build lists' zip, one per platform
    if row.get("output_key") != key and row.get("output_key") not in EXTRA_KEYS.get(platform, ()) and not c89:
        raise HubError(f"build {build} is {row.get('output_key')}, this node needs {key}", 409)
    if not row.get("store_exists"):
        raise HubError(f"build {build} is missing from the build store", 410)
    return row
