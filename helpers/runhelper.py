"""runhelper.py"""

import traceback
import datetime
import os
import secrets
import iotrace
import storagepaths
import threading

import appstate
import apphelpers
import errorlog
import proccheck
import hostflags
import resultstore
import test_runner
import runsession
import apphelpers as testid
from appstate import progress_state, run_registry, batch_registry, process_registry, active_runs
from dbhelper import db


class RunBusyError(Exception):
    """Raised when a run is requested while every run slot of this host is taken."""
    pass


class HostArchError(Exception):
    """Test's host_flag not provided by this host and its container has host_arch_gating on. Nothing is recorded."""
    pass


def arch_filter(items):
    """Batch items (test id | (test id, extra, label)) -> (runnable here, [(test id, reason)] refused)."""
    kept, skipped = [], []
    for item in items:
        t = item[0] if isinstance(item, tuple) else item
        t = testid.resolve(t, apphelpers.testfile_registry.keys()) or t
        reason = hostflags.gate(t)
        if reason:
            skipped.append((t, reason))
        else:
            kept.append(item)
    return kept, skipped


def is_busy() -> bool:
    """Anything running on this host: a run or a local batch."""
    return active_runs.count() > 0 or bool(batch_registry.current())


def used_slots() -> int:
    """Run slots in use: each active run is one; a local batch holds one between its items too."""
    n = active_runs.count()
    b = batch_registry.current()
    if b and not any(ps.run_id == b.get("current_run_id") for ps in active_runs.active()):
        n += 1
    return n


def free_slots() -> int:
    return max(0, hostflags.host_slots() - used_slots())


def is_full() -> bool:
    """No run slot free: hostflags.host_slots, default 1, so one run at a time unless the host is given more."""
    return free_slots() <= 0


def progress_for(run_id):
    """That run's ProgressState while it runs, else None."""
    return active_runs.get(run_id)


def ensure_registry() -> None:
    """Reload testfile_registry unless it is the one the last full reload built (run_testfile() leaves only the module it ran). Used by slug resolution and apiv1 lookups."""
    test_runner.ensure_loaded()


def _new_run_id(test_id: str) -> str:
    # run_id: resultstore.new_run_id (timestamp, host, test, random suffix)
    return resultstore.new_run_id(test_id)


def _new_batch_id(container: str) -> str:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{resultstore.host_tag()}_{container}_batch_{secrets.token_hex(2)}"


def _execute(test_id: str, run_id: str, options: dict = None) -> str:
    """Run one registered run_id and record its outcome in the calling thread; shared by launch_run and the batch worker.
    The caller made the run's ProgressState with active_runs.begin; this binds the thread to it and ends it."""
    batch_id = (options or {}).get("batch_id")
    ps = active_runs.get(run_id)
    if ps is not None:
        active_runs.bind(ps)
    iotrace.reset()
    try:
        test_runner.reload_tests()
        options = dict(options or {})
        digest = options.pop("testlist_digest", None)
        if digest:
            # handed over by the manager: this host's copy of the testlist files must be the one the manager hashed
            progress_state.step, progress_state.test_name = "Checking", "testlist files match the manager's"
            same, why = test_runner.verify_digest(digest)
            if not same:
                error = f"{test_id} refused before step 1: {why}"
                run_registry.finish(run_id, "error", error=error)
                errorlog.log("refused", error, batch_id=batch_id, run_id=run_id, test_id=test_id)
                return "error"
        test_runner.refresh_for_run(test_id)

        # preflight: process list + memory before step 1; test_runner.run_testfile takes the after one and stores the diff
        progress_state.step = "Process snapshot before the run"
        proccheck.begin(run_id)

        results = test_runner.run_testfile(test_id, progress_state, options)

        if not results:
            why = (getattr(progress_state, "test_name", "") or ""
                   if getattr(progress_state, "step", "") == "Error" else "")
            error = (f"{test_id} refused before step 1: {why}" if why else
                     f"{test_id} ran no steps and produced no report "
                     f"(missing registry entry, unreadable test file, "
                     f"or a testlist with no runnable steps)")
            run_registry.finish(run_id, "error", error=error)
            errorlog.log("refused", error, batch_id=batch_id, run_id=run_id, test_id=test_id)
            return "error"

        session = runsession.sessions.get(run_id)
        if session is not None and session.stop_kind == "abandon":
            run_registry.finish(run_id, "abandoned")
            return "abandoned"

        # report row by run_id; None while a deferred run awaits manager merge
        report_id = report_path = None
        merged = resultstore.report_for_run(run_id)
        if merged:
            report_id, report_path = merged

        session = runsession.sessions.get(run_id)
        if session is not None:
            failed = session.effective_failed()
        else:
            failed = any((r[1] or "").upper() in ("FAIL", "ERROR") for r in results)
        status = "error" if failed else "done"

        error = None
        if failed:
            superseded = {r["name"] for r in (session.records if session is not None else [])
                          if r["status"] in ("FAIL", "ERROR")
                          and (r.get("superseded_by") or r.get("manual"))}
            ff = errorlog.first_failure([r for r in results if r[0] not in superseded]) \
                or errorlog.first_failure(results)
            error = (errorlog.failure_reason([r for r in results if r[0] == ff[0]])
                     if ff else f"{test_id} failed (no FAIL step in its results)")
            errorlog.log("step_fail", error, batch_id=batch_id, run_id=run_id, test_id=test_id,
                         step=ff[0] if ff else "", output=ff[1] if ff else "",
                         report=errorlog.report_url(run_id))

        run_registry.finish(run_id, status, error=error,
                             report_id=report_id, report_path=report_path)
    except Exception as e:
        status = "error"
        run_registry.finish(run_id, "error", error=str(e))
        errorlog.log("start", f"{type(e).__name__}: {e}", batch_id=batch_id, run_id=run_id,
                     test_id=test_id, traceback=traceback.format_exc()[-1500:])
    finally:
        proccheck.discard(run_id)
        if iotrace.ENABLED:
            iotrace.dump(os.path.join(storagepaths.path("testlistruns"), run_id, "iotrace.json"))
        progress_state.step     = "Done"
        progress_state.testname = None
        if ps is not None:
            active_runs.end(ps)
            active_runs.unbind()
    return status


def launch_run(test_id: str, options: dict = None) -> str:
    """Start test_id in a background thread -> run_id. Raises RunBusyError if every run slot is taken. Outcome goes to run_registry."""
    if is_full():
        raise RunBusyError(f"A run is already in progress: {progress_state.testname}")

    ensure_registry()
    test_id = testid.resolve(test_id, apphelpers.testfile_registry.keys()) or test_id

    reason = hostflags.gate(test_id)
    if reason:
        raise HostArchError(reason)

    run_id = _new_run_id(test_id)
    run_registry.create(run_id, test_id)
    active_runs.begin(run_id, test_id)

    def _worker():
        _execute(test_id, run_id, options)

    threading.Thread(target=_worker, daemon=True).start()
    return run_id


def launch_batch(container: str, mode: str, items: list) -> str:
    """Run test_ids sequentially (Run All / Run Failed) -> batch_id.
    Item = test id | (test id, extra run options, label); label e.g. "... [A]" is what the batch reports.
    """
    if is_full():
        raise RunBusyError(f"A run is already in progress: {progress_state.testname}")
    if not items:
        raise ValueError("No tests to run for this batch")

    ensure_registry()
    # in: items; out: runnable subset (dropped ones via arch_filter())
    items, _skipped = arch_filter(items)
    if not items:
        raise HostArchError("No test in this batch can run on this host "
                            f"(host flags: {', '.join(hostflags.host_flags()) or 'none'})")
    resolved = []
    for item in items:
        t, extra, label = item if isinstance(item, tuple) else (item, {}, None)
        t = testid.resolve(t, apphelpers.testfile_registry.keys()) or t
        resolved.append((t, extra or {}, label or t))
    batch_id = _new_batch_id(container)
    batch_registry.create(batch_id, container, mode, [label for _, _, label in resolved])

    def _worker():
        for i, (test_id, extra, label) in enumerate(resolved):
            if batch_registry.stop_requested(batch_id):
                break

            run_id = _new_run_id(test_id)
            run_registry.create(run_id, test_id)
            batch_registry.set_current(batch_id, i, run_id)
            active_runs.begin(run_id, test_id)

            status = _execute(test_id, run_id, {**extra, "interactive": False})
            batch_registry.record_result(batch_id, label, run_id, status)

        batch_registry.finish(
            batch_id, "stopped" if batch_registry.stop_requested(batch_id) else "done")

    threading.Thread(target=_worker, daemon=True).start()
    return batch_id


def request_stop(run_id=None) -> bool:
    """Stop run_id, or every run and local batch on this host when None; False if nothing matched."""
    stopped_something = False
    runs = active_runs.active() if run_id is None else [ps for ps in active_runs.active() if ps.run_id == run_id]

    for ps in runs:
        if isinstance(ps.context, dict):
            ps.context["abort"] = True
            stopped_something = True
        session = runsession.sessions.get(ps.run_id)
        if session is not None and session.state != "finished":
            try:
                session.control("stop")
                stopped_something = True
            except runsession.SessionError:
                pass

    batch = batch_registry.current()
    if batch and (run_id is None or batch.get("current_run_id") == run_id):
        batch_registry.request_stop(batch["batch_id"])
        stopped_something = True

    if run_id is None:
        process_registry.kill_all()
    else:
        for ps in runs:
            process_registry.kill_all(run_id=ps.run_id)

    return stopped_something
