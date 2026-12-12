"""Testrun process cleanup check: a process list and memory snapshot before and after every run, the diff stored at
the end of the run as reports/<run_id>/process_cleanup.json.

Mode is the global host setting process_check (hostflags.PROCESS_CHECK_MODES), read when the run starts:
  off   no snapshots
  diff  store the diff
  warn  diff + a WARN manual record in the run when it left processes running
  task  warn + a review note on the test's container (POST /api/v1/notes on the manager)

Processes: Linux/macOS/BSD `ps -axww -o pid=,ppid=,lstart=,rss=,command=`; Windows Win32_Process through PowerShell.
A process is keyed by pid + start time so a reused pid is a new process.
Memory: `top` header lines (Linux `top -b -n 1`, macOS `top -l 1 -n 0`), Windows Win32_OperatingSystem.

Leftover = in the after snapshot, not in the before one, and one of: a descendant of this runner process, or an
orphan (its parent is gone, or is init / launchd / systemd). New processes of other runs that overlapped on this
host (process_registry pids and their descendants) are listed apart, never leftovers.
"""

import json
import os
import platform
import subprocess
import threading
import time

import hostflags

FILE_NAME = "process_cleanup.json"
INIT_NAMES = {"init", "systemd", "launchd", "wininit.exe", "services.exe"}
SNAP_TIMEOUT = 30
SETTLE_CAP = 5.0          # s: how long leftovers may take to exit after the run's last step
SETTLE_POLL = 0.5

_lock = threading.Lock()
_open = {}                # run_id -> {"mode", "t0", "procs", "mem", "overlap": set}

_IS_WIN = platform.system().lower().startswith("win")

_WIN_PS = ("Get-CimInstance Win32_Process | ForEach-Object { [pscustomobject]@{"
           "pid=$_.ProcessId; ppid=$_.ParentProcessId; "
           "start=$(if ($_.CreationDate) { $_.CreationDate.ToString('o') } else { '' }); "
           "rss=[int64]($_.WorkingSetSize/1024); "
           "cmd=$(if ($_.CommandLine) { $_.CommandLine } else { $_.Name }); name=$_.Name } } "
           "| ConvertTo-Json -Compress")
_WIN_MEM = ("$o = Get-CimInstance Win32_OperatingSystem; "
            "'Mem total {0} MiB, free {1} MiB, used {2} MiB; commit total {3} MiB, free {4} MiB' -f "
            "[int]($o.TotalVisibleMemorySize/1024), [int]($o.FreePhysicalMemory/1024), "
            "[int](($o.TotalVisibleMemorySize-$o.FreePhysicalMemory)/1024), "
            "[int]($o.TotalVirtualMemorySize/1024), [int]($o.FreeVirtualMemory/1024)")


def mode():
    """The global setting in effect on this host."""
    try:
        return hostflags.load_settings().get("process_check") or hostflags.PROCESS_CHECK_DEFAULT
    except Exception:
        return hostflags.PROCESS_CHECK_DEFAULT


def _run(cmd):
    """(stdout, pid of the snapshot process); the pid is left out of the snapshot it took."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         text=True, encoding="utf-8", errors="replace")
    try:
        out, _ = p.communicate(timeout=SNAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
    return out or "", p.pid


def _powershell(script):
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])


def processes():
    """{key: {"pid", "ppid", "start", "rss_kb", "cmd"}} for every process on this host, minus the snapshot itself."""
    out = {}
    if _IS_WIN:
        text, self_pid = _powershell(_WIN_PS)
        try:
            rows = json.loads(text or "[]")
        except ValueError:
            rows = []
        for r in rows if isinstance(rows, list) else [rows]:
            pid = int(r.get("pid") or 0)
            if pid in (0, self_pid):
                continue
            out[f"{pid}@{r.get('start') or ''}"] = {"pid": pid, "ppid": int(r.get("ppid") or 0),
                                                   "start": r.get("start") or "", "rss_kb": int(r.get("rss") or 0),
                                                   "cmd": r.get("cmd") or r.get("name") or ""}
        return out
    text, self_pid = _run(["ps", "-axww", "-o", "pid=,ppid=,lstart=,rss=,command="])
    for line in text.splitlines():
        f = line.split(None, 8)
        # pid ppid  Wkd Mon DD HH:MM:SS YYYY  rss  command
        if len(f) < 9 or not f[0].isdigit():
            continue
        pid, ppid = int(f[0]), int(f[1])
        if pid == self_pid or pid == 2 or ppid == 2:   # the ps itself; Linux kernel threads
            continue
        start = " ".join(f[2:7])
        rss, cmd = (f[7], f[8]) if f[7].isdigit() else ("0", " ".join(f[7:]))
        out[f"{pid}@{start}"] = {"pid": pid, "ppid": ppid, "start": start, "rss_kb": int(rss), "cmd": cmd}
    return out


def memory():
    """Memory summary lines from top, or the Windows equivalent."""
    try:
        if _IS_WIN:
            return _powershell(_WIN_MEM)[0].strip()
        if platform.system() == "Darwin":
            text = _run(["top", "-l", "1", "-n", "0", "-s", "0"])[0]
            return "\n".join(l for l in text.splitlines() if l.startswith(("PhysMem", "VM:", "Swap", "Load Avg")))
        text = _run(["top", "-b", "-n", "1"])[0]
        return "\n".join(text.splitlines()[:5])
    except (OSError, subprocess.SubprocessError) as e:
        return f"memory snapshot failed: {type(e).__name__}: {e}"


def begin(run_id):
    """Dispatcher preflight, before the run's first step: take the before snapshot when the setting is on."""
    m = mode()
    if m == "off" or not run_id:
        return
    try:
        procs, mem = processes(), memory()
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[proccheck] {run_id}: before snapshot failed: {type(e).__name__}: {e}")
        return
    with _lock:
        for other in _open.values():
            other["overlap"].add(run_id)
        _open[run_id] = {"mode": m, "t0": time.time(), "procs": procs, "mem": mem,
                         "overlap": {r for r in _open}}


def discard(run_id):
    """Drop a run's before snapshot; finish() already did when it ran."""
    with _lock:
        _open.pop(run_id, None)


def _other_run_pids(run_id):
    """{pid: run_id} of processes other active runs on this host registered."""
    try:
        from appstate import process_registry
        return {p["pid"]: p["run_id"] for p in process_registry.snapshot()
                if p.get("run_id") and p["run_id"] != run_id and p.get("alive")}
    except Exception:
        return {}


def classify(before, after, run_id, runner_pid=None, other_pids=None):
    """Diff two process snapshots -> (leftover, other_runs, unrelated, gone) lists of process dicts."""
    runner_pid = runner_pid or os.getpid()
    other_pids = other_pids or {}
    by_pid = {p["pid"]: p for p in after.values()}

    def chain(p):
        seen = []
        cur = p
        while cur is not None and cur["pid"] not in seen and len(seen) < 64:
            seen.append(cur["pid"])
            cur = by_pid.get(cur["ppid"])
        return seen

    leftover, other_runs, unrelated = [], [], []
    for key, p in after.items():
        if key in before or p["pid"] == runner_pid:
            continue
        anc = chain(p)
        owner = next((other_pids[a] for a in anc if a in other_pids), None)
        parent = by_pid.get(p["ppid"])
        pname = os.path.basename((parent or {}).get("cmd", "").split(" ")[0]).lower() if parent else ""
        orphan = parent is None or p["ppid"] in (0, 1) or pname in INIT_NAMES
        if owner:
            other_runs.append(dict(p, run_id=owner))
        elif runner_pid in anc[1:] or orphan:
            leftover.append(p)
        else:
            unrelated.append(p)
    gone = [p for k, p in before.items() if k not in after]
    return leftover, other_runs, unrelated, gone


def finish(run_id, test_id, report_dir):
    """End of the run, after teardown and before the report: after snapshot, store the diff, return it or None.
    Waits up to SETTLE_CAP for leftovers to exit, so a process the teardown is still stopping is not counted."""
    with _lock:
        st = _open.pop(run_id, None)
    if st is None:
        return None
    deadline = time.monotonic() + SETTLE_CAP
    while True:
        try:
            after = processes()
        except (OSError, subprocess.SubprocessError) as e:
            print(f"[proccheck] {run_id}: after snapshot failed: {type(e).__name__}: {e}")
            return None
        leftover, other_runs, unrelated, gone = classify(st["procs"], after, run_id,
                                                         other_pids=_other_run_pids(run_id))
        if not leftover or time.monotonic() >= deadline:
            break
        time.sleep(SETTLE_POLL)
    diff = {
        "run_id": run_id, "test_id": test_id, "host": hostflags.hostname(), "mode": st["mode"],
        "before_at": st["t0"], "after_at": time.time(),
        "process_count": {"before": len(st["procs"]), "after": len(after)},
        "leftover": sorted(leftover, key=lambda p: p["pid"]),
        "other_runs": sorted(other_runs, key=lambda p: p["pid"]),
        "new_unrelated": sorted(unrelated, key=lambda p: p["pid"]),
        "gone_count": len(gone),
        "overlapping_runs": sorted(st["overlap"]),
        "memory": {"before": st["mem"], "after": memory()},
    }
    try:
        os.makedirs(report_dir, exist_ok=True)
        with open(os.path.join(report_dir, FILE_NAME), "w", encoding="utf-8") as f:
            json.dump(diff, f, indent=1)
    except OSError as e:
        print(f"[proccheck] {run_id}: could not write {FILE_NAME}: {e}")
    return diff


def summary(diff, limit=20):
    """WARN record text: the leftovers, then the memory before and after."""
    rows = diff["leftover"]
    lines = [f"{len(rows)} process(es) started during this run are still running on {diff['host']}:"]
    lines += [f"  pid {p['pid']} ppid {p['ppid']} rss {p['rss_kb']} KiB  {p['cmd'][:300]}" for p in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"  ... {len(rows) - limit} more in {FILE_NAME}")
    if diff["overlapping_runs"]:
        lines.append("other runs overlapped on this host: " + ", ".join(diff["overlapping_runs"]))
    lines += ["", "memory before:", diff["memory"]["before"], "", "memory after:", diff["memory"]["after"]]
    return "\n".join(lines)


def create_task_note(diff, test_id, scope=None):
    """Review note for the leftovers on the test's container: through the manager's API from a worker, else locally.
    Returns the note id or None."""
    body = {"kind": "review",
            "title": f"process cleanup: {test_id} left {len(diff['leftover'])} process(es) running on {diff['host']}",
            "body": summary(diff), "tags": ["process-cleanup"],
            "refs": [{"type": "test", "value": test_id}, {"type": "run", "value": diff["run_id"]},
                     {"type": "host", "value": diff["host"]},
                     {"type": "file", "value": f"reports/{diff['run_id']}/{FILE_NAME}"}]}
    try:
        import clusterhub
        client, hub = clusterhub.CLIENT, clusterhub.HUB
        if client.base and not hub.active:
            import urllib.request
            import authz
            req = urllib.request.Request(f"{client.base}/api/v1/notes", method="POST",
                                         data=json.dumps(body).encode("utf-8"),
                                         headers=authz.internal_headers({"Content-Type": "application/json"}))
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))["data"]["id"]
    except Exception as e:
        print(f"[proccheck] task note through the manager failed, writing it here: {type(e).__name__}: {e}")
    try:
        import notes
        actor = {"who": f"cluster:{hostflags.hostname()}", "kind": "cluster", "role": "full"}
        return notes.create(actor, dict(body, scope=scope or "global"))["id"]
    except Exception as e:
        print(f"[proccheck] could not create the task note: {type(e).__name__}: {e}")
        return None
