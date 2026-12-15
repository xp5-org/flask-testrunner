import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)
import sys
import tempfile as _tempfile
# bytecode goes to a per-host local dir, never into the shared tree: testlists and helpers live on the NAS, and
# without a cache every registry reload recompiles all of them from there
sys.pycache_prefix = (_os.environ.get("RUNNER_PYCACHE")
                      or _os.path.join(_tempfile.gettempdir(), "testrunner-pycache"))
sys.dont_write_bytecode = False

import iotrace          # RUNNER_IOTRACE=1: per-call-site fs/sqlite op counters, see iotrace.py
iotrace.install()

import copy
import os
import re
import threading
import time
import json
import apphelpers
import dispatchhelper
import stepplan
import importlib.util
from appstate import progress_state
from flask import Flask, render_template, send_from_directory, jsonify, request, abort, redirect, url_for
from jinja2 import ChoiceLoader, FileSystemLoader
import apphelpers, test_runner
import runhelper
import hostflags
import uitheme
import homeview
import buildhelper
import activityreport
import apphelpers as testid
from dbhelper import ReportDB, db
import archivehelper
from appstate import build_nav, nav, render_info_markup
from appstate import process_registry
from apiv1 import api_v1
from step_validator import validate_config_steps, format_results_text, has_blocking_issues
from repair_config import repair_config, apply_step_param_fixes
from newprojecthelper import copybuildtest, copy_sourcedir, update_config_in_file


app = Flask(__name__)
app.jinja_env.filters["linkify"] = apphelpers.linkify
app.jinja_env.filters["render_description"] = apphelpers.render_description


import collections as _collections
SLOW_REQUESTS = _collections.deque(maxlen=200)   # newest requests over 1 s, served by /api/v1/slow-requests


@app.before_request
def _req_timer_start():
    from flask import g
    g._req_t0 = time.perf_counter()
    g._req_marks = []


def req_mark(name):
    """Note the end of one phase of the current request; it shows in Server-Timing and the slow log."""
    from flask import g, has_request_context
    if has_request_context() and getattr(g, "_req_t0", None) is not None:
        g._req_marks.append((name, time.perf_counter()))


@app.after_request
def _req_timer_stop(resp):
    """Server-Timing on every response; a request over 1 s is logged with its phases."""
    from flask import g
    t0 = getattr(g, "_req_t0", None)
    if t0 is None:
        return resp
    now = time.perf_counter()
    phases, prev = [], t0
    for name, t in getattr(g, "_req_marks", []):
        phases.append((name, (t - prev) * 1000))
        prev = t
    ms = (now - t0) * 1000
    resp.headers["Server-Timing"] = ", ".join(
        [f"{n};dur={d:.0f}" for n, d in phases] + [f"app;dur={ms:.0f}"])
    if ms > 1000:
        row = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ms": round(ms), "method": request.method,
               "path": request.full_path.rstrip("?"), "phases": {n: round(d) for n, d in phases}}
        SLOW_REQUESTS.append(row)
        print(f"[slow] {row}", flush=True)
    return resp


@app.route("/api/v1/slow-requests")
def slow_requests():
    """Requests over 1 s since this process started, newest first, with their phases."""
    return jsonify({"data": list(reversed(SLOW_REQUESTS))})
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
import storagepaths
FLASKRUNNER_HELPERDIR = "/testrunnerapp/helpers"

import testsrcpaths
TESTLIST_ROOT     = testsrcpaths.SOURCEDIR
TESTSRC_HELPERDIR = testsrcpaths.PYHELPERS
PROJFILES_ROOT    = testsrcpaths.TESTSRC_BASE  # served read-only at /projfiles/
if TESTSRC_HELPERDIR not in sys.path:
    sys.path.insert(0, TESTSRC_HELPERDIR)


@app.context_processor
def inject_nav_and_paths():
    return {
        "nav_actions": build_nav(app),
        "paths": {},
        "theme_css": uitheme.css_vars(),
    }


@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')


@app.route("/api/teststeps/<path:module_path>", methods=["GET"])
def get_test_steps(module_path):
    test_runner.reload_tests()
    # in: slug ("98se-isapc.98se-boot") or module dot-path; registry is keyed by dot-path
    modname = testid.resolve(module_path, apphelpers.testfile_registry.keys()) or module_path
    meta = apphelpers.testfile_registry.get(modname)
    testlist_path = meta.get("__full_path__") if meta else None

    if not testlist_path:
        parts = modname.split('.')
        target_file_base = next((p for p in parts if p.startswith("__testlist__")), None)
        if not target_file_base:
            return jsonify([]), 200
        fname = target_file_base + ".py"
        for root, dirs, files in os.walk(TESTLIST_ROOT):
            if fname in files:
                testlist_path = os.path.join(root, fname)
                break

    if not testlist_path or not os.path.exists(testlist_path):
        return jsonify([]), 200

    config = test_runner.load_config_from_path(testlist_path)
    return jsonify(config.get("steps", []) if config else [])


@app.route("/api/validate_steps", methods=["GET", "POST"])
def api_validate_steps():
    import ast

    dispatch_dir = TESTSRC_HELPERDIR

    config        = None
    resolved_vars = None

    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        config = body.get("config")
        resolved_vars = body.get("resolved_vars")
        if not config:
            return jsonify({"status": "error",
                            "message": "POST body must contain 'config' key"}), 400
    else:
        src_module = request.args.get("src_module")
        if not src_module:
            return jsonify({"status": "error",
                            "message": "src_module param required"}), 400

        if not apphelpers.testfile_registry:
            test_runner.reload_tests()

        meta      = apphelpers.testfile_registry.get(src_module)
        full_path = meta.get("__full_path__") if meta else None

        if not full_path or not os.path.exists(full_path):
            return jsonify({"status": "error",
                            "message": f"Module not found: {src_module}"}), 404

        try:
            with open(full_path, "r") as f:
                source = f.read()
            tree = ast.parse(source)
            config = None
            for node in ast.walk(tree):
                if (isinstance(node, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "CONFIG"
                                for t in node.targets)):
                    config = ast.literal_eval(node.value)
                    break
            if config is None:
                return jsonify({"status": "error",
                                "message": "No CONFIG found in file"}), 404
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    try:
        results    = validate_config_steps(config, dispatch_dir,
                                           resolved_vars=resolved_vars)
        has_errors = has_blocking_issues(results)
        summary    = format_results_text(results)
        return jsonify({
            "status":     "ok",
            "results":    results,
            "has_errors": has_errors,
            "summary":    summary,
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


_index_cache_lock = threading.Lock()
_index_cache = {"report_id": None, "data": None}

def get_index_summaries(db_conn):
    latest_report_id = db_conn.get_max_report_id()

    with _index_cache_lock:
        if _index_cache["data"] is not None and _index_cache["report_id"] == latest_report_id:
            return _index_cache["data"]

    if not apphelpers.testfile_registry:
        test_runner.reload_tests()

    data = db_conn.get_latest_report_summary(known_test_ids=apphelpers.testfile_registry.keys())

    with _index_cache_lock:
        _index_cache["report_id"] = latest_report_id
        _index_cache["data"] = data

    return data


@app.route("/")
@nav("Home")
def index():
    os.makedirs(storagepaths.path("testlistruns"), exist_ok=True)
    return render_template("index.html", home_mode=homeview.load())


@app.route("/reports")
@nav("Reports")
def reports_page():
    db_conn = ReportDB()
    if not apphelpers.testfile_registry:
        test_runner.reload_tests()
    rows = db_conn.get_reports_index()
    for r in rows:
        info = apphelpers.testfile_registry.get(r["test_id"]) or {}
        r["system"] = (info.get("system") or "Unknown").upper()
        r["platform"] = info.get("platform") or ""
        r["host_flag"] = (hostflags.required_flag(r["test_id"]) if info else "") or ""
        node = (r.get("tags") or {}).get("release_node") if isinstance(r.get("tags"), dict) else None
        node = node or info.get("release_node")
        if node:
            r["host"] = f"{node} via {r.get('host') or 'unknown'}"
    return render_template("reports.html", reports=rows)


@app.route("/api/archive_reports", methods=["POST"])
def api_archive_reports():
    """Archive reports for one container: keep its N most recent (across variant testlists) or clear all.
    Keyed on testparentname (as /test/<container> groups).
    """
    body = request.get_json(silent=True) or {}
    testparentname = body.get("testparentname")
    test_id = body.get("test_id")
    mode = body.get("mode")

    if mode == "ids":
        ids = body.get("report_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            return jsonify({"status": "error", "message": "report_ids must be a non-empty list"}), 400
        result = archivehelper.archive_reports(ids, ReportDB())
        with _index_cache_lock:
            _index_cache["data"] = None
        return jsonify({"status": "ok", "remaining": 0, **result})

    if not (testparentname or test_id) or mode not in ("keep_n", "container"):
        return jsonify({"status": "error",
                        "message": "testparentname (or test_id) and mode ('keep_n' or 'container') are required"}), 400

    db_conn = ReportDB()
    # test_id: one testlist; testparentname: whole container
    if test_id:
        report_ids = db_conn.get_report_ids_for_test_id(test_id)
    else:
        report_ids = db_conn.get_report_ids_for_testparentname(testparentname)

    if mode == "keep_n":
        try:
            keep_n = int(body.get("keep_n"))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "keep_n must be an integer"}), 400
        if keep_n < 0:
            return jsonify({"status": "error", "message": "keep_n must be >= 0"}), 400
        report_ids = report_ids[keep_n:]

    # "limit": batch cap; "remaining": go again?
    remaining = 0
    try:
        limit = int(body.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0:
        remaining = max(0, len(report_ids) - limit)
        report_ids = report_ids[:limit]

    if not report_ids:
        return jsonify({"status": "ok", "archived": [], "failed": [], "remaining": 0,
                        "message": "Nothing to archive"})

    result = archivehelper.archive_reports(report_ids, db_conn)

    with _index_cache_lock:
        _index_cache["data"] = None

    return jsonify({"status": "ok", "remaining": remaining, **result})


@app.route("/newproj")
@nav("New project")
def newproj():
    """New parent container from a few answers and example testlists (static/newproj.js; API /api/v1/patterns, /api/v1/newproj)."""
    return render_template("newproj.html")


@app.route("/cloneproj")
def cloneproj():
    """Archived, replaced by /newproj and off the nav bar: compose a container from parts of another (static/compose.js; API /api/v1/compose)."""
    return render_template("cloneproj.html")


@app.route("/add_from_git")
def add_from_git():
    """Add a project from a git URL: inspect (url, size, file count), then clone into sourcedir (API /api/v1/git/*)."""
    return render_template("add_from_git.html", url=request.args.get("url", ""))


@app.route("/cloneproj/legacy")
def cloneproj_legacy():
    """Archived with /cloneproj: the one-testlist clone wizard (POST /api/v1/tests)."""
    test_runner.reload_tests()
    return render_template("cloneproj_legacy.html")


@app.route("/testbuilder", defaults={'test_id': None}, methods=["GET", "POST"])
@app.route("/testbuilder/<path:test_id>", methods=["GET", "POST"])
@nav("Testbuilder")
def testbuilder(test_id):
    test_runner.reload_tests()
    proj_dir    = TESTSRC_HELPERDIR
    raw_dispatch = dispatchhelper.load_step_dispatch(proj_dir)
    schemas     = dispatchhelper.PROJECT_STEP_SCHEMAS.get(proj_dir, {})

    dispatch = {
        name: func for name, func in raw_dispatch.items()
        if getattr(func, "_is_teststep", False)
    }

    if request.method == "POST":
        data    = request.json
        test_id = data.get("testid")
        steps   = data.get("steps", [])
        CONFIG  = data.get("build_config", {})

        if data.get("description") is not None:
            CONFIG["description"] = data["description"]

        if not test_id:
            return jsonify({"status": "error", "message": "No test ID provided"}), 400

        for step in steps:
            func_name = step.get("action")
            if func_name in schemas:
                for k, v in schemas[func_name].items():
                    step.setdefault("param", {})[k] = step["param"].get(k, v)

        success, message = sync_test_data(test_id, steps, CONFIG)
        return jsonify({"status": "ok" if success else "error", "message": message}), \
               200 if success else 500

    # in: module name "98SE_isapc.__testlist__98se_boot" or slug "98se-isapc.98se-boot"
    if test_id:
        mods = list(apphelpers.testfile_registry.keys())
        modname = testid.resolve(test_id, mods)
        if modname:
            test_id = testid.slug_for(modname, mods)

    output       = {"functions": list(dispatch.keys()), "schemas": schemas}
    action_schema = get_dynamic_action_schema(output)
    aliases = {n: f._alias_of for n, f in dispatch.items() if dispatchhelper.is_alias(f)}
    return render_template("testbuilder.html", schema=action_schema, action_aliases=aliases,
                           initial_testid=test_id)


@app.route("/containeredit", defaults={"container": None})
@app.route("/containeredit/<path:container>")
def containeredit(container):
    """Editor for a directory's __testparent__.py (blurb, batch buttons, page layout); a form over /api/v1/tests and /api/v1/containers/<id>/parent."""
    test_runner.reload_tests()
    return render_template("containeredit.html", initial_container=container,
                           arch_types=[a for a in hostflags.ARCH_TYPES if a != "NONE"],
                           max_presets=apphelpers.MAX_BATCH_PRESETS,
                           max_slots=buildhelper.MAX_SLOTS,
                           default_slots=list(buildhelper.SLOTS))


@app.route("/failed_tests")
def failedtestsinfo():
    test_runner.reload_tests()
    return jsonify(test_runner.failed_loads)


@app.route("/testfile_list")
def testfile_list():
    test_runner.reload_tests()
    _, mod_to_slug = testid.build_index(apphelpers.testfile_registry.keys())
    result = []
    for modname, info in apphelpers.testfile_registry.items():
        latest_status = {}
        rows = db.get_latest_namedteststatus(info["id"])
        if rows:
            for r in rows:
                latest_status[r["types"]] = r["status"]
        result.append({
            "id":           mod_to_slug.get(modname, modname),
            "display_name": info["id"],
            "module":       modname,
            "path":         apphelpers.project_relpath(info),
            "container_id": testid.container_id(info["id"], info.get("system")),
            "types":        info["types"],
            "system":       info.get("system"),
            "platform":     info.get("platform"),
            "description":  info.get("description") or "",
            "tags":          info.get("tags") or [],
            "latest_status": latest_status,
        })
    return jsonify(result)


@app.route("/run/<path:testname>")
def run_named_tests(testname):
    try:
        runhelper.launch_run(testname)
    except runhelper.RunBusyError:
        return "Error: test already running", 400
    except runhelper.HostArchError as e:
        return f"Error: {e}", 400
    return "Started"


@app.route("/progress")
def progress():
    return jsonify({
        "step":      progress_state.step,
        "testname":  progress_state.testname,
        "testid":    progress_state.testid,
        "testtype":  progress_state.testtype,
        "step_name": progress_state.step_name,
        "processes": process_registry.snapshot(),
    })


@app.route("/reports/<path:filepath>")
def view_report(filepath):
    """A run report file; runs written before a storage move and the reports scratch folder are found too."""
    full_path = storagepaths.report_file(filepath)
    if not full_path:
        return "File not found", 404
    directory, filename = os.path.split(full_path)
    return send_from_directory(directory, filename)


@app.route("/batchreport/<batch_id>")
def view_batch_report(batch_id):
    """A distributed batch's results table, rendered fresh on every request."""
    import batchreport, clusterhelper
    batch = clusterhelper.get_batch(batch_id)
    if not batch:
        return "Batch not found", 404
    return batchreport.render(batch)


@app.route("/notes")
@nav("Notes")
def notes_page():
    """Notes, review requests and action approvals (helpers/notes.py), filterable by container scope."""
    return render_template("notes.html")


@app.route("/notes/<nid>")
def note_page(nid):
    """One note, review or action with its full comment chain; the shareable link for it (comments at #c<n>)."""
    try:
        notes.get(nid)
    except notes.NoteError as e:
        return str(e), e.status
    return render_template("note.html", nid=nid)


@app.route("/cluster/errors")
def cluster_errors_page():
    """The dispatch / queue error log, every host's (GET /api/v1/cluster/errors)."""
    return render_template("cluster_errors.html")


@app.route("/matrix/<path:test_id>")
def matrix_viewer(test_id):
    """Bare step-matrix viewer (no base.html), opened by the floating widget (_step_matrix_widget.html); loads GET /api/v1/tests/<test_id>/matrix client-side."""
    return render_template("matrix_viewer.html", test_id=test_id)


@app.route("/projfiles/<path:filepath>")
def serve_projfile(filepath):
    """pull file from the project dir"""
    full_path = os.path.normpath(os.path.join(PROJFILES_ROOT, filepath))
    if full_path != PROJFILES_ROOT and not full_path.startswith(PROJFILES_ROOT + os.sep):
        abort(403)
    if not os.path.isfile(full_path):
        return "File not found", 404
    directory, filename = os.path.split(full_path)
    return send_from_directory(directory, filename)


@app.route("/reload", methods=["GET", "POST"])
def reload_app():
    """Re-exec this process in place to pick up code changes to app.py.  Every process the runs registered
    (appstate.process_registry: emulators, host services and their process groups) is killed first: exec keeps
    this pid but forgets them, and they would keep running on the host and break the next run."""
    import time as _time

    def _reexec():
        _time.sleep(0.5)
        try:
            killed = process_registry.kill_all()
            if killed:
                print(f"[reload] killed registered processes: {', '.join(killed)}", flush=True)
        except Exception as e:
            print(f"[reload] kill_all failed: {e}", flush=True)
        # werkzeug marks its listening socket inheritable and names it in WERKZEUG_SERVER_FD; the new process must
        # not hold it, or its own bind of the port fails. Windows has no fcntl and its execv spawns a child.
        server_fd = os.environ.pop("WERKZEUG_SERVER_FD", None)
        if server_fd and server_fd.isdigit():
            try:
                if os.name == "nt":
                    os.set_handle_inheritable(int(server_fd), False)
                else:
                    os.set_inheritable(int(server_fd), False)
            except OSError as e:
                print(f"[reload] could not make the server socket non-inheritable: {e}", flush=True)
        try:
            import fcntl
            for fd in range(3, 4096):
                try:
                    flags = fcntl.fcntl(fd, fcntl.F_GETFD)
                    fcntl.fcntl(fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
                except OSError:
                    pass
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_reexec, daemon=True).start()
    return jsonify({"status": "reloading", "pid": os.getpid()}), 200


@app.route('/module_path')
def module_path():
    import ast

    src_module = request.args.get('src_module')
    if not src_module:
        return jsonify({"status": "error", "message": "No module specified"}), 400

    if not apphelpers.testfile_registry:
        test_runner.reload_tests()

    meta      = apphelpers.testfile_registry.get(src_module)
    full_path = meta.get("__full_path__") if meta else None

    if not full_path or not os.path.exists(full_path):
        return jsonify({"status": "error",
                        "message": f"Module not found in registry: {src_module}"}), 404

    try:
        with open(full_path, 'r') as f:
            source = f.read()
        tree = ast.parse(source)
        cfg  = None
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == 'CONFIG'
                            for t in node.targets)):
                cfg = ast.literal_eval(node.value)
                break
        if cfg is None:
            return jsonify({"status": "error", "message": "No CONFIG found in file"}), 404

        repaired_cfg, repair_log = repair_config(cfg, cfg)
        if repair_log:
            print(f"[module_path] {len(repair_log)} repair(s) for {src_module}:")
            for e in repair_log:
                print(f"  [{e['scope']}] {e['key']}: {e['old']!r} → {e['new']!r}")

        return jsonify({"status": "success", "config": repaired_cfg,
                        "repairs": repair_log})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/clone_as_new')
def clone_as_new():
    import importlib

    src_module = request.args.get('src_module')
    target_id  = request.args.get('target_id')

    if not all([src_module, target_id]):
        return jsonify({"status": "error", "message": "Missing parameters"}), 400

    try:
        mod              = importlib.import_module(src_module)
        testfile_path    = os.path.abspath(mod.__file__)
        testfile_src_dir = os.path.dirname(testfile_path)
        module_config    = getattr(mod, 'CONFIG', {})

        dst_dir_from_client = request.args.get('target_path')

        SKIP = {'src_module', 'target_id', 'target_path', 'testlist_name', 'step_param_fixes'}
        client_overrides = {k: v for k, v in request.args.to_dict().items()
                            if k not in SKIP}

        new_vars = {**module_config, **client_overrides}

        step_fixes = []
        raw_step_fixes = request.args.get('step_param_fixes')
        if raw_step_fixes:
            try:
                step_fixes = json.loads(raw_step_fixes)
            except (TypeError, ValueError) as e:
                print(f"[clone_as_new] could not parse step_param_fixes: {e}")
                step_fixes = []
        fixed_config, ui_fix_log = apply_step_param_fixes(module_config, step_fixes)

        repaired_config, repair_log = repair_config(fixed_config, new_vars)
        repair_log = ui_fix_log + repair_log

        if repair_log:
            print(f"[clone_as_new] {len(repair_log)} repair(s) applied:")
            for entry in repair_log:
                print(f"  [{entry['scope']}] {entry['key']}: "
                      f"{entry['old']!r} → {entry['new']!r}")

        for k, v in client_overrides.items():
            if k in repaired_config and k not in ('structure', 'steps'):
                repaired_config[k] = v

        dest_dir, testlist_file = copybuildtest(
            src_dir=testfile_src_dir,
            outputname=target_id,
            dest_dir=dst_dir_from_client,
            testlist_name=request.args.get('testlist_name'),
            repaired_config=repaired_config,
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"status": "error", "message": str(e)}), 500

    return jsonify({
        "status":        "success",
        "src_path":      testfile_src_dir,
        "dst_dir":       dest_dir,
        "testlist_file": testlist_file,
        "config_used":   module_config,
        "repairs":       repair_log,
    }), 200


def _warm_container_caches():
    """Prime what a container page builds once per process: the step catalog, the build schema, every resolved
    testlist CONFIG, and each tracked container's build rows, store paths and slot git info."""
    import containercache, dispatchhelper
    t0 = time.time()
    try:
        dispatchhelper.canonical("run.terminate_all")
        buildhelper.ensure_schema()
        with apphelpers.registry_lock:
            cids = sorted({apphelpers.container_id(i.get("id"), i.get("system"))
                           for i in apphelpers.testfile_registry.values() if i.get("id")})
        app.jinja_env.get_template("test_detail.html")
        import apiv1 as _apiv1
        for cid in cids:
            children, cdir = containercache.lookup(cid)
            for m in children or []:
                _load_module_config(m, shared=True)
            if cdir and any((apphelpers.testfile_registry.get(m) or {}).get("vm_config")
                            or (apphelpers.testfile_registry.get(m) or {}).get("vm_matrix") for m in children or []):
                try:
                    _apiv1._vmconfigs_payload(cdir, children, cid)
                    containercache.get(cid, "vmgrid", containercache.stamp(cid),
                                       lambda: _apiv1._vm_grid_payload(cid, cdir, children))
                except Exception as e:
                    print(f"[warm] VM configs of {cid}: {type(e).__name__}: {e}")
            parent = (apphelpers.load_parent(cdir) if cdir else None) or {}
            if not children or not (parent.get("ab_testing") or parent.get("build_tracker")):
                continue
            buildhelper.list_builds(cid, limit=25)
            buildhelper.lane_state(cid, buildhelper.host_platform())
            slots = list(buildhelper.container_slots(cid))
            if len(slots) > 1:
                with apphelpers.registry_lock:
                    tools = [m for m in children if (apphelpers.testfile_registry.get(m) or {}).get("build_tool")]
                tool_cfgs = [(m, _load_module_config(m, shared=True) or {}) for m in tools]
                buildhelper.slot_map(cid, tool_cfgs)
    except Exception as e:
        print(f"[warm] container caches: {type(e).__name__}: {e}")
    print(f"[warm] container caches ready in {time.time() - t0:.1f}s")


@app.route("/test/<path:container>")
def test_details(container):
    report_name = request.args.get("report_name")
    test_runner.reload_tests()
    req_mark("reload")

    import containercache
    children, _cdir = containercache.lookup(container)
    with apphelpers.registry_lock:
        if not children or children[0] not in apphelpers.testfile_registry:
            return "Container not found", 404

        meta        = apphelpers.testfile_registry[children[0]]
        human_label = meta["id"]

        container_dirpath = None
        full_path = meta.get("__full_path__")
        if full_path:
            container_dirpath = os.path.dirname(os.path.abspath(full_path))
        container_parent = apphelpers.load_parent(container_dirpath) if container_dirpath else None
        container_description = (container_parent or {}).get("description")
        container_batch_all    = bool((container_parent or {}).get("batch_run_all"))
        container_batch_failed = bool((container_parent or {}).get("batch_run_failed"))
        container_batch_tools  = bool((container_parent or {}).get("batch_run_tools"))
        container_ab_testing   = bool((container_parent or {}).get("ab_testing"))
        container_build_tracker = (container_ab_testing
                                   or bool((container_parent or {}).get("build_tracker")))
        # release_lanes: build_output keys whose newest zip per platform gets a download row even with A/B on
        container_release_lanes = [str(k) for k in ((container_parent or {}).get("release_lanes") or [])]
        container_tool_registry = bool((container_parent or {}).get("tool_registry"))
        container_activity_thumbs = bool((container_parent or {}).get("activity_thumbnails"))
        container_vm_registry = bool((container_parent or {}).get("vm_registry"))
        container_status_by_platform = bool((container_parent or {}).get("status_by_platform"))
        container_hide_unreported = (container_parent or {}).get("status_hide_unreported") is not False
        if request.args.get("hide_unreported") in ("0", "1"):
            container_hide_unreported = request.args.get("hide_unreported") == "1"
        # ?status=platform|latest: preview of an unsaved choice
        requested_status = (request.args.get("status") or "").strip().lower()
        if requested_status in ("platform", "latest"):
            container_status_by_platform = requested_status == "platform"
        container_view = apphelpers.parent_view(container_parent)
        # ?view=table|cards: layout for this request only
        requested_view = (request.args.get("view") or "").strip().lower()
        view_forced = requested_view in apphelpers.CONTAINER_VIEWS
        if view_forced:
            container_view = requested_view

        all_summaries  = db.get_all_reports_summary(test_parent_name=human_label, per_parent_limit=3)
        latest_status_rows = db.get_latest_namedteststatus(human_label)
        req_mark("status_db")

        summary_by_type = {}
        for s in latest_status_rows:
            if s["testparentname"] != human_label:
                continue
            types_field = s.get("types")
            if isinstance(types_field, list):
                summary_types = types_field
            else:
                summary_types = [t.strip() for t in (types_field or "").split(",") if t.strip()]
                if types_field and types_field.strip() not in summary_types:
                    summary_types.append(types_field.strip())
            for type_name in summary_types:
                summary_by_type.setdefault(type_name, []).append(s)

        _, mod_to_slug = testid.build_index(apphelpers.testfile_registry.keys())
        matching_tests, child_cfgs = [], {}
        for modname in children:
            info = apphelpers.testfile_registry[modname]
            test_copy = dict(info)
            test_copy["module"] = modname
            test_copy["slug"]   = mod_to_slug.get(modname, modname)
            test_copy["path"]   = apphelpers.project_relpath(info)
            test_copy["latest_status"] = {}
            for type_name in info.get("types", {}):
                type_summary = summary_by_type.get(type_name, [])
                if not type_summary:
                    test_copy["latest_status"][type_name] = None
                elif any(s["status"] in ("FAIL", "ERROR") for s in type_summary):
                    test_copy["latest_status"][type_name] = "FAIL"
                elif any(s["status"] == "WARN" for s in type_summary):
                    test_copy["latest_status"][type_name] = "WARN"
                elif any(s["status"] == "SKIP" for s in type_summary):
                    test_copy["latest_status"][type_name] = "SKIP"
                else:
                    test_copy["latest_status"][type_name] = "PASS"
            child_cfgs[modname] = _load_module_config(modname, shared=True) or {}
            test_copy["pause_label"] = _pause_step_label(child_cfgs[modname])
            test_copy["discard_writes_label"] = _discard_writes_label(child_cfgs[modname])
            test_copy["host_flag"] = hostflags.required_flag(modname)
            test_copy["host_flag_ok"] = (not test_copy["host_flag"]
                                         or test_copy["host_flag"] in hostflags.host_flags())
            matching_tests.append(test_copy)

    req_mark("configs")
    container_plan = _container_plan_rows(children, container_dirpath)

    # keyed by container id (URL slug); per lane: {lane: {slot: state}}
    tracked_builds, ab_selection = [], {}
    latest_builds = []          # build_tracker without ab_testing: [{lane, label, rows: newest build per platform}]
    tracked_extra = 0
    ab_state = {}
    # ?plat=: host type the A/B pins are viewed/edited for (default: this host)
    pin_platform = request.args.get("plat")
    if pin_platform not in buildhelper.PLATFORMS or pin_platform == "any":
        pin_platform = buildhelper.host_platform()
    build_slots = list(buildhelper.container_slots(container))
    run_slots = []
    build_input = {s: {} for s in build_slots}
    slot_workdir = {s: (None, False) for s in build_slots}
    slot_map = None
    if container_build_tracker:
        tracked_builds = buildhelper.list_builds(container, limit=25)
        ab_state       = buildhelper.lane_state(container, pin_platform)
        ab_selection   = {k: {s: st["build"] for s, st in lane.items()}
                          for k, lane in ab_state.items()}
        build_input    = buildhelper.get_build_inputs(container)
        # a slot's resolved build can be older than the newest 25 (other host types, stale fallback): list it so its pill shows
        listed = {b["id"] for b in tracked_builds}
        for lane in ab_selection.values():
            for b in lane.values():
                if b and b["container"] == container and b["id"] not in listed:
                    tracked_builds.append(b)
                    listed.add(b["id"])
                    tracked_extra += 1
        tracked_builds.sort(key=lambda b: -b["id"])
        run_slots = [sl for sl in build_slots if any(lane.get(sl) for lane in ab_selection.values())]
        if not container_ab_testing or container_release_lanes:
            # no A/B: one row per lane x platform = the newest stored build there (what a plain run uses on that host type);
            # with A/B, only the PARENT release_lanes, so each release zip has its download
            for b in buildhelper.list_builds(container, limit=500):
                if b["container"] != container or not (b["store_exists"] or buildhelper.is_system(b)):
                    continue
                if container_ab_testing and b["output_key"] not in container_release_lanes:
                    continue
                lane = next((l for l in latest_builds if l["lane"] == b["output_key"]), None)
                if lane is None:
                    lane = {"lane": b["output_key"], "label": buildhelper.lane_label(b["output_key"]), "rows": []}
                    latest_builds.append(lane)
                if all(r["platform"] != b["platform"] for r in lane["rows"]):
                    lane["rows"].append(b)
            order = list(buildhelper.KEY_LABELS)
            latest_builds.sort(key=lambda l: (order.index(l["lane"]) if l["lane"] in order else len(order), l["lane"]))
        tool_cfgs = [(tc["module"], child_cfgs[tc["module"]])
                     for tc in matching_tests if tc.get("build_tool")]
        slot_workdir = {sl: buildhelper.slot_workdir(container, sl, tool_cfgs)
                        for sl in build_slots}
        if len(build_slots) > 1:
            slot_map = buildhelper.slot_map(container, tool_cfgs)
    tool_registry = []
    if container_tool_registry:
        declared = {n: m for m in children
                    for n in (apphelpers.testfile_registry[m].get("tool_outputs") or [])
                    if apphelpers.testfile_registry[m].get("tool_build")}
        tool_registry = buildhelper.tool_registry(container, declared)
    if container_ab_testing and ab_state:
        container_lanes = list(ab_state)
        for test_copy in matching_tests:
            try:
                cfg = child_cfgs[test_copy["module"]]
                test_copy["build_lanes"] = buildhelper.consumed_keys(
                    cfg, cfg.get("steps") or [], container_lanes)
            except Exception as e:
                print(f"[test_details] lanes for {test_copy['module']}: {e}")
                test_copy["build_lanes"] = []
    slot_runs, status_platforms = {}, []
    if container_ab_testing:
        slot_runs, run_platforms = buildhelper.latest_slot_runs(container)
        if container_status_by_platform:
            status_platforms = run_platforms
    for test_copy in matching_tests:
        test_copy["slot_runs"] = slot_runs.get(test_copy["module"], {})
    dep_view = {"parents": [], "children": []}
    try:
        dep_view = buildhelper.dependency_view(container)
        dep_stale = buildhelper.dependency_staleness(container) if dep_view["parents"] else {}
    except Exception as e:
        print(f"[test_details] dependencies of {container}: {e}")
        dep_stale = {}
    for test_copy in matching_tests:
        test_copy["dep_stale"] = dep_stale.get(test_copy["module"], {})

    req_mark("builds")
    failure_logs = db.get_failed_steps_log(human_label)

    reports_by_variant = {}
    for r in all_summaries:
        filename = os.path.basename(r[0])
        if report_name is not None and report_name not in filename:
            continue
        variant_id = r[4]
        reports_by_variant.setdefault(variant_id, []).append({
            "filename":  filename,
            "filepath":  r[0],
            "duration":  r[1],
            "status":    r[2],
            "timestamp": r[3],
        })


    for test_copy in matching_tests:
        test_copy["reports"] = reports_by_variant.get(test_copy["module"], [])
    req_mark("failures")

    return render_template(
        "test_detail.html",
        testname=human_label,
        test_info=matching_tests,
        slug=container,
        project_path=apphelpers.project_relpath(meta),
        proj_rel=lambda p, _d=(os.path.dirname(meta['__full_path__']) if meta and meta.get('__full_path__') else None):
            (apphelpers.safe_relpath(p, _d) if _d and p and os.path.isabs(p) else p),
        container_description=container_description,
        container_batch_all=container_batch_all,
        container_batch_failed=container_batch_failed,
        container_batch_tools=container_batch_tools,
        container_build_tracker=container_build_tracker,
        container_tool_registry=container_tool_registry,
        tool_registry=tool_registry,
        container_activity_thumbs=container_activity_thumbs,
        dep_parents=dep_view["parents"],
        dep_children=dep_view["children"],
        activity_charts=(activityreport.list_charts(container, limit=12) if container_activity_thumbs else []),
        container_vm_registry=(container_vm_registry
                               or any(t.get("vm_config") or t.get("vm_matrix") for t in matching_tests)),
        container_ab_testing=container_ab_testing,
        status_platforms=status_platforms,
        hide_unreported=container_hide_unreported,
        tracked_builds=tracked_builds,
        tracked_extra=tracked_extra,
        latest_builds=latest_builds,
        ab_selection=ab_selection,
        ab_state=ab_state,
        pin_platform=pin_platform,
        build_store=buildhelper.BUILD_STORE,
        pin_platforms=[p for p in buildhelper.PLATFORMS if p != 'any'],
        system_presets=buildhelper.SYSTEM_PRESETS,
        lane_labels={k: buildhelper.lane_label(k) for k in ab_state},
        host_platform=buildhelper.host_platform(),
        host_flags=hostflags.host_flags(),
        container_host_arch_gating=bool((container_parent or {}).get("host_arch_gating")),
        container_distributed=bool((container_parent or {}).get("distributed_batch")),
        container_batch_presets=apphelpers.batch_presets(container_parent),
        build_input=build_input,
        build_slots=build_slots,
        slot_labels=buildhelper.slot_labels(container),
        ab_follow_latest=bool((container_parent or {}).get("ab_follow_latest")),
        collapsed_sections=list((container_parent or {}).get("collapsed_sections") or []),
        run_slots=run_slots,
        slot_workdir=slot_workdir,
        slot_map=slot_map,
        ab_orders=list(buildhelper.AB_ORDERS),
        container_view=container_view,
        container_views=list(apphelpers.CONTAINER_VIEWS),
        view_forced=view_forced,
        container_plan=container_plan,
        failure_logs=failure_logs,
    )


def _container_plan_rows(children, container_dirpath):
    """Container plan as table rows: one per template and matrix, with the testlists that reference it (counted from each child's UNEXPANDED steps)."""
    if not container_dirpath:
        return []
    try:
        plan = stepplan.load_plan(container_dirpath)
    except stepplan.PlanError as e:
        return [{"kind": "error", "id": "__testplan__.py", "label": str(e),
                 "used_by": [], "step_count": 0}]
    if not plan:
        return []

    import apiv1
    usage = {}
    # first testlist using each item (target of "Edit steps")
    usage_mods = {}
    for modname in children:
        with apphelpers.registry_lock:
            info = apphelpers.testfile_registry.get(modname) or {}
        full_path = info.get("__full_path__")
        if not full_path or not os.path.exists(full_path):
            continue
        try:
            cfg = apiv1._extract_config(full_path)
        except Exception:
            continue
        labels = sorted(info.get("types") or {}) or [modname.split(".")[-1]]
        for entry in (cfg.get("steps") or []):
            kind = stepplan.entry_kind(entry)
            key = entry.get("use") if kind == "template" else entry.get("matrix")
            if not key:
                continue
            usage_mods.setdefault(key, modname)
            for lbl in labels:
                usage.setdefault(key, [])
                if lbl not in usage[key]:
                    usage[key].append(lbl)

    rows = []
    for tid, tpl in (plan.get("templates") or {}).items():
        steps = (tpl or {}).get("steps") or []
        rows.append({
            "kind": "template", "id": tid,
            "label": (tpl or {}).get("label") or tid,
            "description": (tpl or {}).get("description") or "",
            "step_count": len(steps), "cell_count": None,
            "expands_to": len(steps),
            "used_by": usage.get(tid, []),
            "edit_test": usage_mods.get(tid),
            "axes": [],
        })
    for mid, mtx in (plan.get("matrices") or {}).items():
        steps = (mtx or {}).get("steps") or []
        try:
            cells = stepplan.matrix_cells({"matrix": mid}, plan)
        except stepplan.PlanError:
            cells = (mtx or {}).get("cells") or []
        rows.append({
            "kind": "matrix", "id": mid,
            "label": (mtx or {}).get("label") or mid,
            "description": (mtx or {}).get("description") or "",
            "step_count": len(steps), "cell_count": len(cells),
            "expands_to": sum(len(steps) - len(c.get("skip") or []) for c in cells),
            "used_by": usage.get(mid, []),
            "edit_test": usage_mods.get(mid),
            "axes": _matrix_axis_summary(cells),
        })
    rows.sort(key=lambda r: (r["kind"] != "matrix", r["label"].lower()))
    return rows


def _matrix_axis_summary(cells):
    """Varying values of a matrix as (name, [values]); derived from the cells, constants omitted."""
    skip = {"id", "label", "description", "override", "skip", "wav",
            "call_no", "prev_call", "prev_rate", "prev_bits", "slug",
            "verdict", "probe_verb"}
    seen = {}
    for cell in cells:
        for k, v in (cell or {}).items():
            if k in skip or isinstance(v, (dict, list)):
                continue
            seen.setdefault(k, [])
            if v not in seen[k]:
                seen[k].append(v)
    return [{"name": k, "choices": v} for k, v in seen.items()
            if 2 <= len(v) <= 12]


def _pause_step_label(cfg: dict) -> str | None:
    """First 'pause_on' step label of a testlist's CONFIG (step number = enumerate(steps, 1) as test_runner.run_tests); None if none."""
    for i, step in enumerate(cfg.get("steps", []), 1):
        if test_runner._pause_flag(step.get("pause_on", False)):
            return f"PAUSE - STEP{i}"
    return None


def _discard_writes_label(cfg: dict) -> str | None:
    """'discard_writes' badge: testlist has a step whose param sets hdd1_persist false explicitly (C: overlay rebuilt each run, see dispatch_functions._prepare_hdd_overlay). Flag name only, no STEPx."""
    for step in cfg.get("steps", []):
        param = step.get("param", {})
        if "hdd1_persist" in param and not test_runner._pause_flag(param["hdd1_persist"]):
            return "discard_writes"
    return None


_resolved_cfg_cache = {}  # src_module -> (source signature, resolved CONFIG)


def _load_module_config(src_module: str, shared: bool = False) -> dict | None:
    """CONFIG dict of a testlist module (slug or module dot-path), with plan references expanded. Shared by module_path, test_details, api_build_artifacts.
    The literal on-disk form is apiv1._raw_config.
    Resolved once per stamp of the module's own dir, its testlists, parent and plans; not per page load.
    shared=True returns the cached dict itself: the caller must not modify it.
    """
    import apiv1, containercache
    full_path = apiv1._full_path(src_module)
    if not full_path:
        return None
    sig = containercache.dir_stamp(os.path.dirname(os.path.abspath(full_path)))
    hit = _resolved_cfg_cache.get(src_module)
    if sig is not None and hit and hit[0] == sig:
        resolved = hit[1]
    else:
        try:
            cfg = apiv1._extract_config(full_path)
        except ValueError:
            return None
        resolved, _notes = stepplan.resolve_config(cfg, full_path, strict=False)
        if sig is not None:
            _resolved_cfg_cache[src_module] = (sig, resolved)
    return resolved if (shared or resolved is None) else copy.deepcopy(resolved)


@app.route("/api/test_description/<path:test_id>", methods=["GET", "POST"])
def api_test_description(test_id):
    import apiv1
    full_path = apiv1._full_path(test_id)
    if not full_path or not os.path.exists(full_path):
        return jsonify({"status": "error",
                        "message": f"No testlist file on disk for: {test_id}"}), 404

    if request.method == "GET":
        cfg = _load_module_config(test_id)
        if cfg is None:
            return jsonify({"status": "error",
                            "message": f"Could not read CONFIG for: {test_id}"}), 404
        return jsonify({"status": "ok", "id": test_id,
                        "description": cfg.get("description", "")})

    body = request.get_json(silent=True) or {}
    if "description" not in body:
        return jsonify({"status": "error",
                        "message": "POST body must contain 'description'"}), 400
    description = body["description"]
    if description is None:
        description = ""
    if not isinstance(description, str):
        return jsonify({"status": "error",
                        "message": "'description' must be a string"}), 400

    try:
        update_config_in_file(full_path, {"description": description})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

    return jsonify({"status": "ok", "id": test_id, "description": description,
                    "written_to": full_path})


@app.route("/api/build_artifacts/<path:test_id>")
def api_build_artifacts(test_id):
    """Build artifacts for a test (slug or dot-path): latest run from DB, else derived from the testlist's CONFIG (same as GET /api/v1/tests/<id>/artifacts).
    Response: {artifacts: [{artifact_key, artifact_path, exists_on_disk, file_size}]}
    """
    test_runner.reload_tests()
    test_id = testid.resolve(test_id, apphelpers.testfile_registry.keys()) or test_id

    artifacts = db.get_latest_build_artifacts(test_id)

    if not artifacts:
        try:
            cfg = _load_module_config(test_id)
            if cfg:
                from repair_config import repair_config
                repaired, _ = repair_config(cfg, cfg)
                artifacts = db.extract_build_artifacts(repaired)
        except Exception as e:
            return jsonify({"error": str(e), "artifacts": []}), 500

    return jsonify({"artifacts": artifacts})


@app.route("/api/teststep_dirlist", methods=["POST"])
def teststep_dirlist():
    config    = request.json
    base_dir  = config.get("projbasedir", "")
    proj_dir  = config.get("projdir", "")
    full_path = os.path.abspath(os.path.join(base_dir, proj_dir))

    resolved_paths = apphelpers.resolve_meta(config, config)

    files_found = []
    if os.path.exists(full_path):
        for root, dirs, files in os.walk(full_path):
            for file in files:
                rel_path = os.path.relpath(os.path.join(root, file), full_path)
                files_found.append(rel_path)

    return jsonify({
        "project_root":    full_path,
        "exists":          os.path.exists(full_path),
        "files_on_disk":   files_found,
        "resolved_config": resolved_paths,
    })


@app.route("/api/scan_drivers", methods=["POST"])
def scan_drivers():
    """Scan the project's src/ for cc65 driver binaries (.emd, .mou, .ser, .joy, .tgi).
    Body: full CONFIG (or resolved vars).
    Returns {"src_dir": "/resolved/src/path", "exists": true,
             "drivers": [{"filename": "c64-reu.emd", "path_token": "{src}c64-reu.emd", "label": "c64-reu", "ext": ".emd"}, ...]}
    """
    config = request.json or {}

    resolved = apphelpers.resolve_meta(config, config)
    src_dir  = resolved.get("src", "").rstrip("/")

    DRIVER_EXTS = {".emd", ".mou", ".ser", ".joy", ".tgi"}

    drivers = []
    exists  = os.path.isdir(src_dir)
    if exists:
        for fname in sorted(os.listdir(src_dir)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in DRIVER_EXTS:
                continue
            stem = os.path.splitext(fname)[0]          # e.g. "c64-reu"
            drivers.append({
                "filename":   fname,
                "path_token": "{src}" + fname,          # e.g. "{src}c64-reu.emd"
                "label":      stem,                     # e.g. "c64-reu"  (sanitized at assemble time)
                "ext":        ext,
            })

    return jsonify({
        "src_dir": src_dir,
        "exists":  exists,
        "drivers": drivers,
    })


@app.route("/api/make_disk_image", methods=["POST"])
def make_disk_image_route():
    """Create a blank FAT disk image for the current project (qemuhelpers.create_fat_disk_image from TESTSRC_HELPERDIR).
    Body: {"size_mb": 16, "path": "..."} or {"size_mb": 16, "config": {...}} (path = {projbasedir}{projdir}/{hdd1_img}); optional label, overwrite, image_name.
    """
    data      = request.json or {}
    size_mb   = data.get("size_mb")
    path      = data.get("path")
    label     = data.get("label", "")
    overwrite = bool(data.get("overwrite", False))

    if not path:
        config   = data.get("config") or {}
        resolved = apphelpers.resolve_meta(config, config)
        base     = str(resolved.get("projbasedir", "")).rstrip("/")
        projdir  = str(resolved.get("projdir", "")).strip("/")
        img      = data.get("image_name") or resolved.get("hdd1_img") or "hdd.img"
        if base and projdir:
            path = f"{base}/{projdir}/{img}"

    if not path or not size_mb:
        return jsonify({"status": "error",
                        "message": "need size_mb and (path or config with projbasedir/projdir)"}), 400

    abspath = os.path.abspath(path)
    if not testsrcpaths.under_sourcedir(abspath):
        return jsonify({"status": "error",
                        "message": f"path must be under /testsrc/sourcedir/: {abspath}"}), 400

    helper_file = os.path.join(TESTSRC_HELPERDIR, "qemuhelpers.py")
    if not os.path.isfile(helper_file):
        return jsonify({"status": "error", "message": "project has no qemuhelpers.py"}), 400

    spec = importlib.util.spec_from_file_location("qemuhelpers_diskutil", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return jsonify({"status": "error", "message": f"failed to load qemuhelpers: {e}"}), 500
    if not hasattr(mod, "create_fat_disk_image"):
        return jsonify({"status": "error",
                        "message": "create_fat_disk_image not found in qemuhelpers"}), 400

    ok, msg = mod.create_fat_disk_image(abspath, size_mb, label=label, overwrite=overwrite)
    return jsonify({"status": "ok" if ok else "error", "message": msg, "path": abspath}), \
           (200 if ok else 500)


@app.route("/api/list_disk_images", methods=["GET"])
def list_disk_images():
    """Disk-image file references (.img/.qcow2/...) across all registered testlists' CONFIG -> de-duplicated list of absolute paths with existence + size."""
    import ast
    test_runner.reload_tests()
    IMG_EXTS = (".img", ".qcow2", ".qcow", ".vfd", ".ima")
    seen = {}
    for modname, meta in apphelpers.testfile_registry.items():
        full_path = meta.get("__full_path__")
        if not full_path or not os.path.exists(full_path):
            continue
        try:
            tree = ast.parse(open(full_path).read())
            cfg = None
            for node in ast.walk(tree):
                if (isinstance(node, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "CONFIG" for t in node.targets)):
                    cfg = ast.literal_eval(node.value)
                    break
        except Exception:
            continue
        if not cfg:
            continue
        resolved = apphelpers.resolve_meta(cfg, cfg)
        base    = str(resolved.get("projbasedir", "")).rstrip("/")
        projdir = str(resolved.get("projdir", "")).strip("/")
        projpath = f"{base}/{projdir}" if base and projdir else None
        for k, v in resolved.items():
            if not isinstance(v, str) or not v.lower().endswith(IMG_EXTS):
                continue
            p = v if v.startswith("/") else (f"{projpath}/{v}" if projpath else None)
            if not p:
                continue
            ap = os.path.abspath(p)
            if ap in seen:
                continue
            exists = os.path.isfile(ap)
            seen[ap] = {
                "path": ap, "filename": os.path.basename(ap), "key": k,
                "exists": exists,
                "size_mb": round(os.path.getsize(ap) / (1024 * 1024), 1) if exists else None,
                "project": projdir or modname,
            }
    images = sorted(seen.values(), key=lambda x: (not x["exists"], x["path"]))
    return jsonify({"images": images})


@app.route("/api/clone_disk_image", methods=["POST"])
def clone_disk_image_route():
    """Clone a disk image into the project. Body: {"source_path": "...", "config": {...}} (dest {projbasedir}{projdir}/{hdd1_img}) or {"source_path": "...", "path": "..."};
    optional size_mb (grow: file copy non bootable image), image_name, overwrite. Exact copy without size_mb.
    """
    data      = request.json or {}
    src       = data.get("source_path")
    size_mb   = data.get("size_mb") or None
    overwrite = bool(data.get("overwrite", False))
    dst       = data.get("path")

    if not dst:
        config   = data.get("config") or {}
        resolved = apphelpers.resolve_meta(config, config)
        base     = str(resolved.get("projbasedir", "")).rstrip("/")
        projdir  = str(resolved.get("projdir", "")).strip("/")
        img      = data.get("image_name") or resolved.get("hdd1_img") or "hdd.img"
        if base and projdir:
            dst = f"{base}/{projdir}/{img}"

    if not src or not dst:
        return jsonify({"status": "error",
                        "message": "need source_path and (path or config with projbasedir/projdir)"}), 400
    if not testsrcpaths.under_sourcedir(dst):
        return jsonify({"status": "error",
                        "message": f"destination must be under /testsrc/sourcedir/: {dst}"}), 400

    helper_file = os.path.join(TESTSRC_HELPERDIR, "qemuhelpers.py")
    spec = importlib.util.spec_from_file_location("qemuhelpers_diskutil", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return jsonify({"status": "error", "message": f"failed to load qemuhelpers: {e}"}), 500
    if not hasattr(mod, "clone_disk_image"):
        return jsonify({"status": "error", "message": "clone_disk_image not found in qemuhelpers"}), 400

    ok, msg = mod.clone_disk_image(src, os.path.abspath(dst), size_mb=size_mb, overwrite=overwrite)
    return jsonify({"status": "ok" if ok else "error", "message": msg,
                    "path": os.path.abspath(dst)}), (200 if ok else 500)


def _load_artifacthelpers():
    """Load the projects artifacthelpers module fresh -> (module, error_str)."""
    helper_file = os.path.join(TESTSRC_HELPERDIR, "mediahelpers.py")
    if not os.path.isfile(helper_file):
        return None, "project has no mediahelpers.py"
    spec = importlib.util.spec_from_file_location("artifacthelpers_diskutil", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return None, f"failed to load artifacthelpers: {e}"
    return mod, None


def _guard_sourcedir(path):
    """return abspath if it's under /testsrc/sourcedir/, else None."""
    ap = os.path.abspath(str(path))
    return ap if testsrcpaths.under_sourcedir(ap) else None


@app.route("/store")
@nav("Store")
def store():
    """Store: VM disks, media and program files, build and tool objects, disk usage; the disk builder is a tab."""
    test_runner.reload_tests()
    return render_template("store.html")


@app.route("/diskbuilder")
def diskbuilder():
    """Old address of the Store page."""
    return redirect("/store#tab=builder")


@app.route("/api/list_artifacts", methods=["GET"])
def list_artifacts_route():
    mod, err = _load_artifacthelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    return jsonify({"status": "ok", "artifacts": mod.list_artifacts()})


@app.route("/api/capture_artifact", methods=["POST"])
def capture_artifact_route():
    """Freeze a DOS dir from a disk image into a reusable artifact. Body: {"name","source_img","dos_dir", optional "dest","description","overwrite"}."""
    data = request.json or {}
    mod, err = _load_artifacthelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    src = _guard_sourcedir(data.get("source_img", ""))
    if not src:
        return jsonify({"status": "error",
                        "message": "source_img must be under /testsrc/sourcedir/"}), 400
    if not data.get("name") or not data.get("dos_dir"):
        return jsonify({"status": "error", "message": "need name and dos_dir"}), 400
    ok, msg = mod.capture_artifact(
        data["name"], src, data["dos_dir"],
        dest=data.get("dest"), description=data.get("description", ""),
        overwrite=bool(data.get("overwrite", False)))
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 500)


@app.route("/api/inject_artifact", methods=["POST"])
def inject_artifact_route():
    """Copy an artifact into a disk image. Body: {"name","hdd_img_path", optional "dest"} or {"name","config"}."""
    data = request.json or {}
    mod, err = _load_artifacthelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    path = data.get("hdd_img_path")
    if not path:
        config   = data.get("config") or {}
        resolved = apphelpers.resolve_meta(config, config)
        base     = str(resolved.get("projbasedir", "")).rstrip("/")
        projdir  = str(resolved.get("projdir", "")).strip("/")
        img      = data.get("image_name") or resolved.get("hdd1_img") or "hdd.img"
        if base and projdir:
            path = f"{base}/{projdir}/{img}"
    hdd = _guard_sourcedir(path or "")
    if not hdd or not data.get("name"):
        return jsonify({"status": "error",
                        "message": "need name and (hdd_img_path or config) under /testsrc/sourcedir/"}), 400
    ok, msg = mod.inject_artifact(data["name"], hdd, dest=data.get("dest"),
                                  apply_bootfiles=bool(data.get("apply_bootfiles", False)))
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 500)


@app.route("/api/remove_from_disk", methods=["POST"])
def remove_from_disk_route():
    """delete a directory tree off a disk image. Body: {"dest","hdd_img_path"}."""
    data = request.json or {}
    mod, err = _load_artifacthelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    hdd = _guard_sourcedir(data.get("hdd_img_path", ""))
    if not hdd or not data.get("dest"):
        return jsonify({"status": "error",
                        "message": "need dest and hdd_img_path under /testsrc/sourcedir/"}), 400
    ok, msg = mod.remove_dir_from_disk(data["dest"], hdd)
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 500)


def _load_qemuhelpers():
    """load the project's qemuhelpers module fresh. Returns (module, error)."""
    helper_file = os.path.join(TESTSRC_HELPERDIR, "qemuhelpers.py")
    if not os.path.isfile(helper_file):
        return None, "project has no qemuhelpers.py"
    spec = importlib.util.spec_from_file_location("qemuhelpers_diskutil", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return None, f"failed to load qemuhelpers: {e}"
    return mod, None


@app.route("/api/list_projects", methods=["GET"])
def list_projects_route():
    """list registered testlists with parent projectdir"""
    test_runner.reload_tests()
    out = []
    for modname, meta in apphelpers.testfile_registry.items():
        fp = meta.get("__full_path__")
        if not fp:
            continue
        out.append({
            "testlist": fp,
            "dir": os.path.dirname(fp),
            "name": os.path.basename(os.path.dirname(fp)),
            "testlist_file": os.path.basename(fp),
        })
    out.sort(key=lambda x: x["name"])
    return jsonify({"status": "ok", "projects": out})


@app.route("/api/create_disk", methods=["POST"])
def create_disk_route():
    """Create a disk image in a testlist's parent dir. Body: {"testlist_path" | "dir","disk_name","media","fat_bits","size_mb" | "size_kb", optional "bootable","make_src_dir","overwrite"}."""
    data = request.json or {}
    mod, err = _load_qemuhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400

    tl = data.get("testlist_path")
    target_dir = data.get("dir") or (os.path.dirname(tl) if tl else None)
    if not target_dir:
        return jsonify({"status": "error", "message": "need testlist_path or dir"}), 400
    target_dir = os.path.abspath(target_dir)
    if not testsrcpaths.under_sourcedir(target_dir) or not os.path.isdir(target_dir):
        return jsonify({"status": "error",
                        "message": f"dir must be an existing dir under /testsrc/sourcedir/: {target_dir}"}), 400

    disk_name = os.path.basename(str(data.get("disk_name", "")).strip())
    if not disk_name or disk_name in (".", ".."):
        return jsonify({"status": "error", "message": "invalid disk_name"}), 400

    path = os.path.join(target_dir, disk_name)
    ok, msg = mod.create_disk_image(
        path,
        size_mb=data.get("size_mb") or None,
        size_kb=data.get("size_kb") or None,
        fat_bits=data.get("fat_bits"),
        media=data.get("media", "hdd"),
        bootable=bool(data.get("bootable", False)),
        make_src_dir=bool(data.get("make_src_dir", False)),
        overwrite=bool(data.get("overwrite", False)),
    )
    return jsonify({"status": "ok" if ok else "error", "message": msg, "path": path}), \
           (200 if ok else 500)


@app.route("/api/disk_toplevel", methods=["GET"])
def disk_toplevel_route():
    """list the top level dirs on a disk image. use: ?path=..."""
    mod, err = _load_artifacthelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    hdd = _guard_sourcedir(request.args.get("path", ""))
    if not hdd:
        return jsonify({"status": "error", "message": "path must be under /testsrc/sourcedir/"}), 400
    ok, res = mod.list_disk_toplevel(hdd)
    if not ok:
        return jsonify({"status": "error", "message": res}), 500
    return jsonify({"status": "ok", "dirs": res})


def _load_medialibhelpers():
    """Load the project's medialibhelpers module fresh. Returns (module, error)."""
    helper_file = os.path.join(TESTSRC_HELPERDIR, "mediahelpers.py")
    if not os.path.isfile(helper_file):
        return None, "project has no mediahelpers.py"
    spec = importlib.util.spec_from_file_location("medialibhelpers_diskutil", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return None, f"failed to load medialibhelpers: {e}"
    return mod, None


@app.route("/api/list_media", methods=["GET"])
def list_media_route():
    """List indexed media. Query: ?kind=floppy|iso|hdd (optional)."""
    mod, err = _load_medialibhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    return jsonify({"status": "ok", "root": mod.IMAGES_ROOT,
                    "media": mod.list_media(kind=request.args.get("kind") or None)})


@app.route("/api/scan_media", methods=["POST"])
def scan_media_route():
    """Rescan /testsrc/images for media files, preserving existing annotations."""
    mod, err = _load_medialibhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    ok, msg = mod.scan_media()
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 500)


@app.route("/api/update_media", methods=["POST"])
def update_media_route():
    """Annotate an indexed item. Body: {"id", optional "shortname","description","kind","platform"}."""
    data = request.json or {}
    mod, err = _load_medialibhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    if not data.get("id"):
        return jsonify({"status": "error", "message": "need id"}), 400
    ok, msg = mod.update_media(data["id"], shortname=data.get("shortname"),
                              description=data.get("description"), kind=data.get("kind"),
                              platform=data.get("platform"))
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 400)


@app.route("/api/forget_media", methods=["POST"])
def forget_media_route():
    """Drop the index row for an item whose file is gone. Body: {"id"}. Index only."""
    data = request.json or {}
    mod, err = _load_medialibhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    if not data.get("id"):
        return jsonify({"status": "error", "message": "need id"}), 400
    ok, msg = mod.forget_media(data["id"])
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 400)


@app.route("/api/export_media", methods=["POST"])
def export_media_route():
    """Copy a library floppy into a project dir. Body: {"id", "testlist_path" | "dir", optional "dest_name","overwrite"}."""
    data = request.json or {}
    mod, err = _load_medialibhelpers()
    if err:
        return jsonify({"status": "error", "message": err}), 400
    tl = data.get("testlist_path")
    target_dir = data.get("dir") or (os.path.dirname(tl) if tl else None)
    if not data.get("id") or not target_dir:
        return jsonify({"status": "error", "message": "need id and testlist_path or dir"}), 400
    dest_dir = _guard_sourcedir(target_dir)
    if not dest_dir:
        return jsonify({"status": "error",
                        "message": "destination must be under /testsrc/sourcedir/"}), 400
    ok, msg = mod.export_media(data["id"], dest_dir, dest_name=data.get("dest_name"),
                               overwrite=bool(data.get("overwrite", False)))
    return jsonify({"status": "ok" if ok else "error", "message": msg}), (200 if ok else 500)


@app.route("/instances")
@nav("Instances")
def instances_page():
    """return every process liveview.py can see, anything started by the test framework"""
    return render_template("instances.html")


INFO_CONTENT_PATH = os.path.join(BASE_DIR, "info_content.txt")

@app.route("/settings")
@nav("Settings", align="right")
def settings_page():
    """Global UI theme, cluster auth, and the about text from info_content.txt."""
    try:
        with open(INFO_CONTENT_PATH, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        raw = ""
    return render_template("settings.html", content=render_info_markup(raw),
                           theme=uitheme.load(), theme_options=uitheme.options())


@app.route("/info")
def info_page():
    return redirect(url_for("settings_page"))


def get_dynamic_action_schema(output_data):
    return {
        func_name: output_data["schemas"].get(func_name, {})
        for func_name in output_data["functions"]
    }


def sync_test_data(module_name, new_steps, new_build_config):
    meta = apphelpers.testfile_registry.get(module_name)
    if not meta or "__full_path__" not in meta:
        return False, f"Registry lookup failed for {module_name}"

    file_path = meta["__full_path__"]
    if not os.path.exists(file_path):
        return False, f"File not found on disk: {file_path}"

    try:
        updates = {k: v for k, v in {**new_build_config, "steps": new_steps}.items()
                   if k != "snap_registry"}
        update_config_in_file(file_path, updates)
        return True, "Successfully synced steps and build config to disk"
    except Exception as e:
        return False, str(e)


import authz
import notes
import storehelper
import tasktrace
import apitraffic
apitraffic.install(app)   # first, so its timer runs before authz and tasktrace
import reqprofile
reqprofile.install(app)   # ?_profile=1 from this host or a cluster caller
tasktrace.init_app(app)
authz.init_app(app)
app.register_blueprint(api_v1)


def _notes_scope(scope, refs):
    """A container id that has testlists, or "global"; with no scope given, the first test ref's container."""
    import apiv1
    runhelper.ensure_registry()
    if not scope:
        for r in refs:
            if r["type"] == "test":
                meta = apiv1._meta(r["value"])
                if not meta:
                    raise notes.NoteError(f"unknown test {r['value']}", 404)
                return testid.container_id(meta["id"], meta.get("system"))
            if r["type"] == "container":
                scope = r["value"]
                break
    if not scope or scope == "global":
        return "global"
    with apphelpers.registry_lock:
        if not testid.resolve_container(scope, apphelpers.testfile_registry):
            raise notes.NoteError(f"unknown container {scope!r} (ids carry an arch suffix, e.g. "
                                  "86box-remote-monitor--i386)", 404)
    return scope


app.register_blueprint(notes.make_blueprint(_notes_scope))
app.register_blueprint(storehelper.make_blueprint())


import testlistops
from newprojecthelper import update_parent_in_file


def _registry_entries():
    runhelper.ensure_registry()
    with apphelpers.registry_lock:
        return {m: dict(i) for m, i in apphelpers.testfile_registry.items()}


def _entries_in(directory):
    d = os.path.abspath(directory)
    return {m: i for m, i in _registry_entries().items()
            if i.get("__full_path__") and os.path.dirname(os.path.abspath(i["__full_path__"])) == d}


def _testlist_busy(module, slug):
    """Where the testlist is queued or running, cluster-wide, else None."""
    import clusterhelper
    from appstate import run_registry
    needles = (f'"{module}"', f'"{slug}"')
    try:
        act = json.dumps(clusterhelper.activity(), default=str)
        if any(n in act for n in needles):
            return "queued or running in the cluster (GET /api/v1/cluster/activity)"
        runs = json.dumps(run_registry.snapshot(), default=str)
        if any(n in runs for n in needles):
            return "a run on this host uses it (GET /api/v1/runs)"
    except Exception as e:
        return f"could not check cluster activity: {e}"
    return None


def _vm_consumers(directory, vm_id):
    import vmconfig
    try:
        entries, _ = vmconfig.scan(directory)
    except Exception:
        return []
    out = []
    for m, i in _entries_in(directory).items():
        spec = i.get("vm_matrix")
        if not spec:
            continue
        try:
            if any(vmconfig.split_cell(c)[0] == vm_id for c in vmconfig.select(spec, entries)):
                out.append(m)
        except Exception:
            out.append(m)
    return out


def _container_dir_any(cid):
    """Dir of a container id, including a registered container with no testlists yet."""
    import apiv1
    import projecthelper
    d = apiv1._container_dir(cid)[1]
    if d:
        return d
    for row in projecthelper.list_registered():
        if row.get("container") == cid and not row.get("error"):
            return row.get("dir") or row.get("path") or projecthelper._abs(row["rel_dir"])
    return None


def _scope_for(directory):
    for i in _entries_in(directory).values():
        return testid.container_id(i["id"], i.get("system"))
    import projecthelper
    d = os.path.abspath(directory)
    for row in projecthelper.list_registered():
        if projecthelper._abs(row["rel_dir"]) == d and row.get("container"):
            return row["container"]
    return "global"


def _testlistops_ctx():
    import apiv1
    return testlistops.Ctx(
        root=TESTLIST_ROOT, db_path=storagepaths.path("report_db"), meta=apiv1._meta,
        all_meta=lambda: list(_registry_entries().values()),
        container_dir=_container_dir_any,
        scope_for=_scope_for,
        siblings=lambda d: {m: list((i.get("types") or {}).keys()) for m, i in _entries_in(d).items()},
        busy=_testlist_busy, reload=lambda: test_runner.reload_tests(),
        parent_of=lambda d: apphelpers.load_parent(d) or {},
        write_config=update_config_in_file, write_parent=update_parent_in_file,
        vm_consumers=_vm_consumers)


app.register_blueprint(testlistops.make_blueprint(_testlistops_ctx))


route_file = os.path.join(TESTSRC_HELPERDIR, 'customflaskroutes.py')
if os.path.isfile(route_file):
    spec   = importlib.util.spec_from_file_location('custom_routes', route_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app.jinja_loader = ChoiceLoader([
        app.jinja_loader,
        FileSystemLoader(testsrcpaths.FLASKTEMPLATES),
    ])
    if hasattr(module, 'register_routes'):
        module.register_routes(app)


PORT_WAIT = 120     # seconds startup polls for the API port; after /reload the old process may still hold it


def _port_free(port):
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # as werkzeug binds; TIME_WAIT is not "in use"
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _serve(port):
    """Serve the API, or end the process: a runner whose API cannot bind must not stay up heartbeating to the hub
    as a live worker with no HTTP."""
    import time as _time
    deadline = _time.monotonic() + PORT_WAIT
    while not _port_free(port):
        if _time.monotonic() >= deadline:
            print(f"[startup] port {port} still in use after {PORT_WAIT}s; exiting", flush=True)
            os._exit(1)
        _time.sleep(0.5)
    try:
        app.run(host="0.0.0.0", port=port, debug=True, use_reloader=False)
    except BaseException as e:
        print(f"[startup] API server on port {port} stopped: {type(e).__name__}: {e}; exiting", flush=True)
        os._exit(1)


if __name__ == "__main__":
    test_runner.db.init_report_db()
    test_runner.initial_load()
    threading.Thread(target=_warm_container_caches, daemon=True, name="warm-containers").start()
    try:
        import nodestatus
        nodestatus.start_reporter_thread()
    except Exception as e:
        print(f"nodestatus reporter not started: {e}")
    try:
        import jitterprobe
        jitterprobe.start()
    except Exception as e:
        print(f"jitter probe not started: {e}")
    try:
        import clusterhelper
        clusterhelper.start_thread()
    except Exception as e:
        print(f"cluster worker not started: {e}")
    _serve(8080)