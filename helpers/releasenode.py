"""RELEASE node agent -- NOT a full testrunner node.

A release node deploys, starts, stops and launches instances of a release bundle (the ne0k-modem-<plat>.zip
that the css-ofdm-audiomodem BUILD testlists produce) on a Mac / Linux / Windows machine that has none of the
testrunner machinery: no emulators, no test queue, no NFS share, no builds.  It never receives test items; the
manager's scheduler does not know it exists (it is not in cluster/workers, roles are ["RELEASE"] only).

The 86box-rmm-xp5-studio zips of 86box_remote_monitor deploy the same way; their executable is
xp5-studio.command on macOS and xp5-studio elsewhere.

Stdlib only, Python 3.8+, one file: copy it to the node and run

    python3 releasenode.py --manager http://192.168.1.8:8085 [--port 8090] [--home DIR] [--token T]

What it does
  * heartbeats to  <manager>/api/v1/release-nodes/heartbeat  every 5 s (full_node=false, role=RELEASE, url, platform)
  * serves its own small API (below) that the manager proxies for the UI / scripts
  * keeps state under --home (default ~/ne0k-release-node): bundles/<id>/ (unzipped), instances/<iid>/run.log

API (all JSON, prefix /api/v1/release-node)
  GET  /                      info (banner, platform, bundles, instances)
  GET  /bundles               POST {url, sha256, filename?, label?}  download + verify + unzip
  DELETE /bundles/<id>        refused while an instance uses it
  GET  /instances             POST {bundle, args?, name?, env?, count?}  launch (count = N new instances)
  POST /instances/<iid>/stop  POST /instances/<iid>/restart  DELETE /instances/<iid>  GET /instances/<iid>/log?tail=N

Safety: downloads are only accepted from the manager's host; instances run only the bundle's own ne0k-modem
executable with an argument list (never a shell); an optional shared token (--token / RELEASE_NODE_TOKEN) gates
every request.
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
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 2
BANNER = "RELEASE NODE - not a full node: runs release bundles only, never test items"
HEARTBEAT_S = 5
_SAFE = re.compile(r"[A-Za-z0-9._-]{1,80}")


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
        self.manager = manager.rstrip("/") if manager else ""
        self.port = port
        self.token = token
        self.host = socket.gethostname()
        self.bundles_dir = os.path.join(self.home, "bundles")
        self.inst_dir = os.path.join(self.home, "instances")
        self.state_file = os.path.join(self.home, "instances.json")
        self.lock = threading.RLock()
        self.procs = {}          # iid -> Popen (only ones this process started)
        self.insts = {}          # iid -> record
        self.last_hb = None      # (time, error or None)
        for d in (self.bundles_dir, self.inst_dir):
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
            if not rec["alive"] and rec.get("state") == "running":
                rec["state"] = "exited"

    def _save(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.insts, f, indent=1)
        os.replace(tmp, self.state_file)

    def _refresh(self):
        with self.lock:
            for iid, rec in self.insts.items():
                p = self.procs.get(iid)
                if p is not None:
                    rc = p.poll()
                    if rc is not None and rec["state"] == "running":
                        rec.update(state="exited", exit_code=rc, ended=time.time(), alive=False)
                elif rec["state"] == "running" and not _pid_alive(rec.get("pid")):
                    rec.update(state="exited", ended=time.time(), alive=False)
            self._save()

    # ---- bundles ----
    def bundles(self):
        out = []
        for bid in sorted(os.listdir(self.bundles_dir)):
            meta = _read_json(os.path.join(self.bundles_dir, bid, "bundle.json"))
            if meta:
                out.append(meta)
        return out

    def deploy(self, url, sha256="", filename="", label=""):
        if self.manager:
            if urllib.parse.urlparse(url).netloc != urllib.parse.urlparse(self.manager).netloc:
                raise ReleaseError("bundle URL must be on the manager host", 403)
        elif not url.startswith("file:"):
            raise ReleaseError("no manager configured: only file: URLs allowed", 403)
        tmpzip = os.path.join(self.home, "download.tmp.zip")
        h = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=60) as r, open(tmpzip, "wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                f.write(chunk)
        digest = h.hexdigest()
        if sha256 and digest != sha256.lower():
            os.remove(tmpzip)
            raise ReleaseError(f"sha256 mismatch: got {digest[:12]}, wanted {sha256[:12]}", 422)
        bid = digest[:12]
        dest = os.path.join(self.bundles_dir, bid)
        if os.path.isfile(os.path.join(dest, "bundle.json")):
            os.remove(tmpzip)
            return _read_json(os.path.join(dest, "bundle.json"))
        shutil.rmtree(dest, ignore_errors=True)
        _extract(tmpzip, os.path.join(dest, "files"))
        os.remove(tmpzip)
        exe = _find_exe(os.path.join(dest, "files"))
        if not exe:
            shutil.rmtree(dest, ignore_errors=True)
            raise ReleaseError("zip has no ne0k-modem, ne0k-nuklear or xp5-studio executable", 422)
        meta = {"id": bid, "sha256": digest, "filename": filename or os.path.basename(url),
                "label": label, "exe": exe, "platform": host_platform(), "deployed": time.time()}
        with open(os.path.join(dest, "bundle.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1)
        return meta

    def remove_bundle(self, bid):
        self._check_id(bid)
        self._refresh()
        if any(r["bundle"] == bid and r["state"] == "running" for r in self.insts.values()):
            raise ReleaseError("an instance of this bundle is running", 409)
        shutil.rmtree(os.path.join(self.bundles_dir, bid), ignore_errors=True)

    # ---- instances ----
    def launch(self, bundle, args=None, name="", env=None, count=1):
        meta = _read_json(os.path.join(self.bundles_dir, self._check_id(bundle), "bundle.json"))
        if not meta:
            raise ReleaseError(f"bundle {bundle} is not deployed", 404)
        args = [str(a) for a in (args or ["gui"])]
        count = max(1, min(int(count or 1), 16))
        made = []
        for n in range(count):
            iid = f"i{int(time.time() * 1000) % 10**9}{n}"
            made.append(self._start(iid, meta, args, name or f"{bundle[:6]}-{iid}", env or {}))
        return made

    def _start(self, iid, meta, args, name, env):
        wd = os.path.join(self.inst_dir, iid)
        os.makedirs(wd, exist_ok=True)
        e = dict(os.environ)
        e.update({str(k): str(v) for k, v in env.items()})
        if host_platform() == "linux" and not e.get("DISPLAY") and not e.get("WAYLAND_DISPLAY"):
            e.setdefault("QT_QPA_PLATFORM", "offscreen")     # headless node: GUI runs, nobody sees it
        exe = os.path.join(self.bundles_dir, meta["id"], "files", meta["exe"])
        log = open(os.path.join(wd, "run.log"), "ab")
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        p = subprocess.Popen([exe] + args, cwd=wd, env=e, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
        rec = {"id": iid, "name": name, "bundle": meta["id"], "args": args, "env": env, "pid": p.pid,
               "state": "running", "alive": True, "started": time.time(), "log": os.path.join(wd, "run.log")}
        with self.lock:
            self.procs[iid] = p
            self.insts[iid] = rec
            self._save()
        return rec

    def stop(self, iid, wait=8):
        self._check_id(iid)
        with self.lock:
            rec = self.insts.get(iid)
            if not rec:
                raise ReleaseError("no such instance", 404)
        pid = rec.get("pid")
        if rec["state"] == "running" and pid:
            _terminate(pid, wait)
        self._refresh()
        rec = self.insts[iid]
        if rec["state"] == "running":
            rec.update(state="stopped", alive=False, ended=time.time())
        else:
            rec["state"] = "stopped" if rec["state"] == "exited" else rec["state"]
        self._save()
        return rec

    def restart(self, iid):
        rec = self.stop(iid)
        meta = _read_json(os.path.join(self.bundles_dir, rec["bundle"], "bundle.json"))
        if not meta:
            raise ReleaseError("bundle was removed", 404)
        return self._start(iid, meta, rec["args"], rec["name"], rec.get("env") or {})

    def delete(self, iid):
        self._check_id(iid)
        self._refresh()
        rec = self.insts.get(iid)
        if not rec:
            raise ReleaseError("no such instance", 404)
        if rec["state"] == "running":
            raise ReleaseError("stop it first", 409)
        with self.lock:
            self.insts.pop(iid, None)
            self.procs.pop(iid, None)
            self._save()
        shutil.rmtree(os.path.join(self.inst_dir, iid), ignore_errors=True)

    def log(self, iid, tail=200):
        self._check_id(iid)
        try:
            with open(os.path.join(self.inst_dir, iid, "run.log"), "rb") as f:
                return b"".join(f.readlines()[-tail:]).decode("utf-8", "replace")
        except OSError:
            raise ReleaseError("no log", 404)

    @staticmethod
    def _check_id(x):
        if not isinstance(x, str) or not _SAFE.fullmatch(x):
            raise ReleaseError("bad id", 400)
        return x

    # ---- info / heartbeat ----
    def info(self):
        self._refresh()
        return {"role": "RELEASE", "full_node": False, "banner": BANNER, "version": VERSION,
                "host": self.host, "platform": host_platform(), "os": _platform.platform(),
                "python": sys.version.split()[0], "url": f"http://{_lan_ip()}:{self.port}",
                "manager_url": self.manager, "home": self.home, "timestamp": time.time(),
                "capabilities": ["deploy", "start", "stop", "restart", "launch", "list", "log"],
                "bundles": self.bundles(), "instances": list(self.insts.values())}

    def heartbeat_loop(self):
        while True:
            err = None
            try:
                req = urllib.request.Request(
                    f"{self.manager}/api/v1/release-nodes/heartbeat", data=json.dumps(self.info()).encode(),
                    headers={"Content-Type": "application/json", "X-Release-Token": self.token}, method="POST")
                urllib.request.urlopen(req, timeout=8).read()
            except Exception as e:      # manager down / restarting: keep trying forever
                err = str(e)
            self.last_hb = (time.time(), err)
            time.sleep(HEARTBEAT_S)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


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


def _find_exe(files_dir):
    # ne0k-modem first (Qt bundle, and the C89 zip's launcher); ne0k-nuklear = older C89 zips with no launcher;
    # xp5-studio = the 86box_remote_monitor release zips, xp5-studio.command on macOS, which execs the .app with args
    if os.name == "nt":
        wants = ["ne0k-modem.exe", "xp5-studio.exe"]
    else:
        wants = ["ne0k-modem", "ne0k-nuklear", "xp5-studio.command", "xp5-studio"]
    for want in wants:
        for dirpath, _dirs, names in os.walk(files_dir):
            if want in names and os.path.isfile(os.path.join(dirpath, want)):
                p = os.path.join(dirpath, want)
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
                    return agent.deploy(b.get("url", ""), b.get("sha256", ""), b.get("filename", ""), b.get("label", ""))
            if len(p) == 2 and p[0] == "bundles" and m == "DELETE":
                agent.remove_bundle(p[1])
                return {"removed": p[1]}
            if p == ["instances"]:
                if m == "GET":
                    agent._refresh()
                    return list(agent.insts.values())
                if m == "POST":
                    return agent.launch(b.get("bundle", ""), b.get("args"), b.get("name", ""), b.get("env"), b.get("count", 1))
            if len(p) >= 2 and p[0] == "instances":
                iid = p[1]
                if len(p) == 3 and p[2] == "stop" and m == "POST":
                    return agent.stop(iid)
                if len(p) == 3 and p[2] == "restart" and m == "POST":
                    return agent.restart(iid)
                if len(p) == 3 and p[2] == "log" and m == "GET":
                    return {"log": agent.log(iid, int((q.get("tail") or ["200"])[0]))}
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
    if agent.manager:
        threading.Thread(target=agent.heartbeat_loop, daemon=True).start()
    print(f"{BANNER}\nhost={agent.host} platform={host_platform()} port={a.port} home={agent.home} manager={agent.manager or '(none)'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(agent)).serve_forever()


if __name__ == "__main__":
    main()
