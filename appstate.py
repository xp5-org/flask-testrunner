import os
import re
import threading
import time
from markupsafe import escape, Markup

class ProgressState:
    """One run's progress. Each concurrent run on this host has its own; `progress_state` routes to the right one."""
    def __init__(self, run_id="", testname=""):
        self.step = "Idle"
        self.testname = testname  # dot path
        self.testid = ""  # display name
        self.testtype = ""  # button label
        self.step_name = ""
        self.run_id = run_id     # set by runhelper; see current_reports_dir()
        self.live_results = []  # [(name, status, color, output, stdout, duration, info)]: test_runner.run_tests -> /api/v1/runs/current
        self.context = None   # the run's context dict, set by LiveContextRegistry.publish
        self.module = ""


class ActiveRuns:
    """Runs in flight on this host, one ProgressState each, plus which run the calling thread belongs to.

    A run's thread is bound to its ProgressState by bind; every thread started from a bound thread is bound to the
    same run by _start_bound, so a step's helper threads, such as a GIF recorder, read their own run.
    An unbound thread, such as a Flask request or the cluster loop, sees the newest active run, else the run that
    finished last, else an idle state: with one run at a time that is exactly the old single global.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._runs = {}           # run_id -> ProgressState, oldest first
        self._last = ProgressState()
        self._local = threading.local()

    def begin(self, run_id, testname=""):
        ps = ProgressState(run_id, testname)
        ps.step = "0/0"
        with self._lock:
            self._runs[run_id] = ps
        return ps

    def end(self, ps):
        with self._lock:
            if self._runs.get(ps.run_id) is ps:
                del self._runs[ps.run_id]
            self._last = ps

    def bind(self, ps):
        self._local.ps = ps

    def unbind(self):
        self._local.ps = None

    def bound(self):
        return getattr(self._local, "ps", None)

    def active(self):
        """Active runs, oldest first."""
        with self._lock:
            return list(self._runs.values())

    def count(self):
        with self._lock:
            return len(self._runs)

    def get(self, run_id):
        """The run's ProgressState while active, or the last finished one if it is that run; else None."""
        with self._lock:
            ps = self._runs.get(run_id)
            if ps is None and run_id and self._last.run_id == run_id:
                ps = self._last
            return ps

    def target(self):
        ps = self.bound()
        if ps is not None:
            return ps
        with self._lock:
            if self._runs:
                return next(reversed(self._runs.values()))
            return self._last


active_runs = ActiveRuns()


class _ProgressProxy:
    """progress_state: attribute reads and writes go to the calling thread's run, as ActiveRuns.target picks it."""

    def __getattr__(self, name):
        return getattr(active_runs.target(), name)

    def __setattr__(self, name, value):
        setattr(active_runs.target(), name, value)


progress_state = _ProgressProxy()

_thread_start = threading.Thread.start


def _start_bound(self):
    """Thread.start: a thread started by a run's thread belongs to that run."""
    ps = active_runs.bound()
    if ps is not None and not getattr(self, "_run_bound", False):
        self._run_bound = True
        run = self.run

        def run_bound():
            active_runs.bind(ps)
            try:
                run()
            finally:
                active_runs.unbind()
        self.run = run_bound
    return _thread_start(self)


threading.Thread.start = _start_bound

def current_reports_dir() -> str:
    """Per-run dir for in-flight screenshots/gifs/logs; reports scratch when no run is bound."""
    import storagepaths
    run_id = progress_state.run_id
    d = (os.path.join(storagepaths.path("testlistruns"), run_id) if run_id
         else storagepaths.path("reports_scratch"))
    os.makedirs(d, exist_ok=True)
    return d


class ProcessRegistry:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._procs = {}
            cls._instance._rlock = threading.RLock()
        return cls._instance


    def register(self, key: str, proc, source: str = "") -> None:
        """Entries are per run: the same instance name in two concurrent runs is two entries."""
        run_id = _bound_run_id()
        with self._rlock:
            self._procs[(run_id, key)] = {"proc": proc, "pid": proc.pid, "source": source, "run_id": run_id}

    def unregister(self, key: str) -> None:
        run_id = _bound_run_id()
        with self._rlock:
            if self._procs.pop((run_id, key), None) is None:
                for k in [k for k in self._procs if k[1] == key][:1]:
                    self._procs.pop(k)

    def _select(self, run_id):
        return [(k, v) for k, v in self._procs.items() if run_id is None or k[0] == run_id]

    def alive(self, run_id=None) -> dict[str, bool]:
        with self._rlock:
            status = {k: (v["proc"].poll() is None) for k, v in self._select(run_id)}
            for k, is_alive in list(status.items()):
                if not is_alive:
                    self._procs.pop(k)
            return {f"{k[1]}@{k[0]}" if k[0] else k[1]: a for k, a in status.items()}

    def snapshot(self, run_id=None) -> list[dict]:
        """Returns a serializable list of current process info; run_id limits it to that run's processes."""
        with self._rlock:
            return [
                {"name": k[1], "pid": v["pid"], "source": v["source"], "alive": v["proc"].poll() is None,
                 "run_id": k[0] or None}
                for k, v in self._select(run_id)
            ]

    def any_alive(self, run_id=None) -> bool:
        return any(self.alive(run_id).values())

    @staticmethod
    def _signal(proc, sig) -> None:
        """A process that leads its own process group (start_new_session: host services) is signalled as a group, so
        its children (a dialer's audio bridges, an encoder's ffmpeg) go with it; anything else just the process."""
        try:
            if hasattr(os, "killpg") and os.getpgid(proc.pid) == proc.pid:
                os.killpg(proc.pid, sig)
                return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.send_signal(sig)
        except Exception:
            pass

    def kill_all(self, escalate_after: float = 3.0, run_id=None) -> list[str]:
        """Terminate every registered process, or only run_id's, and the process group each leads; SIGKILL what ignores it."""
        import signal as _signal
        with self._rlock:
            entries = self._select(run_id)
            for k, v in entries:
                self._signal(v["proc"], _signal.SIGTERM)

        killed = [k[1] for k, v in entries]
        deadline = time.time() + escalate_after
        for k, v in entries:
            remaining = deadline - time.time()
            try:
                if remaining > 0:
                    v["proc"].wait(timeout=max(0, remaining))
            except Exception:
                try:
                    self._signal(v["proc"], getattr(_signal, "SIGKILL", _signal.SIGTERM))
                    v["proc"].wait(timeout=2)
                except Exception:
                    pass

        with self._rlock:
            for k, _ in entries:
                self._procs.pop(k, None)
        return killed


def _bound_run_id():
    ps = active_runs.bound()
    return ps.run_id if ps is not None else ""

process_registry = ProcessRegistry()


def register(name, proc, source=""):
    try:
        process_registry.register(name, proc, source=source)
    except Exception:
        pass


def unregister(name):
    try:
        process_registry.unregister(name)
    except Exception:
        pass


class RunRegistry:
    """run_id -> run row {run_id, test_id, status, started_at, finished_at, report_id, report_path, error}.
    status: running | done | error. In-memory singleton; durable record is the report.sqlite row at report_id.
    """
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._runs = {}
                    cls._instance._rlock = threading.RLock()
        return cls._instance

    def create(self, run_id: str, test_id: str) -> dict:
        import time as _time
        with self._rlock:
            row = {
                "run_id":      run_id,
                "test_id":     test_id,
                "status":      "running",
                "started_at":  _time.time(),
                "finished_at": None,
                "report_id":   None,
                "report_path": None,
                "error":       None,
            }
            self._runs[run_id] = row
            return dict(row)

    def finish(self, run_id: str, status: str, report_id=None,
               report_path=None, error=None) -> None:
        import time as _time
        with self._rlock:
            row = self._runs.get(run_id)
            if not row:
                return
            row["status"]      = status
            row["finished_at"] = _time.time()
            row["report_id"]   = report_id
            row["report_path"] = report_path
            row["error"]       = error

    def get(self, run_id: str):
        with self._rlock:
            row = self._runs.get(run_id)
            return dict(row) if row else None

    def snapshot(self) -> list:
        with self._rlock:
            return [dict(v) for v in self._runs.values()]

run_registry = RunRegistry()


class BatchRegistry:
    """In-flight batch runs: id -> row, plus current item and stop-requested flag. Singleton, thread-locked."""
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._batches = {}
                    cls._instance._rlock = threading.RLock()
        return cls._instance

    def create(self, batch_id: str, container: str, mode: str, items: list) -> dict:
        with self._rlock:
            row = {
                "batch_id":        batch_id,
                "container":       container,
                "mode":            mode,
                "items":           list(items),
                "index":           -1,
                "current_run_id":  None,
                "results":         [],
                "status":          "running",
                "stop_requested":  False,
            }
            self._batches[batch_id] = row
            return dict(row)

    def set_current(self, batch_id: str, index: int, run_id: str) -> None:
        with self._rlock:
            row = self._batches.get(batch_id)
            if row:
                row["index"] = index
                row["current_run_id"] = run_id

    def record_result(self, batch_id: str, test_id: str, run_id: str, status: str) -> None:
        with self._rlock:
            row = self._batches.get(batch_id)
            if row:
                row["results"].append({"test_id": test_id, "run_id": run_id, "status": status})

    def request_stop(self, batch_id: str) -> bool:
        with self._rlock:
            row = self._batches.get(batch_id)
            if not row:
                return False
            row["stop_requested"] = True
            return True

    def stop_requested(self, batch_id: str) -> bool:
        with self._rlock:
            row = self._batches.get(batch_id)
            return bool(row and row["stop_requested"])

    def finish(self, batch_id: str, status: str) -> None:
        with self._rlock:
            row = self._batches.get(batch_id)
            if row:
                row["status"] = status

    def get(self, batch_id: str):
        with self._rlock:
            row = self._batches.get(batch_id)
            return dict(row) if row else None

    def current(self):
        """Most recent batch still running, or None."""
        with self._rlock:
            running = [r for r in self._batches.values() if r["status"] == "running"]
            return dict(running[-1]) if running else None

batch_registry = BatchRegistry()


class LiveContextRegistry:
    """Live run context dicts (context[name] = instance, set in test_runner.run_testfile) so API requests reach live emulator objects.
    Each run publishes its own; context() and module() answer for the calling thread's run, all() lists every run's."""
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._ctx = None
            cls._instance._module = None
            cls._instance._run_id = ""
            cls._instance._rlock = threading.RLock()
        return cls._instance

    def publish(self, context: dict, module_name: str = "") -> None:
        ps = active_runs.bound()
        with self._rlock:
            if ps is not None:
                ps.context, ps.module = context, module_name
            self._ctx = context
            self._module = module_name
            self._run_id = ps.run_id if ps is not None else ""

    def clear(self) -> None:
        with self._rlock:
            self._ctx = None
            self._module = None
            self._run_id = ""

    def _target(self):
        ps = active_runs.target()
        if isinstance(ps.context, dict):
            return ps.context, ps.module
        if active_runs.bound() is None:
            for ps in reversed(active_runs.active()):
                if isinstance(ps.context, dict):
                    return ps.context, ps.module
        return (self._ctx if isinstance(self._ctx, dict) else {}), (self._module or "")

    def context(self) -> dict:
        """The live context dict, or {} when no run is active."""
        with self._rlock:
            return self._target()[0]

    def module(self) -> str:
        with self._rlock:
            return self._target()[1] or ""

    def for_run(self, run_id):
        """That run's context and module, or None and ""."""
        ps = active_runs.get(run_id)
        with self._rlock:
            if ps is not None and isinstance(ps.context, dict):
                return ps.context, ps.module
            if run_id and run_id == self._run_id and isinstance(self._ctx, dict):
                return self._ctx, self._module or ""
        return None, ""

    def all(self) -> list:
        """A list of run_id, module, context triples: every active run, then the last published context if its run has ended."""
        out, seen = [], set()
        for ps in active_runs.active():
            if isinstance(ps.context, dict):
                out.append((ps.run_id, ps.module, ps.context))
                seen.add(id(ps.context))
        with self._rlock:
            if isinstance(self._ctx, dict) and id(self._ctx) not in seen:
                out.append((self._run_id, self._module or "", self._ctx))
        return out

live_context = LiveContextRegistry()


def build_nav(app):
    items = []
    for endpoint, view in app.view_functions.items():
        label = getattr(view, "nav_label", None)
        when = getattr(view, "nav_when", None)
        if label and (when is None or when()):
            items.append({
                "name": label,
                "endpoint": endpoint,
                "align": getattr(view, "nav_align", "left"),
            })
    return items

def nav(label, align="left", when=None):
    """Nav button for a view; `when` (optional callable) is checked per request and hides the button on False."""
    def decorator(f):
        f.nav_label = label
        f.nav_align = align
        f.nav_when = when
        return f
    return decorator


# in: text, blank-line paragraphs, '# '/'## ' headers, '- ' items, **bold**, *italic*, bare URLs
_INFO_URL_RE = re.compile(r"(https?://[^\s<]+)")
_INFO_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_INFO_ITALIC_RE = re.compile(r"\*(.+?)\*")

def _render_info_line(line):
    line = str(escape(line))
    line = _INFO_URL_RE.sub(
        lambda m: f'<a href="{m.group(1)}" target="_blank" rel="noopener noreferrer">{m.group(1)}</a>',
        line,
    )
    line = _INFO_BOLD_RE.sub(r"<strong>\1</strong>", line)
    line = _INFO_ITALIC_RE.sub(r"<em>\1</em>", line)
    return line

def render_info_markup(text):
    if not text:
        return Markup("")

    html = []
    list_open = False
    blank_count = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()

        if not line:
            blank_count += 1
            continue

        if blank_count > 1:
            if list_open:
                html.append("</ul>")
                list_open = False
            html.append('<div class="info-spacer"></div>' * (blank_count - 1))
        blank_count = 0

        header_match = re.match(r"^(#{1,3})\s+(.*)$", line)
        if header_match:
            if list_open:
                html.append("</ul>")
                list_open = False
            level = len(header_match.group(1))
            html.append(f"<h{level}>{_render_info_line(header_match.group(2))}</h{level}>")
            continue

        if line.startswith("- "):
            if not list_open:
                html.append("<ul>")
                list_open = True
            html.append(f"<li>{_render_info_line(line[2:])}</li>")
            continue

        if list_open:
            html.append("</ul>")
            list_open = False
        html.append(f"<p>{_render_info_line(line)}</p>")

    if list_open:
        html.append("</ul>")

    return Markup("\n".join(html))