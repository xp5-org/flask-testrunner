"""Mock cluster nodes for load checks: N threads, each a real clusterhub.Client joining the manager and syncing every TICK.

Each mock sends a heartbeat copied from a live idle worker, renamed mock-NN, with roles ["MOCK"] and ready false, so the
planner never hands it a run. Like a real worker it takes the registry snapshot when the sync reply names a new
registry_rev, and with --workers-every it asks /cluster/hub/workers as a page served on that node would.
Stop with Ctrl-C or SIGTERM; mocks then stop syncing and the manager drops them after WORKER_STALE seconds.

    /opt/venv/bin/python3 /testrunnerapp/selftests/mock_nodes.py --count 20 --seconds 300
"""

import argparse
import copy
import gzip
import json
import os
import random
import signal
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "helpers"))

import authz          # noqa: E402
import clusterhub     # noqa: E402

LEASE_FILE = os.path.join(os.path.dirname(HERE), "cluster", "manager.json")
STOP = threading.Event()
STATS = {"sync": 0, "sync_fail": 0, "join": 0, "not_joined": 0, "snapshot": 0, "snapshot_bytes": 0, "workers": 0}
STATS_LOCK = threading.Lock()


def bump(k, n=1):
    with STATS_LOCK:
        STATS[k] += n


def read_lease():
    try:
        with open(LEASE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def template_hb(base):
    """An idle real worker's heartbeat from the manager, as the shape every mock sends."""
    req = urllib.request.Request(f"{base}/api/v1/cluster/hub/workers", headers=authz.internal_headers())
    with urllib.request.urlopen(req, timeout=10) as r:
        workers = json.loads(r.read().decode("utf-8"))["data"]["workers"]
    idle = [hb for h, hb in workers.items() if hb.get("state") == "idle" and not h.startswith("mock-")]
    if not idle:
        idle = list(workers.values())
    hb = copy.deepcopy(min(idle, key=lambda hb: len(json.dumps(hb))))
    for k in ("age", "node_flags", "via", "worker_timestamp"):
        hb.pop(k, None)
    return hb


class MockNode(threading.Thread):
    def __init__(self, n, hb, workers_every):
        super().__init__(daemon=True, name=f"mock-{n:02d}")
        self.host = f"mock-{n:02d}"
        self.hb = dict(hb, host=self.host, ip=f"10.99.0.{n}", roles=["MOCK"], role="MOCK", state="idle",
                       item=None, items=[], live=None, lives=[], used=0, api_candidates=[f"http://10.99.0.{n}:8080"],
                       app_started_at=time.time())
        self.client = clusterhub.Client()
        self.workers_every = workers_every
        self.rev = None
        self.joined = False

    def headers(self, extra=None):
        h = authz.internal_headers(extra)
        h["X-Runner-Host"] = self.host
        return h

    def run(self):
        next_workers = time.monotonic() + random.uniform(0, self.workers_every or 1)
        while not STOP.is_set():
            t0 = time.monotonic()
            self.hb["timestamp"] = time.time()
            was = self.client.base
            reply = self.client.sync(self.hb, read_lease, False, False)
            if self.client.base and not was:
                bump("join")
            if reply is None:
                bump("sync_fail" if was else "not_joined")
            else:
                bump("sync")
                rev = self.client.registry_rev
                if rev and rev != self.rev:
                    self.take_snapshot()
                    self.rev = rev
            if self.workers_every and self.client.base and time.monotonic() >= next_workers:
                next_workers = time.monotonic() + self.workers_every
                self.client.invalidate()
                if self.client.fetch_workers(0) is not None:
                    bump("workers")
            STOP.wait(max(0.0, clusterhub.TICK - (time.monotonic() - t0)))

    def take_snapshot(self):
        req = urllib.request.Request(self.client.base.rstrip("/") + "/api/v1/registry/snapshot",
                                     headers=self.headers({"Accept-Encoding": "gzip"}))
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    gzip.decompress(raw)
            bump("snapshot")
            bump("snapshot_bytes", len(raw))
        except OSError as e:
            print(f"{self.host}: snapshot: {e}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--seconds", type=int, default=300, help="0 = until stopped")
    ap.add_argument("--workers-every", type=float, default=0, help="seconds between /cluster/hub/workers reads per mock")
    a = ap.parse_args()
    lease = read_lease()
    base = next(iter(clusterhub.CLIENT._candidates(lease)), None)
    if not base:
        sys.exit("no manager in the lease file")
    hb = template_hb(base)
    # every urllib call the Client makes goes through authz.internal_headers: tag it with the calling mock's name
    real = authz.internal_headers

    def tagged(headers=None):
        out = real(headers)
        name = threading.current_thread().name
        if name.startswith("mock-"):
            out["X-Runner-Host"] = name
        return out
    authz.internal_headers = tagged
    clusterhub.authz.internal_headers = tagged
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    nodes = [MockNode(i + 1, hb, a.workers_every) for i in range(a.count)]
    print(f"{a.count} mocks -> {base}, heartbeat {len(json.dumps(nodes[0].hb))} bytes, tick {clusterhub.TICK}s", flush=True)
    for n in nodes:
        n.start()
    end = time.monotonic() + a.seconds if a.seconds else None
    try:
        while not STOP.is_set() and (end is None or time.monotonic() < end):
            STOP.wait(30)
            with STATS_LOCK:
                print(f"{time.strftime('%H:%M:%S')} {dict(STATS)} joined {sum(1 for n in nodes if n.client.base)}",
                      flush=True)
    except KeyboardInterrupt:
        pass
    STOP.set()
    for n in nodes:
        n.join(timeout=10)
    print("stopped", dict(STATS), flush=True)


if __name__ == "__main__":
    main()
