"""Distributed batches across runner hosts sharing the /testrunnerapp NFS mount, coordinated only through JSON files under cluster/.
Since the hub transport (clusterhub.py) nodes no longer exchange state through these files: the manager keeps workers/inbox/done/stop/control
in memory and nodes sync with it over HTTP; the file protocol below remains for nodes whose app.py predates it and as the on-disk queue snapshot.
Each runner runs one thread (start_thread). ROLE (hostflags.ROLE_TYPES) with WORKER takes items; with MANAGER may hold the lease.
Run slots: a worker takes up to hostflags.host_slots() items at once, default 1; its heartbeat carries "slots", "used" and
"items"; "item" stays the first for older readers. The manager hands a host an item while it has a free slot (_SlotUse), never two
items that share an exclusive key (_exclusive_keys): the same testlist and cell nowhere in the cluster, since its vm_path is on the
shared mount; the same VM config cell, fixed port or CONFIG "exclusive" string not on one host. A "batch" batch gets only one
item at a time so it stays in order.
Lease goes to the preferred manager, handed over only while the cluster is idle (_Lease); role/preferred-manager/NTP changes wait for idle (apply_pending_settings).

Files (one writer each):
  cluster/workers/<host>.json       host: heartbeat (flags, idle/busy, running dist item)
  cluster/inbox/<host>/<item>.json  manager: "run this"; worker deletes on pickup
  cluster/done/<host>/<item>.json   host: how the item ended; manager deletes once recorded
  cluster/requests/*.json           any host: submit/cancel a batch; manager deletes once acted on
  cluster/stop/<host>/<item>.json   manager: "stop this item"; worker deletes on stop
  cluster/control/<host>/<id>.json  any host: pause/resume/stop the run on <host> (even a local one); worker deletes once applied
  cluster/batches/<batch_id>.json   manager: batch and item states (status panel)
  cluster/manager.json              the lease
  cluster/results_pending/          resultstore: dispatched runs' results, merged by the manager

plan() assigns each test to one eligible live host (balanced by last run time, priority group first; hostflags.load_priority); queued on RUN.
Dead-host items move to another eligible host; an item lost mid-run is retried once.
All runs go through the manager: dispatch() = one-item batch kind "run" (interactive) on the least-busy eligible host;
dispatch_batch() = kind "batch" (Run All / Failed / Tools / A/B), every item on ONE host, in order.
With no manager holding the lease, a host runs a single Run itself (apiv1.runs).
"""

import collections
import json
import os
import re
import platform as _platform
import sys
import threading
import time
import uuid

import errorlog
import hostflags
import queuelog
import authz
import resultstore
import clusterhub
import clusterremote
import grouphelper
import hosthold
import switchover

CLUSTER_DIR = hostflags.CLUSTER_DIR
WORKERS_DIR = os.path.join(CLUSTER_DIR, "workers")
INBOX_DIR = os.path.join(CLUSTER_DIR, "inbox")
DONE_DIR = os.path.join(CLUSTER_DIR, "done")
STOP_DIR = os.path.join(CLUSTER_DIR, "stop")
CONTROL_DIR = os.path.join(CLUSTER_DIR, "control")
CONTROL_COMMANDS = ("pause", "resume", "stop")
REQUESTS_DIR = os.path.join(CLUSTER_DIR, "requests")
BATCHES_DIR = os.path.join(CLUSTER_DIR, "batches")
LEASE_FILE = os.path.join(CLUSTER_DIR, "manager.json")

PARENT_KEY = "distributed_batch"
PUSH_TIMEOUT = 1.5    # seconds an HTTP stop push waits for the worker's ack
TICK = 3              # seconds between loop passes
WORKER_STALE = 20     # heartbeat older than this = host not available
CLOCK_TOL = 10        # heartbeat this far in the future / older than WORKER_STALE = wrong clock
TIME_ERR = "TIME_ERR" # node_flags value: heartbeating, but its clock is off
DRIFT_TOL = 2         # NTP hosts: heartbeat age outside [-this, TICK + this] = drifted
REPLAN_AFTER = 60     # a planned host gone this long loses its pending items
CLAIM_TIMEOUT = 600   # an item waiting this long in a live worker's inbox is logged (once)
LEASE_TTL = 15
HUB = clusterhub.HUB
CLIENT = clusterhub.CLIENT
DEFAULT_EST = 120.0   # seconds, for a test with no run history
FINAL = ("pass", "fail", "error", "refused", "lost", "cancelled")


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, payload):
    hostflags.shared_write_json(path, payload)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _json_files(d):
    try:
        return sorted(n for n in os.listdir(d) if n.endswith(".json") and ".tmp." not in n)
    except OSError:
        return []


def me():
    return resultstore.host_tag()


def _item_key(batch_id, idx):
    return f"{batch_id}__{idx:04d}"


# host -> [last heartbeat value seen, monotonic() when it last changed (None until seen)]
_observed = {}
_observed_lock = threading.Lock()


def _rewritten_recently(host, timestamp):
    """True if this heartbeat's timestamp changed since last looked, within WORKER_STALE (first sight sets the baseline)."""
    mono = time.monotonic()
    with _observed_lock:
        entry = _observed.get(host)
        if entry is None or entry[0] != timestamp:
            entry = _observed[host] = [timestamp, mono if entry is not None else None]
        changed_at = entry[1]
    return changed_at is not None and mono - changed_at <= max(WORKER_STALE, 2 * TICK)


LIVE_CACHE_TTL = 3    # seconds a live_workers() result is shared between callers (endpoints, loop)
_live_cache = [0.0, None]   # [monotonic() when read, result]
_live_cache_lock = threading.Lock()


def invalidate_live_workers():
    """Drop the cached live_workers() result; the cluster loop calls this once per pass so its decisions use a fresh read."""
    with _live_cache_lock:
        _live_cache[1] = None


def live_workers(stale=WORKER_STALE):
    """{host: heartbeat} for workers that checked in recently; a wrong-clock worker is listed with node_flags ["TIME_ERR"] and "age" = clock skew.
    Cached LIVE_CACHE_TTL s (default `stale` only), one reader refreshes while the rest wait; callers must not mutate the heartbeats."""
    if stale != WORKER_STALE:
        return _read_live_workers(stale)
    with _live_cache_lock:
        if _live_cache[1] is None or time.monotonic() - _live_cache[0] >= LIVE_CACHE_TTL:
            _live_cache[:] = [time.monotonic(), _hub_workers(stale)]
        return dict(_live_cache[1])


def _hub_workers(stale):
    """The manager: hosts synced over HTTP, plus file heartbeats of hosts that have not joined (old app.py). Others ask the manager."""
    if HUB.active:
        out = {h: hb for h, hb in _read_live_workers(stale).items() if not HUB.knows(h)}
        out.update(HUB.live(stale))
        return out
    remote = CLIENT.fetch_workers(LIVE_CACHE_TTL)
    return remote if remote is not None else _read_live_workers(stale)


def _read_live_workers(stale):
    now = time.time()
    out = {}
    for name in _json_files(WORKERS_DIR):
        hb = _read(os.path.join(WORKERS_DIR, name))
        if not hb or "timestamp" not in hb or "host" not in hb:
            continue
        age = now - hb["timestamp"]
        skewed = age > stale or age < -CLOCK_TOL
        if skewed and not _rewritten_recently(hb["host"], hb["timestamp"]):
            continue
        hb["age"] = round(age, 1)
        hb["node_flags"] = [TIME_ERR] if skewed else []
        out[hb["host"]] = hb
    return out


def _time_err_hosts():
    return {h for h, hb in live_workers().items() if TIME_ERR in hb["node_flags"]}


def _worker_host_age(host):
    """Seconds since the host's last heartbeat (our clock for a rewrite we saw, else its timestamp)."""
    if HUB.knows(host):
        return HUB.silent_for(host)
    hb = _read(os.path.join(WORKERS_DIR, f"{host}.json"))
    if not hb or "timestamp" not in hb:
        return float("inf")
    age = time.time() - hb["timestamp"]
    if age > WORKER_STALE or age < -CLOCK_TOL:
        with _observed_lock:
            entry = _observed.get(host)
        if entry and entry[0] == hb["timestamp"] and entry[1] is not None:
            return time.monotonic() - entry[1]
        return float("inf")
    return age


def _is_worker_hb(hb):
    """Heartbeats from before roles existed count as workers."""
    return "WORKER" in (hb.get("roles") or ["WORKER"])


def _can_run(hb, flag):
    return not flag or flag in (hb.get("flags") or [])


def _worker_platform(hb):
    """buildhelper platform name for a worker (falls back to platform.platform())."""
    if hb.get("platform"):
        return hb["platform"]
    osname = (hb.get("os") or "").lower()
    if osname.startswith("windows"):
        return "windows"
    if osname.startswith(("macos", "darwin")):
        return "macos"
    if osname.startswith("freebsd"):
        return "freebsd"
    return "linux"


def _arch_ok(hb, archs):
    """A batch preset's host restriction: None/empty allows every host."""
    return not archs or hostflags.arch_of(hb.get("flags")) in archs


def _free_first(eligible, load, entries, mine=None):
    """Host for a run queued now: a free host (priority group first); only if all are busy, the least-loaded; `mine` wins a tie."""
    def key(h):
        busy = load.get(h, 0.0)
        pri = hostflags.is_priority(h, entries)
        return (0, not pri, h != mine, h) if not busy else (1, busy, not pri, h != mine, h)
    return min(eligible, key=key)


def _prefer_priority(eligible, entries):
    """Eligible hosts in the priority group if any, else all (strict)."""
    top = [h for h in eligible if hostflags.is_priority(h, entries)]
    return top or eligible


def _native_blocks(hb, flag=None, build_platform=None, archs=None):
    """A native-only host takes only runs native to it (hostflags.native_fit); a run pinned to it by name skips this."""
    return (hostflags.native_only_on((hb or {}).get("host") or "")
            and not hostflags.native_fit(hb.get("flags"), flag, build_platform, archs, _worker_platform(hb)))


def _held(host):
    """True while `host` is in maintenance or waits to restart (hosthold): it takes no new work."""
    return hosthold.held(host)


def _unheld(hosts):
    """`hosts` without the held ones, or all of them when every one is held: a run then waits on a held host."""
    free = [h for h in hosts if not _held(h)]
    return free or list(hosts)


def _can_run_item(hb, item):
    """Worker role and flag gate; A/B item only where its resolved build runs; preset item only on its preset's arch types;
    a native-only host only for a native or pinned item; never a held host."""
    if _held((hb or {}).get("host") or ""):
        return False
    if not _is_worker_hb(hb) or not _can_run(hb, item.get("flag")) or not _arch_ok(hb, item.get("host_archs")):
        return False
    if not item.get("pinned") and _native_blocks(hb, item.get("flag"), item.get("build_platform"), item.get("host_archs")):
        return False
    bp = item.get("build_platform")
    return not bp or bp == "any" or _worker_platform(hb) == bp


def _avoid_manager_blocks(item, host, workers):
    """Avoid-manager item stays off the manager while another live worker that can run it exists (a preference, never a refusal). Off cluster-wide via hostflags.avoid_manager_on()."""
    return (bool(item.get("avoid_manager")) and host == manager_host() and hostflags.avoid_manager_on()
            and any(h != host and _can_run_item(hb, item) for h, hb in workers.items()))


def _hb_items(hb):
    """Items a heartbeat says the host runs: "items", or the single "item" of a host predating run slots."""
    hb = hb or {}
    items = hb.get("items")
    if isinstance(items, list):
        return [i for i in items if i]
    return [hb["item"]] if hb.get("item") else []


def _hb_slots(hb):
    try:
        return max(1, int((hb or {}).get("slots") or 1))
    except (TypeError, ValueError):
        return 1


def _hb_used(hb):
    """Slots in use per the heartbeat; a host predating run slots uses its one slot unless idle."""
    hb = hb or {}
    if "used" in hb:
        try:
            return int(hb["used"])
        except (TypeError, ValueError):
            pass
    return 0 if hb.get("state") == "idle" else 1


class _SlotUse:
    """Run slots per host for one manager pass: items assigned or running there, each counted by add.
    `host in use` = no slot left, which is what _free and grouphelper test."""

    def __init__(self, workers):
        self.workers = workers
        self.n = collections.Counter()

    def add(self, host):
        self.n[host] += 1

    def free(self, host):
        hb = self.workers.get(host)
        if not hb:
            return 0
        return _hb_slots(hb) - max(self.n[host], _hb_used(hb) + _inbox_count(host))

    def __contains__(self, host):
        return self.free(host) <= 0


EXCL_TTL = 60          # seconds an item's exclusive keys are cached
_excl_cache = {}       # (test_id, cell) -> (monotonic(), keys)
_PORT_KEY = re.compile(r"(^|_)port$")


def _literal_config(path):
    """A testlist's CONFIG read as a literal, without running the file; None if it is not one."""
    import ast
    try:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), path)
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "CONFIG"):
            try:
                cfg = ast.literal_eval(node.value)
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                return None
            return cfg if isinstance(cfg, dict) else None
    return None


def _fixed_ports(cfg):
    out = set()
    for k, v in (cfg or {}).items():
        if isinstance(k, str) and _PORT_KEY.search(k) and not isinstance(v, bool):
            try:
                n = int(str(v).strip())
            except (TypeError, ValueError):
                continue
            if 0 < n < 65536:
                out.add(f"port:{n}")
    return out


def _exclusive_keys(item):
    """Keys no two items may hold at once. Cluster-wide: the testlist and cell, since runs of one testlist share its
    vm_path on the shared mount and kill-stale steps match by it. Per host: the VM config cell it boots and that VM config's fixed ports;
    the testlist's own fixed ports, CONFIG keys named *port with a literal number; and CONFIG "exclusive" strings.
    Group members are placed by grouphelper, one per host, and get none."""
    opts = item.get("run_options") or {}
    if opts.get("group"):
        return frozenset()
    test, cell = item.get("test_id") or "", str(opts.get("cell") or "")
    hit = _excl_cache.get((test, cell))
    if hit and time.monotonic() - hit[0] < EXCL_TTL:
        return hit[1]
    keys = set()
    try:
        import apphelpers
        with apphelpers.registry_lock:
            reg = dict(apphelpers.testfile_registry)
        meta = reg.get(test) or reg.get(apphelpers.resolve(test, reg) or "") or {}   # items carry the slug id
        path = meta.get("__full_path__")
        cfg = _literal_config(path) if path else None
        cfg = cfg or {}
        cdir = os.path.dirname(path) if path else ""
        if not cell and isinstance(cfg.get("vm_matrix"), dict):
            cell = str(cfg["vm_matrix"].get("default") or "")
        vm_id = cell if isinstance(cfg.get("vm_matrix"), dict) else (cfg.get("vm_id") if cfg.get("vm_config") else None)
        if vm_id:
            keys.add(f"vm:{cdir}/{vm_id}")
            for m in reg.values():
                if (m.get("vm_config") and m.get("vm_id") == vm_id and m.get("__full_path__")
                        and os.path.dirname(m["__full_path__"]) == cdir):
                    keys |= _fixed_ports(_literal_config(m["__full_path__"]))
                    break
        keys |= _fixed_ports(cfg)
        for x in cfg.get("exclusive") or []:
            if isinstance(x, str) and x.strip():
                keys.add(f"x:{x.strip()}")
    except Exception as e:
        print(f"cluster: exclusive keys of {test}: {type(e).__name__}: {e}")
    keys.add(f"test:{test}#{cell}")
    keys = frozenset(keys)
    _excl_cache[(test, cell)] = (time.monotonic(), keys)
    return keys


def _excl_scope(key, host):
    """Where a key is held: "*" for the cluster-wide testlist key, else the host."""
    return "*" if key.startswith("test:") else host


def _excl_hold(keys, host):
    return {(k, _excl_scope(k, host)) for k in keys}


def _excl_clash(keys, host, active):
    """The first of `keys` already held where it counts for `host`, else None. active holds key and host, or "*", pairs."""
    for k in keys:
        if (k, _excl_scope(k, host)) in active:
            return k
    return None


def _node_status():
    """Hosts-section status from the nodestatus reporter app.py starts, or None when it is not running."""
    ns = sys.modules.get("nodestatus")
    get = getattr(ns, "latest_status", None)
    return get() if get else None


class _Worker:
    def __init__(self):
        self.currents = []    # [{batch_id, idx, test_id, run_id, started_at}], one per run slot in use
        self.undeletable = set()   # inbox paths already logged as untakeable
        self.finished_keys = collections.deque(maxlen=200)   # items this host ran: a late duplicate is ignored
        self.dirty = False    # started or finished an item this pass: tell the manager now, not next TICK

    @property
    def current(self):
        return self.currents[0] if self.currents else None

    def _running_key(self, key):
        return any(_item_key(c["batch_id"], c["idx"]) == key for c in self.currents)

    def _ready(self):
        import runhelper
        return hostflags.is_worker() and runhelper.free_slots() > 0

    def _sync(self, host, ready):
        """One hub round trip (heartbeat + finished items out; next item, stop, controls back). None = file protocol / no manager reachable."""
        import runhelper
        if CLIENT.legacy():
            self._drain_done(host)
            return None
        return CLIENT.sync(self._hb(host), lambda: _read(LEASE_FILE), ready, runhelper.is_busy())

    def _drain_done(self, host):
        """Records queued for the hub whose manager turned out to predate it: file them the old way."""
        for key, record in list(CLIENT.pending_done.items()):
            self._file_done(host, key, record)
            CLIENT.pending_done.pop(key, None)

    def tick(self):
        import runhelper
        from appstate import run_registry
        host = me()
        ready = self._ready()
        reply = self._sync(host, ready)
        stops, controls = self._pending_requests(host, reply)
        for c in controls:
            apply_control(c.get("run_id"), c.get("command"))
        for cur in list(self.currents):
            if _item_key(cur["batch_id"], cur["idx"]) in stops:
                cur["stopped"] = True
                runhelper.request_stop(cur["run_id"])
            row = run_registry.get(cur["run_id"])
            if row is None or row["status"] != "running":
                status = ("cancelled" if cur.get("stopped")
                          or (row and row["status"] == "abandoned")
                          else "pass" if row and row["status"] == "done"
                          else "fail" if row else "lost")
                error = (row or {}).get("error")
                if status == "lost":
                    error = f"run {cur['run_id']} vanished from {host}'s run registry"
                    errorlog.log("worker_lost", error, batch_id=cur["batch_id"],
                                 run_id=cur["run_id"], test_id=cur.get("test_id"))
                self._done(host, cur, status, error)
                self.currents.remove(cur)
        if hostflags.is_worker() and runhelper.free_slots() > 0:
            for item in self._claim_items(host, reply, ready):
                if not item:
                    continue
                opts = {"interactive": False, **(item.get("run_options") or {}),
                        "defer_ingest": True, "batch_id": item.get("batch_id")}
                if item.get("build_override"):
                    opts["build_override"] = item["build_override"]
                if item.get("testlist_digest"):
                    opts["testlist_digest"] = item["testlist_digest"]
                try:
                    run_id = runhelper.launch_run(item["test_id"], opts)
                except runhelper.HostArchError as e:
                    errorlog.log("claim", f"refused by {host}: {e}", batch_id=item.get("batch_id"),
                                 test_id=item.get("test_id"))
                    self._done(host, item, "refused", str(e))
                    continue
                except Exception as e:
                    errorlog.log("start", f"launch on {host} failed: {type(e).__name__}: {e}",
                                 batch_id=item.get("batch_id"), test_id=item.get("test_id"))
                    self._done(host, item, "error", f"{type(e).__name__}: {e}")
                    continue
                self.currents.append({**item, "run_id": run_id, "started_at": time.time()})
                self.dirty = True
                if runhelper.free_slots() <= 0:
                    break
        if reply is not None:
            if self.dirty:   # an item started or ended: the manager must see it now, not after TICK
                self.dirty = False
                self._sync(host, False)
        else:
            self.dirty = False
            if CLIENT.legacy():
                self._publish(self._hb(host))

    def _hb(self, host):
        """This host's heartbeat: what it can run and what it is doing."""
        import runhelper
        from appstate import active_runs, progress_state
        import buildhelper
        used = runhelper.used_slots()
        mine = {c["run_id"] for c in self.currents}
        local = [ps for ps in active_runs.active() if ps.run_id not in mine]
        busy_local = used > len(self.currents) or (runhelper.is_busy() and not self.currents)
        info = hostflags.host_info()
        lives = _live_briefs()
        return {
            "host": host, "flags": info["flags"], "flags_source": info["source"],
            "os": _platform.platform(), "platform": buildhelper.host_platform(),
            "timestamp": time.time(),
            "state": "running" if self.currents else "busy" if busy_local else "idle",
            "local_test": ((local[-1].testname if local else progress_state.testname)
                           if busy_local else None),
            "item": self.current,
            "items": list(self.currents),
            "slots": hostflags.host_slots(), "used": used, "native_only": hostflags.native_only_on(),
            "live": lives[-1] if lives else None,
            "lives": lives,
            "manager_eligible": _manager_eligible(),
            "roles": hostflags.host_roles(), "role": hostflags.role_of(),
            "ip": _lan_ip(), "container": hostflags._in_container(),
            "public_url": _public_url(),
            "api_candidates": [f"http://{ip}:{API_PORT}" for ip in _ipv4_addrs()],
            "ntp_status": ntp_status(),
            "code_fp": errorlog.fingerprint(), "app_started_at": errorlog.STARTED_AT,
            "node": _node_status(),
        }

    def _pending_requests(self, host, reply):
        """Stops and controls: keys of running items the manager asked to stop, and the pause/resume/stop requests filed for this host; all consumed."""
        import runhelper
        keys = [_item_key(c["batch_id"], c["idx"]) for c in self.currents]
        if reply is not None:
            return set(keys) & set(reply.get("stops") or []), reply.get("controls") or []
        if not CLIENT.legacy():   # hub transport, manager not reachable: nothing can arrive
            return set(), []
        want_controls = runhelper.is_busy()
        if not keys and not want_controls:
            return set(), []
        if clusterremote.enabled():
            stops, controls = set(), []
            for n, key in enumerate(keys or [None]):
                got = self._remote_claim(host, False, key, want_controls and n == 0)
                if key and got.get("stop"):
                    stops.add(key)
                controls += got.get("controls") or []
            return stops, controls
        stops = set()
        for key in keys:
            path = os.path.join(STOP_DIR, host, key + ".json")
            if os.path.exists(path):
                _remove(path)
                stops.add(key)
        return stops, (take_controls(host) if want_controls else [])

    def _claim_items(self, host, reply, ready):
        """Items for this host, one at a time; the caller stops pulling once its run slots are full."""
        if reply is not None:
            item = reply.get("item")
            if item is None and not ready:   # the previous item ended this pass: ask again now it is free
                item = (self._sync(host, True) or {}).get("item")
            while item:
                key = _item_key(item["batch_id"], item["idx"])
                if key in self.finished_keys:
                    # a late redelivered copy of an item this host already ran; see clusterhub.redeliver
                    errorlog.log("claim", f"ignored a second copy of {key}: "
                                 f"already ran here", level="warn", batch_id=item["batch_id"],
                                 test_id=item.get("test_id"), host=host)
                elif not self._running_key(key):
                    yield item
                # the next one, asked for only when the caller still has a free slot
                item = (self._sync(host, True) or {}).get("item")
            return
        if not CLIENT.legacy():
            return
        if clusterremote.enabled():
            item = self._remote_claim(host, True, None)["item"]
            if item:
                yield item
            return
        inbox = os.path.join(INBOX_DIR, host)
        for name in _json_files(inbox):
            path = os.path.join(inbox, name)
            item = _read(path)
            _remove(path)
            if os.path.exists(path):
                print(f"cluster: cannot take {path} (not deletable by this host); skipping")
                if path not in self.undeletable:
                    self.undeletable.add(path)
                    errorlog.log("claim", f"cannot take {name}: inbox file not deletable by "
                                 f"{host} (dir perms across uids)",
                                 batch_id=(item or {}).get("batch_id"),
                                 test_id=(item or {}).get("test_id"))
                continue
            yield item

    @staticmethod
    def _remote_claim(host, ready, stop_key, controls=False):
        return clusterremote.claim(host, ready, stop_key, controls)

    @staticmethod
    def _publish(hb):
        if clusterremote.enabled():
            clusterremote.heartbeat(hb)
        else:
            _write(os.path.join(WORKERS_DIR, f"{hb['host']}.json"), hb)

    def _done(self, host, item, status, error=None):
        key = _item_key(item["batch_id"], item["idx"])
        self.finished_keys.append(key)
        record = {"batch_id": item["batch_id"], "idx": item["idx"], "host": host,
                  "run_id": item.get("run_id"), "status": status, "error": error,
                  "started_at": item.get("started_at"), "finished_at": time.time()}
        self.dirty = True
        if CLIENT.legacy():
            self._file_done(host, key, record)
        else:
            CLIENT.pending_done[key] = record   # resent with every sync until the manager acks

    @staticmethod
    def _file_done(host, key, record):
        if clusterremote.enabled():
            clusterremote.done(host, key, record)
        else:
            _write(os.path.join(DONE_DIR, host, key + ".json"), record)


# NTP: status only (runners aren't root); gates manager handover (handover_blocker); configs from GET /api/v1/cluster/ntp, see ntp_cluster_setup.md

NTP_PROBE_EVERY = 30
_NAS_IP = "192.168.1.2"
_ntp_cache = [0.0, None]


def _lan_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((_NAS_IP, 123))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


# host URLs: heartbeat advertises candidate URLs + RUNNER_PUBLIC_URL; URLS_FILE pins one per host (GET /ping)

API_PORT = 8080              # app.py: app.run(port=8080)
URLS_FILE = os.path.join(CLUSTER_DIR, "host_urls.json")   # {host: url}, manual
ADDR_PROBE_EVERY = 60
_addr_cache = [0.0, []]


def _ipv4_addrs():
    """Non-loopback, non-link-local IPv4 addresses, LAN-facing (_lan_ip) first; OS tool, at most every ADDR_PROBE_EVERY s."""
    import re
    import socket
    if _addr_cache[0] and time.monotonic() - _addr_cache[0] < ADDR_PROBE_EVERY:
        return _addr_cache[1]
    system = _platform.system()
    if system == "Windows":
        cmds = [["ipconfig"]]
        pat = re.compile(r"IPv4[^:]*:\s*(\d+\.\d+\.\d+\.\d+)")
    else:
        cmds = [["ip", "-4", "-o", "addr", "show"]] if system == "Linux" else []
        cmds += [[p, "-a"] for p in ("ifconfig", "/sbin/ifconfig", "/usr/sbin/ifconfig")]
        pat = re.compile(r"\binet (?:addr:)?(\d+\.\d+\.\d+\.\d+)")
    found = []
    for cmd in cmds:
        out = _run(cmd)
        if out:
            found = pat.findall(out)
            break
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    lan = _lan_ip()
    addrs = []
    for ip in ([lan] if lan else []) + found:
        if ip not in addrs and not ip.startswith(("127.", "169.254.", "0.")):
            addrs.append(ip)
    _addr_cache[:] = [time.monotonic(), addrs]
    return addrs


def _public_url():
    url = os.environ.get("RUNNER_PUBLIC_URL", "").strip()
    try:
        return normalize_url(url) if url else None
    except ValueError:
        return None


def normalize_url(url):
    """"http://host[:port]" without path or trailing slash, "" for none; bare host[:port] gets http://. Raises ValueError otherwise."""
    from urllib.parse import urlsplit
    url = str(url or "").strip().rstrip("/")
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query:
        raise ValueError(f"not a host URL: {url!r} (want http://host:port)")
    try:
        u.port
    except ValueError:
        raise ValueError(f"bad port in {url!r}")
    return f"{u.scheme}://{u.netloc}"


def load_url_overrides():
    raw = _read(URLS_FILE) or {}
    return {str(k): str(v) for k, v in (raw.get("hosts") or {}).items() if v}


def set_url_override(host, url):
    """Pin (or with empty url, clear) the URL browsers use for `host`; immediate."""
    host = str(host or "").strip()
    if not host:
        raise ValueError("host is required")
    url = normalize_url(url)
    cur = load_url_overrides()
    key = hostflags._key_in(host, cur) or host
    if url:
        cur[key] = url
    else:
        cur.pop(key, None)
    _write(URLS_FILE, {"hosts": dict(sorted(cur.items(), key=lambda kv: kv[0].lower()))})
    return cur


def host_url(host, hb=None, overrides=None):
    """(url or None, source) for `host`: Instances-page pin ("manual"), else deploy-declared ("env"), else LAN address on API_PORT ("auto"); not in docker."""
    overrides = load_url_overrides() if overrides is None else overrides
    k = hostflags._key_in(host, overrides)
    if k:
        return overrides[k], "manual"
    hb = hb if hb is not None else _find_worker(host, live_workers()) or {}
    if hb.get("public_url"):
        return hb["public_url"], "env"
    if hb.get("container"):
        return None, "container: set it on the Instances page (or RUNNER_PUBLIC_URL)"
    cands = hb.get("api_candidates") or []
    return (cands[0], "auto") if cands else (None, "no address reported")


def _run(cmd):
    import subprocess
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _probe_ntp():
    """{"daemon", "synced", "source", "offset_ms", "stratum"}; synced None = unknown. Unprivileged queries only."""
    import shutil
    if hostflags._in_container():
        return {"daemon": "docker host", "synced": None,
                "note": "container clock is the docker host's; sync that host"}
    if _platform.system() == "Windows":
        out = _run(["w32tm", "/query", "/status"]) or ""
        f = dict(l.split(":", 1) for l in out.splitlines() if ":" in l)
        f = {k.strip(): v.strip() for k, v in f.items()}
        if not f:
            return {"daemon": "w32time", "synced": None, "note": "w32tm /query /status gave nothing (service stopped?)"}
        leap = f.get("Leap Indicator", "")
        off = f.get("Phase Offset", "").rstrip("s")
        try:
            off = round(float(off) * 1000, 2)
        except ValueError:
            off = None
        src = f.get("Source", "").split(",")[0]
        return {"daemon": "w32time", "synced": not leap.startswith("3") and "Local CMOS" not in src,
                "source": src, "offset_ms": off,
                "stratum": int(f.get("Stratum", "").split(" ")[0] or 0) or None}
    for exe in ("chronyc", "/usr/local/bin/chronyc", "/usr/bin/chronyc"):
        if shutil.which(exe):
            out = (_run([exe, "-c", "tracking"]) or "").strip().split(",")
            if len(out) >= 14:
                stratum = int(out[2]) if out[2].isdigit() else None
                return {"daemon": "chrony", "synced": out[13] != "Not synchronised" and stratum not in (None, 0, 16),
                        "source": "LOCAL (orphan leader)" if out[0] == "7F7F0101" else out[1],
                        "offset_ms": round(float(out[4]) * 1000, 2), "stratum": stratum}
            return {"daemon": "chrony", "synced": False, "note": "chronyc can't reach chronyd"}
    for exe in ("ntpq", "/usr/sbin/ntpq", "/usr/bin/ntpq"):
        if shutil.which(exe):
            out = _run([exe, "-pn"])
            if out is None:
                return {"daemon": "ntpd", "synced": False, "note": "ntpq failed"}
            for line in out.splitlines():
                if line.startswith("*"):
                    cols = line[1:].split()
                    return {"daemon": "ntpd", "synced": True,
                            "source": "LOCAL (orphan leader)" if cols[0].startswith("127.127.") else cols[0],
                            "offset_ms": float(cols[8]) if len(cols) > 8 else None,
                            "stratum": int(cols[2]) if len(cols) > 2 and cols[2].isdigit() else None}
            rv = _run([exe, "-c", "rv 0 leap,stratum"]) or ""
            if "leap=00" in rv or "leap=0," in rv:
                m = [x for x in rv.replace(",", " ").split() if x.startswith("stratum=")]
                return {"daemon": "ntpd", "synced": True, "source": "LOCAL (orphan leader)",
                        "offset_ms": 0.0, "stratum": int(m[0][8:]) if m and m[0][8:].isdigit() else None}
            return {"daemon": "ntpd", "synced": False, "note": "no system peer (*) yet"}
    if _platform.system() == "Darwin":
        return {"daemon": "timed", "synced": None, "note": "macOS timed has no unprivileged status query"}
    return {"daemon": None, "synced": False, "note": "no chrony/ntpd found"}


def ntp_status():
    """_probe_ntp(), at most every NTP_PROBE_EVERY seconds."""
    if time.monotonic() - _ntp_cache[0] >= NTP_PROBE_EVERY or _ntp_cache[1] is None:
        try:
            _ntp_cache[1] = _probe_ntp()
        except Exception as e:
            _ntp_cache[1] = {"daemon": None, "synced": None, "note": f"probe failed: {type(e).__name__}: {e}"}
        _ntp_cache[0] = time.monotonic()
    return _ntp_cache[1]


def ntp_servers(workers=None, settings=None):
    """NTP mesh: live NTP-on MANAGER-capable hosts that can serve (not docker) [{"host", "ip"}]."""
    workers = workers if workers is not None else live_workers()
    settings = settings or hostflags.load_settings()
    return [{"host": h, "ip": hb.get("ip")} for h, hb in sorted(workers.items())
            if hostflags.ntp_on(h, settings) and hb.get("manager_eligible")
            and not hb.get("container") and hb.get("ip")]


def _live_brief(ps):
    """One run's progress for other hosts' status widgets: test, step, interactive session, local batch."""
    import runsession
    from appstate import run_registry, batch_registry
    run_id = ps.run_id or None
    row = run_registry.get(run_id) if run_id else None
    out = {"test_id": ps.testname or None, "run_id": run_id,
           "testid": ps.testid, "testtype": ps.testtype,
           "step": ps.step, "step_name": ps.step_name,
           "started_at": (row or {}).get("started_at"), "session": None, "batch": None}
    s = runsession.sessions.get(run_id) if run_id else None
    if s is not None and s.state != "finished":
        snap = s.snapshot()
        rs = snap["running_step"]
        out["session"] = {
            "state": snap["state"], "reason": snap["reason"], "mode": snap["mode"],
            "next_ordinal": len(snap["executed"]) + 1,
            "next_title": (snap["next"] or {}).get("title"),
            "total": len(snap["executed"]) + len(snap["pending"]),
            "running_step": {"ordinal": rs.get("ordinal"), "title": rs.get("title"),
                             "elapsed": rs.get("elapsed")} if rs else None}
    b = batch_registry.current()
    if b and (b.get("current_run_id") in (run_id, None) or not run_id):
        out["batch"] = {"batch_id": b["batch_id"], "container": b["container"],
                        "mode": b["mode"], "index": b["index"], "total": len(b["items"]),
                        "done": len(b["results"]),
                        "passed": sum(1 for r in b["results"] if r["status"] == "done"),
                        "stop_requested": b["stop_requested"]}
    return out


def _live_briefs():
    """What this host is doing: one _live_brief per run in flight, oldest first; [] while idle."""
    import runhelper
    from appstate import active_runs
    if not runhelper.is_busy():
        return []
    runs = active_runs.active() or [active_runs.target()]
    return [_live_brief(ps) for ps in runs]


def _manager_eligible():
    """This host's ROLE includes MANAGER (hostflags.detect_role default)."""
    return hostflags.is_manager_capable()


def cluster_idle(workers=None):
    """(True, "") when no test is active or queued anywhere, else (False, why)."""
    if _running_batches():
        return False, "a batch is running"
    if _submit_requests():
        return False, "a batch is queued"
    busy = sorted(h for h, hb in (workers if workers is not None else live_workers()).items()
                  if hb.get("state") != "idle")
    if busy:
        return False, f"test active on {', '.join(busy)}"
    return True, ""


def _find_worker(host, workers):
    key = hostflags._host_key(host)
    return next((hb for h, hb in workers.items() if hostflags._host_key(h) == key), None)


def _drift(workers, settings):
    """NTP-enabled live hosts whose heartbeat age shows clock drift (sane age 0..TICK). [] if none or NTP off."""
    out = []
    for h, hb in sorted(workers.items()):
        if not hostflags.ntp_on(h, settings):
            continue
        age = hb.get("age") or 0
        if TIME_ERR in hb.get("node_flags", []) or not -DRIFT_TOL <= age <= TICK + DRIFT_TOL:
            out.append(f"{h} ({age:+.1f}s)")
        elif (hb.get("ntp_status") or {}).get("synced") is False:
            out.append(f"{h} (not NTP-synced)")
    return out


def _handover_target(workers, settings):
    """Preferred manager's worker name if live, MANAGER role and sane clock; else None."""
    pm = settings["preferred_manager"]
    hb = _find_worker(pm, workers) if pm else None
    if not hb or not hb.get("manager_eligible") or TIME_ERR in hb.get("node_flags", []):
        return None
    return hb["host"]


def handover_blocker(target, workers, settings):
    """Why the lease can't move to `target` now, or None (needs idle cluster and, with NTP on, no drift)."""
    idle, why = cluster_idle(workers)
    if not idle:
        return why
    if hostflags.ntp_on(target, settings) or hostflags.ntp_on(me(), settings):
        drifted = _drift(workers, settings)
        if drifted:
            return "clock drift: " + ", ".join(drifted)
    return None


def _beacon():
    """What the manager says about itself in the lease file; a joining node reads it once (clusterhub.Client._join)."""
    ov = load_url_overrides()
    k = hostflags._key_in(me(), ov)
    return {"api_candidates": [f"http://{ip}:{API_PORT}" for ip in _ipv4_addrs()],
            "public_url": _public_url() or (ov[k] if k else None), "ip": _lan_ip(),
            "epoch": HUB.epoch, "server_time": time.time(), "tick": TICK}


class _Lease:
    """cluster/manager.json = {host, expires, + _beacon()}; the only cluster file a node reads, and only while it is not linked to a live manager. A host takes an absent/expired lease by writing it and acts as manager once a LATER tick still reads its own name.
    Preferred manager: while up, no other host claims a free lease; a non-preferred holder writes the lease over once handover_blocker allows.
    Manager death: lease expires, next eligible host takes it; batch state in cluster/batches/ carries over (see _Manager._collect).
    """
    def __init__(self):
        self.claimed = False

    def hold(self):
        now = time.time()
        host = me()
        linked = CLIENT.manager_host()
        taking = switchover.taking()
        if linked and linked != host and not taking:
            # another host answers our syncs as manager, so it holds the lease: no lease file read on a node with a laggy mount
            self.claimed = False
            return False
        lease = _read(LEASE_FILE) or {}
        if taking and lease.get("host") != host:
            # switchover: the old manager wrote the lease to us and stopped; our view of the file may lag behind
            lease = {"host": host, "since": now - 2 * TICK}
        if lease.get("host") != host and lease.get("host") in _time_err_hosts():
            lease = {}
        if lease.get("host") == host:
            if not _manager_eligible():
                _remove(LEASE_FILE)
                self.claimed = False
                return False
            confirmed = self.claimed or lease.get("since", now) < now - TICK
            wait = None
            if confirmed:
                workers = live_workers()
                settings = hostflags.load_settings()
                target = None if switchover.guard() else _handover_target(workers, settings)
                if target and target != host:
                    wait = handover_blocker(target, workers, settings)
                    if wait is None:
                        _write(LEASE_FILE, {"host": target, "expires": now + LEASE_TTL,
                                            "since": now, "handed_over_by": host})
                        print(f"cluster: manager lease handed over {host} -> {target}")
                        self.claimed = False
                        return False
                    wait = f"handover to {target} waiting: {wait}"
            _write(LEASE_FILE, {"host": host, "expires": now + LEASE_TTL,
                                "since": lease.get("since", now), "handover_wait": wait, **_beacon()})
            self.claimed = True
            return confirmed
        self.claimed = False
        if lease.get("expires", 0) > now or not _manager_eligible():
            return False
        settings = hostflags.load_settings()
        target = _handover_target(live_workers(), settings)
        if target and target != host:
            return False
        if _preferred_holds_back(host, settings):
            return False
        _write(LEASE_FILE, {"host": host, "expires": now + LEASE_TTL, "since": now, **_beacon()})
        return False


_PROCESS_START = time.monotonic()


def _preferred_holds_back(host, settings):
    """True while a node must not claim a free lease because the preferred manager may well be up.
    live_workers() is empty on a node that has not joined the hub yet (reboot), so _handover_target() cannot see the preferred
    manager; without this a rebooted MANAGER-capable host took the lease and the cluster followed it. Two guards, both only
    for a node that is NOT the preferred manager: (1) no claim in the first LEASE_TTL+TICK s after startup; (2) no claim while the
    preferred manager answers /ping at its pinned or advertised URL (it takes the lease itself). A dead preferred manager
    answers nothing, so failover is unchanged."""
    pm = settings.get("preferred_manager")
    if not pm or hostflags._host_key(pm) == hostflags._host_key(host):
        return False
    if time.monotonic() - _PROCESS_START < LEASE_TTL + TICK:
        return True
    overrides = load_url_overrides()
    k = hostflags._key_in(pm, overrides)
    url = overrides[k] if k else host_url(pm, None, {})[0]
    if not url:
        return False
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url.rstrip("/") + "/api/v1/ping",
                                                           headers=authz.internal_headers()), timeout=2) as r:
            got = json.loads(r.read().decode("utf-8"))["data"]["host"]
    except (OSError, ValueError, KeyError):
        return False
    return hostflags._host_key(got) == hostflags._host_key(pm)


def _apply_safe_roles(req, workers):
    """Put requested role changes into effect while the cluster is busy, except one that takes MANAGER from the manager
    or WORKER from a host with a run in flight; those and NTP/preferred-manager changes wait for idle."""
    cur = hostflags.load_settings(fresh=True)
    mgr = manager_host()
    roles = dict(cur["roles"])
    for h in set(roles) | set(req["roles"]):
        if roles.get(hostflags._key_in(h, roles)) == req["roles"].get(hostflags._key_in(h, req["roles"])):
            continue
        old = hostflags.role_of(h, cur) or "MANAGER+WORKER"   # unmapped peer: its own detect_role, assumed the default
        new = hostflags.role_of(h, req) or "MANAGER+WORKER"
        if mgr and hostflags._host_key(h) == hostflags._host_key(mgr) and "MANAGER" not in new:
            continue
        hb = _find_worker(h, workers)
        if hb is not None and hb.get("state") != "idle" and "WORKER" in old and "WORKER" not in new:
            continue
        roles.pop(hostflags._key_in(h, roles), None)
        mapped = req["roles"].get(hostflags._key_in(h, req["roles"]))
        if mapped:
            roles[h] = mapped
    if roles == cur["roles"]:
        return
    hostflags.save_settings({**cur, "roles": roles})
    print(f"cluster: applied role changes requested by {req.get('requested_by')} on {me()} while busy")
    if all(req[k] == cur[k] for k in ("ntp", "preferred_manager")) and req["roles"] == roles:
        if (hostflags.load_settings_request() or {}).get("rev") == req.get("rev"):
            _remove(hostflags.SETTINGS_REQUEST_FILE)


def apply_pending_settings():
    """Copy the pending role/NTP/preferred-manager request into effect once the cluster is idle; safe role changes go in
    at once. Returns None if applied/nothing pending, else why waiting."""
    req = hostflags.load_settings_request()
    if not req:
        return None
    workers = live_workers()
    idle, why = cluster_idle(workers)
    if not idle:
        _apply_safe_roles(req, workers)
        return why if hostflags.load_settings_request() else None
    req["slots"] = hostflags.load_settings(fresh=True)["slots"]   # set_slots applies at once; a request never reverts it
    hostflags.save_settings(req)
    cur = hostflags.load_settings_request()
    if cur and cur.get("rev") == req.get("rev"):
        _remove(hostflags.SETTINGS_REQUEST_FILE)
    print(f"cluster: applied host settings requested by {req.get('requested_by')} on {me()}")
    return None


def manager_host():
    if HUB.active:
        return me()
    linked = CLIENT.manager_host()   # told by the manager itself on the last sync: no NFS read to go stale
    if linked:
        return linked
    lease = _read(LEASE_FILE) or {}
    if lease.get("host") in _time_err_hosts():
        return None
    return lease.get("host") if lease.get("expires", 0) > time.time() else None


def _last_durations(test_ids):
    """{test_id: last report's total_duration} in one pass over the DB."""
    if not test_ids:
        return {}
    import sqlite3
    from dbhelper import db
    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    try:
        q = ",".join("?" * len(test_ids))
        rows = conn.execute(
            f"SELECT tr.test_id, r.total_duration FROM report r JOIN "
            f"(SELECT test_id, MAX(report_id) AS rid FROM test_result "
            f" WHERE test_id IN ({q}) GROUP BY test_id) tr ON r.id = tr.rid",
            list(test_ids)).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    return {t: d for t, d in rows if d}


def plan(tests, resolve=None, archs=None, hosts=None, load=None, free_first=False,
         avoid_manager=False, avoid_tests=None, platform=None, pinned=False):
    """tests: [(test_id, label, host_flag, slot)]; slot "A"/"B" = that build slot, None = as written. Each goes to one live worker providing its flag, longest first onto the least-loaded host.
    resolve(test_id, slot, platform) -> (build_override, None) | (None, reason): build fixed at preview time.
    archs: arch types (hostflags.ARCH_TYPES keys) a preset limits the batch to; items keep them. hosts: only these hosts. load: {host: seconds} already queued.
    free_first: idle host beats busy priority host (_free_first). avoid_manager / avoid_tests: keep off the manager (_avoid_manager_blocks; CONFIG "avoid_manager": True).
    platform: the A/B build platform the runs need. pinned: `hosts` is a pin by name, so native-only hosts take any run (_native_blocks).
    Returns {"items": [...], "hosts": {...}, "unplaced": [...]}.
    """
    archs = sorted(archs) if archs else None
    workers = {h: hb for h, hb in live_workers().items()
               if _is_worker_hb(hb) and _arch_ok(hb, archs) and (not hosts or h in hosts)}
    est = _last_durations(list({t[0] for t in tests}))
    load = {h: float((load or {}).get(h, 0)) for h in workers}
    pri = hostflags.load_priority()
    items, unplaced = [], []
    order = sorted(tests, key=lambda t: -(est.get(t[0]) or DEFAULT_EST))
    avoid_tests = set(avoid_tests or ())
    if not hostflags.avoid_manager_on():
        avoid_manager, avoid_tests = False, set()
    mgr = manager_host() if (avoid_manager or avoid_tests) else None
    for test_id, label, flag, slot in order:
        secs = est.get(test_id)
        avoid = avoid_manager or test_id in avoid_tests
        eligible = [h for h, hb in workers.items() if _can_run(hb, flag)
                    and (pinned or not _native_blocks(hb, flag, platform, archs))]
        eligible = _unheld(eligible)
        if avoid and mgr:
            # a preference: off the manager when another host can take it, else on the manager
            others = [h for h in eligible if h != mgr]
            if others:
                eligible = others
        builds, why = {}, []
        if slot and resolve:
            for h in list(eligible):
                plat = _worker_platform(workers[h])
                ov, reason = resolve(test_id, slot, plat)
                if ov:
                    builds[h] = (ov, plat)
                else:
                    eligible.remove(h)
                    if reason not in why:
                        why.append(reason)
        if not eligible:
            unplaced.append({"test_id": test_id, "label": label, "flag": flag or None,
                             "slot": slot, "reason": "; ".join(why) or (
                                 (f"needs {flag}; preset allows only {'/'.join(archs)} hosts" if flag
                                  else f"no live {'/'.join(archs)} host") if archs else
                                 (f"no live host {'/'.join(hosts)} provides {flag or 'what it needs'}"
                                  if hosts else f"no live host provides {flag}" if flag else
                                  "no live host"))})
            continue
        host = (_free_first(eligible, load, pri, me()) if free_first else
                min(_prefer_priority(eligible, pri), key=lambda h: (load[h], h)))
        load[host] += secs or DEFAULT_EST
        item = {"test_id": test_id, "label": label, "flag": flag or None,
                "host": host, "est": secs}
        if avoid:
            item["avoid_manager"] = True
        if archs:
            item["host_archs"] = archs
        if slot:
            ov, plat = builds[host]
            # "[A]" -> "[A · QEMU]"
            import buildhelper
            keys = list(ov.get("builds") or {})
            item.update(slot=slot, build_override=ov, build_id=ov["build_id"],
                        build_keys=keys, build_platform=plat,
                        label=label.replace(f"[{slot}]", "[" + buildhelper.slot_text(
                            {"slot": slot, "builds": [{"output_key": k} for k in keys]}) + "]"))
        items.append(item)
    hosts = {}
    for h, hb in sorted(workers.items()):
        mine = [i for i in items if i["host"] == h]
        by_flag = {}
        for i in mine:
            by_flag[i["flag"] or "any"] = by_flag.get(i["flag"] or "any", 0) + 1
        hosts[h] = {"flags": hb.get("flags"), "state": hb.get("state"),
                    "priority": hostflags.is_priority(h, pri), "tests": len(mine), "by_flag": by_flag, "est_seconds": round(load[h]),
                    "unknown_est": sum(1 for i in mine if not i["est"])}
    return {"items": items, "hosts": hosts, "unplaced": unplaced}


_plans = {}   # plan_id -> (created, container, plan): previews waiting for RUN
_plans_lock = threading.Lock()
PLAN_TTL = 900


def save_plan(container, p):
    plan_id = uuid.uuid4().hex[:12]
    with _plans_lock:
        now = time.time()
        for k in [k for k, v in _plans.items() if now - v[0] > PLAN_TTL]:
            del _plans[k]
        _plans[plan_id] = (now, container, p)
    return plan_id


def submit(plan_id, container):
    """Queue a previewed plan exactly as shown. Returns the batch_id."""
    with _plans_lock:
        entry = _plans.pop(plan_id, None)
    if not entry or entry[1] != container:
        raise ValueError("that preview has expired -- run Batch Preview again")
    p = entry[2]
    if not p["items"]:
        raise ValueError("nothing in that preview can run on any live host")
    return _queue(container, p, "dist")


def new_batch_id(container, kind):
    return f"{time.strftime('%Y%m%d_%H%M%S')}_{me()}_{container}_{kind}_{uuid.uuid4().hex[:4]}"


def _queue(container, p, kind, mode=None, batch_id=None, extra=None):
    """extra: more fields for the submit request (a group batch carries its group record). batch_id: pre-made (see new_batch_id)."""
    batch_id = batch_id or new_batch_id(container, kind)
    client_ip, forwarded_for = queuelog.request_origin()
    _file_request(f"submit__{batch_id}.json", {
        "client_ip": client_ip, "forwarded_for": forwarded_for, "actor": authz.actor_summary(),
        "kind": "submit", "batch_kind": kind, "batch_id": batch_id, "container": container,
        "mode": mode, "requested_by": me(), "requested_at": time.time(),
        "items": [{**i, "idx": n} for n, i in enumerate(p["items"])],
        "unplaced": p["unplaced"], **(extra or {})})
    return batch_id


def _file_request(name, payload):
    """Hand a submit/cancel to the manager over HTTP; its endpoint files it on the manager's own mount. Unreachable: file it here as before."""
    if HUB.active or not CLIENT.forward("request", {"name": name, "payload": payload}):
        _write(os.path.join(REQUESTS_DIR, name), payload)


def backlog():
    """Host to seconds of work ahead of a new item: running plus planned, unfinished, shared over its run slots;
    0 while a slot is free, so _free_first counts a host with a free slot as free."""
    workers = live_workers()
    out, count = {}, collections.Counter()
    for h, hb in workers.items():
        count[h] = _hb_used(hb)
        out[h] = DEFAULT_EST * count[h]
    for b in _running_batches():
        for i in b["items"]:
            if i["state"] in ("pending", "assigned"):
                out[i["host"]] = out.get(i["host"], 0.0) + (i.get("est") or DEFAULT_EST)
                count[i["host"]] += 1
    for r in _submit_requests():
        for i in r.get("items") or []:
            out[i["host"]] = out.get(i["host"], 0.0) + (i.get("est") or DEFAULT_EST)
            count[i["host"]] += 1
    for h in out:
        slots = _hb_slots(workers.get(h))
        out[h] = 0.0 if count[h] < slots else out[h] / slots
    return out


def dispatch(container, test_id, label, flag, slot=None, resolve=None, host=None,
             run_options=None, platform=None, avoid_manager=False, manager_only=False,
             archs=None):
    """Queue ONE run through the manager as a one-item batch (kind "run") -> (batch_id, planned host). Raises ValueError if no live host can.
    host: pin (never replanned away). platform: buildhelper platform (fixed build_id). avoid_manager: see _avoid_manager_blocks.
    manager_only: pin follows the lease until the run starts (_Manager.tick). archs: arch type restriction kept by the item.
    """
    hosts = [host] if host else None
    if platform:
        hosts = [h for h, hb in live_workers().items()
                 if _is_worker_hb(hb) and _worker_platform(hb) == platform and (not host or h == host)]
        if not hosts:
            raise ValueError(f"no live {platform} host{' ' + host if host else ''} for that build")
    p = plan([(test_id, label, flag, slot)], resolve=resolve, archs=archs, hosts=hosts,
             load=backlog(), free_first=True, avoid_manager=avoid_manager and not host,
             platform=platform, pinned=bool(host))
    if not p["items"]:
        u = (p["unplaced"] or [{}])[0]
        why = u.get("reason") or f"no live host can run {label}"
        errorlog.log("plan", f"not queued: {why}", test_id=test_id, label=label)
        raise ValueError(why)
    if run_options:
        p["items"][0]["run_options"] = run_options
    if platform:
        p["items"][0]["build_platform"] = platform
    if host:
        p["items"][0]["pinned"] = True
    if manager_only:
        p["items"][0]["manager_only"] = True
    return _queue(container, p, "run"), p["items"][0]["host"]


def dispatch_batch(container, mode, items, host=None, platform=None, avoid_manager=False):
    """Queue a container's Run All / Failed / Tools / A/B as ONE batch (kind "batch"), all items on one host, in order -> (batch_id, host). Raises ValueError if no host can.
    items: [(test_id, run_options, label, host_flag)]. host: pin. Else least-backlogged live worker providing every flag (idle first, priority group first, this host on tie).
    platform: buildhelper platform (A/B builds). avoid_manager: any host but the manager while another worker is up.
    """
    flags = {f for *_, f in items if f}
    mine = me()
    workers = live_workers()
    mgr = manager_host() if avoid_manager and not host and hostflags.avoid_manager_on() else None
    cands = [h for h, hb in workers.items()
             if _is_worker_hb(hb) and all(_can_run(hb, f) for f in flags)
             and (not platform or _worker_platform(hb) == platform)
             and (host or not any(_native_blocks(hb, f, platform) for f in (flags or {None})))
             and (not host or h == host)]
    cands = _unheld(cands)
    if mgr and any(h != mgr for h in cands):
        cands = [h for h in cands if h != mgr]   # preference: manager only if it is the sole candidate
    if not cands:
        need = " + ".join(sorted(flags)) or "a live worker"
        why = (f"no live host{' ' + host if host else ''}"
               f"{' (' + platform + ')' if platform else ''} provides {need}")
        errorlog.log("plan", f"{container} {mode} batch not queued: {why}", label=f"{container} {mode}")
        raise ValueError(why)
    load = backlog()
    chosen = _free_first(cands, load, hostflags.load_priority(), mine)
    est = _last_durations(list({t for t, *_ in items}))
    out = []
    for test_id, opts, label, flag in items:
        i = {"test_id": test_id, "label": label, "flag": flag or None, "host": chosen,
             "est": est.get(test_id), "run_options": opts or None}
        ov = (opts or {}).get("build_override")
        if ov:
            i.update(build_id=ov.get("build_id"), build_keys=list(ov.get("builds") or {}))
        if platform:
            i["build_platform"] = platform
        if host:
            i["pinned"] = True
        out.append(i)
    return _queue(container, {"items": out, "unplaced": []}, "batch", mode=mode), chosen


def take_controls(host):
    """Pop this host's filed run-control requests, oldest first."""
    d = os.path.join(CONTROL_DIR, host)
    out = []
    for name in _json_files(d):
        path = os.path.join(d, name)
        req = _read(path)
        _remove(path)
        if req:
            out.append(req)
    return out


def stop_now(run_id=None, key=None):
    """Stop this host's run at once, no file involved. key = a queued item (batch__idx), run_id = any live run (queued or started on this host's own page). False if neither is the live run."""
    import runhelper
    w = _worker
    for cur in list(w.currents if w else []):
        if key and _item_key(cur["batch_id"], cur["idx"]) == key or run_id and cur.get("run_id") == run_id:
            cur["stopped"] = True
            runhelper.request_stop(cur["run_id"])
            _wake.set()
            return True
    return bool(run_id) and apply_control(run_id, "stop")


def push_stop(host, run_id=None, key=None):
    """Ask <host> over HTTP to stop its run now. True if it acked; False -> caller falls back to the stop/control files (host unreachable or no known URL)."""
    if host == me():
        return stop_now(run_id, key)
    import json as _json
    import urllib.request
    base, _src = host_url(host)
    if not base:
        return False
    req = urllib.request.Request(f"{base}/api/v1/cluster/stop-now",
                                 data=_json.dumps({"run_id": run_id, "key": key}).encode(),
                                 headers=authz.internal_headers({"Content-Type": "application/json"}),
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=PUSH_TIMEOUT) as r:
            return bool(_json.loads(r.read().decode())["data"]["stopped"])
    except (OSError, ValueError, KeyError):
        return False


def apply_control(run_id, command):
    """Apply a pause/resume/stop to this host's live run run_id; a stale request, for an unknown or finished run, is dropped."""
    import runhelper
    import runsession
    s = runsession.sessions.get(run_id) if run_id else None
    if command not in CONTROL_COMMANDS or s is None or s.state == "finished":
        return False
    if command == "stop":
        runhelper.request_stop(run_id)
        return True
    try:
        s.control("resume" if command == "resume" else "pause")
    except runsession.SessionError as e:
        errorlog.log("control", f"{command} on {me()} refused: {e}", run_id=run_id, level="warn")
        return False
    return True


def control(host, run_id, command):
    """Ask <host> to pause/resume/stop its run <run_id>; a request for this host is applied at once. Any host may call."""
    if command not in CONTROL_COMMANDS:
        raise ValueError(f"command must be one of {', '.join(CONTROL_COMMANDS)}")
    if host == me():
        return apply_control(run_id, command)
    if command == "stop" and push_stop(host, run_id=run_id):
        return True
    req = {"run_id": run_id, "command": command, "requested_by": me(), "at": time.time()}
    if HUB.active and HUB.knows(host):
        HUB.put_control(host, req)
    elif HUB.active or not CLIENT.forward("control", {"host": host, "req": req}):
        _write(os.path.join(CONTROL_DIR, host, f"{time.time():.3f}__{uuid.uuid4().hex[:8]}.json"), req)
    return True


def cancel(batch_id, stop_running=False):
    """Drop the batch's not-yet-started items; with stop_running also stop running ones (hosts teardown and report cancelled)."""
    _file_request(f"cancel__{batch_id}.json",
                  {"kind": "cancel", "batch_id": batch_id, "requested_by": me(),
                   "stop_running": bool(stop_running)})
    _wake.set()
    if not stop_running:
        return
    b = _read(os.path.join(BATCHES_DIR, f"{batch_id}.json")) or {}
    running = [i for i in b.get("items", []) if i.get("state") == "running" and i.get("host")]
    threads = [threading.Thread(target=push_stop, args=(i["host"],),
                                kwargs={"key": _item_key(batch_id, i["idx"])}) for i in running]
    for t in threads:
        t.start()
    for t in threads:
        t.join(PUSH_TIMEOUT + 0.5)


def _inbox_put(host, key, item):
    """Queue `item` for `host`: in the hub's memory for a joined node, else its inbox file (old app.py)."""
    if HUB.knows(host):
        HUB.put_item(host, key, item)
    else:
        _write(os.path.join(INBOX_DIR, host, key + ".json"), item)


def _inbox_has(host, key):
    if HUB.knows(host):
        return HUB.has_item(host, key)
    return os.path.exists(os.path.join(INBOX_DIR, host, key + ".json"))


def _inbox_drop(host, key):
    if HUB.knows(host):
        HUB.drop_item(host, key)
    _remove(os.path.join(INBOX_DIR, host, key + ".json"))


def _inbox_count(host):
    if HUB.knows(host):
        return HUB.pending_count(host)
    return len(_json_files(os.path.join(INBOX_DIR, host)))


def _free(host, hb, busy):
    """True if the manager may hand `host` an item now: a live worker with a run slot left after what it runs, what was
    assigned to it and what waits in its inbox or was handed over unconfirmed. busy: _SlotUse, or a set of hosts taken this tick."""
    if not (bool(hb) and _is_worker_hb(hb)) or _held(host):
        return False
    if isinstance(busy, _SlotUse):
        return busy.free(host) > 0
    return host not in busy and hb.get("state") == "idle" and not _inbox_count(host)


class _Manager:
    def __init__(self):
        self.suspect = {}   # item key -> ticks it has looked lost in a row
        self.versions = {}  # host -> (its code_fp, ours) last logged as differing
        self.claim_late = set()   # item keys already logged as waiting past CLAIM_TIMEOUT
        # run_id -> error last logged (once per failing merge)
        self._ingest_logged = {}
        self.qlogged = set()   # (batch_id, idx) already in the queue log

    def tick(self):
        self._requests()
        workers = live_workers()
        batches = _running_batches()
        busy = _SlotUse(workers)
        active = set()   # exclusive key and host, or "*", pairs held by assigned or running items
        for b in batches:
            self._collect(b, workers)
            for i in b["items"]:
                if i["state"] in ("assigned", "running"):
                    busy.add(i["host"])
                    active.update(_excl_hold(_exclusive_keys(i), i["host"]))
        pri = hostflags.load_priority()
        for b in batches:
            if HUB.frozen:
                # switchover draining: record what finished, hand nothing out; the next manager plans the rest
                if b.pop("_dirty", False):
                    _write(os.path.join(BATCHES_DIR, f"{b['batch_id']}.json"), b)
                continue
            changed = self._replan(b, workers)
            if b.get("kind") == "group":
                changed = grouphelper.manage(b, workers, busy) or changed
            for i in b["items"]:
                if i["state"] != "pending" or b.get("kind") == "group":
                    continue
                if b.get("kind") == "batch" and any(x["state"] in ("assigned", "running") for x in b["items"]):
                    break   # a batch runs in order: its next item waits for the one in flight
                keys = _exclusive_keys(i)
                if i.get("manager_only"):
                    mgr = manager_host()
                    if mgr and i["host"] != mgr:
                        if not (workers.get(mgr) and _can_run_item(workers[mgr], i)):
                            continue
                        print(f"cluster: {b['batch_id']} manager-only, moved {i['host']} -> {mgr}")
                        i.update(moved_from=i["host"], host=mgr)
                        changed = True
                steered = b.get("kind") == "run" and _avoid_manager_blocks(i, i["host"], workers)
                if (steered or not _free(i["host"], workers.get(i["host"]), busy)
                        or _excl_clash(keys, i["host"], active)):
                    if (b.get("kind") != "run" or i.get("pinned")):
                        continue
                    idle = [h for h, hb in workers.items()
                            if _free(h, hb, busy) and _can_run_item(hb, i)
                            and not _avoid_manager_blocks(i, h, workers)
                            and not _excl_clash(keys, h, active)]
                    if not idle:
                        continue
                    new = _free_first(idle, {h: float(_hb_used(workers[h]) + busy.n[h]) for h in idle}, pri)
                    print(f"cluster: {b['batch_id']} moved {i['host']} (busy) -> {new} (free slot)")
                    i.update(moved_from=i["host"], host=new)
                try:
                    _inbox_put(i["host"], _item_key(b["batch_id"], i["idx"]),
                               {"batch_id": b["batch_id"], "idx": i["idx"], "test_id": i["test_id"],
                                "build_override": i.get("build_override"),
                                "run_options": i.get("run_options")})
                except OSError as e:
                    errorlog.log("dispatch", f"could not queue it in {i['host']}'s inbox: {e}",
                                 batch_id=b["batch_id"], test_id=i["test_id"], label=i.get("label"),
                                 host=i["host"])
                    continue
                i.update(state="assigned", assigned_at=time.time())
                busy.add(i["host"])
                active.update(_excl_hold(keys, i["host"]))
                changed = True
            for i in b["items"]:
                if i["state"] in FINAL and (b["batch_id"], i["idx"]) not in self.qlogged:
                    self.qlogged.add((b["batch_id"], i["idx"]))
                    queuelog.record_item(b, i)
            if all(i["state"] in FINAL for i in b["items"]):
                b.update(state="done", finished_at=time.time())
                changed = True
            if changed or b.pop("_dirty", False):
                _write(os.path.join(BATCHES_DIR, f"{b['batch_id']}.json"), b)
        for run_id, res in resultstore.ingest_pending(limit=20):
            if isinstance(res, str):
                self._ingest_failed(run_id, res)
            else:
                queuelog.record_report(run_id)
        self._check_versions(workers)
        apply_pending_settings()
        if not HUB.frozen:
            self._holds(workers, batches)

    def _holds(self, workers, batches):
        """Restart holds (hosthold): POST /reload to a held host once it runs nothing, queued or local, and no item is
        assigned to it; clear the hold when it heartbeats from the new process."""
        holds = hosthold.load(fresh=True)
        if not holds:
            return
        now = time.time()
        for host, h in holds.items():
            hb = _find_worker(host, workers)
            if h["mode"] == "reloading":
                if hb and (hb.get("app_started_at") or 0) >= h.get("reload_at", now) - 1:
                    after = h.get("after")
                    if after:
                        hosthold.update(host, mode=after, since=now, restarted_at=now, error=None)
                    else:
                        hosthold.set_hold(host, None)
                    print(f"cluster: {host} restarted; hold {'back to ' + after if after else 'cleared'}")
                elif now - h.get("reload_at", now) > hosthold.RELOAD_TIMEOUT:
                    hosthold.update(host, mode="maintenance", error=f"no heartbeat from a new process "
                                    f"{hosthold.RELOAD_TIMEOUT}s after /reload; left in maintenance")
                    errorlog.log("hold", f"{host} did not come back from /reload; left in maintenance",
                                 level="warn", host=host)
                continue
            if h["mode"] != "restart" or not hb or now < (h.get("retry_at") or 0):
                continue
            name = hb.get("host") or host
            mine = [i for b in batches for i in b["items"]
                    if i["state"] in ("assigned", "running") and hostflags._host_key(i["host"]) == hostflags._host_key(name)]
            if (mine or _hb_used(hb) or hb.get("state") != "idle" or _inbox_count(name)
                    or hb.get("timestamp", 0) < h.get("since", now)):
                continue   # still running or holding something; a heartbeat from before the request proves nothing
            url, src = host_url(name, hb)
            if not url:
                hosthold.update(host, error=f"no URL to send /reload to: {src}", retry_at=now + 30)
                continue
            hosthold.update(host, mode="reloading", reload_at=now, url=url, error=None)
            try:
                authz._host_call(url, "/reload", method="POST")
                print(f"cluster: {name} drained; POST {url}/reload")
            except Exception as e:
                hosthold.update(host, mode="restart", error=f"POST {url}/reload: {type(e).__name__}: {e}",
                                retry_at=now + 30)
                errorlog.log("hold", f"restart of {name}: POST {url}/reload failed: {e}", level="warn", host=name)

    def _ingest_failed(self, run_id, error):
        if self._ingest_logged.get(run_id) == error:
            return
        self._ingest_logged[run_id] = error
        host = (run_id.split("_")[2:3] or [None])[0]   # <date>_<time>_<host>_...
        errorlog.log("ingest", f"merging {run_id} into report.sqlite failed: {error}",
                     run_id=run_id, host=host)

    def _check_versions(self, workers):
        """"version" warning once per change for each live host whose code fingerprint differs from ours, and for ourselves if files changed since start."""
        mine = errorlog.fingerprint()
        for h, hb in workers.items():
            if h == me():
                continue
            fp = hb.get("code_fp")
            if fp == mine:
                self.versions.pop(h, None)
                continue
            if self.versions.get(h) == (fp, mine):
                continue
            self.versions[h] = (fp, mine)
            errorlog.log("version", (f"{h} runs app code {fp}, the manager {me()} runs {mine}: "
                                     f"restart app.py on whichever is stale" if fp else
                                     f"{h} reports no code fingerprint: its app.py predates the check "
                                     f"(stale code) -- restart it"),
                         level="warn", host=h, worker_fp=fp, manager_fp=mine)
        disk = disk_fingerprint()
        if disk and disk != mine and self.versions.get(me()) != (disk, mine):
            self.versions[me()] = (disk, mine)
            errorlog.log("version", f"runner code on disk ({disk}) changed since the manager {me()} "
                         f"started ({mine}): restart app.py on every host",
                         level="warn", disk_fp=disk, manager_fp=mine)

    def _requests(self):
        for name in _json_files(REQUESTS_DIR):
            path = os.path.join(REQUESTS_DIR, name)
            req = _read(path)
            if not req:
                continue
            bpath = os.path.join(BATCHES_DIR, f"{req['batch_id']}.json")
            if req["kind"] == "submit" and not os.path.exists(bpath):
                if req.get("group"):
                    grouphelper.register(req["group"])
                _write(bpath, {
                    "group_id": req["group"]["id"] if req.get("group") else None,
                    "batch_id": req["batch_id"], "container": req["container"],
                    "kind": req.get("batch_kind") or "dist", "mode": req.get("mode"),
                    "state": "running", "created_at": time.time(),
                    "requested_by": req.get("requested_by"), "manager": me(),
                    "requested_at": req.get("requested_at"),
                    "client_ip": req.get("client_ip"), "forwarded_for": req.get("forwarded_for"),
                    "actor": req.get("actor"),
                    "unplaced": req.get("unplaced") or [],
                    "items": [{"tries": 0, **i, "state": "pending"} for i in req["items"]]})
                for u in req.get("unplaced") or []:
                    errorlog.log("plan", f"left out of the batch: {u.get('reason')}",
                                 batch_id=req["batch_id"], test_id=u.get("test_id"),
                                 label=u.get("label"), level="warn")
            elif req["kind"] == "cancel":
                b = _read(bpath)
                if b and b.get("state") == "running":
                    for i in b["items"]:
                        if i["state"] == "pending":
                            i["state"] = "cancelled"
                        elif i["state"] == "assigned":
                            _inbox_drop(i["host"], _item_key(b["batch_id"], i["idx"]))
                            i["state"] = "cancelled"
                        elif i["state"] == "running" and req.get("stop_running"):
                            stop = {"requested_by": req.get("requested_by"), "at": time.time()}
                            key = _item_key(b["batch_id"], i["idx"])
                            if HUB.knows(i["host"]):
                                HUB.put_stop(i["host"], key, stop)
                            else:
                                _write(os.path.join(STOP_DIR, i["host"], key + ".json"), stop)
                    b["cancelled_at"] = time.time()
                    _write(bpath, b)
            _remove(path)

    def _collect(self, b, workers):
        """Fold done records and worker heartbeats into item states."""
        items = {i["idx"]: i for i in b["items"]}
        prefix = b["batch_id"] + "__"
        for host in {i["host"] for i in b["items"]}:
            found = [(k, r) for k, r in HUB.take_done(host, prefix).items()]
            ddir = os.path.join(DONE_DIR, host)
            for name in _json_files(ddir):
                if name.startswith(prefix):
                    found.append((name, _read(os.path.join(ddir, name))))
                    _remove(os.path.join(ddir, name))
            for _name, d in found:
                if d and d["idx"] in items:
                    if d["status"] in ("fail", "error", "lost", "refused") and not d.get("error"):
                        d["error"] = self._reason_for(b, items[d["idx"]], d, host)
                    elif d["status"] in ("fail", "error") and d.get("run_id"):
                        # the worker filed a reason but its own error-log line may be missing (seen on Windows): backfill it
                        if not any(e.get("run_id") == d["run_id"] and e.get("phase") in ("step_fail", "start")
                                   for e in errorlog.read(batch_id=b["batch_id"], limit=0, cleared=True)):
                            errorlog.log("step_fail", d["error"], batch_id=b["batch_id"], run_id=d["run_id"],
                                         test_id=items[d["idx"]].get("test_id"), label=items[d["idx"]].get("label"),
                                         host=host, report=errorlog.report_url(d["run_id"]),
                                         note="logged by the manager: the worker's own error-log line was missing")
                    items[d["idx"]].update(state=d["status"], run_id=d.get("run_id"),
                                           error=d.get("error"), finished_at=d.get("finished_at"),
                                           started_at=d.get("started_at") or items[d["idx"]].get("started_at"))
                    b["_dirty"] = True
        for i in b["items"]:
            if i["state"] not in ("assigned", "running"):
                continue
            key = _item_key(b["batch_id"], i["idx"])
            host = i["host"]
            hb = workers.get(host)
            cur = next((c for c in _hb_items(hb)
                        if c.get("batch_id") == b["batch_id"] and c.get("idx") == i["idx"]), None) or {}
            if cur:
                if i["state"] != "running":
                    i.update(state="running", run_id=cur.get("run_id"), started_at=cur.get("started_at"))
                    b["_dirty"] = True
                self.suspect.pop(key, None)
                continue
            if HUB.in_grace() and not hb:
                continue   # manager just took over: nodes are still rejoining
            if HUB.knows(host):
                # direct from the node over HTTP: no NFS view involved, so judge only on what it reported
                handed = HUB.delivery(host, key)
                if handed is not None:
                    if handed > clusterhub.DELIVER_CONFIRM and HUB.redeliver(host, key):
                        errorlog.log("claim", f"{host} never confirmed {key}; handing it over again",
                                     level="warn", batch_id=b["batch_id"], test_id=i["test_id"], host=host)
                    continue
                waiting = HUB.has_item(host, key)
                if not hb and HUB.silent_for(host) < clusterhub.HOST_LOST:
                    # node silent for a moment, mid-run or busy loading/starting an item it just took -- a mac
                    # loading a group testlist went quiet past the item's confirm and was written off 0.2 s before
                    # its run started, 2026-11-08. It retries every TICK and its next sync settles this
                    continue
                if i["state"] == "assigned" and not waiting and hb and not HUB.in_grace():
                    # neither queued, handed over nor running: the manager restarted and lost its inbox
                    i["state"] = "pending"
                    b["_dirty"] = True
                    continue
            else:
                waiting = os.path.exists(os.path.join(INBOX_DIR, host, key + ".json"))
            if hb and waiting and (not _is_worker_hb(hb) or _held(host)):
                _inbox_drop(host, key)
                i["state"] = "pending"
                b["_dirty"] = True
                continue
            if hb and waiting:
                if (i["state"] == "assigned" and key not in self.claim_late
                        and time.time() - (i.get("assigned_at") or time.time()) > CLAIM_TIMEOUT):
                    self.claim_late.add(key)
                    errorlog.log("timeout", f"waiting {int(time.time() - i['assigned_at'])}s in "
                                 f"{host}'s inbox; the host is live ({hb.get('state')}) but "
                                 f"hasn't taken it", level="warn", batch_id=b["batch_id"],
                                 test_id=i["test_id"], label=i.get("label"), host=host)
                continue
            self.suspect[key] = self.suspect.get(key, 0) + 1
            if self.suspect[key] >= 2:
                self.suspect.pop(key, None)
                _inbox_drop(host, key)
                i["tries"] = i.get("tries", 0) + 1
                i.update(state="cancelled" if b.get("cancelled_at")
                         else "pending" if i["tries"] < 2 else "lost",
                         error=f"lost on {host}")
                errorlog.log("worker_lost", f"lost on {host} ({'host gone' if not hb else 'not queued, running or done there'})"
                             + ("; retrying" if i["state"] == "pending"
                                else "; batch was cancelled" if i["state"] == "cancelled"
                                else "; giving up after 2 tries"),
                             batch_id=b["batch_id"], run_id=i.get("run_id"), test_id=i["test_id"],
                             label=i.get("label"), host=host)
                b["_dirty"] = True

    @staticmethod
    def _reason_for(b, item, d, host):
        """Short reason for a failed item whose done file has none: first FAIL step in its result.json, else nothing to go on."""
        run_id = d.get("run_id")
        found = errorlog.reason_from_report(run_id) if run_id else None
        if found:
            reason, step, output, report = found
            errorlog.log("step_fail", reason, batch_id=b["batch_id"], run_id=run_id,
                         test_id=item.get("test_id"), label=item.get("label"), host=host,
                         step=step, output=output, report=report, note="reason taken by the manager "
                         "from result.json: the worker filed none (stale app.py?)")
            return reason
        reason = (f"{d['status']} on {host} with no reason given and no result.json"
                  f"{' for ' + run_id if run_id else ''} (worker running stale app.py?)")
        errorlog.log("refused" if run_id else "start", reason, batch_id=b["batch_id"], run_id=run_id,
                     test_id=item.get("test_id"), label=item.get("label"), host=host)
        return reason

    def _replan(self, b, workers):
        """Pending items whose host is gone REPLAN_AFTER s, or held, move to the least-loaded capable live host; pinned
        items wait. A "batch" batch moves to one host, so it still runs in order there."""
        changed = False
        pri = hostflags.load_priority()
        moved = {}
        for i in b["items"]:
            if i["state"] != "pending" or i.get("pinned"):
                continue
            hb = workers.get(i["host"])
            if hb and _is_worker_hb(hb) and not _held(i["host"]):
                continue
            if b.get("kind") == "batch" and i["host"] in moved:
                i.update(moved_from=i["host"], host=moved[i["host"]])
                changed = True
                continue
            if not hb and _worker_host_age(i["host"]) < REPLAN_AFTER:
                continue
            eligible = [h for h, hb in workers.items() if _can_run_item(hb, i)
                        and not _avoid_manager_blocks(i, h, workers)]
            if not eligible:
                continue
            eligible = _prefer_priority(eligible, pri)
            load = {h: sum(1 for x in b["items"] if x["host"] == h and x["state"] == "pending")
                    for h in eligible}
            new = min(eligible, key=lambda h: (load[h], h))
            moved[i["host"]] = new
            i.update(moved_from=i["host"], host=new)
            changed = True
        return changed


FP_PROBE_EVERY = 60
_fp_cache = [0.0, None]


def disk_fingerprint():
    """errorlog.current_fingerprint() at most every FP_PROBE_EVERY s."""
    if _fp_cache[1] is None or time.monotonic() - _fp_cache[0] >= FP_PROBE_EVERY:
        _fp_cache[:] = [time.monotonic(), errorlog.current_fingerprint()]
    return _fp_cache[1]


def get_batch(batch_id):
    """One batch by id, or None; id must be a bare file name inside BATCHES_DIR."""
    if not batch_id or os.path.basename(batch_id) != batch_id or batch_id.startswith("."):
        return None
    return _read(os.path.join(BATCHES_DIR, f"{batch_id}.json"))


def get_request(batch_id):
    """The submit request of a batch the manager hasn't picked up yet."""
    if not batch_id or os.path.basename(batch_id) != batch_id or batch_id.startswith("."):
        return None
    return _read(os.path.join(REQUESTS_DIR, f"submit__{batch_id}.json"))


def batch_brief(b, waiting=False):
    """GET /api/v1/batches/<id> body: state ("waiting" until a manager picks it up), counts, items, host(s)."""
    import batchreport
    items = [{k: i.get(k) for k in ("idx", "test_id", "label", "host", "state", "run_id",
                                     "error", "started_at", "finished_at")}
             | ({"state": "waiting"} if waiting else {})
             for i in b.get("items") or []]
    counts = {}
    for i in items:
        counts[i["state"]] = counts.get(i["state"], 0) + 1
    return {"batch_id": b["batch_id"], "queued": True,
            "kind": b.get("batch_kind") if waiting else b.get("kind") or "dist",
            "mode": b.get("mode"), "container": b.get("container"),
            "state": "waiting" if waiting else b.get("state"),
            "requested_by": b.get("requested_by"),
            "hosts": sorted({i["host"] for i in items if i.get("host")}),
            "total": len(items), "counts": counts,
            "done": sum(1 for i in items if i["state"] in FINAL),
            "passed": counts.get("pass", 0),
            "cancelled": bool(b.get("cancelled_at")),
            "items": items, "manager": manager_host(),
            "host_urls": {h: host_url(h)[0] for h in {i["host"] for i in items if i.get("host")}},
            "report_url": batchreport.url_for(b["batch_id"])}


# done batches, cached (never rewritten)
_done_batches = {}


def _batch_doc(name):
    doc = _done_batches.get(name)
    if doc is not None:
        return doc
    doc = _read(os.path.join(BATCHES_DIR, name))
    if doc and doc.get("state") == "done":
        _done_batches[name] = doc
    return doc


def _running_batches():
    return [b for b in (_batch_doc(n) for n in _json_files(BATCHES_DIR))
            if b and b.get("state") == "running"]


def _submit_requests():
    return [r for r in (_read(os.path.join(REQUESTS_DIR, n)) for n in _json_files(REQUESTS_DIR))
            if r and r.get("kind") == "submit"]


def batches_for(container, limit=1, kind="dist"):
    """Batches newest first; kind "dist" omits one-item "run" batches; None keeps both."""
    out = []
    for n in reversed(_json_files(BATCHES_DIR)):
        b = _batch_doc(n)
        if (b and b.get("container") == container
                and (kind is None or (b.get("kind") or "dist") == kind)):
            out.append(b)
            if len(out) >= limit:
                break
    return out


def pending_request(container):
    """A submitted batch the manager hasn't picked up yet (no manager up?)."""
    for r in _submit_requests():
        if r.get("container") == container and (r.get("batch_kind") or "dist") == "dist":
            return r["batch_id"]
    return None


def status(container):
    workers = live_workers()
    batch = (batches_for(container) or [None])[0]
    hosts = {}
    urls = load_url_overrides()
    for h, hb in sorted(workers.items()):
        cur = hb.get("item") or {}
        hosts[h] = {"flags": hb.get("flags"), "state": hb.get("state"), "age": hb.get("age"),
                    "url": host_url(h, hb, urls)[0],
                    "now": (cur.get("test_id") if hb.get("state") == "running"
                            else hb.get("local_test")),
                    "since": cur.get("started_at"),
                    "slots": _hb_slots(hb), "used": _hb_used(hb),
                    "running": [c.get("test_id") for c in _hb_items(hb)],
                    "done": 0, "pass": 0, "fail": 0, "left": 0}
    summary = {}
    if batch:
        for i in batch["items"]:
            h = hosts.setdefault(i["host"], {"flags": None, "state": "offline", "age": None,
                                             "now": None, "since": None,
                                             "done": 0, "pass": 0, "fail": 0, "left": 0})
            summary[i["state"]] = summary.get(i["state"], 0) + 1
            if i["state"] in FINAL:
                h["done"] += 1
                if i["state"] == "pass":
                    h["pass"] += 1
                elif i["state"] != "cancelled":
                    h["fail"] += 1
            else:
                h["left"] += 1
        import batchreport
        batch = {k: batch[k] for k in ("batch_id", "state", "created_at", "finished_at",
                                        "requested_by", "unplaced") if k in batch} | {
            "report_url": batchreport.url_for(batch["batch_id"]),
            "total": len(batch["items"]), "counts": summary,
            "items": [{k: i.get(k) for k in ("idx", "test_id", "label", "host", "state",
                                             "run_id", "error", "flag", "slot", "build_id",
                                             "build_keys")}
                      | {"build_num": _build_num(i.get("build_id"))}
                      for i in batch["items"]]}
    return {"manager": manager_host(), "me": me(), "hosts": hosts, "batch": batch,
            "queued_request": pending_request(container), "now": time.time()}


def activity():
    """Cluster-wide activity: each live host's run (and local batch) plus every queued/running batch item (floating status widget)."""
    now = time.time()
    pri = hostflags.load_priority()
    hosts = []
    urls = load_url_overrides()
    workers = live_workers()
    mgr = manager_host()
    # stale = differs from the manager's code (_Manager._check_versions); no manager: this host's
    ref_fp = (workers.get(mgr) or {}).get("code_fp") if mgr in workers else errorlog.fingerprint()
    for h, hb in sorted(workers.items()):
        cur = hb.get("item") or {}
        hosts.append({"host": h, "state": hb.get("state"), "flags": hb.get("flags"),
                      "url": host_url(h, hb, urls)[0],
                      "priority": hostflags.is_priority(h, pri),
                      "age": hb.get("age"), "live": hb.get("live"),
                      "node_flags": hb.get("node_flags") or [],
                      "roles": hb.get("roles") or ["WORKER"],
                      "code_fp": hb.get("code_fp"),
                      "stale_code": bool(ref_fp) and hb.get("code_fp") != ref_fp,
                      "item": {k: cur.get(k) for k in ("batch_id", "idx", "test_id", "started_at")}
                              if cur else None,
                      "slots": _hb_slots(hb), "used": _hb_used(hb), "hold": hosthold.get(h),
                      "items": [{k: c.get(k) for k in ("batch_id", "idx", "test_id", "run_id", "started_at")}
                                for c in _hb_items(hb)],
                      "lives": hb.get("lives") if isinstance(hb.get("lives"), list)
                               else ([hb["live"]] if hb.get("live") else [])})
    batches = []
    for b in _running_batches():
        counts = {}
        for i in b["items"]:
            counts[i["state"]] = counts.get(i["state"], 0) + 1
        batches.append({
            "batch_id": b["batch_id"], "kind": b.get("kind") or "dist", "mode": b.get("mode"),
            "container": b.get("container"), "requested_by": b.get("requested_by"),
            "created_at": b.get("created_at"), "total": len(b["items"]), "counts": counts,
            "cancelled": bool(b.get("cancelled_at")),
            "items": [{k: i.get(k) for k in ("idx", "test_id", "label", "host", "state",
                                             "started_at", "moved_from", "pinned", "avoid_manager",
                                             "manager_only")}
                      for i in b["items"] if i["state"] not in FINAL]})
    waiting = [{"batch_id": r["batch_id"], "kind": r.get("batch_kind") or "dist",
                "container": r.get("container"), "requested_by": r.get("requested_by"),
                "requested_at": r.get("requested_at"),
                "items": [{k: i.get(k) for k in ("idx", "test_id", "label", "host")}
                          for i in r.get("items") or []]}
               for r in _submit_requests()]
    return {"me": me(), "manager": manager_host(), "hosts": hosts,
            "code_fp": ref_fp, "disk_code_fp": disk_fingerprint(),
            "batches": sorted(batches, key=lambda b: b.get("created_at") or 0),
            "waiting": waiting, "estimates": _runtime_estimates(hosts, batches, waiting), "now": now}


def _runtime_estimates(hosts, batches, waiting):
    """{test_id: {"seconds", "runs"}} for every live, running or queued test with past runs: median of its last 3."""
    ids = {L.get("test_id") for h in hosts for L in h["lives"] if isinstance(L, dict)}
    ids |= {i.get("test_id") for b in batches + waiting for i in b["items"]}
    ids.discard(None)
    try:
        from dbhelper import db
        return {t: e for t in sorted(ids) if (e := db.runtime_estimate(t))}
    except Exception as e:
        print(f"runtime estimate failed on {me()}: {type(e).__name__}: {e}")
        return {}


_started = False
_start_lock = threading.Lock()


def start_thread():
    """Idempotent; called once at app startup, like nodestatus's reporter."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, daemon=True, name="cluster").start()


_wake = threading.Event()   # set to run the next loop pass now instead of after TICK
_worker = None              # this process's _Worker, for stop_now


def _manage(lease, manager):
    held = lease.hold()
    if held and switchover.taking():
        CLIENT.base = None           # stop syncing with the old manager: this process is the hub now
    was = HUB.active
    HUB.set_active(held, {"host": me(), **_beacon()} if held else None)
    if HUB.active != was:
        _lease_changed(HUB.active)
    if held:
        switchover.took()
        manager.tick()
        if switchover.handing() and HUB.frozen:
            if switchover.hand_over(lease):   # the frozen pass above folded in every acked done record
                _lease_changed(False)


def _lease_changed(active):
    """State a manager caches in memory is reread from cluster/ when the lease comes or goes: groups, services."""
    import services
    for name, fn in (("groups", grouphelper.on_lease), ("services", services.on_lease)):
        try:
            fn(active)
        except Exception as e:
            print(f"cluster: {name} on lease {'gained' if active else 'lost'} failed: {type(e).__name__}: {e}")


def _loop():
    global _worker
    worker, lease, manager = _Worker(), _Lease(), _Manager()
    _worker = worker
    last_err = {}
    while True:
        invalidate_live_workers()
        for name, fn in (("worker", worker.tick),
                         ("manager", lambda: _manage(lease, manager)),
                         ("settings", lambda: manager_host() is None and apply_pending_settings())):
            try:
                fn()
                last_err.pop(name, None)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if last_err.get(name) != msg:
                    print(f"cluster {name} tick failed on {me()}: {msg}")
                    errorlog.log("tick", f"cluster {name} tick failed on {me()}: {msg}")
                    last_err[name] = msg
        _wake.wait(TICK)
        _wake.clear()


def _build_num(build_id):
    """Per-container number of a build id (the id is internal; users see #num)."""
    if not build_id:
        return None
    import buildhelper
    b = buildhelper.get_build(build_id)
    return b["num"] if b else None
