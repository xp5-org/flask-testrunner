"""RELEASE node agent -- NOT a full testrunner node.

A release node deploys, starts, stops and launches instances of a release bundle on a host
Stdlib only, Python 3.8+

    python3 releasenode.py --manager 192.168.1.8 [--port 8090] [--home DIR] [--token T]

--manager takes a host, host:port or a full URL; http and port 8085 are assumed when left out.

What it does
  * heartbeats to  <manager>/api/v1/release-nodes/heartbeat  every 5 s: full_node=false, role=RELEASE, url, platform,
    bundles, assets and instances with their health, restarts and faults
  * follows the manager: the heartbeat reply names the host that manages the cluster now.  After a manager switchover the
    agent checks that host answers /api/v1/ping as itself, heartbeats there from then on and keeps it in <home>/manager.json,
    so a restart with the same --manager starts at the new manager.  After FOLLOW_FAILS failed heartbeats in a row it tries
    the next manager it knows, --manager included.
  * serves its own small API, below, that the manager proxies for the UI, scripts and cluster services
  * supervises instances: restart policy, health probe, and a fault record with a crash log for each crash
  * keeps state under --home, default ~/ne0k-release-node: bundles/<id>/ unzipped, assets/<key>/ single files,
    instances/<iid>/run.log and crash-<n>.log

API, all JSON, prefix /api/v1/release-node
  GET  /                      info: banner, platform, bundles, assets, instances
  GET  /bundles               POST {url, sha256, filename?, label?, exe?}  download + verify + unzip
  DELETE /bundles/<id>        refused while an instance uses it
  GET  /assets                POST {url, sha256 or md5, filename}  fetch one file in the background, resumable;
                              GET shows progress.  DELETE /assets/<key>, refused while a running instance uses it
  GET  /instances             POST {bundle, args?, name?, env?, count?, restart?, max_restarts?, health?, service?}
  POST /instances/<iid>/stop  POST /instances/<iid>/restart  DELETE /instances/<iid>
  GET  /instances/<iid>/log?tail=N&file=run|crash-<n>    GET /instances/<iid>/faults

Instance options
  restart       "no", the default; "on-failure": a crash or a failed health check starts it again; "always": any exit
  max_restarts  restarts allowed within one hour before the instance is left crashed, default 5
  health        {url, interval_s: 10, timeout_s: 5, start_period_s: 600, fail_after: 3}: an HTTP GET that must answer
                2xx.  Until the first good answer and within start_period_s the instance is "starting"; after that
                fail_after misses in a row kill it, which counts as a crash
  args          a list, never a shell; {bundle} is the bundle's files dir, {asset:<key or filename>} an asset's path,
                {instance} the instance dir

Safety: downloads are only accepted from the manager's host; instances run only the bundle's own executable with an
argument list, never a shell; an optional shared token, --token or RELEASE_NODE_TOKEN, gates every request.
"""

import argparse
import hashlib
import json
import os
import platform as _platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 5
BANNER = "RELEASE NODE - not a full node: runs release bundles only, never test items"
HEARTBEAT_S = 5
FOLLOW_FAILS = 6        # failed heartbeats in a row before trying the next known manager
SUPERVISE_S = 2
MANAGER_PORT = 8085     # the port the manager's runner is published on when --manager names only a host
FAULTS_KEPT = 20        # fault records per instance
CRASH_LOGS_KEPT = 10    # crash-<n>.log files per instance
CRASH_LOG_BYTES = 2 << 20
RUN_LOG_ROTATE = 64 << 20
_SAFE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_SAFE_FILE = re.compile(r"[A-Za-z0-9._+-]{1,160}")
_ARG_REF = re.compile(r"\{(bundle|instance|asset:[^}]+)\}")


def host_platform():
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("freebsd"):
        return "freebsd"
    return "linux"


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class ReleaseError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


class Agent:
    def __init__(self, home, manager, port, token=""):
        self.home = os.path.abspath(home)
        self.manager_arg = _manager_url(manager)
        self.manager = self.manager_arg
        self.manager_file = os.path.join(self.home, "manager.json")
        self.known = [self.manager_arg] if self.manager_arg else []   # managers to fall back on, newest first
        saved = _read_json(self.manager_file) if self.manager_arg else None
        if saved and saved.get("arg") == self.manager_arg and saved.get("followed"):
            self.manager = saved["followed"]
            self.known = list(dict.fromkeys([saved["followed"]] + list(saved.get("known") or []) + self.known))
        self.port = port
        self.token = token
        self.host = socket.gethostname()
        self.bundles_dir = os.path.join(self.home, "bundles")
        self.assets_dir = os.path.join(self.home, "assets")
        self.inst_dir = os.path.join(self.home, "instances")
        self.state_file = os.path.join(self.home, "instances.json")
        self.lock = threading.RLock()
        self.deploy_lock = threading.Lock()     # one unzip at a time; downloads run in parallel
        self.procs = {}          # iid -> Popen, only ones this process started
        self.insts = {}          # iid -> record
        self.downloads = {}      # asset key -> progress record while it downloads or after it failed
        self.last_hb = None      # (time, error or None)
        for d in (self.bundles_dir, self.assets_dir, self.inst_dir):
            os.makedirs(d, exist_ok=True)
        self._load()

    # ---- state ----
    def _load(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                self.insts = json.load(f)
        except (OSError, ValueError):
            self.insts = {}
        for rec in self.insts.values():     # survived an agent restart: re-adopt by pid
            rec["alive"] = _pid_alive(rec.get("pid"))
            if not rec["alive"] and rec.get("state") in ("running", "stopping"):
                rec["state"] = "exited"
            if rec.get("state") == "backoff":
                rec["next_start"] = 0       # the supervisor starts it on its first pass

    def _save(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.insts, f, indent=1)
        os.replace(tmp, self.state_file)

    def _exit_status(self, iid, rec):
        """(alive, exit code or None) of a running instance."""
        p = self.procs.get(iid)
        if p is not None:
            rc = p.poll()
            return rc is None, rc
        return _pid_alive(rec.get("pid")), None

    def _refresh(self):
        with self.lock:
            for iid, rec in list(self.insts.items()):
                if rec.get("state") != "running":
                    continue
                alive, rc = self._exit_status(iid, rec)
                if not alive:
                    self._on_exit(iid, rec, rc)
            self._save()

    # ---- bundles ----
    def bundles(self):
        out = []
        for bid in sorted(os.listdir(self.bundles_dir)):
            meta = _read_json(os.path.join(self.bundles_dir, bid, "bundle.json"))
            if meta:
                out.append(meta)
        return out

    def _check_url(self, url):
        if self.manager:
            if urllib.parse.urlparse(url).netloc != urllib.parse.urlparse(self.manager).netloc:
                raise ReleaseError("download URL must be on the manager host", 403)
        elif not url.startswith("file:"):
            raise ReleaseError("no manager configured: only file: URLs allowed", 403)

    def deploy(self, url, sha256="", filename="", label="", exe=""):
        self._check_url(url)
        exe = _clean_rel(exe) if exe else ""
        tmpzip = os.path.join(self.home, f"download.{os.urandom(4).hex()}.tmp.zip")   # two deploys may overlap
        h = hashlib.sha256()
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(tmpzip, "wb") as f:
                for chunk in iter(lambda: r.read(1 << 20), b""):
                    h.update(chunk)
                    f.write(chunk)
        except BaseException:
            if os.path.exists(tmpzip):
                os.remove(tmpzip)
            raise
        digest = h.hexdigest()
        if sha256 and digest != sha256.lower():
            os.remove(tmpzip)
            raise ReleaseError(f"sha256 mismatch: got {digest[:12]}, wanted {sha256[:12]}", 422)
        bid = digest[:12]
        with self.deploy_lock:
            return self._unpack(tmpzip, bid, digest, url, filename, label, exe)

    def _unpack(self, tmpzip, bid, digest, url, filename, label, exe):
        dest = os.path.join(self.bundles_dir, bid)
        meta_path = os.path.join(dest, "bundle.json")
        if os.path.isfile(meta_path):
            os.remove(tmpzip)
            meta = _read_json(meta_path)
            if exe and meta.get("exe") != exe and os.path.isfile(os.path.join(dest, "files", exe)):
                meta["exe"] = exe
                _write_json(meta_path, meta)
            return meta
        shutil.rmtree(dest, ignore_errors=True)
        _extract(tmpzip, os.path.join(dest, "files"))
        os.remove(tmpzip)
        found = _find_exe(os.path.join(dest, "files"), exe)
        if not found:
            shutil.rmtree(dest, ignore_errors=True)
            raise ReleaseError(f"zip has no {exe or 'ne0k-modem or xp5-studio'} executable", 422)
        meta = {"id": bid, "sha256": digest, "filename": filename or os.path.basename(url),
                "label": label, "exe": found, "platform": host_platform(), "deployed": time.time()}
        _write_json(meta_path, meta)
        return meta

    def remove_bundle(self, bid):
        self._check_id(bid)
        self._refresh()
        if any(r["bundle"] == bid and r["state"] in ("running", "backoff") for r in self.insts.values()):
            raise ReleaseError("an instance of this bundle is running", 409)
        shutil.rmtree(os.path.join(self.bundles_dir, bid), ignore_errors=True)

    # ---- assets: single large files such as model weights, fetched once and kept by content hash ----
    def assets(self):
        out = []
        for key in sorted(os.listdir(self.assets_dir)):
            meta = _read_json(os.path.join(self.assets_dir, key, "asset.json"))
            if meta:
                out.append(dict(meta, state="ready"))
        with self.lock:
            ready = {a["key"] for a in out}
            out += [dict(d) for k, d in self.downloads.items() if k not in ready]
        return out

    def _asset(self, ref):
        """Ready asset by key, key prefix or filename."""
        for a in self.assets():
            if a.get("state") == "ready" and (a["key"] == ref or a["key"].startswith(ref) or a["filename"] == ref):
                return a
        return None

    def fetch_asset(self, url, filename, sha256="", md5=""):
        self._check_url(url)
        want = (sha256 or md5 or "").lower()
        if not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", want):
            raise ReleaseError("sha256 or md5 is required: an asset is kept and resumed by its hash", 400)
        if not isinstance(filename, str) or not _SAFE_FILE.fullmatch(filename):
            raise ReleaseError("bad filename", 400)
        key = want[:16]
        dest = os.path.join(self.assets_dir, key)
        meta = _read_json(os.path.join(dest, "asset.json"))
        if meta:
            return dict(meta, state="ready")
        with self.lock:
            cur = self.downloads.get(key)
            if cur and cur["state"] == "downloading":
                return dict(cur)
            rec = {"key": key, "filename": filename, "url": url, "state": "downloading", "bytes": 0, "total": None,
                   "started": time.time(), "error": None}
            self.downloads[key] = rec
        threading.Thread(target=self._download_asset, args=(rec, dest, sha256.lower(), md5.lower()),
                         daemon=True).start()
        return dict(rec)

    def _download_asset(self, rec, dest, sha256, md5):
        os.makedirs(dest, exist_ok=True)
        part = os.path.join(dest, rec["filename"] + ".part")
        try:
            for attempt in range(8):
                try:
                    if self._download_range(rec, part):
                        break
                except (OSError, urllib.error.URLError) as e:
                    rec["error"] = f"attempt {attempt + 1}: {e}"
                    time.sleep(min(60, 5 * (attempt + 1)))
            else:
                raise ReleaseError(f"download kept failing: {rec['error']}")
            rec["state"] = "verifying"
            got_md5, got_sha = _hash_file(part)
            if (sha256 and got_sha != sha256) or (md5 and got_md5 != md5):
                os.remove(part)
                raise ReleaseError(f"hash mismatch: md5 {got_md5[:12]} sha256 {got_sha[:12]}")
            path = os.path.join(dest, rec["filename"])
            os.replace(part, path)
            _write_json(os.path.join(dest, "asset.json"), {
                "key": rec["key"], "filename": rec["filename"], "path": path, "size": os.path.getsize(path),
                "md5": got_md5, "sha256": got_sha, "url": rec["url"], "fetched": time.time()})
            with self.lock:
                self.downloads.pop(rec["key"], None)
        except Exception as e:
            rec.update(state="failed", error=str(e))

    def _download_range(self, rec, part):
        """One resumable pass; True when the whole file is on disk."""
        have = os.path.getsize(part) if os.path.exists(part) else 0
        req = urllib.request.Request(rec["url"], headers={"Range": f"bytes={have}-"} if have else {})
        try:
            r = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as e:
            if e.code == 416:       # already complete
                rec["bytes"] = rec["total"] = have
                return True
            raise
        with r:
            if have and r.status != 206:
                have = 0            # server ignored the range: start over
            length = int(r.headers.get("Content-Length") or 0)
            rec["total"] = have + length if length else None
            if rec["total"]:
                free = shutil.disk_usage(os.path.dirname(part)).free
                if rec["total"] - have > free:
                    raise ReleaseError(f"needs {(rec['total'] - have) >> 20} MiB, {free >> 20} MiB free")
            with open(part, "ab" if have else "wb") as f:
                rec["bytes"] = have
                for chunk in iter(lambda: r.read(4 << 20), b""):
                    f.write(chunk)
                    rec["bytes"] += len(chunk)
        return rec["total"] is None or rec["bytes"] >= rec["total"]

    def remove_asset(self, key):
        self._check_id(key)
        a = self._asset(key)
        if not a:
            raise ReleaseError("no such asset", 404)
        self._refresh()
        if any(a["path"] in " ".join(r.get("argv") or []) for r in self.insts.values()
               if r["state"] in ("running", "backoff")):
            raise ReleaseError("a running instance uses this asset", 409)
        shutil.rmtree(os.path.join(self.assets_dir, a["key"]), ignore_errors=True)

    # ---- instances ----
    def launch(self, bundle, args=None, name="", env=None, count=1, restart="no", max_restarts=5, health=None,
               service=""):
        meta = _read_json(os.path.join(self.bundles_dir, self._check_id(bundle), "bundle.json"))
        if not meta:
            raise ReleaseError(f"bundle {bundle} is not deployed", 404)
        if restart not in ("no", "on-failure", "always"):
            raise ReleaseError("restart is no, on-failure or always", 400)
        if health is not None and (not isinstance(health, dict) or not str(health.get("url", "")).startswith("http")):
            raise ReleaseError("health needs an http url", 400)
        args = [str(a) for a in (args or ["gui"])]
        count = max(1, min(int(count or 1), 16))
        policy = {"restart": restart, "max_restarts": max(0, int(max_restarts)), "health": health or None,
                  "service": str(service or "")}
        made = []
        for n in range(count):
            iid = f"i{int(time.time() * 1000) % 10**9}{n}"
            made.append(self._start(iid, meta, args, name or f"{bundle[:6]}-{iid}", env or {}, policy))
        return made

    def _expand(self, arg, meta, wd):
        def sub(m):
            ref = m.group(1)
            if ref == "bundle":
                return os.path.join(self.bundles_dir, meta["id"], "files")
            if ref == "instance":
                return wd
            a = self._asset(ref.split(":", 1)[1])
            if not a:
                raise ReleaseError(f"asset {ref.split(':', 1)[1]} is not on this node yet", 409)
            return a["path"]
        return _ARG_REF.sub(sub, arg)

    def _start(self, iid, meta, args, name, env, policy, carry=None):
        wd = os.path.join(self.inst_dir, iid)
        os.makedirs(wd, exist_ok=True)
        argv = [self._expand(a, meta, wd) for a in args]
        e = dict(os.environ)
        e.update({str(k): str(v) for k, v in env.items()})
        if host_platform() == "linux" and not e.get("DISPLAY") and not e.get("WAYLAND_DISPLAY"):
            e.setdefault("QT_QPA_PLATFORM", "offscreen")     # headless node: GUI runs, nobody sees it
        exe = os.path.join(self.bundles_dir, meta["id"], "files", meta["exe"])
        log_path = os.path.join(wd, "run.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > RUN_LOG_ROTATE:
            os.replace(log_path, log_path + ".1")
        log = open(log_path, "ab")
        log.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} {meta['exe']} {' '.join(argv)}\n".encode())
        log.flush()
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        p = subprocess.Popen([exe] + argv, cwd=wd, env=e, stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, **kw)
        log.close()
        rec = {"id": iid, "name": name, "bundle": meta["id"], "args": args, "argv": argv, "env": env, "pid": p.pid,
               "state": "running", "alive": True, "started": time.time(), "log": log_path,
               "restart": policy.get("restart", "no"), "max_restarts": policy.get("max_restarts", 5),
               "health": policy.get("health"), "service": policy.get("service", ""),
               "health_state": "starting" if policy.get("health") else None, "health_fails": 0,
               "health_ok_at": None, "health_detail": "", "exit_code": None,
               "restarts": 0, "restart_times": [], "faults": [], "fault_seq": 0}
        for k in ("restarts", "restart_times", "faults", "fault_seq"):
            if carry and k in carry:
                rec[k] = carry[k]
        with self.lock:
            self.procs[iid] = p
            self.insts[iid] = rec
            self._save()
        return rec

    @staticmethod
    def _policy(rec):
        return {k: rec.get(k) for k in ("restart", "max_restarts", "health", "service")}

    def _on_exit(self, iid, rec, rc, kind="exit", detail=""):
        """The instance died while it should run: record a fault with a crash log, then restart or leave it."""
        now = time.time()
        uptime = now - rec.get("started", now)
        rec.update(alive=False, exit_code=rc, ended=now)
        self.procs.pop(iid, None)
        crashed = kind != "exit" or rc != 0
        if crashed:
            rec["fault_seq"] = rec.get("fault_seq", 0) + 1
            crash = f"crash-{rec['fault_seq']}.log"
            wd = os.path.join(self.inst_dir, iid)
            tail = ""
            try:
                with open(os.path.join(wd, "run.log"), "rb") as f:
                    f.seek(max(0, os.path.getsize(f.name) - CRASH_LOG_BYTES))
                    data = f.read()
                with open(os.path.join(wd, crash), "wb") as f:
                    f.write(data)
                tail = b"\n".join(data.splitlines()[-40:]).decode("utf-8", "replace")[-4000:]
                old = os.path.join(wd, f"crash-{rec['fault_seq'] - CRASH_LOGS_KEPT}.log")
                if os.path.exists(old):
                    os.remove(old)
            except OSError:
                crash = None
            rec.setdefault("faults", []).append({
                "seq": rec["fault_seq"], "at": now, "kind": kind, "exit_code": rc, "uptime_s": round(uptime, 1),
                "detail": detail or (f"exit code {rc}" if rc is not None else "process vanished"),
                "log": crash, "tail": tail})
            rec["faults"] = rec["faults"][-FAULTS_KEPT:]
        policy = rec.get("restart") or "no"
        if policy == "always" or (policy == "on-failure" and crashed):
            recent = [t for t in rec.get("restart_times", []) if now - t < 3600]
            if len(recent) >= int(rec.get("max_restarts", 5)):
                rec.update(state="crashed", next_start=None,
                           give_up=f"{len(recent)} restarts within the hour, max_restarts {rec.get('max_restarts')}")
            else:
                rec.update(state="backoff", next_start=now + min(60, 2 ** len(recent)))
        else:
            rec["state"] = "crashed" if crashed else "exited"
        self._save()

    def supervise_once(self):
        now = time.time()
        with self.lock:
            items = list(self.insts.items())
        for iid, rec in items:
            with self.lock:
                st = rec.get("state")
                if st == "running":
                    alive, rc = self._exit_status(iid, rec)
                    if not alive:
                        self._on_exit(iid, rec, rc)
                        continue
                elif st == "backoff" and now >= (rec.get("next_start") or 0):
                    self._respawn(iid, rec)
                    continue
                else:
                    continue
            self._probe(iid, rec, now)

    def _respawn(self, iid, rec):
        meta = _read_json(os.path.join(self.bundles_dir, rec["bundle"], "bundle.json"))
        carry = dict(rec, restarts=rec.get("restarts", 0) + 1,
                     restart_times=[t for t in rec.get("restart_times", []) if time.time() - t < 3600] + [time.time()])
        try:
            if not meta:
                raise ReleaseError("bundle was removed")
            self._start(iid, meta, rec["args"], rec["name"], rec.get("env") or {}, self._policy(rec), carry)
        except Exception as e:
            rec.update(state="crashed", give_up=f"restart failed: {e}")
            self._save()

    def _probe(self, iid, rec, now):
        h = rec.get("health")
        if not h or now - (rec.get("health_at") or 0) < float(h.get("interval_s", 10)):
            return
        rec["health_at"] = now
        ok, why = _http_ok(h["url"], float(h.get("timeout_s", 5)))
        with self.lock:
            if rec.get("state") != "running":
                return
            if ok:
                rec.update(health_state="ok", health_ok_at=now, health_fails=0, health_detail="")
                return
            grace = not rec.get("health_ok_at") and now - rec["started"] < float(h.get("start_period_s", 600))
            if grace:
                rec.update(health_state="starting", health_detail=why)
                return
            rec["health_fails"] = rec.get("health_fails", 0) + 1
            rec.update(health_state="failing", health_detail=why)
            if rec["health_fails"] < int(h.get("fail_after", 3)):
                return
            rec["state"] = "stopping"
        _terminate(rec["pid"], 8)
        with self.lock:
            self._on_exit(iid, rec, None, kind="health",
                          detail=f"health check failed {rec['health_fails']} times: {why}")

    def supervise_loop(self):
        while True:
            try:
                self.supervise_once()
            except Exception as e:      # never let one bad record stop supervision
                print(f"supervisor: {type(e).__name__}: {e}", flush=True)
            time.sleep(SUPERVISE_S)

    def stop(self, iid, wait=8):
        self._check_id(iid)
        with self.lock:
            rec = self.insts.get(iid)
            if not rec:
                raise ReleaseError("no such instance", 404)
            was = rec["state"]
            if was == "running":
                rec["state"] = "stopping"       # the supervisor leaves a stopping instance alone
        pid = rec.get("pid")
        if was == "running" and pid:
            _terminate(pid, wait)
        with self.lock:
            p = self.procs.pop(iid, None)
            if p is not None:
                rec["exit_code"] = p.poll()
            if was in ("running", "backoff", "stopping"):
                rec.update(state="stopped", alive=False, ended=time.time(), next_start=None)
            elif was in ("exited", "crashed"):
                rec["state"] = "stopped"
            self._save()
        return rec

    def restart(self, iid):
        rec = self.stop(iid)
        meta = _read_json(os.path.join(self.bundles_dir, rec["bundle"], "bundle.json"))
        if not meta:
            raise ReleaseError("bundle was removed", 404)
        return self._start(iid, meta, rec["args"], rec["name"], rec.get("env") or {}, self._policy(rec),
                           dict(rec, restart_times=[]))

    def delete(self, iid):
        self._check_id(iid)
        self._refresh()
        rec = self.insts.get(iid)
        if not rec:
            raise ReleaseError("no such instance", 404)
        if rec["state"] in ("running", "backoff", "stopping"):
            raise ReleaseError("stop it first", 409)
        with self.lock:
            self.insts.pop(iid, None)
            self.procs.pop(iid, None)
            self._save()
        shutil.rmtree(os.path.join(self.inst_dir, iid), ignore_errors=True)

    def log(self, iid, tail=200, name="run"):
        self._check_id(iid)
        if not re.fullmatch(r"run|run\.log\.1|crash-\d+", name or "run"):
            raise ReleaseError("file is run or crash-<n>", 400)
        fn = name if name.endswith(".1") else f"{name}.log"
        try:
            with open(os.path.join(self.inst_dir, iid, fn), "rb") as f:
                f.seek(max(0, os.path.getsize(f.name) - (8 << 20)))
                return b"".join(f.readlines()[-tail:]).decode("utf-8", "replace")
        except OSError:
            raise ReleaseError("no log", 404)

    def faults(self, iid):
        self._check_id(iid)
        rec = self.insts.get(iid)
        if not rec:
            raise ReleaseError("no such instance", 404)
        return rec.get("faults") or []

    @staticmethod
    def _check_id(x):
        if not isinstance(x, str) or not _SAFE.fullmatch(x):
            raise ReleaseError("bad id", 400)
        return x

    # ---- info / heartbeat ----
    def _brief(self, rec):
        """An instance for the heartbeat: the last few faults only."""
        out = dict(rec)
        out.pop("restart_times", None)
        out["faults"] = (rec.get("faults") or [])[-3:]
        return out

    def info(self):
        self._refresh()
        with self.lock:
            insts = [self._brief(r) for r in self.insts.values()]
        return {"role": "RELEASE", "full_node": False, "banner": BANNER, "version": VERSION,
                "host": self.host, "platform": host_platform(), "os": _platform.platform(),
                "python": sys.version.split()[0], "url": f"http://{_lan_ip()}:{self.port}",
                "manager_url": self.manager, "home": self.home, "timestamp": time.time(),
                "manager_arg": self.manager_arg,
                "capabilities": ["deploy", "start", "stop", "restart", "launch", "list", "log", "assets",
                                 "supervise", "health", "faults", "follow_manager"],
                "bundles": self.bundles(), "assets": self.assets(), "instances": insts}

    def heartbeat_loop(self):
        fails = 0
        while True:
            err = None
            try:
                req = urllib.request.Request(
                    f"{self.manager}/api/v1/release-nodes/heartbeat", data=json.dumps(self.info()).encode(),
                    headers={"Content-Type": "application/json", "X-Release-Token": self.token}, method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    reply = (json.loads(r.read() or b"{}") or {}).get("data") or {}
                fails = 0
                self._follow(reply)
            except Exception as e:      # manager down / restarting: keep trying forever
                err = str(e)
                fails += 1
                if fails >= FOLLOW_FAILS and len(self.known) > 1:
                    i = self.known.index(self.manager) if self.manager in self.known else -1
                    nxt = self.known[(i + 1) % len(self.known)]
                    print(f"manager {self.manager} unreachable for {fails} heartbeats; trying {nxt}", flush=True)
                    self.manager, fails = nxt, 0
            self.last_hb = (time.time(), err)
            time.sleep(HEARTBEAT_S)

    def _follow(self, reply):
        """The heartbeat reply names the current manager; move there once it answers /api/v1/ping as that host."""
        new = _manager_url(reply.get("manager_url") or "")
        if not new or new == self.manager or not reply.get("manager"):
            return
        try:
            with urllib.request.urlopen(f"{new}/api/v1/ping", timeout=5) as r:
                host = (json.loads(r.read()).get("data") or {}).get("host")
        except Exception as e:
            print(f"manager moved to {reply['manager']} at {new}, but it does not answer: {e}", flush=True)
            return
        if str(host).split(".")[0].lower() != str(reply["manager"]).split(".")[0].lower():
            print(f"manager moved to {reply['manager']}, but {new} answers as {host}; staying on {self.manager}", flush=True)
            return
        print(f"manager moved: {self.manager} -> {new} ({host})", flush=True)
        self.manager = new
        self.known = list(dict.fromkeys([new] + self.known))[:5]
        try:
            _write_json(self.manager_file, {"arg": self.manager_arg, "followed": new, "known": self.known,
                                            "at": time.time(), "host": host})
        except OSError as e:
            print(f"could not save {self.manager_file}: {e}", flush=True)


def _manager_url(manager):
    """--manager as a base URL: http:// when no scheme is given, MANAGER_PORT when no port is given."""
    m = (manager or "").strip().rstrip("/")
    if not m:
        return ""
    if "://" not in m:
        m = "http://" + m
    u = urllib.parse.urlparse(m)
    if u.port is None:
        m = f"{u.scheme}://{u.hostname}:{MANAGER_PORT}{u.path}"
    return m


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _hash_file(path):
    m, s = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            m.update(chunk)
            s.update(chunk)
    return m.hexdigest(), s.hexdigest()


def _http_ok(url, timeout):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 300, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _clean_rel(p):
    """A relative path inside a bundle, or an error."""
    p = str(p).replace("\\", "/").strip("/")
    if not p or p.startswith("../") or "/../" in p or re.match(r"^[A-Za-z]:", p):
        raise ReleaseError("exe must be a relative path inside the bundle", 400)
    return p.replace("/", os.sep)


def _pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie we have not reaped still answers kill(0)
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def _terminate(pid, wait):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True)
        end = time.time() + wait
        while time.time() < end and _pid_alive(pid):
            time.sleep(0.3)
        if _pid_alive(pid):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.time() + (wait if sig == signal.SIGTERM else 2)
        while time.time() < end:
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)      # reap if it is our child
                if done:
                    return
            except ChildProcessError:
                if not _pid_alive(pid):
                    return
            time.sleep(0.2)


def _extract(zpath, dest):
    os.makedirs(dest, exist_ok=True)
    root = os.path.realpath(dest)
    with zipfile.ZipFile(zpath) as z:
        for zi in z.infolist():
            target = os.path.realpath(os.path.join(dest, zi.filename))
            if not target.startswith(root + os.sep) and target != root:
                raise ReleaseError("zip path escapes the bundle dir", 422)
            z.extract(zi, dest)
            mode = zi.external_attr >> 16
            if mode and not zi.is_dir() and os.name != "nt":
                os.chmod(target, mode & 0o777 | 0o200)


def _find_exe(files_dir, exe=""):
    """The bundle's executable, relative to files_dir: `exe` when the deploy names it, else ne0k-modem first, then
    xp5-studio, the 86box_remote_monitor release zips; xp5-studio.command on macOS execs the .app."""
    if exe:
        if os.path.isfile(os.path.join(files_dir, exe)):
            wants, exact = [exe], True
        else:
            wants, exact = [os.path.basename(exe)], False
    else:
        exact = False
        wants = ["ne0k-modem.exe", "xp5-studio.exe"] if os.name == "nt" else ["ne0k-modem", "xp5-studio.command", "xp5-studio"]
    for want in wants:
        hits = [os.path.join(files_dir, want)] if exact else [
            os.path.join(d, want) for d, _dirs, names in os.walk(files_dir) if want in names]
        for p in hits:
            if os.path.isfile(p):
                if os.name != "nt":
                    os.chmod(p, os.stat(p).st_mode | 0o111)
                return os.path.relpath(p, files_dir)
    return None


# ---------------------------------------------------------------- HTTP
PREFIX = "/api/v1/release-node"


def make_handler(agent):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, method):
            try:
                if agent.token and self.headers.get("X-Release-Token", "") != agent.token:
                    return self._send(401, {"error": {"code": "unauthorized", "message": "bad token"}})
                u = urllib.parse.urlparse(self.path)
                if not u.path.startswith(PREFIX):
                    return self._send(404, {"error": {"code": "not_found", "message": u.path}})
                parts = [p for p in u.path[len(PREFIX):].split("/") if p]
                q = urllib.parse.parse_qs(u.query)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                self._send(200, {"data": self._route(method, parts, q, body)})
            except ReleaseError as e:
                self._send(e.status, {"error": {"code": "release_node", "message": str(e)}})
            except Exception as e:
                self._send(500, {"error": {"code": "internal", "message": f"{type(e).__name__}: {e}"}})

        def _route(self, m, p, q, b):
            if not p and m == "GET":
                return agent.info()
            if p == ["bundles"]:
                if m == "GET":
                    return agent.bundles()
                if m == "POST":
                    return agent.deploy(b.get("url", ""), b.get("sha256", ""), b.get("filename", ""),
                                        b.get("label", ""), b.get("exe", ""))
            if len(p) == 2 and p[0] == "bundles" and m == "DELETE":
                agent.remove_bundle(p[1])
                return {"removed": p[1]}
            if p == ["assets"]:
                if m == "GET":
                    return agent.assets()
                if m == "POST":
                    return agent.fetch_asset(b.get("url", ""), b.get("filename", ""), b.get("sha256", ""),
                                             b.get("md5", ""))
            if len(p) == 2 and p[0] == "assets" and m == "DELETE":
                agent.remove_asset(p[1])
                return {"removed": p[1]}
            if p == ["instances"]:
                if m == "GET":
                    agent._refresh()
                    return list(agent.insts.values())
                if m == "POST":
                    return agent.launch(b.get("bundle", ""), b.get("args"), b.get("name", ""), b.get("env"),
                                        b.get("count", 1), b.get("restart", "no"), b.get("max_restarts", 5),
                                        b.get("health"), b.get("service", ""))
            if len(p) >= 2 and p[0] == "instances":
                iid = p[1]
                if len(p) == 3 and p[2] == "stop" and m == "POST":
                    return agent.stop(iid)
                if len(p) == 3 and p[2] == "restart" and m == "POST":
                    return agent.restart(iid)
                if len(p) == 3 and p[2] == "log" and m == "GET":
                    return {"log": agent.log(iid, int((q.get("tail") or ["200"])[0]), (q.get("file") or ["run"])[0])}
                if len(p) == 3 and p[2] == "faults" and m == "GET":
                    return agent.faults(iid)
                if len(p) == 2 and m == "DELETE":
                    agent.delete(iid)
                    return {"removed": iid}
            raise ReleaseError("unknown route", 404)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_DELETE(self):
            self._handle("DELETE")

    return H


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--manager", default=os.environ.get("RELEASE_NODE_MANAGER", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("RELEASE_NODE_PORT", "8090")))
    ap.add_argument("--home", default=os.environ.get("RELEASE_NODE_HOME", os.path.join(os.path.expanduser("~"), "ne0k-release-node")))
    ap.add_argument("--token", default=os.environ.get("RELEASE_NODE_TOKEN", ""))
    a = ap.parse_args(argv)
    agent = Agent(a.home, a.manager, a.port, a.token)
    threading.Thread(target=agent.supervise_loop, daemon=True).start()
    if agent.manager:
        threading.Thread(target=agent.heartbeat_loop, daemon=True).start()
    print(f"{BANNER}\nhost={agent.host} platform={host_platform()} port={a.port} home={agent.home} manager={agent.manager or '(none)'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(agent)).serve_forever()


if __name__ == "__main__":
    main()
