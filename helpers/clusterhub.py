"""Manager-hub transport: the manager is the only writer of cluster state, nodes talk to it over HTTP, not through NFS files.

Why: a node with a laggy NFS client (Windows, macOS) wrote heartbeats / done files that the manager and other nodes then read stale, so a
live item looked "not queued, running or done there" and was marked worker_lost during heavy writes. Nothing here depends on a peer's
NFS view being current.

Flow:
  manager   writes its beacon (host, api_candidates, epoch, server_time) into the lease file cluster/manager.json (clusterhelper._Lease)
  node      at startup (no API connection yet) reads the beacon ONCE, checks its clock against server_time, POSTs /cluster/hub/join;
            from then on one POST /cluster/hub/sync per TICK carrying its heartbeat and any finished-item records; the reply carries the
            next item, stop requests and run controls. A lost connection retries with backoff + jitter and re-reads the beacon only
            after SYNC_FAILS misses in a row (manager moved or restarted).
  manager   keeps workers, inbox, done, stop and control state in memory (class Hub); batches/*.json stays the on-disk queue snapshot.

A node whose manager predates this (join answers 404) falls back to the old file protocol; the manager still reads file heartbeats of
hosts that have not joined. Results (reports/, results_pending/) stay on NFS: they are written once and read much later.
Load: one sync per node per TICK (100 nodes = ~33 req/s); queue depth costs nothing per request (only the next item is handed over).
"""

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request

import authz
import hostflags

TICK = 3
WORKER_STALE = 20        # no sync for this long = host not available (same meaning as the old file heartbeat)
CLOCK_TOL = 10           # heartbeat clock this far off the manager's = TIME_ERR
TIME_ERR = "TIME_ERR"
DELIVER_CONFIRM = 4 * TICK   # handed-over item not seen in the node's heartbeat by now = reply was lost, hand it over again
HOST_LOST = 60           # node silent this long mid-run = its item is lost (HTTP retries every TICK, so this is ~20 missed syncs)
MANAGER_GRACE = 30       # after becoming manager, nodes get this long to rejoin before anything is judged lost
SYNC_TIMEOUT = 8
SYNC_FAILS = 3           # consecutive failed syncs before the node re-reads the beacon
MAX_BACKOFF = 30
SHARED_TTL = 2           # manager re-reads the settings and host map files at most this often for sync replies
REGISTRY_REV = None      # test_runner.registry_rev, set at its import: revision of the manager's testlist registry
ITEM_DIGEST = None       # test_runner.testlist_digest: hash of an item's testlist files, attached when it is handed over

_SAFE = re.compile(r"[A-Za-z0-9._-]+")
REQUEST_FILE = re.compile(r"(submit|cancel)__[A-Za-z0-9._-]+\.json")


def safe(name, what):
    """Names become dict keys and path components: refuse anything that could leave cluster/."""
    if not isinstance(name, str) or not _SAFE.fullmatch(name) or name.startswith(".."):
        raise ValueError(f"bad {what}: {name!r}")
    return name


# ---------------------------------------------------------------- manager side

class Hub:
    """In-memory cluster state of whichever process holds the lease. Every method is thread-safe (Flask threads + the cluster loop)."""

    def __init__(self):
        self.lock = threading.RLock()
        self.epoch = os.urandom(4).hex()
        self.active = False
        self.active_since = None     # monotonic() of the pass that confirmed the lease
        self.workers = {}            # host -> {"hb", "mono"}
        self.queue = {}              # host -> {key: item}  "run this", not yet handed over
        self.delivered = {}          # (host, key) -> [item, monotonic() handed over]  until the node's heartbeat shows it
        self.done = {}               # host -> {key: record}
        self.stops = {}              # host -> {key: payload}
        self.controls = {}           # host -> [request]
        self.beacon = {}             # what the lease file says about us (set by the lease)
        self.frozen = False          # switchover draining: no item handed out, no done record acked
        self.moved_to = None         # after a switchover: {"host", "api_candidates"} every sync reply points nodes at
        self.shared_cache = [0.0, None]

    def shared(self):
        """Settings and host map every sync reply carries, so nodes never read those files (hostflags.set_pushed)."""
        if self.shared_cache[1] is None or time.monotonic() - self.shared_cache[0] >= SHARED_TTL:
            rev = None
            if REGISTRY_REV is not None:
                try:
                    rev = REGISTRY_REV()
                except Exception as e:
                    print(f"cluster hub: registry_rev failed: {type(e).__name__}: {e}")
            self.shared_cache[:] = [time.monotonic(), {"settings": hostflags.load_settings(fresh=True),
                                                       "host_map": hostflags.load_host_map(fresh=True),
                                                       "registry_rev": rev}]
        return self.shared_cache[1]

    # -- lease

    def set_active(self, active, beacon=None, moved_to=None):
        with self.lock:
            if active and not self.active:
                self.active_since = time.monotonic()
                self.epoch = os.urandom(4).hex()
                self.moved_to = None
            if not active and self.active:
                self.queue.clear()
                self.delivered.clear()
                self.frozen = False
            if moved_to:
                self.moved_to = moved_to
            self.active = bool(active)
            if beacon:
                self.beacon = beacon

    def freeze(self, on):
        with self.lock:
            self.frozen = bool(on)

    def in_grace(self):
        return self.active_since is not None and time.monotonic() - self.active_since < MANAGER_GRACE

    # -- node calls

    def join(self, body):
        host = safe(body.get("host"), "host")
        now = time.time()
        with self.lock:
            if not self.active:
                return {"active": False}
            sent = body.get("sent_at")
            skew = round(sent - now, 1) if isinstance(sent, (int, float)) else None
            first = host not in self.workers
            self.workers.setdefault(host, {"hb": None, "mono": time.monotonic()})["mono"] = time.monotonic()
            return {"active": True, "epoch": self.epoch, "manager": self.beacon.get("host"), "server_time": now,
                    "clock_skew": skew, "tick": TICK, "first_join": first}

    def sync(self, body):
        """One node round trip: file its heartbeat + done records, hand back stop/controls/next item.
        A handed-over item carries testlist_digest, hashed now and outside the lock; the node checks it before step 0."""
        out = self._sync(body)
        item = out.get("item")
        if item and ITEM_DIGEST is not None and item.get("test_id"):
            try:
                digest = ITEM_DIGEST(item["test_id"])
            except Exception as e:
                digest = None
                print(f"cluster hub: testlist digest for {item['test_id']} failed: {type(e).__name__}: {e}")
            if digest:
                out["item"] = dict(item, testlist_digest=digest)
        return out

    def _sync(self, body):
        host = safe(body.get("host"), "host")
        hb = body.get("hb")
        if not isinstance(hb, dict) or hb.get("timestamp") is None:
            raise ValueError("sync needs hb with a timestamp")
        now = time.time()
        shared = self.shared() if self.active else None
        with self.lock:
            if not self.active:
                return {"active": False, "manager": (self.moved_to or self.beacon).get("host"), "moved_to": self.moved_to}
            if body.get("epoch") not in (None, self.epoch) and host not in self.workers:
                return {"active": True, "rejoin": True, "epoch": self.epoch}
            acked = []
            for key, record in ({} if self.frozen else body.get("done") or {}).items():
                self.done.setdefault(host, {})[safe(key, "key")] = record
                self.delivered.pop((host, key), None)
                self.queue.get(host, {}).pop(key, None)      # a redelivered copy must not run it twice
                acked.append(key)
            hb = dict(hb)
            hb["host"] = host
            hb["worker_timestamp"] = hb["timestamp"]
            age = now - hb["timestamp"]
            hb["age"] = round(age, 1)
            hb["node_flags"] = [TIME_ERR] if abs(age) > CLOCK_TOL else []
            hb["timestamp"] = now
            hb["via"] = "hub"
            self.workers[host] = {"hb": hb, "mono": time.monotonic()}
            running = hb.get("items") if isinstance(hb.get("items"), list) else [hb.get("item")]
            for cur in running:
                if not cur or cur.get("batch_id") is None:
                    continue
                # the node runs it: confirmed.  Drop a copy redeliver queued meanwhile too: the node only skips the
                # items it runs NOW, so a copy handed over after it finished would run the item a second time
                key = f"{cur['batch_id']}__{cur['idx']:04d}"
                self.delivered.pop((host, key), None)
                self.queue.get(host, {}).pop(key, None)
            out = {"active": True, "epoch": self.epoch, "server_time": now, "done_ack": acked,
                   "manager": self.beacon.get("host"), "item": None,
                   "stops": list((self.stops.pop(host, None) or {}).keys()),
                   "controls": self.controls.pop(host, None) or [],
                   "shared": shared}
            if body.get("ready") and not self.frozen:
                q = self.queue.get(host)
                if q:
                    key = sorted(q)[0]
                    item = q.pop(key)
                    self.delivered[(host, key)] = [item, time.monotonic()]
                    out["item"] = item
            return out

    # -- views for the manager's own logic

    def knows(self, host):
        return host in self.workers

    def live(self, stale=WORKER_STALE):
        """{host: heartbeat} of hosts that synced within `stale` seconds (a wrong-clock host is listed with TIME_ERR)."""
        mono = time.monotonic()
        with self.lock:
            return {h: dict(w["hb"]) for h, w in self.workers.items()
                    if w["hb"] and mono - w["mono"] <= stale}

    def silent_for(self, host):
        with self.lock:
            w = self.workers.get(host)
            return float("inf") if not w else time.monotonic() - w["mono"]

    def put_item(self, host, key, item):
        with self.lock:
            self.queue.setdefault(host, {})[key] = item

    def has_item(self, host, key):
        with self.lock:
            return key in self.queue.get(host, {})

    def drop_item(self, host, key):
        with self.lock:
            self.queue.get(host, {}).pop(key, None)
            self.delivered.pop((host, key), None)

    def pending_count(self, host):
        """Items handed to / waiting for `host` that its heartbeat does not show yet."""
        with self.lock:
            return len(self.queue.get(host, {})) + sum(1 for h, _k in self.delivered if h == host)

    def delivery(self, host, key):
        """Seconds since the item was handed over and is still unconfirmed, else None."""
        with self.lock:
            d = self.delivered.get((host, key))
            return None if d is None else time.monotonic() - d[1]

    def redeliver(self, host, key):
        """The reply that carried this item was lost: queue it again (the node ignores an item it already runs)."""
        with self.lock:
            d = self.delivered.pop((host, key), None)
            if d:
                self.queue.setdefault(host, {})[key] = d[0]
            return bool(d)

    def take_done(self, host, prefix):
        with self.lock:
            d = self.done.get(host) or {}
            mine = {k: d.pop(k) for k in [k for k in d if k.startswith(prefix)]}
            return mine

    def put_stop(self, host, key, payload):
        with self.lock:
            self.stops.setdefault(host, {})[key] = payload

    def put_control(self, host, req):
        with self.lock:
            self.controls.setdefault(host, []).append(req)

    def summary(self):
        with self.lock:
            return {"epoch": self.epoch, "active": self.active,
                    "workers": {h: round(time.monotonic() - w["mono"], 1) for h, w in self.workers.items()},
                    "queued": {h: len(q) for h, q in self.queue.items() if q},
                    "delivered": len(self.delivered), "done": {h: len(d) for h, d in self.done.items() if d},
                    "grace": self.in_grace(), "frozen": self.frozen, "moved_to": self.moved_to}


HUB = Hub()


# ---------------------------------------------------------------- node side

class Client:
    """A node's connection to the manager. Used from the cluster loop thread only (live_workers() fetch aside, which has its own lock)."""

    def __init__(self):
        self.base = None            # manager API base URL once joined
        self.manager = None
        self.epoch = None
        self.fails = 0
        self.next_try = 0.0         # monotonic(): no join/sync attempt before
        self.legacy_until = 0.0     # monotonic(): manager answered 404 to join -> use files until then
        self.last_ok = 0.0
        self.pending_done = {}      # key -> record, resent every sync until the manager acks
        self.first = True
        self.logged = None
        self.live_cache = [0.0, None]
        self.live_lock = threading.Lock()
        self.redirect = None        # (lease-like dict, monotonic() deadline): join here instead of reading the lease file
        self.registry_rev = None    # manager's testlist registry revision from the last sync (test_runner._fed_reload)

    # -- helpers

    def _post(self, base, path, payload, timeout=SYNC_TIMEOUT):
        req = urllib.request.Request(f"{base}/api/v1/cluster/hub/{path}",
                                     data=json.dumps(payload, default=str).encode("utf-8"),
                                     headers=authz.internal_headers({"Content-Type": "application/json"}),
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))["data"]
        except urllib.error.HTTPError as e:
            raise OSError(f"{base} {path}: HTTP {e.code}") from e
        except (urllib.error.URLError, ValueError, KeyError) as e:
            raise OSError(f"{base} {path}: {e}") from e

    def _backoff(self):
        self.fails += 1
        delay = min(MAX_BACKOFF, TICK * 2 ** min(self.fails - 1, 4)) + random.uniform(0, TICK)
        self.next_try = time.monotonic() + delay

    def manager_host(self):
        """Manager name from the last good sync (fresh), else None."""
        return self.manager if self.base and time.monotonic() - self.last_ok <= 3 * TICK else None

    def legacy(self):
        return time.monotonic() < self.legacy_until

    def _note(self, msg):
        if self.logged != msg:
            self.logged = msg
            print(f"cluster hub: {msg}")

    # -- join

    def _candidates(self, lease):
        out = []
        for u in [lease.get("public_url")] + list(lease.get("api_candidates") or []):
            if u and u not in out:
                out.append(u)
        return out

    def _join(self, hb, lease):
        """Read the beacon once, check the clocks, find a URL the manager answers on."""
        now = time.time()
        if not lease.get("host") or lease.get("expires", 0) <= now:
            self._note("no manager holds the lease yet")
            self._backoff()
            return False
        drift = lease.get("server_time")
        if isinstance(drift, (int, float)) and abs(drift - now) > CLOCK_TOL and now - drift < 5 * 60:
            # the beacon is rewritten every TICK; a read that old is a stale NFS view, not proof of a wrong clock
            self._note(f"clock differs from the manager's by {now - drift:+.0f}s (beacon); joining anyway, the manager flags TIME_ERR")
        err = None
        for base in self._candidates(lease):
            try:
                got = self._post(base, "join", {"host": hb["host"], "sent_at": time.time()}, timeout=5)
            except OSError as e:
                if "HTTP 404" in str(e):
                    self.legacy_until = time.monotonic() + 60
                    self._note(f"{lease['host']} predates the hub API; using the cluster/ files")
                    return False
                err = e
                continue
            if not got.get("active"):
                err = OSError(f"{base} is not the manager")
                continue
            self.base, self.manager, self.epoch = base, got.get("manager") or lease["host"], got["epoch"]
            self.fails, self.last_ok, self.redirect = 0, time.monotonic(), None
            self._note(f"joined manager {self.manager} at {base} (epoch {self.epoch}, skew {got.get('clock_skew')}s)")
            return True
        self._note(f"cannot reach manager {lease.get('host')}: {err}")
        self._backoff()
        return False

    # -- per-tick

    def sync(self, hb, lease_reader, ready, controls):
        """Returns the manager's reply dict, or None (not joined / unreachable / legacy). Local manager: in-process."""
        if HUB.active:
            return self._local(hb, ready)
        if self.legacy() or time.monotonic() < self.next_try:
            return None
        if self.first:
            self.first = False
            self.next_try = time.monotonic() + random.uniform(0, TICK)   # smear 100 nodes starting at once
            if self.next_try > time.monotonic():
                return None
        if not self.base:
            if not self._join(hb, self._redirected() or lease_reader() or {}):
                return None
        body = {"host": hb["host"], "hb": hb, "ready": ready, "controls": controls,
                "epoch": self.epoch, "done": dict(self.pending_done)}
        try:
            reply = self._post(self.base, "sync", body)
        except OSError as e:
            self._note(f"sync failed: {e}")
            self._backoff()
            if self.fails >= SYNC_FAILS:
                self.base = None    # re-read the beacon: the manager moved or restarted
            return None
        if not reply.get("active") or reply.get("rejoin"):
            mv = reply.get("moved_to")
            if isinstance(mv, dict) and mv.get("host"):
                # manager switchover: the old manager names the new one, no lease file read on a laggy mount
                # the old manager stays last in the list: after a rolled-back switchover it is the manager again
                self.redirect = ({"host": mv["host"], "api_candidates": list(mv.get("api_candidates") or []) + [self.base]},
                                 time.monotonic() + 90)
                self._note(f"manager moved to {mv['host']}; joining it")
            self.base = None
            self.fails = 0
            self.next_try = time.monotonic() + random.uniform(0, TICK)
            return None
        self.fails, self.last_ok = 0, time.monotonic()
        self.manager, self.epoch = reply.get("manager") or self.manager, reply.get("epoch") or self.epoch
        for k in reply.get("done_ack") or []:
            self.pending_done.pop(k, None)
        hostflags.set_pushed(reply.get("shared"))
        shared = reply.get("shared")
        self.registry_rev = shared.get("registry_rev") if isinstance(shared, dict) else None
        return reply

    def _redirected(self):
        """The switchover target as a lease, while the redirect is fresh."""
        if self.redirect and time.monotonic() < self.redirect[1]:
            return dict(self.redirect[0], expires=time.time() + 60)
        self.redirect = None
        return None

    def _local(self, hb, ready):
        self.base, self.manager, self.epoch = None, HUB.beacon.get("host"), HUB.epoch
        body = {"host": hb["host"], "hb": hb, "ready": ready, "done": dict(self.pending_done)}
        reply = HUB.sync(body)
        for k in reply.get("done_ack") or []:
            self.pending_done.pop(k, None)
        self.last_ok = time.monotonic()
        return reply

    def forward(self, path, payload):
        """POST to the manager from a non-manager (submit/cancel/control). True if the manager took it; False -> caller writes the file."""
        if not self.base or HUB.active:
            return False
        try:
            return bool(self._post(self.base, path, payload, timeout=5).get("ok"))
        except OSError:
            return False

    def fetch_workers(self, ttl):
        """{host: heartbeat} from the manager (cached ttl s), or None when it can't be asked."""
        if not self.base:
            return None
        with self.live_lock:
            if self.live_cache[1] is not None and time.monotonic() - self.live_cache[0] < ttl:
                return self.live_cache[1]
            try:
                req = urllib.request.Request(f"{self.base}/api/v1/cluster/hub/workers", headers=authz.internal_headers())
                with urllib.request.urlopen(req, timeout=5) as r:
                    data = json.loads(r.read().decode("utf-8"))["data"]
                if not data.get("active"):
                    return None
                self.live_cache[:] = [time.monotonic(), data["workers"]]
                return data["workers"]
            except (OSError, ValueError, KeyError):
                return None

    def invalidate(self):
        with self.live_lock:
            self.live_cache[1] = None


CLIENT = Client()
