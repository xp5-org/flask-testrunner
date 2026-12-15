import ast
import copy
import os
import json
import threading
import time
import re

from flask import Blueprint, jsonify, request, redirect, url_for
from werkzeug.exceptions import HTTPException

import apphelpers
import stepplan
import cascade
import vmconfig
import test_runner
import dispatchhelper
import runhelper
import runsession
import drafthelper
import buildhelper
import projecthelper
import githelper
import composehelper
import patterns
import newproj
import hostflags
import resultstore
import clusterhelper
import clusterhub
import clusterremote
import grouphelper
import errorlog
import queuelog
import uitheme
import storagepaths
import hosthold
import homeview
import snapstore
import vmpackage
import vminputs
import vmtemplates
import apphelpers as testid
import dbhelper
from dbhelper import db
from appstate import progress_state, process_registry, run_registry, batch_registry
from repair_config import repair_config, apply_step_param_fixes
from step_validator import validate_config_steps, format_results_text, has_blocking_issues, validate_config_shape
from newprojecthelper import (copybuildtest, update_config_in_file,
                             parent_literal_keys, update_parent_in_file)

import testsrcpaths
TESTLIST_ROOT       = testsrcpaths.SOURCEDIR
TESTSRC_HELPERDIR   = testsrcpaths.PYHELPERS

api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def _since_arg(args):
    """?since= as epoch seconds, None when absent; ValueError when present but unreadable."""
    raw = args.get("since")
    if not raw:
        return None
    v = apphelpers.parse_since(raw)
    if v is None:
        raise ValueError(raw)
    return v


def ok(data, links=None, status=200):
    payload = {"data": data}
    if links:
        payload["links"] = links
    return jsonify(payload), status


def err(code, message, status, **extra):
    """extra keys, such as suggestions, sit beside code and message, so a caller can act on them."""
    return jsonify({"error": {"code": code, "message": message, **extra}}), status


@api_v1.errorhandler(Exception)
def _uniform_error(e):
    if isinstance(e, HTTPException):
        return err("http_error", e.description or e.name, e.code or 500)
    import traceback
    traceback.print_exc()
    return err("internal_error", str(e), 500)


# shared with runhelper.ensure_registry
_ensure_registry = runhelper.ensure_registry


_slug_cache = [None, None]  # [frozenset of modules, build_index result]


def _slug_maps():
    """(slug -> module, module -> slug) for the current registry."""
    _ensure_registry()
    with apphelpers.registry_lock:
        key = frozenset(apphelpers.testfile_registry)
        if _slug_cache[0] != key:
            _slug_cache[:] = [key, testid.build_index(key)]
        return _slug_cache[1]


def _resolve(test_id):
    """Accept either a slug or a module dot-path; return the module name."""
    _ensure_registry()
    with apphelpers.registry_lock:
        if test_id in apphelpers.testfile_registry:
            return test_id
        slug_to_mod, _ = _slug_maps()
        return slug_to_mod.get(test_id)


def _slug(modname):
    _, mod_to_slug = _slug_maps()
    return mod_to_slug.get(modname, modname)


def _meta(test_id):
    modname = _resolve(test_id)
    with apphelpers.registry_lock:
        return apphelpers.testfile_registry.get(modname) if modname else None


def _full_path(test_id):
    meta = _meta(test_id)
    p = meta.get("__full_path__") if meta else None
    return p if (p and os.path.exists(p)) else None


_config_cache = {}  # full_path -> ((mtime_ns, size), CONFIG)


def _extract_config(full_path, shared=False):
    """CONFIG tolerant of broken steps. Cached per file (mtime, size): a computed CONFIG is exec'd under registry_lock, which stalls every other request and run start while it runs.
    shared=True returns the cached dict itself (no copy) for read-only callers."""
    st = os.stat(full_path)
    key = (st.st_mtime_ns, st.st_size)
    hit = _config_cache.get(full_path)
    if hit and hit[0] == key:
        return hit[1] if shared else copy.deepcopy(hit[1])
    cfg = _parse_config(full_path)
    _config_cache[full_path] = (key, copy.deepcopy(cfg))
    return cfg


def _parse_config(full_path):
    with open(full_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "CONFIG"
                        for t in node.targets)):
            try:
                return ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError,
                    MemoryError, RecursionError):
                cfg = test_runner.load_config_from_path(full_path)
                if cfg is None:
                    raise ValueError(
                        f"CONFIG in {full_path} is computed and could not be "
                        f"evaluated by import")
                return cfg
    raise ValueError("No CONFIG found in file")


def _raw_config(test_id):
    """CONFIG as on disk, UNexpanded (references kept); what the editor loads and writes back. Use _expanded_config() for the steps that run."""
    full_path = _full_path(test_id)
    if not full_path:
        return None
    return _extract_config(full_path)


def _expanded_config(test_id, strict=False):
    """CONFIG with plan references resolved -> (config, notes). Non-strict: a broken reference shows as an unresolved step."""
    cfg = _raw_config(test_id)
    if cfg is None:
        return None, []
    vm_cfg = _vm_cell_config(test_id, cfg)
    if vm_cfg is not cfg:
        # CONFIG expanded on the default VM config cell ({"use": "vm_boot"})
        expanded, notes = stepplan.resolve_config(vm_cfg, _full_path(test_id), strict=strict)
        return {**cfg, "steps": expanded["steps"]}, notes
    return stepplan.resolve_config(cfg, _full_path(test_id), strict=strict)


def _vm_cell_config(test_id, cfg):
    """vm_matrix testlist's CONFIG with its default VM config cell applied; `cfg` itself if none/bad."""
    if not cascade.is_vm_matrix(cfg):
        return cfg
    full_path = _full_path(test_id)
    try:
        out, vid = vmconfig.apply(cfg, os.path.dirname(os.path.abspath(full_path)))
    except (vmconfig.VmConfigError, OSError, TypeError):
        return cfg
    return out if vid else cfg


def _vm_template_summary(test_id):
    """vm_boot template (default VM config cell) as editor plan template, or None."""
    cfg = _raw_config(test_id)
    if cfg is None:
        return None
    applied = _vm_cell_config(test_id, cfg)
    tpl = vmconfig.template(applied)
    if not tpl:
        return None
    module = (applied.get(vmconfig.INFO_KEY) or {}).get("module") or ""
    container = os.path.basename(os.path.dirname(os.path.abspath(_full_path(test_id))))
    return {
        "vm_test": (container.replace("_", "-") + "." +
                    module.replace("__testlist__", "", 1).replace("_", "-")),
        "label": tpl["label"],
        "description": tpl["description"],
        "params": sorted(tpl["params"]),
        "step_count": len(tpl["steps"]),
        "step_ids": [s.get("id") for s in tpl["steps"]],
        "overridable": {s.get("id") or str(i): s.get("overridable")
                        for i, s in enumerate(tpl["steps"], 1)},
    }


def _plan_summary(test_id):
    """What the container offers this testlist: templates, matrices, machines."""
    full_path = _full_path(test_id)
    if not full_path:
        return None
    try:
        plan = stepplan.load_plan(os.path.dirname(os.path.abspath(full_path)))
    except stepplan.PlanError as e:
        return {"error": str(e)}
    vm_tpl = _vm_template_summary(test_id)
    if vm_tpl:
        plan = dict(plan or {})
        plan["templates"] = {**(plan.get("templates") or {}), vmconfig.TEMPLATE_ID: vm_tpl}
    if not plan:
        return None
    return {
        "templates": {
            tid: {
                "label": (t or {}).get("label") or tid,
                "description": (t or {}).get("description"),
                "params": sorted((t or {}).get("params") or {}),
                "step_count": len((t or {}).get("steps") or []),
                "step_ids": [s.get("id") for s in ((t or {}).get("steps") or [])],
                "overridable": {
                    s.get("id") or str(i): s.get("overridable")
                    for i, s in enumerate(((t or {}).get("steps") or []), 1)
                },
            }
            for tid, t in (plan.get("templates") or {}).items()
            if tid != vmconfig.TEMPLATE_ID
        } | ({vmconfig.TEMPLATE_ID: vm_tpl} if vm_tpl else {}),
        "matrices": {
            mid: {
                "label": (m or {}).get("label") or mid,
                "description": (m or {}).get("description"),
                "axes": (m or {}).get("axes"),
                # None when the plan defines no cells (each use site brings its own)
                "cell_count": (len(stepplan.matrix_cells({"matrix": mid}, plan))
                               if ((m or {}).get("axes") or (m or {}).get("cells"))
                               else None),
                "step_count": len((m or {}).get("steps") or []),
                "step_ids": [s.get("id") for s in ((m or {}).get("steps") or [])],
                # per (step, param) pair
                "overridable": {
                    s.get("id") or str(i): s.get("overridable")
                    for i, s in enumerate(((m or {}).get("steps") or []), 1)
                },
                "columns": sorted({
                    c for s in ((m or {}).get("steps") or [])
                    for c in (s.get("overridable") or [])
                }),
                # plan's own cells; explicit block.cells win client-side
                "cells": (m or {}).get("cells"),
            }
            for mid, m in (plan.get("matrices") or {}).items()
        },
        "machines": {
            k: {"backend": (v or {}).get("backend"),
                "params": sorted((v or {}).get("params") or {})}
            for k, v in (plan.get("machines") or {}).items()
        },
    }


def _test_links(test_id):
    base = f"/api/v1/tests/{test_id}"
    return {
        "self":      base,
        "steps":     f"{base}/steps",
        "validate":  f"{base}/validate",
        "artifacts": f"{base}/artifacts",
        "reports":   f"{base}/reports",
        "matrix":    f"{base}/matrix",
        "cells":     f"{base}/cells",
        "run":       "/api/v1/runs",
    }


def _dispatch_and_schemas():
    dispatch = dispatchhelper.load_step_dispatch(TESTSRC_HELPERDIR)
    schemas  = dispatchhelper.PROJECT_STEP_SCHEMAS.get(TESTSRC_HELPERDIR, {})
    return dispatch, schemas


@api_v1.route("", strict_slashes=False)
def index():
    """API index."""
    data = {
        "name":         "flask-testrunner API",
        "version":      "v1",
        "canonical_id": "module dot-path, e.g. "
                        "c64src.mcmdemo1.__testlist__C64_mcmgradient",
        "workflow": [
            "GET  /api/v1/tests                     — discover tests",
            "GET  /api/v1/patterns                  — plan a new project from what exists",
            "GET  /api/v1/config-schema             — learn the CONFIG vocabulary",
            "GET  /api/v1/actions                   — learn the step vocabulary",
            "GET  /api/v1/tests/{id}                — read a test's config + steps",
            "PUT  /api/v1/tests/{id}/steps          — edit steps/build config",
            "POST /api/v1/tests/{id}/validate       — validate before running",
            "POST /api/v1/runs                       — execute {\"test\": id}",
            "GET  /api/v1/runs/{run_id}             — poll until status=done",
            "GET  /api/v1/reports/{report_id}       — read structured results",
            "GET  /api/v1/instances                 — see what is running NOW",
            "GET  /api/v1/instances/{id}/screenshot — look at it (PNG)",
            "GET  /api/v1/instances/{id}/ocr        — read its screen as text",
            "GET  /api/v1/nodes                     — see which hosts are up right now",
        ],
        "data_model": {
            "test": "a __testlist__*.py file exposing a CONFIG dict (metadata + "
                    "resolved paths). Steps come either from CONFIG['steps'] or "
                    "from @register_mytest-decorated functions — see "
                    "authoring_modes in GET /api/v1/config-schema.",
            "step": {"action": "<name from GET /api/v1/actions>",
                     "param":  {"<schema key>": "<value>"},
                     "subaction": ""},
            "id": "URL-safe slug (owc-clonetest2.86box). The module dot-path is "
                  "also accepted anywhere an id is taken.",
            "container": "A source directory declaring a __testparent__.py. "
                         "Tests sharing container_id are its children and "
                         "belong on its one row, one button each. Only a "
                         "container has a page (/test/<container_id>); a "
                         "testlist is addressed only by the run/edit APIs.",
        },
        "envelope": {
            "success": {"data": "<payload>", "links": {"<rel>": "<url>"}},
            "error":   {"error": {"code": "<machine_code>", "message": "<text>"}},
        },
        "resources": [
            {"rel": "actions", "method": "GET", "href": "/api/v1/actions",
             "summary": "Available step actions and their param schemas."},
            {"rel": "config-schema", "method": "GET", "href": "/api/v1/config-schema",
             "summary": "CONFIG field reference for authoring a new testlist: "
                        "what each key controls, the identity/grouping rules, "
                        "and how to add a variant of an existing test."},
            {"rel": "tests", "method": "GET", "href": "/api/v1/tests",
             "summary": "List all tests with latest status."},
            {"rel": "test", "method": "GET", "href": "/api/v1/tests/{id}",
             "summary": "Read one test: raw on-disk config, steps, artifacts, status."},
            {"rel": "edit-steps", "method": "PUT", "href": "/api/v1/tests/{id}/steps",
             "summary": "Write steps + build config back to the .py file.",
             "example": {"steps": [{"action": "vice.type_run", "param": {}, "subaction": ""}],
                         "build_config": {"warpmode": "True"}}},
            {"rel": "buildplan", "method": "GET", "href": "/api/v1/buildplan?test={id}",
             "summary": "How to build and run a new program the way test {id} does: the compile command, what each "
                        "compiler flag means for the code, how the program is started and must end, the "
                        "reference sources, and which other testlists use each flag."},
            {"rel": "toolchains", "method": "GET", "href": "/api/v1/toolchains",
             "summary": "Compiler tables: what every flag does, and which kind of testlist uses which flag set."},
            {"rel": "toolchain", "method": "GET", "href": "/api/v1/toolchains/{name}",
             "summary": "One compiler table with the testlists that use each flag and profile now."},
            {"rel": "toolchain_match", "method": "GET", "href": "/api/v1/toolchains/{name}/match?tag={a,b}&q={words}",
             "summary": "The compile lines testlists of one kind use, ranked: pick them by tags and words, get each "
                        "line's profile, when and run notes and the code rule of each flag. With no tag or q it "
                        "lists the tags to pick from."},
            {"rel": "validate", "method": "POST", "href": "/api/v1/tests/{id}/validate",
             "summary": "Validate steps (on-disk CONFIG, or a posted config)."},
            {"rel": "clone", "method": "POST", "href": "/api/v1/tests",
             "summary": "Clone an existing test into a new one.",
             "example": {"src_module": "<id>", "target_id": "mynewtest"}},
            {"rel": "run", "method": "POST", "href": "/api/v1/runs",
             "summary": "Start a run.", "example": {"test": "<id>"}},
            {"rel": "run-status", "method": "GET", "href": "/api/v1/runs/{run_id}",
             "summary": "Run progress, then final result + report link."},
            {"rel": "run-cancel", "method": "POST",
             "href": "/api/v1/containers/{container}/dist-runs/{run_id}/cancel",
             "summary": "Cancel a queued run: run_id is the batch id POST /runs returned. "
                        "{\"stop_running\": true} also stops it once started. Also linked as links.cancel."},
            {"rel": "run-stop", "method": "POST", "href": "/api/v1/cluster/hosts/{host}/control",
             "summary": "Stop, pause or resume the live run on any host: body {command: stop|pause|resume, "
                        "run_id: that host's live run id from /cluster/activity hosts[].live.run_id}.",
             "example": {"command": "stop", "run_id": "<live run_id>"}},
            {"rel": "queue-cancel-all", "method": "POST", "href": "/api/v1/cluster/queue/cancel-all",
             "summary": "Drop every queued run and batch cluster-wide; running ones finish."},
            {"rel": "reports", "method": "GET", "href": "/api/v1/reports",
             "summary": "List reports (most recent first)."},
            {"rel": "report", "method": "GET", "href": "/api/v1/reports/{report_id}",
             "summary": "Structured per-step results + build artifacts."},
            {"rel": "instances", "method": "GET", "href": "/api/v1/instances",
             "summary": "Emulator instances running right now — from the current "
                        "run and from a process scan. Each carries a "
                        "`capabilities` list; do not assume an instance has a "
                        "screen (a SimH Nova has only `tty`)."},
            {"rel": "instance", "method": "GET", "href": "/api/v1/instances/{id}",
             "summary": "One instance, with a link per capability it offers."},
            {"rel": "instance-screenshot", "method": "GET",
             "href": "/api/v1/instances/{id}/screenshot",
             "summary": "PNG of the instance's display. ?format=json returns the "
                        "path instead of the image bytes."},
            {"rel": "instance-ocr", "method": "GET",
             "href": "/api/v1/instances/{id}/ocr",
             "summary": "Text read off the instance's display. Optional ?phrase= "
                        "adds a found:true/false match; the text is returned "
                        "either way."},
            {"rel": "instance-keys", "method": "POST",
             "href": "/api/v1/instances/{id}/keys",
             "summary": "Type into the guest. A newline is never implied — ask "
                        "for one with enter:true, key:\"ret\", or \\n in text.",
             "example": {"text": "dir /w", "enter": True}},
            {"rel": "nodes", "method": "GET", "href": "/api/v1/nodes",
             "summary": "Hosts running this framework against the same shared "
                        "NFS mounts, each announcing hostname/os/mem/cpu/disk "
                        "every few seconds. A host that hasn't checked in for "
                        "30s is excluded."},
        ],
    }
    links = {
        "patterns":  "/api/v1/patterns",
        "actions":   "/api/v1/actions",
        "tests":     "/api/v1/tests",
        "runs":      "/api/v1/runs",
        "reports":   "/api/v1/reports",
        "instances": "/api/v1/instances",
        "nodes":     "/api/v1/nodes",
    }
    return ok(data, links)


@api_v1.route("/actions")
def actions():
    """Catalog of step actions (dispatch functions) and their param schemas."""
    dispatch, schemas = _dispatch_and_schemas()
    catalog = []
    for name in sorted(dispatch):
        func = dispatch[name]
        if dispatchhelper.is_alias(func):
            continue
        catalog.append({
            "action":      name,
            "is_teststep": bool(getattr(func, "_is_teststep", False)),
            "params":      schemas.get(name, {}),
        })
    return ok({"actions": catalog, "helper_dir": TESTSRC_HELPERDIR})


@api_v1.route("/jitter")
def jitter():
    """This node's host-contention samples, see pyhelpers/jitterprobe.py: when, calc time in ms, deviation % from the node's own best time.
    ?since=&until= (epoch, ISO or 20261119_101752) or ?last=N (default 60), ?warn=PCT, ?format=text for the plain table.
    Ask the node whose host you suspect: its own URL, see cluster/host_urls.json."""
    import jitterprobe
    try:
        since = _since_arg(request.args)
        raw_until = request.args.get("until")
        until = apphelpers.parse_since(raw_until) if raw_until else None
        if raw_until and until is None:
            raise ValueError(raw_until)
        warn = float(request.args["warn"]) if request.args.get("warn") else None
        last = int(request.args.get("last") or (0 if (since or until) else 60))
    except ValueError as e:
        return err("bad_request", f"unreadable since, until, warn or last: {e}", 400)
    rep = jitterprobe.report(since=since, until=until, last=last or None, warn_pct=warn)
    import socket
    rep["host"] = socket.gethostname()
    if request.args.get("format") == "text":
        from flask import Response
        s = rep["summary"]
        head = (f"{rep['host']}  baseline {rep['baseline_ms']} ms  "
                f"{s.get('n', 0)} samples  max dev {s.get('max_dev_pct', 0):+.1f} %  "
                f"{s.get('over_warn', 0)} at or over {rep['warn_pct']:g} %\n")
        return Response(head + jitterprobe.table(rep["samples"], rep["warn_pct"]) + "\n", mimetype="text/plain")
    return ok(rep)


@api_v1.route("/runs/<run_id>/audit")
def run_audit_manifest(run_id):
    """Audit-mode manifest of a run (POST /runs {"audit": true}): what it launched, with versions."""
    import json
    p = os.path.join(storagepaths.run_dir(os.path.basename(run_id)), "audit_manifest.json")
    if not os.path.isfile(p):
        return err("not_found", f"{run_id} has no audit manifest (start the run with audit: true)", 404)
    with open(p) as f:
        return ok(json.load(f))


@api_v1.route("/audit/diff")
def audit_diff():
    """?good=<run_id>&bad=<run_id>: what the bad run's host lacks or has different from the good one's."""
    import json
    import runaudit
    mans = {}
    for side in ("good", "bad"):
        rid = request.args.get(side, "")
        p = os.path.join(storagepaths.run_dir(os.path.basename(rid)), "audit_manifest.json")
        if not rid or not os.path.isfile(p):
            return err("not_found", f"{side}: no audit manifest for run '{rid}'", 404)
        with open(p) as f:
            mans[side] = json.load(f)
    rows = runaudit.diff(mans["good"], mans["bad"])
    return ok({"good": {k: mans["good"].get(k) for k in ("run_id", "test", "status")} | {"host": mans["good"]["host"].get("host")},
               "bad": {k: mans["bad"].get(k) for k in ("run_id", "test", "status")} | {"host": mans["bad"]["host"].get("host")},
               "differences": rows})


@api_v1.route("/tools")
def list_tools():
    """Host executables the testlists' build steps invoke, where each resolves on THIS host, and which tests use it.
    ?missing=1 keeps only the ones not found here."""
    import toolaudit
    tests = list_tests()[0].get_json()["data"]["tests"]
    tools = toolaudit.audit_tests(tests)
    only_missing = request.args.get("missing") in ("1", "true")
    return ok({"host": os.uname().nodename,
               "tools": [{"tool": k, **v} for k, v in sorted(tools.items())
                         if v["missing"] or not only_missing]})


TEST_ROW_COMPACT = ("id", "container_id", "display_name", "function", "status", "tags", "path")


def _test_row_matches(modname, info, slug, q, container, tags):
    if container and testid.container_id(info["id"], info.get("system")) != container:
        return False
    row_tags = [str(t).lower() for t in info.get("tags") or []]
    if tags and not all(t in row_tags for t in tags):
        return False
    if q:
        own = [t for t, m in (info.get("types") or {}).items() if m == modname]
        hay = " ".join([slug, modname, info.get("id") or "", info.get("description") or "", " ".join(row_tags),
                        " ".join(own)]).lower()
        if not all(w in hay for w in q.split()):
            return False
    return True


@api_v1.route("/tests")
def list_tests():
    """Every registered testlist, one row each.
    ?q=<words>      all words must appear in id, module, container name, description, tags or function (case-insensitive)
    ?container=<id> only that container (arch suffix, e.g. owc-sc2view--i386 style ids from container_id)
    ?tag=a,b        rows carrying every listed tag
    ?fields=a,b     only these keys per row; ?fields=compact = id, container_id, display_name, function, status, tags, path
    Each row's own "function" (its button label) and "status" (its newest result) sit beside latest_status, which
    is the whole container's map."""
    a = request.args
    q = (a.get("q") or "").strip().lower()
    container = (a.get("container") or "").strip() or None
    tags = [t.strip().lower() for t in (a.get("tag") or "").split(",") if t.strip()]
    fields = [f.strip() for f in (a.get("fields") or "").split(",") if f.strip()]
    if fields == ["compact"]:
        fields = list(TEST_ROW_COMPACT)
    test_runner.reload_tests()
    with apphelpers.registry_lock:
        _, mod_to_slug = _slug_maps()
        # one query for all containers' latest status
        status_by_parent = {}
        for r in db.get_latest_namedteststatus():
            status_by_parent.setdefault(r["testparentname"], {})[r["types"]] = r["status"]
        result = []
        parents = {}   # container dir -> PARENT (for shown_sections), loaded once per request
        for modname, info in apphelpers.testfile_registry.items():
            if (q or container or tags) and not _test_row_matches(
                    modname, info, mod_to_slug.get(modname, modname), q, container, tags):
                continue
            latest_status = dict(status_by_parent.get(info["id"], {}))
            pdir = os.path.dirname(os.path.abspath(info["__full_path__"])) if info.get("__full_path__") else None
            if pdir not in parents:
                try:
                    parents[pdir] = (apphelpers.load_parent(pdir) or {}) if pdir else {}
                except Exception:
                    parents[pdir] = {}

            slug = mod_to_slug.get(modname, modname)
            system = info.get("system")
            own_function = next((t for t, m in (info["types"] or {}).items() if m == modname), None)
            result.append({
                "function":      own_function,
                "status":        latest_status.get(own_function, "") if own_function else "",
                "id":            slug,
                "module":        modname,
                "display_name":  info["id"],
                "path":          apphelpers.project_relpath(info),
                "container_id":  testid.container_id(info["id"], system),
                "group_label":   info["id"],
                "variants":      [
                    {"variant": t,
                     "id":      mod_to_slug.get(m, m),
                     "module":  m,
                     "path":    apphelpers.project_relpath(
                                    apphelpers.testfile_registry.get(m)),
                     "status":  latest_status.get(t, "")}
                    for t, m in (info["types"] or {}).items()
                ],
                "types":         info["types"],
                "system":        system,
                "platform":      info.get("platform"),
                "description":   info.get("description") or "",
                "tags":          info.get("tags") or [],
                "latest_status": latest_status,
                # False: left off the index row by the container's shown_sections (container settings)
                "front_shown":   apphelpers.front_shown(info, parents[pdir], slug),
                # container opted into tiles (PARENT home_tiles); front_card: keeps a full button on a tiled row
                "front_tile":    apphelpers.home_tiles(parents[pdir]),
                "front_card":    apphelpers.home_card(slug, parents[pdir]),
                "links":         {"self": f"/api/v1/tests/{slug}"},
            })
    if fields:
        result = [{k: r.get(k) for k in fields} for r in result]
    return ok({"tests": result, "count": len(result)},
              links={"actions": "/api/v1/actions",
                     "config-schema": "/api/v1/config-schema"})


HOME_TTL = 30.0           # seconds a built front page is reused at most, whatever its keys say
HOME_SQUARE = {"PASS": "P", "FAIL": "F", "WARN": "W"}   # squares codes; B = running or queued, N = not run
_home_lock = threading.Lock()
_home_cache = {"key": None, "at": 0.0, "data": None}


def _home_build():
    """Platforms, each with its containers and their shown testlists, before busy marks.
    Sorted by name (platform, container label, testlist module) so reload order never moves a row."""
    _, mod_to_slug = _slug_maps()
    status_by_parent = {}
    for r in db.get_latest_namedteststatus():
        status_by_parent.setdefault(r["testparentname"], {})[r["types"]] = r["status"]
    platforms, parents, systems = {}, {}, set()
    for modname, info in apphelpers.testfile_registry.items():
        pdir = os.path.dirname(os.path.abspath(info["__full_path__"])) if info.get("__full_path__") else None
        if pdir not in parents:
            try:
                parents[pdir] = (apphelpers.load_parent(pdir) or {}) if pdir else {}
            except Exception:
                parents[pdir] = {}
        parent, slug, system = parents[pdir], mod_to_slug.get(modname, modname), info.get("system")
        if system:
            systems.add(system)
        cid = testid.container_id(info["id"], system)
        conts = platforms.setdefault(info.get("platform") or "Unknown", {})
        c = conts.get(cid)
        if c is None:
            c = conts[cid] = {"id": cid, "label": info["id"], "system": system,
                              "tiles": apphelpers.home_tiles(parent), "hidden": 0, "tests": []}
        if not apphelpers.front_shown(info, parent, slug):
            c["hidden"] += 1
            continue
        status = status_by_parent.get(info["id"], {})
        card = apphelpers.home_card(slug, parent)
        for t, m in (info["types"] or {}).items():
            c["tests"].append({"variant": t, "id": mod_to_slug.get(m, m), "module": m, "status": status.get(t, ""),
                               "card": card})
    name = str.casefold
    for cs in platforms.values():
        for c in cs.values():
            c["tests"].sort(key=lambda t: name(t["module"]))
    return {"platforms": [{"platform": p, "containers": sorted(cs.values(), key=lambda c: (name(c["label"]), c["id"]))}
                          for p, cs in sorted(platforms.items(), key=lambda kv: name(kv[0]))],
            "systems": sorted(systems)}


def _home_base():
    """The built page, rebuilt when the registry revision or the newest report id changes, or after HOME_TTL."""
    test_runner.reload_tests()
    key = (test_runner.registry_rev(), db.get_max_report_id())
    now = time.monotonic()
    with _home_lock:
        c = _home_cache
        if c["data"] is not None and c["key"] == key and now - c["at"] < HOME_TTL:
            return c["data"]
    with apphelpers.registry_lock:
        data = _home_build()
    with _home_lock:
        _home_cache.update(key=key, at=now, data=data)
    return data


def _busy_modules():
    """Testlist modules running or queued anywhere in the cluster, from the widget's shared activity read."""
    act = _widget_shared().get("cluster") or {}
    busy = set()
    for h in act.get("hosts") or []:
        for live in h.get("lives") or []:
            if live and live.get("test_id"):
                busy.add(live["test_id"])
    for b in act.get("batches") or []:
        for i in b.get("items") or []:
            if i.get("state") in ("pending", "assigned", "running") and i.get("test_id"):
                busy.add(i["test_id"])
    return busy


@api_v1.route("/home")
def home_page_data():
    """The front page in one gzip reply: platforms, each with its containers and their shown testlists.
    ?mode=rows|tiles, default the saved Front page layout setting. rows: each container lists tests with variant, id,
    module, status, card and busy. tiles: each container has squares, one letter per testlist: P pass, F fail, W warn,
    B running or queued, N not run. hidden counts testlists the container's shown_sections leaves off the row."""
    import gzip
    import homeview
    from flask import Response
    mode = request.args.get("mode") or homeview.load()
    if mode not in homeview.MODES:
        return err("bad_request", f"mode is one of {', '.join(homeview.MODES)}", 400)
    base, busy = _home_base(), _busy_modules()
    platforms = []
    for p in base["platforms"]:
        conts = []
        for c in p["containers"]:
            out = {k: c[k] for k in ("id", "label", "system", "tiles", "hidden")}
            if mode == "tiles":
                out["squares"] = "".join("B" if t["module"] in busy else HOME_SQUARE.get(t["status"], "N")
                                         for t in c["tests"])
            else:
                out["tests"] = [dict(t, busy=True) if t["module"] in busy else t for t in c["tests"]]
            conts.append(out)
        platforms.append({"platform": p["platform"], "containers": conts})
    body = json.dumps({"data": {"mode": mode, "systems": base["systems"], "platforms": platforms}},
                      separators=(",", ":")).encode("utf-8")
    resp = Response(body, mimetype="application/json")
    resp.headers["Cache-Control"] = "no-store"
    if "gzip" in (request.headers.get("Accept-Encoding") or "") and len(body) > 1024:
        resp.set_data(gzip.compress(body, compresslevel=5))
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    return resp


@api_v1.route("/config-schema")
def config_schema():
    """Config actions available for the instance type."""
    _ensure_registry()
    with apphelpers.registry_lock:
        known_types = sorted({
            t for info in apphelpers.testfile_registry.values()
            for t in (info.get("types") or {})
        })
        known_systems = sorted({
            info.get("system") for info in apphelpers.testfile_registry.values()
            if info.get("system")
        })

        known_parents = sorted({
            info["id"] for info in apphelpers.testfile_registry.values() if info.get("id")
        })

    data = {
        "summary": "Fields of the CONFIG dict in a __testlist__*.py file.",
        "containers": {
            "how": "Every source directory holds one __testparent__.py "
                   "declaring PARENT = {name, archtype, platform}. called "
                   "container. It is a bookmark",
            "children": "Each __testlist__*.py in that directory names the "
                        "container in CONFIG['parent'] and contributes"
                        "one button, labelled by CONFIG['function'].",
            "rule": "CONFIG['parent'] must equal the directory stub's name "
                    "exactly, or the testlist fails to load.",
            "stub_fields": {
                "name": "Container name. The row's display_name/group_label.",
                "archtype": "Uppercased into `system`, the second half of the "
                            "row identity. In use: %s" % ", ".join(known_systems),
                "platform": "Section heading the row is filed under.",
            },
            "in_use": known_parents,
        },
        "authoring_modes": {
            "steps": {
                "how": "CONFIG['steps'] is a list of {action, param, subaction}.",
                "actions_from": "/api/v1/actions",
                "use_when": "The test is expressible with existing dispatch "
                            "actions. Editable through the testbuilder UI and "
                            "PUT /api/v1/tests/{id}/steps.",
            },
            "decorator": {
                "how": "No CONFIG['steps']. Functions decorated with "
                       "@register_mytest(testtype, step_name) become the steps, "
                       "in decoration order.",
                "use_when": "The test drives a helper directly (dosboxhelpers, "
                            "box86helpers, basiliskhelpers). Not editable via "
                            "the steps API",
                "note": "run_testfile() clears the step registry and imports "
                        "only the target module, so decorated steps from other "
                        "testlists never leak into a run.",
            },
        },
        "fields": [
            {"key": "parent", "required": True, "type": "string",
             "controls": "Which container this testlist belongs to. Supplies "
                         "the row's display_name/group_label and, via the "
                         "stub, its system and platform.",
             "info": "Must match the name in this directory's "
                       "__testparent__.py character for character; a mismatch "
                       "is a load error",
             "in_use": known_parents,
             "example": "OWC_VGAPLAY_v1"},
            {"key": "function", "required": True, "type": "string",
             "controls": "This test's button under its parent, and the key "
                         "that pass/fail status is stored under.",
             "info": "Must be unique among the children of one container, or "
                       "they overwrite each other's status on that row. Also "
                       "prefixes decorated step names as '<function> N - <step>'.",
             "in_use": known_types,
             "example": "build | dosbox | 86box"},
            {"key": "description", "required": False, "type": "string",
             "controls": "saying what the test is for or why it exists, on the "
                         "testbuilder page and in the registry listing.",
             "info": "Documentation only. Never referenced by a step, and "
                       "not a {token} anything resolves against. For why an "
                       "individual STEP is there rather than the whole test, "
                       "see the per-step \"description\" key instead (sibling "
                       "of a step's action/param/subaction, not part of "
                       "CONFIG)."},
            {"key": "tags", "required": False, "type": "list[string]",
             "controls": "searchable labels (e.g. "
                         "\"floppy\", \"sound\", \"boot\") on /tests "
                         "and filterable in the testbuilder's test picker.",
             "info": "Documentation only, same as description. Free text, "
                       "no fixed vocabulary yet.",
             "example": ["floppy", "boot", "watcom"]},
            {"key": "projbasedir", "required": True, "type": "string",
             "controls": "Root that `structure` paths resolve against.",
             "example": "/testsrc/sourcedir/"},
            {"key": "structure", "required": True, "type": "object",
             "controls": "Declarative path tree. init_test_env() walks it and "
                         "returns PATHS; '_rel' is the directory name and any "
                         "other key becomes a PATHS entry.",
             "info": "Values interpolate {placeholders} from other CONFIG "
                       "keys, so '{projname}' or '{config_file}' resolve "
                       "against this same dict.",
             "example": {"project": {"_rel": "{projname}",
                                     "out_dir": {"_rel": "output"}}}},
            {"key": "steps", "required": False, "type": "array",
             "controls": "Selects the 'steps' authoring mode. Omit it to use "
                         "the decorator mode.",
             "actions_from": "/api/v1/actions"},
            {"key": "instance_name", "required": False, "type": "string",
             "controls": "Handle the emulator instance is stored under in the "
                         "run context; helpers read it back by this name.",
             "example": "qemu1 | dosbox1 | box86_1"},
            {"key": "floppyA_type", "required": False, "type": "string",
             "controls": "86Box floppy drive A (fdd_01_type) for 86box.start_emu. "
                         "Where filled in it overrides 86box.cfg; empty leaves the cfg alone.",
             "info": "86Box only. One of 35_2hd (1.44M), 35_2dd (720K), 525_2hd (1.2M), 525_2dd (360K).",
             "example": "35_2hd"},
            {"key": "floppyA_image", "required": False, "type": "string",
             "controls": "Image mounted in floppy drive A (fdd_01_fn). Must exist and its byte "
                         "length must fit the type, or 86box.start_emu fails.",
             "info": "86Box only. Takes {tokens} like any CONFIG value.",
             "example": "/testsrc/images/dos622_simple.img"},
            {"key": "floppyA_size", "required": False, "type": "string",
             "controls": "Size label for floppy drive A: 1.44M, 720K, 1.2M or 360K. Picks the type "
                         "when floppyA_type is blank; otherwise it must agree with it or the step fails.",
             "info": "86Box only. The emulator has no size field; the size follows the drive type.",
             "example": "1.44M"},
            {"key": "floppyB_type", "required": False, "type": "string",
             "controls": "86Box floppy drive B (fdd_02_type) for 86box.start_emu. "
                         "Where filled in it overrides 86box.cfg; empty leaves the cfg alone.",
             "info": "86Box only. One of 35_2hd (1.44M), 35_2dd (720K), 525_2hd (1.2M), 525_2dd (360K).",
             "example": "35_2hd"},
            {"key": "floppyB_image", "required": False, "type": "string",
             "controls": "Image mounted in floppy drive B (fdd_02_fn). Must exist and its byte "
                         "length must fit the type, or 86box.start_emu fails.",
             "info": "86Box only. Takes {tokens} like any CONFIG value.",
             "example": "/testsrc/images/dos622_simple.img"},
            {"key": "floppyB_size", "required": False, "type": "string",
             "controls": "Size label for floppy drive B: 1.44M, 720K, 1.2M or 360K. Picks the type "
                         "when floppyB_type is blank; otherwise it must agree with it or the step fails.",
             "info": "86Box only. The emulator has no size field; the size follows the drive type.",
             "example": "1.44M"},
            {"key": "snapshots", "required": False, "type": "bool",
             "controls": "Global switch for the QEMU snapshot timeline. Off "
                         "(default): every snap point is a no-op -- a step's "
                         "\"snap\" checkbox, run.snapshot, and "
                         "run.rollback (which then warns). On: the guest "
                         "is savevm'd at those points and a suspended live run "
                         "can roll back/forward to them (control goto_snap).",
             "info": "QEMU only. Every writable disk must be qcow2 (attach "
                       "qcow2 overlays, not raw images) or savevm refuses. "
                       "Control-only, so the live run's switch can also be "
                       "flipped mid-run (control command 'snapshots').",
             "example": True},
            {"key": "reset_snaps_on_start", "required": False, "type": "bool",
             "controls": "With snapshots on, a Play normally RESUMES at the "
                         "last saved snapshot (boot steps run with loadvm, the "
                         "steps up to that snapshot are skipped). On: the saved "
                         "snapshots are moved to <testlist>_snapsarchive/<run_id>/ "
                         "and the run starts fresh from step 1.",
             "info": "Batch runs always start fresh (and archive). See "
                       "snapstore.py and GET /api/v1/tests/<id>/snaps.",
             "example": False},
            {"key": "snap_registry", "required": False, "type": "object",
             "controls": "Written by the runner, not by hand: the persistent "
                         "snapshot registry (every snapshot's id/tag, the step "
                         "that took it, the store disks). Cleared when the set "
                         "is archived.",
             "example": {}},
            {"key": "snapshot_every_step", "required": False, "type": "bool",
             "controls": "With snapshots on, snap after EVERY passing step "
                         "that has a running QEMU (teardown excepted), as if "
                         "each had its \"snap\" checkbox ticked.",
             "example": False},
        ],
        "file_rules": {
            "location": "Anywhere under /testsrc/sourcedir/.",
            "filename": "Must start with '__testlist__' or reload_tests() will "
                        "not discover it.",
            "id": "Derived from the module dot-path; see the 'identity' block.",
            "must_call": "PATHS = init_test_env(CONFIG, __name__) at import ",
        },
        "identity": {
            "canonical": "module dot-path, e.g. "
                         "OWC_CLONETEST2.__testlist__OWC_CLONETEST2_86box",
            "id": "URL/HTML-safe slug derived from it, e.g. "
                  "owc-clonetest2.86box. Every endpoint accepts either form. "
                  "HTML reports on disk are named by the slug too.",
            "path": "The testlist's directory, relative to /testsrc, so you can "
                    "edit its code. it matches the real directory name "
                    "exactly.",
            "container_id": "The declared container this testlist belongs to, "
                            "slugified. Clients should group rows on this "
                            "rather than recomputing it, and it is the id the "
                            "container's page is served under.",
        },
        "reload": {
            "testlists": "Re-imported on every /api/v1/tests call.",
            "helpers": "NOT re-imported. Editing anything in /testsrc/pyhelpers "
                       "(dosboxhelpers, box86helpers, qemuhelpers...) requires "
                       "restarting the runner process; reload_tests() only "
                       "evicts testlist modules.",
        },
        "create_new": {
            "recommended": "POST /api/v1/tests to clone an existing test.",
            "body": {"src_module": "<id of the test to copy>",
                     "target_id": "<new testlist name>",
                     "…": "any other key is applied as a CONFIG override"},
            "variant_example": {
                "src_module": "OWC_VGAPLAY_v1.__testlist__OWC_CLONETEST2_build",
                "target_id": "OWC_CLONETEST2_dosbox",
                "function": "dosbox"},
            "variant_note": "Cloning into the same directory adds another "
                            "button to that directory's container and treats them like groped tests"
                            "__testparent__.py  names its parent container. the new "
                            "child's parent is pinned to it. only 'function' "
                            "needs to change (and must not collide with a "
                            "sibling's). Cloning into a NEW directory creates a "
                            "new container: pass 'parent' to name it, or it "
                            "takes the target_id slug.",
        },
    }
    return ok(data, links={"actions": "/api/v1/actions",
                           "tests": "/api/v1/tests",
                           "clone": "/api/v1/tests"})


@api_v1.route("/failed-loads")
def failed_loads():
    test_runner.ensure_loaded()
    return ok({"failed": test_runner.failed_loads,
               "warnings": apphelpers.registry_warnings()})


@api_v1.route("/tests/<path:test_id>")
def get_test(test_id):
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    cfg = _raw_config(test_id)
    if cfg is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    expanded, notes = _expanded_config(test_id)

    modname = _resolve(test_id)
    artifacts = db.get_latest_build_artifacts(modname)
    if not artifacts:
        try:
            artifacts = db.extract_build_artifacts(cfg)
        except Exception:
            artifacts = []

    latest_status = {}
    for r in db.get_latest_namedteststatus(meta["id"]):
        latest_status[r["types"]] = r["status"]

    data = {
        "id":            _slug(modname),
        "module":        modname,
        "display_name":  meta["id"],
        "path":          apphelpers.project_relpath(meta),
        "container_id":  testid.container_id(meta["id"], meta.get("system")),
        "group_label":   meta["id"],
        "system":        meta.get("system"),
        "platform":      meta.get("platform"),
        "types":         meta.get("types"),
        "description":   cfg.get("description", "") or "",
        "tags":          cfg.get("tags", []) or [],
        "config":        cfg,
        # config/steps: as in the file (PUT writes back); steps_expanded: as the runner executes
        "steps_expanded": expanded.get("steps", []) if expanded else [],
        "expansion_notes": notes,
        "plan":          _plan_summary(test_id),
        "steps":         cfg.get("steps", []),
        "build_artifacts": artifacts,
        "latest_status": latest_status,
    }
    return ok(data, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/steps", methods=["GET", "PUT"])
def test_steps(test_id):
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)

    if request.method == "GET":
        cfg = _raw_config(test_id)
        if cfg is None:
            return err("not_found", f"No config file on disk for: {test_id}", 404)
        expanded, notes = _expanded_config(test_id)
        return ok({"id": test_id,
                   "steps": cfg.get("steps", []),
                   "steps_expanded": expanded.get("steps", []),
                   "expansion_notes": notes,
                   "has_references": stepplan.has_references(cfg),
                   "plan": _plan_summary(test_id)},
                  links=_test_links(test_id))

    # PUT — write steps (+ optional build_config) back to the .py file.
    # "fields": [keys] scopes the write to those CONFIG keys, "steps" among them; every other line stays as it is.
    body = request.get_json(silent=True) or {}
    steps        = body.get("steps")
    build_config = body.get("build_config") or {}
    fields       = body.get("fields")
    if fields is not None:
        if not isinstance(fields, list) or not fields or not all(isinstance(k, str) for k in fields):
            return err("bad_request", "'fields' must be a non-empty list of CONFIG key names", 400)
        missing = [k for k in fields if (steps is None if k == "steps" else k not in build_config)]
        if missing:
            return err("bad_request", f"'fields' names keys the body does not carry: {missing}", 400)
        if steps is not None and "steps" not in fields:
            return err("bad_request", "body carries 'steps' but 'fields' does not name it", 400)
        updates = {k: (steps if k == "steps" else build_config[k]) for k in fields}
    elif steps is None:
        return err("bad_request", "PUT body must contain 'steps', or 'fields' naming what to write", 400)
    else:
        updates = {**build_config, "steps": steps}
    updates = {k: v for k, v in updates.items() if k != snapstore.REGISTRY_KEY}

    full_path = _full_path(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    update_config_in_file(full_path, updates)
    return ok({"id": test_id, "steps": steps, "written": sorted(updates), "written_to": full_path},
              links=_test_links(test_id))


def _bind_tools(meta, cfg, steps=None):
    """(cfg with {tool tokens} bound to the newest registered outputs, [tool rows], error or None): the binding
    test_runner does just before a run, own container's tool_build outputs and borrowed tool-refs alike."""
    container = testid.container_id(meta.get("id"), meta.get("system"))
    with apphelpers.registry_lock:
        declared = {n: m for m, info in apphelpers.testfile_registry.items()
                    if info.get("tool_build")
                    and testid.container_id(info.get("id"), info.get("system")) == container
                    for n in info.get("tool_outputs") or []}
    try:
        bound, rows = buildhelper.apply_tools(container, cfg, steps if steps is not None else cfg.get("steps") or [],
                                              declared)
    except buildhelper.BuildError as e:
        return cfg, [], str(e)
    return bound, [{"token": r.get("name"), "id": r.get("id"), "container": r.get("container"),
                    "md5": r.get("md5"), "created_at": r.get("created_at"), "stale": r.get("stale"),
                    "store_path": r.get("store_path")} for r in rows], None


@api_v1.route("/tests/<path:test_id>/config")
def test_config_resolved(test_id):
    """CONFIG as a run would see it.
    ?resolve=1 (default) resolves {tokens}, with each value's chain of keys; ?resolve=0 is the raw CONFIG.
    ?cell=<id> applies that VM config / cascade cell (default: the testlist's default cell).
    ?host=<hostname> sets host_id as that host would (default: this host).  ?key=a,b limits the keys.
    ?steps=1 also returns the expanded steps with params resolved.
    unresolved_tokens: names nothing defines; runtime_tokens: only set inside a run (group members)."""
    import configresolve
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    cfg = _raw_config(test_id)
    full_path = _full_path(test_id)
    if cfg is None or not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    a = request.args
    if (a.get("resolve") or "1").lower() in ("0", "false", "no"):
        return ok({"id": test_id, "config": cfg})
    keys = {k.strip() for k in (a.get("key") or "").split(",") if k.strip()} or None
    cfg, tools, tool_error = _bind_tools(meta, cfg)
    out, _, _ = configresolve.resolve_config(cfg, full_path, cell=a.get("cell"), host=a.get("host"), keys=keys,
                                             steps=(a.get("steps") or "") in ("1", "true"))
    out["tools"], out["tool_error"] = tools, tool_error
    if a.get("cell") and out.get("cell_error"):
        return err("bad_request", f"cell {a.get('cell')}: {out['cell_error']}", 400)
    if keys:
        missing = sorted(keys - set(out["values"]))
        if missing:
            out["unknown_keys"] = missing
    return ok({"id": test_id, **out}, links={"self": f"/api/v1/tests/{test_id}/config",
                                             "cells": f"/api/v1/tests/{test_id}/cells"})


TOOLCHAIN_DIR = "/testsrc/toolchains"
# a compiler call inside a resolved shell command: the program name, then its arguments up to the next ; && || | > or line end
_CC_CALL = re.compile(r"(?:^|[\s;&|(/])(wcl386|wcl|wcc386|wcc|wpp386|wpp|wlink|owcc)(?=\s)(.*?)(?=$|;|&&|\|\||\||>|\n)", re.M)
_CC_TOOLCHAIN = {"wcl386": "openwatcom", "wcl": "openwatcom", "wcc386": "openwatcom", "wcc": "openwatcom",
                 "wpp386": "openwatcom", "wpp": "openwatcom", "wlink": "openwatcom", "owcc": "openwatcom"}
_SRC_PATH = re.compile(r"(/testsrc/[^\s'\"$;|&<>]+\.(?:c|h|cpp|asm|inc))(?=['\"\s;]|$)", re.I)
_evidence_cache = {}  # toolchain -> (registry key, time, evidence)


def _load_toolchain(name):
    path = os.path.join(TOOLCHAIN_DIR, os.path.basename(name) + ".json")
    if not os.path.isfile(path):
        return None
    import json as _json
    with open(path, encoding="utf-8") as f:
        return _json.load(f)


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def _compiler_calls(steps):
    """[(step index, compiler, argument string, whole step string)] for every compiler call in the resolved steps."""
    calls = []
    for i, s in enumerate(steps or []):
        for text in _strings(s.get("param") or {}):
            for m in _CC_CALL.finditer(text):
                calls.append((i, m.group(1), m.group(2).strip(), text))
    return calls


def _flag_key(tok, table):
    """The table entry a command-line flag belongs to: the flag itself, or a prefix entry such as -fe= or -D."""
    if tok in table:
        return tok
    for k in table:
        if (k.endswith("=") or k == "-D") and tok.startswith(k):
            return k
    return None


def _split_call(args):
    import shlex
    try:
        toks = shlex.split(args)
    except ValueError:
        toks = args.split()
    flags = [t for t in toks if t.startswith("-") and not t.startswith("--")]
    sources = [t for t in toks if re.search(r"\.(c|cpp|asm)$", t, re.I) and not t.startswith("-")]
    return flags, sources


def _resolved_steps(test_id):
    import configresolve
    meta, cfg, full_path = _meta(test_id), _raw_config(test_id), _full_path(test_id)
    if not meta or cfg is None or not full_path:
        return None
    cfg, _, _ = _bind_tools(meta, cfg)
    out, _, _ = configresolve.resolve_config(cfg, full_path, steps=True)
    return out.get("steps") or []


def _toolchain_evidence(name, tc):
    """Per flag and per profile: the testlists whose resolved build commands use it, with their most common tags.
    Computed from the live registry and cached for ten minutes."""
    with apphelpers.registry_lock:
        key = frozenset(apphelpers.testfile_registry)
        items = [(m, dict(i)) for m, i in apphelpers.testfile_registry.items()]
    hit = _evidence_cache.get(name)
    if hit and hit[0] == key and time.time() - hit[1] < 600:
        return hit[2]
    progs = {c for c, t in _CC_TOOLCHAIN.items() if t == name}
    flags_used, prof_used, rows = {}, {}, {}
    pfx = {"-fe=": 1, "-fo=": 1, "-i=": 1, "-D": 1}
    for modname, info in items:
        fp = info.get("__full_path__")
        if not fp or not os.path.exists(fp):
            continue
        try:
            raw = _extract_config(fp, shared=True)
        except Exception:
            continue
        if not any(p in s for s in _strings(raw) for p in progs):
            continue
        slug = _slug(modname)
        try:
            steps = _resolved_steps(slug)
        except Exception:
            continue
        tags = info.get("tags") or []
        for _, prog, args, _ in _compiler_calls(steps):
            if prog not in progs:
                continue
            flags, _ = _split_call(args)
            for f in flags:
                k = _flag_key(f, tc.get("flags") or {}) or f
                flags_used.setdefault(k, {}).setdefault(slug, tags)
            core = {f for f in flags if not _flag_key(f, pfx)}
            prof = None
            for p in tc.get("profiles") or []:
                if p["compiler"] == prog and set(p["flags"].split()) == core:
                    prof_used.setdefault(p["id"], {}).setdefault(slug, tags)
                    prof = p["id"]
            if prog in ("wlink",):
                continue
            row = rows.setdefault(slug, {"tags": [str(t).lower() for t in tags], "function": info.get("function") or "",
                                         "description": (info.get("description") or "")[:400], "calls": []})
            line = " ".join([prog] + sorted(core))
            if all(c["line"] != line for c in row["calls"]):
                row["calls"].append({"line": line, "compiler": prog, "flags": sorted(core), "profile": prof})

    def summary(m):
        counts = {}
        for tags in m.values():
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
        return {"tests": len(m), "examples": sorted(m)[:6],
                "common_tags": [t for t, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:8]]}
    ev = {"flags": {k: summary(v) for k, v in flags_used.items()},
          "profiles": {k: summary(v) for k, v in prof_used.items()},
          "tests": rows}
    _evidence_cache[name] = (key, time.time(), ev)
    return ev


def _ordered(data, status=200):
    """A JSON reply that keeps the key order given, so the facts a reader needs first come first."""
    import json as _json
    from flask import Response
    return Response(_json.dumps({"data": data}, indent=1), status=status, mimetype="application/json")


@api_v1.route("/toolchains")
def toolchains_list():
    """The compiler tables under /testsrc/toolchains: each says what every flag does to a program and which kind of
    testlist uses which flag set."""
    names = sorted(f[:-5] for f in os.listdir(TOOLCHAIN_DIR) if f.endswith(".json")) if os.path.isdir(TOOLCHAIN_DIR) else []
    return ok({"toolchains": [{"name": n, "href": f"/api/v1/toolchains/{n}"} for n in names]})


@api_v1.route("/toolchains/<name>")
def toolchain_one(name):
    """One compiler table with live evidence: for every flag and profile, how many testlists use it, examples and
    their common tags. ?evidence=0 leaves the evidence out."""
    tc = _load_toolchain(name)
    if tc is None:
        return err("not_found", f"No toolchain table {name}; GET /api/v1/toolchains lists them", 404)
    if (request.args.get("evidence") or "1") not in ("0", "false"):
        ev = _toolchain_evidence(name, tc)
        for k, f in (tc.get("flags") or {}).items():
            f["used_by"] = ev["flags"].get(k, {"tests": 0, "examples": [], "common_tags": []})
        for p in tc.get("profiles") or []:
            p["used_by"] = ev["profiles"].get(p["id"], {"tests": 0, "examples": [], "common_tags": []})
        tc["flags_not_in_table"] = sorted(k for k in ev["flags"] if k not in (tc.get("flags") or {}))
    return _ordered(tc)


@api_v1.route("/toolchains/<name>/match")
def toolchain_match(name):
    """Which compiler and flags the testlists of one kind use. ?tag=a,b and ?q=words pick the testlists: a testlist
    counts once for each asked tag it carries and each asked word found as a whole word in its id, function,
    description or tags; one point is enough to be picked. The reply ranks the compile lines of the picked
    testlists by the points of the closest testlist using each line, best, then by the sum over all of them,
    points. Each line comes with the profile it matches and that profile's when and run notes; flag_rules gives
    the code rule of every flag on the listed lines. With no tag
    or q it ranks every testlist. tags always lists the tags the toolchain's testlists carry with their counts,
    most used first, ahead of the lines so a reader who sees only the start still has them.
    Testlists tagged agent are left out, since a model wrote their code and their flags are copied."""
    tc = _load_toolchain(name)
    if tc is None:
        return err("not_found", f"No toolchain table {name}; GET /api/v1/toolchains lists them", 404)
    ev = _toolchain_evidence(name, tc)
    asked_tags = [t.strip().lower() for t in (request.args.get("tag") or "").split(",") if t.strip()]
    words = [w for w in re.findall(r"[a-z0-9]+", (request.args.get("q") or "").lower()) if len(w) > 2]
    rows = {s: r for s, r in ev.get("tests", {}).items() if "agent" not in r["tags"]}
    tag_counts = {}
    for r in rows.values():
        for t in set(r["tags"]):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    picked = {}
    for slug, r in rows.items():
        if not asked_tags and not words:
            picked[slug] = (1, [])
            continue
        hay = " ".join([slug, r["function"], r["description"], " ".join(r["tags"])]).lower()
        hay_words = set(re.findall(r"[a-z0-9]+", hay))
        hits = [t for t in asked_tags if t in r["tags"]] + [w for w in words if w in hay_words]
        if hits:
            picked[slug] = (len(hits), hits)
    profiles = {p["id"]: p for p in tc.get("profiles") or []}
    lines = {}
    for slug, (score, hits) in picked.items():
        for c in rows[slug]["calls"]:
            e = lines.setdefault(c["line"], {"line": c["line"], "profile": c["profile"], "points": 0, "best": 0, "tests": 0,
                                             "examples": [], "matched_on": {}})
            e["points"] += score
            e["best"] = max(e["best"], score)
            e["tests"] += 1
            if len(e["examples"]) < 3:
                e["examples"].append(slug)
            for h in hits:
                e["matched_on"][h] = e["matched_on"].get(h, 0) + 1
    ranked = sorted(lines.values(), key=lambda e: (-e["best"], -e["points"], e["line"]))[:6]
    table = tc.get("flags") or {}
    out_lines, seen_flags = [], []
    for e in ranked:
        p = profiles.get(e["profile"]) or {}
        item = {"line": e["line"], "tests": e["tests"], "best": e["best"], "points": e["points"],
                "matched_on": [k for k, _ in sorted(e["matched_on"].items(), key=lambda kv: -kv[1])][:5],
                "profile": e["profile"], "when": p.get("when"), "run": p.get("run"), "examples": e["examples"]}
        out_lines.append({k: v for k, v in item.items() if v not in (None, [], "")})
        for f in e["line"].split()[1:]:
            k = _flag_key(f, table) or f
            if k not in seen_flags:
                seen_flags.append(k)
    flag_rules = [{"flag": k, "does": (table.get(k) or {}).get("does"), "code": (table.get(k) or {}).get("code")}
                  if k in table else {"flag": k, "does": "not in the toolchain table"} for k in seen_flags]
    return _ordered({
        "toolchain": name,
        "asked": {"tag": asked_tags, "q": words},
        "picked_tests": len(picked),
        "tags": ", ".join("%s %d" % (t, n) for t, n in
                          sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:40]),
        "compile_lines": out_lines,
        "flag_rules": flag_rules,
        "how": "A compile line here is the compiler and the flags that set the code's rules; add -fe=<name>.EXE "
               "and the source file. best is how much of what you asked the closest testlist using the line matched; "
               "points adds that up over every picked testlist using it.",
    })


@api_v1.route("/buildplan")
def buildplan():
    """How to build and run a new program the way a reference testlist does, and what its compiler flags mean for
    the code. ?test=<reference test id> is required; ?sources=0 leaves out the reference's source files.
    Order: the compile command, the rules the code must follow because of each flag, how the program is run and
    how it must end, the reference sources, then each flag with the testlists that use it and the other profiles."""
    test_id = (request.args.get("test") or "").strip()
    if not test_id:
        return err("bad_request", "?test=<reference test id> is required; GET /api/v1/tests?q= finds one", 400)
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    steps = _resolved_steps(test_id)
    if steps is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    calls = [c for c in _compiler_calls(steps) if c[1] in _CC_TOOLCHAIN]
    if not calls:
        return err("not_found", f"{test_id} runs no compiler this API has a table for", 404,
                   compilers=sorted(_CC_TOOLCHAIN))
    build_idx, prog, args, shell = calls[0]
    name = _CC_TOOLCHAIN[prog]
    tc = _load_toolchain(name) or {}
    table = tc.get("flags") or {}
    flags, sources = _split_call(args)
    core = [f for f in flags if not _flag_key(f, {"-fe=": 1, "-fo=": 1, "-i=": 1, "-D": 1})]
    known = [(f, _flag_key(f, table)) for f in flags]
    profile = next((p for p in tc.get("profiles") or [] if p["compiler"] == prog and set(p["flags"].split()) == set(core)), None)
    constraints = []
    for f, k in known:
        for line in (table.get(k) or {}).get("code") or []:
            constraints.append(f"{f}: {line}")

    last_build = max(c[0] for c in calls)
    run_steps = [{"step": i + 1, "action": s.get("action"), "description": s.get("description") or "",
                  "param": s.get("param") or {}} for i, s in enumerate(steps) if i > last_build]
    launch = next((r["param"].get("cmd_text") for r in run_steps
                   if dispatchhelper.canonical(r["action"]) == "pc.type_text" and r["param"].get("cmd_text")), None)
    phrases = [r["param"].get("successphrase") for r in run_steps
               if dispatchhelper.canonical(r["action"]) in ("screen.find_text", "vice.find_text", "86box.find_text")
               and str(r["param"].get("require_success", "True")).lower() == "true" and r["param"].get("successphrase")]
    start = next((r["action"] for r in run_steps
                  if runsession.is_boot_step(r) or dispatchhelper.canonical(r["action"]).endswith(".start_emu")), None)
    builds = sorted({c[1] + " " + c[2] for c in calls})

    src_out = []
    if (request.args.get("sources") or "1") not in ("0", "false"):
        seen = set()
        for _, _, _, text in calls:
            for p in _SRC_PATH.findall(text):
                rp = os.path.realpath(p)
                if rp in seen or not rp.startswith("/testsrc/") or not os.path.isfile(rp) or os.path.getsize(rp) > 65536:
                    continue
                seen.add(rp)
                with open(rp, errors="replace") as f:
                    body = f.read()
                src_out.append({"path": p, "chars": len(body), "text": body[:20000]})

    ev = _toolchain_evidence(name, tc) if tc else {"flags": {}, "profiles": {}}
    plan = {
        "test": test_id,
        "function": next((t for t, m in (meta.get("types") or {}).items() if m == _resolve(test_id)), None),
        "toolchain": name,
        "build": {"compiler": prog, "compile": prog + " " + args, "flags": " ".join(core),
                  "profile": profile["id"] if profile else None,
                  "profile_when": profile["when"] if profile else None,
                  "env": {k: v.replace("{path}", tc.get("install", {}).get("path", ""))
                          for k, v in (tc.get("install", {}).get("env") or {}).items()},
                  "install": tc.get("install", {}).get("path"),
                  "prereq": tc.get("install", {}).get("prereq"), "step": build_idx + 1,
                  "all_compiler_calls": builds},
        "code_constraints": constraints,
        "run": {"start": start, "launch": launch, "must_print": phrases[-1] if phrases else None,
                "profile_run": profile["run"] if profile else None},
        "sources": src_out,
        "run_steps": run_steps,
        "flags": [{"flag": f, "does": (table.get(k) or {}).get("does"), "when": (table.get(k) or {}).get("when"),
                   "used_by": ev["flags"].get(k or f, {"tests": 0})} for f, k in known],
        "unknown_flags": [f for f, k in known if not k],
        "profiles": [{"id": p["id"], "compiler": p["compiler"], "flags": p["flags"], "when": p["when"],
                      "tests": ev["profiles"].get(p["id"], {}).get("tests", 0)} for p in tc.get("profiles") or []],
        "messages": tc.get("messages") or [],
        "links": {"toolchain": f"/api/v1/toolchains/{name}", "test": f"/api/v1/tests/{test_id}",
                  "config": f"/api/v1/tests/{test_id}/config?steps=1"},
    }
    return _ordered(plan)


TEST_META_SCALARS = {"function": str, "description": str, "ham_mode": str,
                     "host_flag": str, "session_s": (int, float)}


@api_v1.route("/tests/<path:test_id>/meta", methods=["PATCH"])
def test_meta(test_id):
    """Edit a testlist's labels without touching its steps. Body keys (all optional):
    function (the button/row name, unique among the container's testlists), description, tags (list or comma string),
    ham_mode, session_s, host_flag, and group = {members: [names] (renames in order, keeps each member's spec),
    host_flag, <timeout>: seconds}. Empty string/None removes a scalar key."""
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    full_path = _full_path(test_id)
    cfg = _raw_config(test_id)
    if not full_path or cfg is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    body = request.get_json(silent=True) or {}
    allowed = set(TEST_META_SCALARS) | {"tags", "group"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        return err("bad_request", "not editable here: %s (writable: %s)"
                   % (", ".join(unknown), ", ".join(sorted(allowed))), 400)

    updates = {}
    for key, typ in TEST_META_SCALARS.items():
        if key not in body:
            continue
        v = body[key]
        if v in (None, ""):
            if key == "function":
                return err("bad_request", "function (the test's name) cannot be empty", 400)
            updates[key] = None
            continue
        if isinstance(v, str) and typ is not str:
            try:
                v = float(v) if "." in v else int(v)
            except ValueError:
                return err("bad_request", f"{key} must be a number", 400)
        if not isinstance(v, typ) or isinstance(v, bool):
            return err("bad_request", f"{key} must be {'a string' if typ is str else 'a number'}", 400)
        updates[key] = v.strip() if isinstance(v, str) and key != "description" else v

    if "function" in updates:
        mod = _resolve(test_id)
        with apphelpers.registry_lock:
            clash = [m for m, info in apphelpers.testfile_registry.items()
                     if m != mod and info.get("id") == meta.get("id") and info.get("function") == updates["function"]]
        if clash:
            return err("conflict", f"another testlist in this container is already named {updates['function']!r}", 409)

    if "tags" in body:
        raw = body["tags"]
        if isinstance(raw, str):
            raw = [t.strip() for t in raw.split(",")]
        if raw is None:
            raw = []
        if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
            return err("bad_request", "tags must be a list of strings", 400)
        updates["tags"] = [t.strip() for t in raw if t.strip()] or None

    if "group" in body:
        spec = cfg.get("group")
        if not isinstance(spec, dict):
            return err("bad_request", "this testlist has no CONFIG[\"group\"]", 400)
        g, patch = dict(spec), body["group"] or {}
        if not isinstance(patch, dict):
            return err("bad_request", "group must be an object", 400)
        if "members" in patch:
            names = patch["members"]
            if isinstance(names, str):
                names = [n.strip() for n in re.split(r"[,\s]+", names) if n.strip()]
            if len(set(names)) != len(names):
                return err("bad_request", "member names must be distinct", 400)
            old = g.get("members")
            if isinstance(old, dict):
                specs = list(old.values())
                g["members"] = {n: (specs[i] if i < len(specs) else {}) for i, n in enumerate(names)}
            else:
                g["members"] = list(names)
        for k in ("host_flag", *grouphelper.TIMEOUTS):
            if k in patch:
                v = patch[k]
                if v in (None, ""):
                    g.pop(k, None)
                elif k == "host_flag":
                    g[k] = str(v).strip()
                else:
                    try:
                        g[k] = float(v)
                    except (TypeError, ValueError):
                        return err("bad_request", f"{k} must be a number of seconds", 400)
        try:
            grouphelper.parse_members(g, {})
            grouphelper.timeouts_of(g, {})
        except ValueError as e:
            return err("bad_request", str(e), 400)
        updates["group"] = g

    if updates:
        try:
            update_config_in_file(full_path, updates)
        except ValueError as e:
            return err("bad_request", str(e), 400)
        test_runner.reload_tests()
    return ok({"id": test_id, "written": sorted(updates), "written_to": full_path},
              links=_test_links(test_id))


_CLS_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])@?cls(?![A-Za-z0-9_])")


def _boot_wait_warnings(config):
    """Non-blocking: a vm_matrix consumer whose step writes an AUTOEXEC.BAT with CLS can wipe the text the VM
    config's boot unit waits for (boot_waits, e.g. "Starting MS"), and fail inside the boot unit."""
    if not cascade.is_vm_matrix(config):
        return []
    out = []
    for idx, st in enumerate(config.get("steps") or []):
        if (st.get("_origin") or {}).get("kind") == "template":
            continue
        cmd = str((st.get("param") or {}).get("command") or "")
        norm = cmd.replace("\\r", "\n").replace("\\n", "\n")
        if "AUTOEXEC" in cmd.upper() and _CLS_RE.search(norm):
            out.append({"step_index": idx, "action": st.get("action"), "found": True, "valid_params": [],
                        "issues": [{"key": "command", "kind": "boot_wait_risk", "value": "", "resolved": "",
                                    "suggestion": None,
                                    "detail": "writes an AUTOEXEC.BAT with CLS: the VM config's boot unit waits "
                                              "for boot text on screen, see boot_waits in GET /containers/<c>/vmconfigs"}]})
    return out


@api_v1.route("/tests/<path:test_id>/validate", methods=["POST"])
def validate_test(test_id):
    """Check a testlist's steps: known actions and params, tokens that resolve, path shape.
    With no body config, the file on disk is checked the way a run would see it: the cell (body "cell", else the
    default VM config / cascade cell) is applied, templates such as vm_boot are expanded, and tokens resolve against
    the run's own map, host_id and the cell's vm_id included. A body "config" is checked as given.
    The CONFIG itself is checked against the container of test_id too: steps and structure present, parent equal to
    the container's name, function unique among the other testlists. A body config counts as an edit of test_id's
    file, so that file's own function is no clash; body "new": true checks it as a new file beside it."""
    body          = request.get_json(silent=True) or {}
    config        = body.get("config")
    resolved_vars = body.get("resolved_vars")

    expansion_notes = []
    cell = cell_error = None
    if config is None:
        import configresolve
        full_path = _full_path(test_id)
        if not full_path:
            return err("not_found", f"No config file on disk for: {test_id}", 404)
        config = _extract_config(full_path)
        applied, cell, cell_error = configresolve.apply_cell(config, full_path, body.get("cell"))
        if body.get("cell") and cell_error:
            return err("bad_request", f"cell {body.get('cell')}: {cell_error}", 400)
        config, expansion_notes = stepplan.resolve_config(applied, full_path, strict=False)
        meta = _meta(test_id) or {}
        config, _tools, tool_error = _bind_tools(meta, config)
        if tool_error:
            expansion_notes = list(expansion_notes) + [f"tools: {tool_error}"]
        if resolved_vars is None:
            resolved_vars = configresolve.build_vars(config, body.get("host"))
            if config.get("group"):
                resolved_vars.update(group_id="G", group_member="M", group_index=0, group_size=0, group_names="M")
    elif stepplan.has_references(config):
        config, expansion_notes = stepplan.resolve_config(
            config, _full_path(test_id), strict=False)

    results    = validate_config_steps(config, TESTSRC_HELPERDIR,
                                       resolved_vars=resolved_vars)
    own_file = _full_path(test_id)
    results = validate_config_shape(config, os.path.dirname(own_file) if own_file else None,
                                    None if body.get("new") else own_file) + results
    results += _boot_wait_warnings(config)
    return ok({
        "id":         test_id,
        "results":    results,
        "has_errors": has_blocking_issues(results),
        "summary":    format_results_text(results),
        "expansion_notes": expansion_notes,
        "cell":       cell,
        "cell_error": cell_error,
    }, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/artifacts")
def test_artifacts(test_id):
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    artifacts = db.get_latest_build_artifacts(_resolve(test_id) or test_id)
    if not artifacts:
        cfg = _raw_config(test_id)
        artifacts = db.extract_build_artifacts(cfg) if cfg else []
    return ok({"id": test_id, "artifacts": artifacts},
              links=_test_links(test_id))


def _flag_arg(name):
    return snapstore.flag(request.args.get(name, "0"))


def _report_link(test_id, run_id):
    """The HTML report a snapshot set belongs to, if that run wrote one."""
    if not run_id:
        return None
    path = os.path.join(storagepaths.run_dir(run_id), f"{_slug(_resolve(test_id) or test_id)}.html")
    return f"/reports/{run_id}/{os.path.basename(path)}" if os.path.isfile(path) else None


@api_v1.route("/tests/<path:test_id>/snaps")
def test_snaps(test_id):
    """Testlist's LIVE snapshot store (CONFIG["snap_registry"] + <testlist>_snapscurrent/): snapshots with step, tag, per-disk sizes.
    ?changed=1 only snapshots differing from the previous; ?verify=1 adds sha256 per disk (slow).
    """
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    full = _full_path_reloading(test_id)
    if not full:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    reg = snapstore.read_registry(full) or {}
    data = snapstore.describe(reg, changed_only=_flag_arg("changed"), verify=_flag_arg("verify"))
    cfg = _raw_config(test_id) or {}
    data.update(id=test_id, testlist=snapstore.testlist_name(full),
                current_dir=snapstore.current_dir(full),
                archive_dir=snapstore.archive_root(full),
                snapshots_enabled=snapstore.flag(cfg.get("snapshots", False)),
                reset_snaps_on_start=snapstore.flag(cfg.get(snapstore.RESET_KEY, False)),
                resumable=bool(reg.get("snaps")) and all(r["present"] for r in data["snaps"][-1:]),
                report=_report_link(test_id, reg.get("run_id")))
    return ok(data, links={**_test_links(test_id),
                           "archive": f"/api/v1/tests/{test_id}/snaps/archive"})


@api_v1.route("/tests/<path:test_id>/snaps/archive")
def test_snaps_archive(test_id):
    """Earlier snapshot sets, newest first (<testlist>_snapsarchive/<run_id>/); same table as /snaps; ?changed=1 ?verify=1 ?run_id= picks one."""
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    full = _full_path_reloading(test_id)
    if not full:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    want = request.args.get("run_id")
    sets = []
    for a in snapstore.list_archive(full):
        if want and a["run_id"] != want:
            continue
        reg = a["registry"] or {}
        table = snapstore.describe(reg, changed_only=_flag_arg("changed"), verify=_flag_arg("verify"))
        sets.append({"run_id": a["run_id"], "dir": a["dir"],
                     "archived_at": reg.get("archived_at"),
                     "archived_by_run": reg.get("archived_by_run"),
                     "reason": reg.get("archive_reason"),
                     "report": _report_link(test_id, reg.get("run_id") or a["run_id"]),
                     **table})
    return ok({"id": test_id, "archive_dir": snapstore.archive_root(full),
               "count": len(sets), "sets": sets}, links=_test_links(test_id))


def _dir_usage(path, depth=1):
    """(files, bytes on disk, newest mtime) of the files in a folder, `depth` levels down."""
    n = size = 0
    newest = None
    try:
        it = list(os.scandir(path))
    except OSError:
        return 0, 0, None
    for e in it:
        try:
            if e.is_dir(follow_symlinks=False):
                if depth > 1:
                    a, b, c = _dir_usage(e.path, depth - 1)
                    n, size = n + a, size + b
                    newest = max(filter(None, (newest, c)), default=None)
                continue
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        n += 1
        size += getattr(st, "st_blocks", 0) * 512 or st.st_size
        newest = max(newest or 0, st.st_mtime)
    return n, size, newest


@api_v1.route("/containers/<path:container>/snaps")
def container_snaps(container):
    """Every snapshot store of a container, one summary row per testlist and VM config.
    rows: kind qemu (a testlist's savevm timeline: snaps in the live store, archived sets and their snaps) or
          rmm_ready (86Box ready snapshots under test_objoutput/snap/<vm_id>) or rmm_run (test_objoutput/vmrun/<testlist>/<vm_id>_snaps),
          with test id, vm_id, dir, files, bytes on disk, newest mtime; an rmm_run row's keys counts its per-binary folders.
    GET /tests/<id>/snaps has the detail of a qemu row."""
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container} (ids carry an arch suffix)", 404)
    with apphelpers.registry_lock:
        metas = {m: dict(apphelpers.testfile_registry.get(m) or {}) for m in children}
    by_stem = {}
    rows = []
    for mod, meta in sorted(metas.items()):
        full = meta.get("__full_path__")
        if not full:
            continue
        stem = snapstore.testlist_name(full)
        by_stem[stem] = mod
        cur, arc = snapstore.current_dir(full), snapstore.archive_root(full)
        if not (os.path.isdir(cur) or os.path.isdir(arc)):
            continue
        reg = snapstore.read_registry(full) or {}
        sets = snapstore.list_archive(full)
        cf, cb, cn = _dir_usage(cur)
        af, ab, an = _dir_usage(arc, depth=2)
        cfg = _extract_config(full) or {}
        rows.append({"kind": "qemu", "test": _slug(mod), "vm_id": cfg.get("vm_id") or "", "dir": cur,
                     "snaps": len(reg.get("snaps") or []), "archived_sets": len(sets),
                     "archived_snaps": sum(len((a.get("registry") or {}).get("snaps") or []) for a in sets),
                     "files": cf + af, "bytes": cb + ab, "newest": max(filter(None, (cn, an)), default=None),
                     "snapshots_enabled": snapstore.flag(cfg.get("snapshots", False))})
    out_dir = os.path.join(cdir, "test_objoutput")
    entries, _ = vmconfig.scan(cdir)
    mods_by_path = _mods_by_path()
    vm_owner = {vid: _slug(mods_by_path[os.path.abspath(e["file"])]) for vid, e in entries.items()
                if os.path.abspath(e["file"]) in mods_by_path}
    snap_root = os.path.join(out_dir, "snap")
    for vid in sorted(os.listdir(snap_root)) if os.path.isdir(snap_root) else []:
        d = os.path.join(snap_root, vid)
        if not os.path.isdir(d):
            continue
        f, b, nw = _dir_usage(d)
        rows.append({"kind": "rmm_ready", "test": vm_owner.get(vid, ""), "vm_id": vid, "dir": d,
                     "snaps": f, "files": f, "bytes": b, "newest": nw})
    run_root = os.path.join(out_dir, "vmrun")
    for stem in sorted(os.listdir(run_root)) if os.path.isdir(run_root) else []:
        base = os.path.join(run_root, stem)
        try:
            subs = sorted(x for x in os.listdir(base) if x.endswith("_snaps"))
        except OSError:
            continue
        for sub in subs:
            d = os.path.join(base, sub)
            f, b, nw = _dir_usage(d, depth=2)
            mod = by_stem.get(stem)
            keys = sum(1 for x in os.scandir(d) if x.is_dir())
            rows.append({"kind": "rmm_run", "test": _slug(mod) if mod else stem, "vm_id": sub[:-len("_snaps")],
                         "dir": d, "snaps": f, "keys": keys, "files": f, "bytes": b, "newest": nw})
    return ok({"container": container, "rows": rows,
               "totals": {"stores": len(rows), "snaps": sum(r["snaps"] for r in rows),
                          "bytes": sum(r["bytes"] for r in rows)}})


@api_v1.route("/tests/<path:test_id>/reports")
def test_reports(test_id):
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    reports = []
    for r in db.get_reports_by_test_id(_resolve(test_id) or test_id):
        report_id = db.get_report_id_for_path(r["filepath"])
        reports.append({
            "report_id": report_id,
            "filename":  r["filename"],
            "timestamp": r["timestamp"],
            "links":     {"self": f"/api/v1/reports/{report_id}"} if report_id else {},
        })
    return ok({"id": test_id, "reports": reports}, links=_test_links(test_id))


def _report_slots(container=None):
    return buildhelper.container_slots(container) + (buildhelper.HOST_SLOT, "plain")


def _want_slot(modname):
    """(slot, error response) from ?slot=A|B|HOST|plain; "" when not given."""
    want = (request.args.get("slot") or "").strip()
    want = want.lower() if want.lower() == "plain" else want.upper()
    allowed = _report_slots(_container_of(modname)[0])
    if want and want not in allowed:
        return None, err("bad_request", f"'slot' must be one of {', '.join(allowed)}", 400)
    return want, None


def _report_when(report_path):
    """'YYYY-MM-DD HH:MM:SS' from a report's run dir (20261007_165826_...), or None."""
    import re
    m = re.search(r"(?:^|[/\\])(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", report_path or "")
    return "{}-{}-{} {}:{}:{}".format(*m.groups()) if m else None


def _report_info(report_id, report, slot, h):
    """Report view "viewing ..." info; `h` = db.get_report_hosts_by_test_id() entry."""
    path = report.get("path") or ""
    return {"report_id": report_id, "slot": slot, "arch": h.get("host_arch"),
            "host": h.get("host") or report.get("host"), "status": h.get("status"),
            "when": _report_when(path), "run_id": os.path.dirname(path),
            "report_url": f"/reports/{path}" if path else None}


def _latest_report(test_id):
    """(report_id, report json, info, error response) for the report view: newest report, or ?slot=A|B|plain (run_build.slot) and/or ?arch=APPLE_SILICON|LINUX_VIRT|... (report.host_arch)."""
    modname = _resolve(test_id) or test_id
    want, e = _want_slot(modname)
    if e:
        return None, None, None, e
    want_arch = (request.args.get("arch") or "").strip().upper()
    want_id = request.args.get("report", type=int)
    slots = buildhelper.report_slots(modname)
    hosts = db.get_report_hosts_by_test_id(modname)
    for r in db.get_reports_by_test_id(modname):
        rid = r["report_id"]
        slot, h = slots.get(rid), hosts.get(rid) or {}
        if want_id:
            # ?report=<id> pins one report; slot/arch don't filter it
            if rid != want_id:
                continue
        elif want and (slot or "plain") != want:
            continue
        elif want_arch and (h.get("host_arch") or "").upper() != want_arch:
            continue
        report = db.get_report_json(rid)
        if report:
            report["path"] = (report.get("path") or "").replace("\\", "/")
            return rid, report, _report_info(rid, report, slot, h), None
        break
    if want_id:
        return None, None, None, err("no_report", f"report #{want_id} is not a report of this test", 404)
    what = {"": "", "plain": " plain-run"}.get(want, f" slot {want}")
    if want_arch:
        what += f" {want_arch}"
    return None, None, None, err("no_report", f"this test has no{what} report yet", 404)


def _report_executed(report):
    """Run's session.json "executed" rows (one per report step, same order); [] if no session.json. Carry plan uid/plan_pos and retry-replaced rows."""
    import json
    path = os.path.join(storagepaths.run_dir(os.path.dirname(report.get("path") or "") or "."), "session.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("executed") or []
    except (OSError, ValueError):
        return []


def _report_plan_maps(executed):
    """(by_uid, by_pos): plan step uid / 1-based plan position -> report step ordinal that is its result (retried/manual rows excluded)."""
    by_uid, by_pos = {}, {}
    for r in executed:
        if r.get("manual") or r.get("superseded_by"):
            continue
        if r.get("uid"):
            by_uid[r["uid"]] = r["ordinal"]
        if r.get("plan_pos"):
            by_pos[r["plan_pos"]] = r["ordinal"]
    return by_uid, by_pos


def _uid_ordinal(by_uid, uid):
    """Report step for plan uid ("e9:s4"); else the first step with the same template step id ("...:s4")."""
    if uid in by_uid:
        return by_uid[uid]
    tail = ":" + uid.rsplit(":", 1)[-1] if ":" in uid else None
    return next((o for u, o in by_uid.items() if tail and u.endswith(tail)), None)


def _ran(status):
    return status not in ("", "SKIPPED")


@api_v1.route("/tests/<path:test_id>/reports/arches")
def test_report_arches(test_id):
    """Host arches (report.host_arch) with reports: [{arch, report_id, status, host, when}], newest per arch. ?slot=A|B|... filters.
    `latest` = slot's newest report on any arch (null: none); `slots` = {slot ("plain" for none): newest report_id}. Reports without arch not listed.
    """
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    modname = _resolve(test_id) or test_id
    want, e = _want_slot(modname)
    if e:
        return e
    slots = buildhelper.report_slots(modname)
    hosts = db.get_report_hosts_by_test_id(modname)
    seen, out, by_slot, latest = set(), [], {}, None
    for r in db.get_reports_by_test_id(modname):
        rid = r["report_id"]
        slot, h = slots.get(rid) or "plain", hosts.get(rid) or {}
        by_slot.setdefault(slot, rid)
        if want and slot != want:
            continue
        row = {"arch": h.get("host_arch"), "report_id": rid, "status": h.get("status"),
               "host": h.get("host"), "when": _report_when(r["filepath"])}
        if latest is None:
            latest = row
        if row["arch"] and row["arch"] not in seen:
            seen.add(row["arch"])
            out.append(row)
    return ok({"id": test_id, "slot": want or None, "arches": out, "latest": latest,
               "slots": by_slot}, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/reports/latest/steps")
def test_latest_report_steps(test_id):
    """Per-step verdicts of the LATEST report: {step (1-based report numbering): status, duration, output (capped)}.
    ?slot=A|B (Run/Build A|B) | plain; ?arch=<...>; combinable.
    """
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    report_id, report, info, e = _latest_report(test_id)
    if e:
        return e
    steps = {}
    for res in report["results"]:
        text = res.get("output") or res.get("stdout") or ""
        steps[res["index"]] = {"status": (res.get("status") or "").upper(),
                               "duration": res.get("duration"),
                               "name": res.get("name"),
                               "output": text[:6000]}
    by_uid, by_pos = _report_plan_maps(_report_executed(report))
    return ok({"id": test_id, **info, "steps": steps, "by_uid": by_uid, "by_pos": by_pos},
              links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/reports/recent")
def test_recent_reports(test_id):
    """Newest reports of the test (?limit= default 30): [{report_id, slot, arch, host, status, when}]; ?slot= ?arch= as /reports/latest/steps."""
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    modname = _resolve(test_id) or test_id
    want, e = _want_slot(modname)
    if e:
        return e
    want_arch = (request.args.get("arch") or "").strip().upper()
    limit = max(1, min(request.args.get("limit", 30, type=int), 200))
    slots = buildhelper.report_slots(modname)
    hosts = db.get_report_hosts_by_test_id(modname)
    out = []
    for r in db.get_reports_by_test_id(modname):
        rid = r["report_id"]
        slot, h = slots.get(rid), hosts.get(rid) or {}
        if want and (slot or "plain") != want:
            continue
        if want_arch and (h.get("host_arch") or "").upper() != want_arch:
            continue
        out.append({"report_id": rid, "slot": slot, "arch": h.get("host_arch"),
                    "host": h.get("host"), "status": h.get("status"),
                    "when": _report_when(r["filepath"])})
        if len(out) >= limit:
            break
    return ok({"id": test_id, "reports": out}, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/reports/latest/screenshot")
def test_latest_report_screenshot(test_id):
    """Screen the LATEST report saw at ?step=N (1-based); falls back to the nearest earlier screenshot step (exact=false). ?instance= picks an emulator; ?slot= as /reports/latest/steps.
    Returns a url under /reports/; 404 'no_screenshot' if none.
    """
    import re
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    step = request.args.get("step", type=int)
    if not step or step < 1:
        return err("bad_request", "need ?step=<1-based step number>", 400)
    want_inst = request.args.get("instance")
    report_id, report, info, e = _latest_report(test_id)
    if e:
        return e
    run_dir = os.path.dirname(report["path"])
    shots = {}
    for res in report["results"]:
        files = []
        for f in res["screenshots"]:
            m = re.match(r"screenshot-([^-]+)-\d+(?:-\d+)?\.(png|gif)$", f)
            if m and (not want_inst or m.group(1) == want_inst):
                files.append((m.group(2) != "png", m.group(1), f))
        if files:
            shots[res["index"]] = sorted(files)
    status = next(((res.get("status") or "").upper() for res in report["results"]
                   if res["index"] == step), "")
    if not _ran(status) and step not in shots:
        # step never ran in this report: say so; ?uid= names the newest report where it ran
        ran_in = _newest_report_where_ran(_resolve(test_id) or test_id,
                                          request.args.get("uid"), report_id)
        return jsonify({"error": {
            "code": "not_run", "ran_in": ran_in,
            "message": f"step {step} did not run in report #{report_id}"
                       + (f" ({status})" if status else " (not reached)")}}), 404
    hit = max((i for i in shots if i <= step), default=None)
    if hit is None:
        return err("no_screenshot", f"latest report ({run_dir}) has no screenshot at or before step {step}", 404)
    _, inst, fname = shots[hit][0]
    return ok({"id": test_id, **info,
               "step": step, "step_status": status, "shot_step": hit, "exact": hit == step,
               "instance": inst, "url": f"/reports/{run_dir}/{fname}",
               "steps_with_shots": sorted(shots)},
              links=_test_links(test_id))


def _newest_report_where_ran(modname, uid, before_id, scan=40):
    """{report_id, step, status, when} of the newest report (not `before_id`, same ?slot=/?arch=) whose run executed plan step `uid`, or None; scans the newest `scan` reports."""
    if not uid:
        return None
    want = (request.args.get("slot") or "").strip()
    want = want.lower() if want.lower() == "plain" else want.upper()
    want_arch = (request.args.get("arch") or "").strip().upper()
    slots = buildhelper.report_slots(modname)
    hosts = db.get_report_hosts_by_test_id(modname)
    for r in db.get_reports_by_test_id(modname)[:scan]:
        rid = r["report_id"]
        if rid == before_id:
            continue
        slot, h = slots.get(rid), hosts.get(rid) or {}
        if want and (slot or "plain") != want:
            continue
        if want_arch and (h.get("host_arch") or "").upper() != want_arch:
            continue
        rep = db.get_report_json(rid)
        if not rep:
            continue
        by_uid, _ = _report_plan_maps(_report_executed(rep))
        o = _uid_ordinal(by_uid, uid)
        st = next(((x.get("status") or "").upper() for x in rep["results"] if x["index"] == o), "")
        if o and _ran(st):
            return {"report_id": rid, "step": o, "status": st, "when": _report_when(r["filepath"])}
    return None


@api_v1.route("/tests/<path:test_id>/ab")
def test_ab(test_id):
    """A/B setup for the testbuilder toggle.
    kind: "variant" (consumes a tracked build lane: Run A / Run B, POST /runs "build") | "build_tool" (Build A / Build B) | null (no A/B).
    single_slot: build_tool with one Build button, CONFIG build_buttons: the slot it launches, "" = plain; null = Build per slot.
    slots: {"A": {"ok", "error"?, "builds": [build brief per lane]}, "B": ...} (container build_slots in order; resolved on THIS host; ok false with reason if POST /runs would refuse).
    results: variant only, newest result per slot: {slot: {"latest", "by_platform": {target: run}, "by_cell": {cell: {"latest", "by_platform"}}}}.
    """
    modname = _resolve(test_id)
    if not modname:
        return err("not_found", f"Unknown test: {test_id}", 404)
    container, meta = _container_of(modname)
    kind, lanes, slots, single_slot = None, [], {}, None
    if meta.get("is_tool"):
        if meta.get("build_tool"):
            kind = "build_tool"
            single_slot = meta.get("build_single_slot")
            inputs = buildhelper.get_build_inputs(container)
            slots = {s: {"ok": True, "builds": [], "input": inputs.get(s) or {}}
                     for s in buildhelper.container_slots(container)}
    else:
        cfg, full_path = _variant_config(modname, meta)
        lanes = buildhelper.variant_lanes(container, cfg or {}, full_path)
        if lanes:
            kind = "variant"
            state = buildhelper.lane_state(container)

            def brief(bid):
                b = buildhelper.get_build(bid) or {}
                key = b.get("output_key")
                return {"id": bid, "num": b.get("num"), "ref": b.get("ref"), "lane": buildhelper.lane_label(key), "output_key": key,
                        "label": b.get("label"), "source": b.get("source"),
                        "platform": b.get("platform"), "filename": b.get("filename"),
                        "git_branch": b.get("git_branch"), "git_sha": b.get("git_sha"),
                        "git_dirty": bool(b.get("git_dirty")), "git_subject": b.get("git_subject"),
                        "created_at": b.get("created_at"),
                        "pinned": bool(state.get(key, {}).get(slot, {}).get("pinned"))}
            for slot in buildhelper.container_slots(container):
                if not any((lane.get(slot) or {}).get("build") for lane in state.values()):
                    slots[slot] = {"ok": False, "builds": [],
                                   "error": f"nothing pinned/registered in slot {slot} (container page)"}
                    continue
                try:
                    o = _build_override_for(modname, slot=slot)
                    slots[slot] = {"ok": True, "builds": [brief(b) for b in o["builds"].values()]}
                except buildhelper.BuildError as e:
                    slots[slot] = {"ok": False, "error": str(e), "builds": []}
    results = {}
    if kind == "variant":
        results = buildhelper.latest_slot_runs(container)[0].get(modname, {})
    return ok({"id": test_id, "module": modname, "container": container, "kind": kind,
               "platform": buildhelper.host_platform(),
               "lanes": {k: buildhelper.lane_label(k) for k in lanes}, "slots": slots,
               "single_slot": single_slot, "results": results},
              links={**_test_links(test_id),
                     "container_ab": f"/api/v1/containers/{container}/ab"})


@api_v1.route("/tests", methods=["POST"])
def clone_test():
    """Clone a test: new parent (new subdir, new testname) or new variant (same parent dir and name, different button label)."""
    import importlib

    body       = request.get_json(silent=True) or {}
    src_module = body.get("src_module")
    target_id  = body.get("target_id")
    if not src_module or not target_id:
        return err("bad_request", "Body must include 'src_module' and 'target_id'", 400)

    mod              = importlib.import_module(src_module)
    testfile_src_dir = os.path.dirname(os.path.abspath(mod.__file__))
    module_config    = getattr(mod, "CONFIG", {})

    SKIP = {"src_module", "target_id", "target_path", "testlist_name", "step_param_fixes"}
    client_overrides = {k: v for k, v in body.items() if k not in SKIP}
    new_vars = {**module_config, **client_overrides}

    step_fixes = body.get("step_param_fixes") or []
    fixed_config, ui_fix_log = apply_step_param_fixes(module_config, step_fixes)
    repaired_config, repair_log = repair_config(fixed_config, new_vars)
    repair_log = ui_fix_log + repair_log

    for k, v in client_overrides.items():
        if k in repaired_config and k not in ("structure", "steps"):
            repaired_config[k] = v

    src_file = os.path.abspath(mod.__file__)
    if src_file.endswith(".pyc"):
        src_file = src_file[:-1]
    dest_dir, testlist_file = copybuildtest(
        src_dir=testfile_src_dir,
        src_file=src_file,
        outputname=target_id,
        dest_dir=body.get("target_path"),
        testlist_name=body.get("testlist_name"),
        repaired_config=repaired_config,
    )

    new_id = None
    try:
        rel = os.path.relpath(os.path.join(dest_dir, testlist_file), TESTLIST_ROOT)
        new_id = os.path.splitext(rel)[0].replace(os.sep, ".")
        test_runner.reload_tests()
    except Exception:
        pass

    data = {
        "src_module":    src_module,
        "new_id":        new_id,
        "dest_dir":      dest_dir,
        "testlist_file": testlist_file,
        "repairs":       repair_log,
    }
    links = {"self": f"/api/v1/tests/{new_id}"} if new_id else {}
    return ok(data, links=links, status=201)


@api_v1.route("/runs", methods=["GET", "POST"])
def runs():
    if request.method == "GET":
        return ok({
            "runs":           run_registry.snapshot(),
            "recent_reports": db.list_reports(limit=20),
        }, links={"reports": "/api/v1/reports"})

    body, bad = _json_body()
    if bad:
        return bad
    unknown = sorted(k for k in body if k not in RUN_BODY_KEYS)
    if not body.get("test"):
        near = {k: _near(k, RUN_BODY_KEYS) for k in unknown}
        hint = "; ".join(f"'{k}'" + (f", did you mean '{near[k]}'" if near[k] else "") for k in unknown)
        return err("bad_request", "POST body must contain 'test' (a test id)"
                   + (f". Unknown keys: {hint}" if unknown else "")
                   + f". Known keys: {', '.join(sorted(RUN_BODY_KEYS))}", 400,
                   unknown_keys=unknown, known_keys=sorted(RUN_BODY_KEYS))
    if body.get("cells") is None and body.get("cell") is None and _runs_every_cell(body["test"]):
        body = {**body, "cells": "all"}
    if body.get("cells") is not None:
        resp, status = _post_runs_cells(body)
    else:
        resp, status = _post_run(body)
    if unknown and status < 300:
        payload = resp.get_json() or {}
        payload.setdefault("data", {})["warnings"] = [
            f"ignored unknown key '{k}'" + (f", did you mean '{_near(k, RUN_BODY_KEYS)}'" if _near(k, RUN_BODY_KEYS) else "")
            for k in unknown]
        resp = jsonify(payload)
    return resp, status


# every key POST /runs reads; others are named back to the caller, refused when 'test' is missing, else a warning
RUN_BODY_KEYS = {"test", "cells", "cell", "host", "arch", "build", "build_id", "audit", "source", "mode",
                 "on_fault", "suspend_timeout", "suspend_timeout_action", "jitter"}

TEST_ID_RULE = ("A test id is the container folder with _ written as -, a dot, and the testlist file name without "
                "__testlist__ and .py, again with _ written as -, such as llama-cpp.c89fix-semicolon for "
                "llama_cpp/__testlist__c89fix_semicolon.py. Search: GET /api/v1/tests?q=WORDS&fields=compact")


def _json_body():
    """(body dict, None), or (None, error response) when a body was sent and is not a JSON object."""
    raw = request.get_data(cache=True) or b""
    if not raw.strip():
        return {}, None
    import json as _json
    try:
        body = _json.loads(raw)
    except ValueError as e:
        return None, err("bad_request", f"the body is not JSON: {e}", 400)
    if not isinstance(body, dict):
        return None, err("bad_request", f"the body must be a JSON object, it is a {type(body).__name__}", 400)
    return body, None


def _near(word, choices, cutoff=0.6):
    import difflib
    hit = difflib.get_close_matches(str(word).lower(), list(choices), 1, cutoff)
    return hit[0] if hit else None


def suggest_test_ids(bad, n=3):
    """Test ids a mistyped id most likely meant: the id rule applied to a folder, file or module form first,
    then the closest ids by spelling."""
    slug_to_mod, _ = _slug_maps()
    ids = list(slug_to_mod)
    norm = str(bad or "").strip().replace("\\", "/")
    norm = re.sub(r"^.*?sourcedir/", "", norm)
    norm = re.sub(r"\.py$", "", norm).replace("__testlist__", "").replace("/", ".")
    norm = re.sub(r"\.+", ".", norm).strip(".").replace("_", "-").lower()
    out = [norm] if norm in slug_to_mod else []
    import difflib
    for cand in difflib.get_close_matches(norm, ids, n, 0.6):
        if cand not in out:
            out.append(cand)
    if len(out) < n and "." in norm:
        tail = norm.split(".", 1)[1]
        out += [i for i in ids if i.split(".", 1)[-1] == tail and i not in out][:n - len(out)]
    return out[:n]


def unknown_test(test_id):
    near = suggest_test_ids(test_id)
    return err("not_found", f"Unknown test: {test_id}"
               + (f". Did you mean: {', '.join(near)}?" if near else "") + " " + TEST_ID_RULE, 404,
               suggestions=near)


def _cell_ids(test_id, sel):
    """Cell ids a POST /runs "cells" selects: "all", a list of ids, or a filter {"tags_all"/"tags_any"/"where"} over a vm_matrix test's VM configs."""
    full_path = _full_path(test_id)
    cfg = _raw_config(test_id) or {}
    all_cells = [c for c, _ in cascade.cells(cfg, cascade.parent_for(full_path),
                                              os.path.dirname(full_path))]
    if not all_cells:
        raise ValueError("this testlist has no cells")
    if sel == "all":
        return all_cells
    if isinstance(sel, list):
        bad = [c for c in sel if c not in all_cells]
        if bad:
            raise ValueError(f"not cells of this testlist: {', '.join(map(str, bad))} "
                             f"(cells: {', '.join(all_cells)})")
        return [str(c) for c in sel]
    if isinstance(sel, dict) and cascade.is_vm_matrix(cfg):
        entries, _ = vmconfig.scan(os.path.dirname(full_path))
        return [c for c in all_cells
                if vmconfig.matches(entries[vmconfig.split_cell(c)[0]], sel.get("where"), sel.get("tags_all"),
                                    sel.get("tags_any"), sel.get("exclude"))]
    raise ValueError('"cells" is "all", a list of cell ids, or (vm_matrix) a '
                     '{"tags_all", "tags_any", "where", "exclude"} filter')


def _runs_every_cell(test_id):
    """True when the testlist's PARENT cascade sets "every_cell": a run that names no cell queues one run per cell."""
    full_path = _full_path(test_id)
    if not full_path:
        return False
    try:
        _, spec = cascade.cascade_of(_raw_config(test_id) or {}, cascade.parent_for(full_path))
    except (cascade.CascadeError, apphelpers.ParentError, ValueError):
        return False
    return bool((spec or {}).get("every_cell"))


def _post_runs_cells(body):
    """POST /runs with "cells": one queued run per cell, same options each."""
    test_id = body.get("test")
    if not test_id or not _meta(test_id):
        return unknown_test(test_id)
    if body.get("cell") is not None:
        return err("bad_request", "give 'cell' or 'cells', not both", 400)
    try:
        ids = _cell_ids(test_id, body["cells"])
    except (cascade.CascadeError, apphelpers.ParentError, ValueError) as e:
        return err("bad_request", f"cells: {e}", 400)
    if not ids:
        return err("bad_request", "cells: the filter selects no cells", 400)
    queued, failed = [], []
    for cell in ids:
        resp, status = _post_run({**{k: v for k, v in body.items() if k != "cells"}, "cell": cell})
        payload = resp.get_json() or {}
        if status < 300:
            queued.append({"cell": cell, **(payload.get("data") or {})})
        else:
            failed.append({"cell": cell, "status": status, "error": payload.get("error")})
    return ok({"test": test_id, "cells": ids, "queued": queued, "failed": failed},
              status=202 if queued else 400)


def _vm_default_slot(container, modname=None):
    """Slot a VM config boots when none is named: the container's first slot if it does A/B, else None.
    modname: a testlist whose CONFIG["ab_slot"] names another of the container's slots runs that one instead;
    "plain" keeps it on its own CONFIG paths."""
    _, cdir = _container_dir(container)
    try:
        parent = (apphelpers.load_parent(cdir) if cdir else None) or {}
    except apphelpers.ParentError:
        return None
    slots = list(buildhelper.container_slots(container))
    if not (parent.get("ab_testing") and slots):
        return None
    if modname:
        try:
            cfg, _ = _variant_config(modname, _meta(modname) or {})
            want = str((cfg or {}).get("ab_slot") or "").strip().upper()
        except Exception:
            want = ""
        if want == "PLAIN":
            return None
        if want in slots:
            return want
    return slots[0]


def _tracker_default_slot(modname):
    """Plain run of a variant in a build_tracker container WITHOUT ab_testing: "HOST" (the newest build of each lane
    it consumes that the host it lands on can run -- e.g. the Windows release zip on a Windows node), else None.
    Those variants have no runnable CONFIG default of their own (release_zip_* = NO_PLAIN_RUN_...)."""
    meta = _meta(modname) or {}
    if meta.get("is_tool"):
        return None
    _, cdir = _container_dir(_container_of(modname)[0])
    try:
        parent = (apphelpers.load_parent(cdir) if cdir else None) or {}
    except apphelpers.ParentError:
        return None
    if not parent.get("build_tracker") or parent.get("ab_testing"):
        return None
    try:
        cfg, full_path = _variant_config(modname, meta)
        lanes = buildhelper.variant_lanes(_container_of(modname)[0], cfg or {}, full_path)
    except Exception:
        return None
    return buildhelper.HOST_SLOT if lanes else None


def _post_run(body):
    test_id = body.get("test")
    if not test_id:
        return err("bad_request", "POST body must contain 'test' (a test id)", 400)
    if not _meta(test_id):
        return unknown_test(test_id)

    modname = _resolve(test_id)

    meta0 = _meta(modname) or {}
    if (body.get("build") is None and body.get("build_id") is None
            and (meta0.get("vm_config") or meta0.get("vm_matrix"))):
        slot = _vm_default_slot(_container_of(modname)[0], modname)
        if slot:
            body = {**body, "build": slot}
    if body.get("build") is None and body.get("build_id") is None:
        slot = _tracker_default_slot(modname)
        if slot:
            body = {**body, "build": slot}

    # optional knobs: on_fault, suspend_timeout, suspend_timeout_action (defaults from CONFIG)
    options = {}
    for key, allowed in (("source", ("lkg", "draft")),
                         ("mode", runsession.MODES),
                         ("on_fault", runsession.ON_FAULT),
                         ("suspend_timeout_action", runsession.TIMEOUT_ACTIONS)):
        if body.get(key) is not None:
            if body[key] not in allowed:
                return err("bad_request",
                           f"'{key}' must be one of {', '.join(allowed)}", 400)
            options[key] = body[key]
    if body.get("audit"):
        options["audit"] = True     # observe what the run launches -> reports/<run>/audit_manifest.json
    if body.get("jitter"):
        options["jitter"] = True    # append the node's jitter table to the report, pyhelpers/jitterprobe.py
    if body.get("suspend_timeout") is not None:
        try:
            options["suspend_timeout"] = max(0.0, float(body["suspend_timeout"]))
        except (TypeError, ValueError):
            return err("bad_request", "'suspend_timeout' is minutes (0 = never)", 400)
    if options.get("source") == "draft" and not drafthelper.load(_full_path_reloading(test_id) or ""):
        return err("not_found", f"{test_id} has no draft to run", 404)
    # "cell": run one cell of the testlist cascade (cascade.py); a cell that sets host_flag picks the hosts
    cell_cfg = None
    if body.get("cell") is not None:
        try:
            cfg = _raw_config(test_id)
            cell_cfg, _ = cascade.apply(cfg or {}, cascade.parent_for(_full_path(test_id)), str(body["cell"]),
                                        container_dir=os.path.dirname(_full_path(test_id)))
        except (cascade.CascadeError, apphelpers.ParentError, ValueError) as e:
            return err("bad_request", f"cell: {e}", 400)
        options["cell"] = str(body["cell"])

    # "host": name pins | none/"any": manager plans | "manager": lease holder | "avoid-manager": any non-manager worker (default for tools)
    target = str(body.get("host") or "").strip()
    avoid_manager = target.lower() in ("avoid-manager", "avoid_manager")
    manager_only = target.lower() in ("manager", "manager-only", "manager_only")
    if avoid_manager or target.lower() in ("any", "*"):
        target = ""
    elif manager_only:
        target = clusterhelper.manager_host() or clusterhelper.me()
    try:
        archs = [hostflags.normalize_arch(body["arch"])] if body.get("arch") else None
    except ValueError as e:
        return err("bad_request", str(e), 400)
    flag = hostflags.required_flag(modname)
    if cell_cfg is not None:
        try:
            flag = hostflags.normalize(cell_cfg.get(hostflags.CONFIG_KEY))
        except ValueError as e:
            return err("bad_request", f"cell: {e}", 400)
    runs_here = hostflags.is_worker() and not (flag and flag not in hostflags.host_flags())
    meta_ = _meta(modname) or {}
    if (not target and "any" != str(body.get("host") or "").strip().lower()
            and (meta_.get("is_tool") or meta_.get("avoid_manager"))):
        avoid_manager = True
    # watched testlist with no host: manager
    if not str(body.get("host") or "").strip() and meta_.get("watched"):
        manager_only = True
        target = clusterhelper.manager_host() or clusterhelper.me()
    if archs or not (clusterhelper.manager_host() is None and runs_here
            and target in ("", clusterhelper.me()) and not runhelper.is_full()):
        return _dispatch_run(modname, flag, target, body, options, avoid_manager, manager_only,
                             archs)

    # "build": "A"|"B" = container's selected build for the slot; "build_id" = registered build; build_tool "Build A"/"Build B" ignores build_id
    if body.get("build") is not None or body.get("build_id") is not None:
        meta = _meta(modname) or {}
        if meta.get("is_tool"):
            if not meta.get("build_tool"):
                return err("bad_request",
                           "this tool has no configurable input; it isn't A/B built", 400)
            if body.get("build_id") is not None:
                return err("bad_request", "build_id doesn't apply to a build_tool run", 400)
            slot = (body.get("build") or "").strip().upper()
            allowed = buildhelper.container_slots(_container_of(modname)[0])
            if slot not in allowed:
                return err("bad_request",
                           f"'build' must be one of {', '.join(allowed)}", 400)
            options["build_input_slot"] = slot
        else:
            try:
                options["build_override"] = _build_override_for(
                    modname, slot=body.get("build"), build_id=body.get("build_id"), cell=options.get("cell"))
            except buildhelper.BuildError as e:
                return err("bad_request", str(e), 400)

    try:
        run_id = runhelper.launch_run(modname, options)
    except runhelper.RunBusyError as e:
        return err("run_in_progress", str(e), 409)
    except runhelper.HostArchError as e:
        return err("host_arch_unsupported", str(e), 409)

    return ok(
        {"run_id": run_id, "status": "running",
         "test": _slug(modname), "module": modname,
         "host": clusterhelper.me(), "me": clusterhelper.me(), "manager": None},
        links={"self": f"/api/v1/runs/{run_id}",
               "test": f"/api/v1/tests/{_slug(modname)}"},
        status=202,
    )


def _dispatch_run(modname, flag, target, body, options, avoid_manager=False,
                  manager_only=False, archs=None):
    """POST /runs through the queue manager (clusterhelper.dispatch); stays interactive on its host; run options travel with it."""
    container, meta = _container_of(modname)
    run_options = {**options, "interactive": True}
    slot, resolve, platform = None, None, None
    if body.get("build") is not None or body.get("build_id") is not None:
        if meta.get("is_tool"):
            if not meta.get("build_tool"):
                return err("bad_request",
                           "this tool has no configurable input; it isn't A/B built", 400)
            if body.get("build_id") is not None:
                return err("bad_request", "build_id doesn't apply to a build_tool run", 400)
            tslot = (body.get("build") or "").strip().upper()
            allowed = buildhelper.container_slots(_container_of(modname)[0])
            if tslot not in allowed:
                return err("bad_request",
                           f"'build' must be one of {', '.join(allowed)}", 400)
            run_options["build_input_slot"] = tslot
        elif body.get("build_id") is not None:
            try:
                build = buildhelper.get_build_ref(container, body["build_id"]) or {}
                platform = build.get("platform")
                run_options["build_override"] = _build_override_for(
                    modname, build_id=body["build_id"], platform=platform, local=False,
                    cell=options.get("cell"))
            except (buildhelper.BuildError, ValueError, TypeError) as e:
                return err("bad_request", str(e), 400)
        else:
            slot = str(body.get("build")).strip().upper()

            def resolve(m, s, platform):
                try:
                    return _build_override_for(m, slot=s, platform=platform, local=False,
                                               cell=options.get("cell")), None
                except buildhelper.BuildError as e:
                    return None, f"{platform}: {e}"
    label = (_slug(modname) + (f" [{slot}]" if slot else "")
             + (f" [{options['cell']}]" if options.get("cell") else ""))
    try:
        batch_id, host = clusterhelper.dispatch(
            container, modname, label, flag or None, slot=slot, resolve=resolve,
            host=target or None, run_options=run_options, platform=platform,
            avoid_manager=avoid_manager, manager_only=manager_only, archs=archs)
    except ValueError as e:
        why = (f"needs a {flag} host; this host ({clusterhelper.me()}) provides "
               f"{', '.join(hostflags.host_flags()) or 'no flags'}. "
               if flag and flag not in hostflags.host_flags() else
               f"this host ({clusterhelper.me()}) is manager-only. " if not hostflags.is_worker() else "")
        return err("host_arch_unsupported", f"{why}Not queued: {e}", 409)
    return ok(
        # run_id: queued handle; GET /runs/<it> follows to the real run
        {"dispatched": True, "batch_id": batch_id, "run_id": batch_id,
         "host": host, "status": "queued",
         "test": _slug(modname), "module": modname, "container": container,
         "me": clusterhelper.me(), "manager": clusterhelper.manager_host()},
        links={"activity": "/api/v1/cluster/activity",
               "cancel": f"/api/v1/containers/{container}/dist-runs/{batch_id}/cancel"},
        status=202,
    )


# ---- distributed test groups -- see helpers/grouphelper.py and /testsrc/distributed_test_groups.md

def _group_rpc(op, **kw):
    """Run a group operation on the manager (in-process or over HTTP) as an API response."""
    try:
        return ok(grouphelper.call(op, **kw))
    except KeyError as e:
        return err("not_found", str(e.args[0]), 404)
    except ValueError as e:
        return err("bad_request", str(e), 400)
    except OSError as e:
        return err("manager_unreachable", str(e), 503)


@api_v1.route("/groups/_rpc", methods=["POST"])
def groups_rpc():
    """Manager only: {"op", "args"} from a member step or a non-manager API host (grouphelper.call)."""
    if not clusterhub.HUB.active or clusterhub.HUB.frozen:
        # frozen = manager switchover draining: the member retries and reaches the new manager
        return err("not_manager", "this host does not hold the manager lease", 409)
    body = request.get_json(silent=True) or {}
    if body.get("op") not in grouphelper.OPS or not isinstance(body.get("args") or {}, dict):
        return err("bad_request", "unknown op", 400)
    try:
        return ok(grouphelper.OPS[body["op"]](**(body.get("args") or {})))
    except KeyError as e:
        return err("not_found", str(e.args[0]), 404)
    except (ValueError, TypeError) as e:
        return err("bad_request", str(e), 400)


@api_v1.route("/groups", methods=["GET", "POST"])
def groups_collection():
    """GET ?container=&limit=: recent groups. POST {test, members?, size?, host_flag?, hosts?, build?, <timeouts>}: queue one group of the testlist's CONFIG["group"].
    build "A"|"B": every member runs on that slot's build for its planned host's platform and records the slot, as Run A / Run B."""
    if request.method == "GET":
        return _group_rpc("list", container=request.args.get("container"),
                          limit=int(request.args.get("limit", 20)))
    _ensure_registry()
    body = request.get_json(silent=True) or {}
    if not body.get("test"):
        return err("bad_request", "POST body must contain 'test' (a test id)", 400)
    modname = _resolve(body["test"])
    if not modname or not _meta(modname):
        return err("not_found", f"Unknown test: {body['test']}", 404)
    cfg = _raw_config(body["test"]) or {}
    spec = cfg.get("group") or {}
    if not isinstance(spec, dict):
        return err("bad_request", 'CONFIG["group"] must be an object', 400)
    try:
        members = grouphelper.parse_members(spec, body)
        timeouts = grouphelper.timeouts_of(spec, body)
        flag = hostflags.normalize(body.get("host_flag") or spec.get("host_flag") or cfg.get("host_flag"))
        hosts = body.get("hosts") or spec.get("hosts") or None
        if hosts is not None and not (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts)):
            raise ValueError('"hosts" is a list of host names')
        for m in members:
            if m["cell"] or m["set"]:
                cfg_m, _ = cascade.apply(cfg, cascade.parent_for(_full_path(body["test"])), m["cell"],
                                         container_dir=os.path.dirname(_full_path(body["test"])))
                grouphelper.apply_member(cfg_m, {"id": "x", "member": m["name"], "index": 0,
                                                 "names": [m["name"]], "set": m["set"]})
        container = _container_of(modname)[0]
        plan = stepplan.load_plan(os.path.dirname(os.path.abspath(_full_path(body["test"])))) \
            if stepplan.has_references(cfg) else None

        def _platforms_ok(planned, workers):
            # per-platform templates, stepplan "platforms": refuse a host that has no steps, before queueing
            bad = []
            for member, host in planned.items():
                for p in stepplan.platform_problems(cfg, plan, (workers.get(host) or {}).get("flags") or []):
                    bad.append(f"member {member} on {host}: {p}")
            if bad:
                raise ValueError("; ".join(bad))
        slot, resolve = None, None
        if body.get("build") is not None:
            slot = str(body["build"]).strip().upper()
            if slot not in buildhelper.container_slots(container):
                raise ValueError(f"'build' must be one of {', '.join(buildhelper.container_slots(container))}")

            def resolve(m, s, platform):
                try:
                    return _build_override_for(m, slot=s, platform=platform, local=False), None
                except buildhelper.BuildError as e:
                    return None, f"{platform}: {e}"
        gid, planned = grouphelper.submit(container, modname, _slug(modname), members, flag, timeouts, hosts,
                                          precheck=_platforms_ok, slot=slot, resolve=resolve)
    except (ValueError, cascade.CascadeError, apphelpers.ParentError, stepplan.PlanError) as e:
        return err("bad_request", str(e), 400)
    clusterhelper._wake.set()
    return ok({"group_id": gid, "batch_id": gid, "status": "queued", "planned_hosts": planned,
               "slot": slot, "timeouts": timeouts, "test": _slug(modname), "container": container,
               "manager": clusterhelper.manager_host()},
              links={"self": f"/api/v1/groups/{gid}", "cancel": f"/api/v1/groups/{gid}/cancel",
                     "report": f"/api/v1/batches/{gid}"}, status=202)


@api_v1.route("/groups/<gid>")
def group_status(gid):
    """Phase (queued|setup|go|done|aborted), members (host, state, status, run_id), barriers with who arrived and what they published, abort reason, merged results."""
    return _group_rpc("status", gid=gid)


@api_v1.route("/groups/<gid>/results")
def group_results(gid):
    """Merged outcome: {outcome pass|fail|None while running, results: [{member, host, status, run_id, error, report}]}."""
    try:
        g = grouphelper.call("status", gid=gid)
    except KeyError as e:
        return err("not_found", str(e.args[0]), 404)
    except OSError as e:
        return err("manager_unreachable", str(e), 503)
    return ok({"group_id": gid, "phase": g["phase"], "outcome": g["outcome"], "abort": g["abort"],
               "results": g["results"]})


@api_v1.route("/groups/<gid>/cancel", methods=["POST"])
def group_cancel(gid):
    """Abort the group now: waiting members fail at their wait step (teardown runs), running ones are stopped at once. {"reason"?}."""
    body = request.get_json(silent=True) or {}
    clusterhelper._wake.set()
    return _group_rpc("abort", gid=gid, reason=str(body.get("reason") or "cancelled via API"),
                      by="api", stop_now=True)


@api_v1.route("/groups/<gid>/members/<member>/ready", methods=["POST"])
def group_member_ready(gid, member):
    """Member reports ready ({"data"?: published to peers}) = arrive at barrier "ready"; non-blocking. Used by group.ready."""
    body = request.get_json(silent=True) or {}
    return _group_rpc("arrive", gid=gid, member=member, barrier=grouphelper.READY, ok=True,
                      data=body.get("data"))


@api_v1.route("/groups/<gid>/members/<member>/fail", methods=["POST"])
def group_member_fail(gid, member):
    """Member reports failure ({"reason", "barrier"?}): the group aborts."""
    body = request.get_json(silent=True) or {}
    return _group_rpc("arrive", gid=gid, member=member, barrier=body.get("barrier") or grouphelper.READY,
                      ok=False, error=str(body.get("reason") or ""))


@api_v1.route("/groups/<gid>/members/<member>/barriers/<name>", methods=["GET", "POST"])
def group_member_barrier(gid, member, name):
    """POST {"data"?}: arrive at barrier <name>. GET ?wait=<s, max 25>: its state (waiting|released|aborted), blocking until it changes; released carries peers {member: {host, data}}. The go signal is the release of "ready"."""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        return _group_rpc("arrive", gid=gid, member=member, barrier=name, ok=True, data=body.get("data"))
    return _group_rpc("poll", gid=gid, member=member, barrier=name,
                      wait=float(request.args.get("wait", 0)))


@api_v1.route("/cluster/activity")
def cluster_activity():
    """What every live host is running and everything queued, cluster-wide."""
    return ok(clusterhelper.activity())


# ---- RELEASE nodes: deploy/start/stop/launch release bundles on machines that are NOT full nodes (releasenode.py) ----

def _rn(fn, *a, **kw):
    import releasenode_hub as rn
    try:
        return ok(fn(*a, **kw))
    except rn.HubError as e:
        return err("release_node", str(e), e.status)


@api_v1.route("/release-nodes/heartbeat", methods=["POST"])
def release_node_heartbeat():
    """A release node's heartbeat (sent by helpers/releasenode.py every 5 s). Never creates a worker, so no test item can be planned on it."""
    import releasenode_hub as rn
    return _rn(lambda: rn.heartbeat(request.get_json(silent=True) or {}, request.remote_addr,
                                    request.headers.get("X-Release-Token", "")))


@api_v1.route("/release-nodes")
def release_nodes():
    """Every release node seen, each marked full_node=false with the banner text to show in a UI."""
    import releasenode_hub as rn
    return ok({"nodes": rn.list_nodes(), "banner": rn.BANNER, "stale_after_seconds": rn.STALE_AFTER,
               "container": rn.DEFAULT_CONTAINER}, links={"self": "/api/v1/release-nodes"})


@api_v1.route("/release-nodes/<host>", methods=["GET", "DELETE"])
def release_node(host):
    import releasenode_hub as rn
    if request.method == "DELETE":
        return _rn(lambda: (rn.forget(host), {"forgotten": host})[1])
    return _rn(lambda: next((n for n in rn.list_nodes() if n["host"] == host), None) or rn.get(host))


@api_v1.route("/release-nodes/<host>/deploy", methods=["POST"])
def release_node_deploy(host):
    """Body {container?, build?: "A"|"B"|<num>|"latest" (default A)}. The node downloads the build from this manager, checks sha256, unzips it."""
    import releasenode_hub as rn
    body = request.get_json(silent=True) or {}
    container = body.get("container") or rn.DEFAULT_CONTAINER

    def go():
        n = rn.get(host)
        row = rn.resolve_bundle(container, n.get("platform"), body.get("build", "A"), buildhelper, _ab_brief(container))
        base = (n.get("manager_url") or request.host_url).rstrip("/")
        return {"build": {k: row.get(k) for k in ("num", "filename", "sha256", "git_sha", "git_dirty", "platform")},
                "bundle": rn.call(host, "POST", "/bundles", {
                    "url": base + row["download_url"], "sha256": row["sha256"], "filename": row["filename"],
                    "label": f"{container}@{row['num']}"})}
    return _rn(go)


@api_v1.route("/release-nodes/<host>/bundles/<bid>", methods=["DELETE"])
def release_node_bundle_remove(host, bid):
    import releasenode_hub as rn
    return _rn(rn.call, host, "DELETE", f"/bundles/{bid}")


@api_v1.route("/release-nodes/<host>/instances", methods=["GET", "POST"])
def release_node_instances(host):
    """POST {bundle (id from deploy; default: the node's newest), args?: ["gui"], name?, env?, count?: N, run_id?, keep?} starts N new instances.
    With run_id, the run's end stops them, unless keep is true."""
    import releasenode_hub as rn
    if request.method == "GET":
        return _rn(rn.call, host, "GET", "/instances")
    body = request.get_json(silent=True) or {}

    def go():
        if not body.get("bundle"):
            bundles = sorted(rn.call(host, "GET", "/bundles") or [], key=lambda b: b.get("deployed", 0))
            if not bundles:
                raise rn.HubError("nothing deployed on this node yet: POST .../deploy first", 409)
            body["bundle"] = bundles[-1]["id"]
        test_id, run_id, via = body.pop("test_id", None), body.pop("run_id", None), body.pop("via", None)
        keep = bool(body.pop("keep", False))
        import authz
        actor = authz.actor_summary()
        if run_id:
            run_actor, item_test = rn.batch_actor(run_id)
            actor, test_id = run_actor or actor, test_id or item_test
        made = rn.call(host, "POST", "/instances", body)
        rn.note_origin(host, made, rn.make_origin(actor, via or "api", test_id, run_id))
        if run_id and not keep:
            rn.note_run_launch(run_id, host, made)
        return made
    return _rn(go)


@api_v1.route("/release-nodes/<host>/instances/<iid>", methods=["DELETE"])
def release_node_instance_delete(host, iid):
    import releasenode_hub as rn
    return _rn(rn.call, host, "DELETE", f"/instances/{iid}")


@api_v1.route("/release-nodes/<host>/instances/<iid>/<action>", methods=["POST"])
def release_node_instance_action(host, iid, action):
    import releasenode_hub as rn
    if action not in ("stop", "restart"):
        return err("not_found", "action is stop or restart", 404)
    return _rn(rn.call, host, "POST", f"/instances/{iid}/{action}")


@api_v1.route("/release-nodes/<host>/instances/<iid>/log")
def release_node_instance_log(host, iid):
    import releasenode_hub as rn
    return _rn(rn.call, host, "GET", f"/instances/{iid}/log?tail={request.args.get('tail', 200)}")


# ---- cluster services: long-running processes a service testlist deploys onto a release node (helpers/services.py) ----

def _svc(fn, *a, **kw):
    import releasenode_hub as rn
    try:
        return ok(fn(*a, **kw))
    except rn.HubError as e:
        return err("service", str(e), e.status)


@api_v1.route("/services", methods=["GET", "POST"])
def services_list():
    """GET: every cluster service with status and liveness. POST: create or replace one and deploy it in the background:
    {name, node, bundle: {container, output_key, build?: "latest"|num, exe?}, assets?: [{container, tool}|{container,
    output_key, build?}], args?: [... "{asset:<tool>}" ...], env?, restart?: on-failure, max_restarts?: 5,
    health?: {url, interval_s?, timeout_s?, start_period_s?, fail_after?}, endpoint?: "http://{node_ip}:port",
    test_id?, run_id?}. Poll GET /services/<id> until status is running."""
    import services
    if request.method == "POST":
        return (_to_manager("POST", "/services", request.get_json(silent=True) or {})
                or _svc(services.up, request.get_json(silent=True) or {}, buildhelper, request.host_url))
    return _svc(lambda: {"services": services.list_views(),
                         "statuses": "deploying deploy_failed starting running degraded restarting crashed exited "
                                     "stopping stopped node_offline missing".split()})


@api_v1.route("/services/<sid>", methods=["GET", "DELETE"])
def service_one(sid):
    """GET: one service with status, liveness, deploy stage and last fault. DELETE: stop it and forget it."""
    import services
    if request.method == "DELETE":
        return _to_manager("DELETE", f"/services/{sid}", None, timeout=120) or _svc(services.remove, sid)
    return _svc(lambda: services.view(services.get(sid)))


@api_v1.route("/services/<sid>/<action>", methods=["POST"])
def service_action(sid, action):
    """stop, start or restart; stop also turns automatic restarts off until start."""
    import services
    return _to_manager("POST", f"/services/{sid}/{action}", {}, timeout=120) or _svc(services.action, sid, action)


@api_v1.route("/services/<sid>/log")
def service_log(sid):
    """?tail=N&file=run|crash-<n>: the service's log, read live from its node."""
    import services
    return _svc(lambda: {"service": sid, "log": services.log(sid, request.args.get("tail", 200),
                                                             request.args.get("file", "run"))})


@api_v1.route("/services/<sid>/faults")
def service_faults(sid):
    """Every crash and failed health check recorded for the service, newest last, with log tail and crash_log link."""
    import services
    return _svc(lambda: {"service": sid, "faults": services.faults(sid, request.args.get("limit", 50))})


@api_v1.route("/services/<sid>/faults/<ref>/log")
def service_fault_log(sid, ref):
    """The full crash log the manager saved for one fault, ref = <iid>-<seq>."""
    import services
    return _svc(lambda: {"service": sid, "fault": ref, "log": services.crash_log(sid, ref)})


@api_v1.route("/cluster/hosts/<host>/control", methods=["POST"])
def cluster_host_control(host):
    """Pause/resume/stop the run on ANY host (queued dispatch or a run started on that host's own page).
    Body: {"command": pause|resume|stop, "run_id": the host's live run (from /cluster/activity hosts[].live.run_id)}.
    The host applies it within one cluster tick (~3 s); this host's own run is applied at once."""
    body = request.get_json(silent=True) or {}
    if not body.get("run_id"):
        return err("bad_request", "body needs 'run_id'", 400)
    if host not in clusterhelper.live_workers() and host != clusterhelper.me():
        return err("not_found", f"No live host {host}", 404)
    try:
        applied = clusterhelper.control(host, body["run_id"], body.get("command"))
    except ValueError as e:
        return err("bad_request", str(e), 400)
    except OSError as e:
        return err("write_failed", f"{type(e).__name__}: {e}", 500)
    return ok({"host": host, "run_id": body["run_id"], "command": body["command"],
               "state": "applied" if host == clusterhelper.me() and applied else
                        "dropped" if host == clusterhelper.me() else "requested"})


@api_v1.route("/cluster/hosts/<host>/hold", methods=["GET", "PUT"])
def cluster_host_hold(host):
    """Hold a host so the manager hands it no new work (helpers/hosthold.py). PUT {"mode": "maintenance" | "restart" | null}.
    maintenance: no new work until cleared, for powering it down. restart: no new work; once nothing runs there the manager
    POSTs its /reload and clears the hold when it is back, or returns it to maintenance if it was in maintenance.
    null clears it. Queued runs that are not pinned move to other hosts; runs pinned to it wait. Applies on the next tick."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        if "mode" not in body:
            return err("bad_request", "body needs 'mode': maintenance, restart or null", 400)
        known = clusterhelper._find_worker(host, clusterhelper.live_workers())
        if body["mode"] and not known and not hosthold.held(host):
            return err("not_found", f"No live host {host}", 404)
        try:
            hosthold.set_hold((known or {}).get("host") or host, body["mode"], by=clusterhelper.me())
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {hosthold.HOLD_FILE}: {e}", 500)
    return ok({"host": host, "hold": hosthold.get(host), "holds": hosthold.load(fresh=True)})


@api_v1.route("/cluster/stop-now", methods=["POST"])
def cluster_stop_now():
    """Stop this host's live run immediately (HTTP push from the manager / UI host; no stop file to poll).
    Body: {"key": batch__idx of a queued item} or {"run_id": any live run}. stopped=false: nothing here matched."""
    body = request.get_json(silent=True) or {}
    if not (body.get("key") or body.get("run_id")):
        return err("bad_request", "body needs 'key' or 'run_id'", 400)
    return ok({"stopped": bool(clusterhelper.stop_now(body.get("run_id"), body.get("key")))})


@api_v1.route("/cluster/errors")
def cluster_errors():
    """Dispatch/queue error log (errorlog.py), all hosts, newest first.
    ?since=<epoch s> &host= &test=<substring> &level=error|warn &phase= &batch= &limit= (default 100, max 2000) &acked=0|1 &cleared=1.
    stale_hosts: live hosts not running the manager's app code.
    """
    a = request.args
    try:
        since = _since_arg(a)
        limit = max(1, min(int(a.get("limit") or 100), 2000))
    except ValueError:
        return err("bad_request", "since must be epoch seconds, ISO 8601 or YYYYMMDD_HHMMSS, and limit an integer", 400)
    acked = {"0": False, "1": True}.get(a.get("acked") or "")
    entries = errorlog.read(since=since, host=a.get("host") or None, test=a.get("test") or None,
                            level=a.get("level") or None, phase=a.get("phase") or None,
                            batch_id=a.get("batch") or None, limit=limit,
                            acked=acked, cleared=a.get("cleared") == "1")
    act = clusterhelper.activity()
    return ok({"entries": entries, "count": len(entries),
               "cleared_before": errorlog.ack_state()[1] or None, "me": act["me"],
               "manager": act["manager"], "code_fp": act["code_fp"],
               "disk_code_fp": act["disk_code_fp"],
               "stale_hosts": [{"host": h["host"], "code_fp": h["code_fp"]}
                               for h in act["hosts"] if h["stale_code"]]},
              links={"self": "/api/v1/cluster/errors", "page": "/cluster/errors"})


@api_v1.route("/cluster/queuelogs")
def cluster_queuelogs():
    """Dispatch log (queuelog.py): one record per queued run in a final state, all hosts, newest queued first
    (queued_from, client_ip, queue_wait_s, worker_s, finished_at, report_landed_at).
    ?since=<epoch s> &host=<worker> &queued_from= &client_ip= &who=<token user or host name> &test=<substring> &status=pass,fail,... &batch= &limit= (default 100, max 2000).
    """
    a = request.args
    try:
        since = _since_arg(a)
        limit = max(1, min(int(a.get("limit") or 100), 2000))
    except ValueError:
        return err("bad_request", "since must be epoch seconds, ISO 8601 or YYYYMMDD_HHMMSS, and limit an integer", 400)
    entries = queuelog.read(since=since, host=a.get("host") or None, test=a.get("test") or None,
                            status=a.get("status") or None, batch_id=a.get("batch") or None,
                            client_ip=a.get("client_ip") or None,
                            queued_from=a.get("queued_from") or None, who=a.get("who") or None,
                            limit=limit)
    return ok({"entries": entries, "count": len(entries), "me": clusterhelper.me(),
               "manager": clusterhelper.manager_host()},
              links={"self": "/api/v1/cluster/queuelogs"})


@api_v1.route("/cluster/errors/ack", methods=["POST"])
def cluster_errors_ack():
    """{"ids": [entry id, ...], "acked": true|false}: (un)acknowledge error log entries, cluster-wide."""
    body = request.get_json(silent=True) or {}
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        return err("bad_request", "ids must be a non-empty list of entry ids", 400)
    n = errorlog.acknowledge(ids, acked=body.get("acked", True) is not False)
    return ok({"updated": n})


@api_v1.route("/cluster/errors/clear", methods=["POST"])
def cluster_errors_clear():
    """{"before": <epoch s>} (default now): hide entries up to then; ?cleared=1 still shows them."""
    body = request.get_json(silent=True) or {}
    try:
        before = errorlog.clear(body.get("before"))
    except (TypeError, ValueError):
        return err("bad_request", "before must be epoch seconds", 400)
    return ok({"cleared_before": before})


def _progress_view(ps):
    return {
        "run_id":       ps.run_id or None,
        "step":         ps.step,
        "testname":     ps.testname,
        "testid":       ps.testid,
        "testtype":     ps.testtype,
        "step_name":    ps.step_name,
        "processes":    process_registry.snapshot(ps.run_id) if ps.run_id else process_registry.snapshot(),
        "live_results": [{"index": i, "name": r[0], "status": r[1], "duration": r[5]}
                         for i, r in enumerate(ps.live_results, start=1)],
        "session":      _session_brief(runsession.sessions.get(ps.run_id)) if ps.run_id else None,
    }


@api_v1.route("/runs/current")
def runs_current():
    """This host's run: the newest in flight, else the last one; ?run_id= picks one. `runs` lists every run in flight
    when the host has more than one run slot; `slots` / `used` say how many it has and uses."""
    from appstate import active_runs
    want = request.args.get("run_id")
    ps = active_runs.get(want) if want else active_runs.target()
    if ps is None:
        return err("not_found", f"No run {want} on this host", 404)
    view = _progress_view(ps)
    if not want and not active_runs.count():
        view["session"] = _session_brief(runsession.sessions.current())
    return ok({
        **view,
        "busy":         runhelper.is_busy(),
        "batch":        batch_registry.current(),
        "slots":        hostflags.host_slots(),
        "used":         runhelper.used_slots(),
        "runs":         [_progress_view(r) for r in active_runs.active()],
        "host":         clusterhelper.me(),
    })


WIDGET_TTL = 1.0          # seconds the widget's cluster part is shared by every tab and page that polls it
WIDGET_ERR_TTL = 10.0     # seconds between reads of the error log for it
_widget_lock = threading.Lock()
_widget_cache = {"at": 0.0, "data": None, "err_at": 0.0, "errors": []}


def _widget_release_nodes():
    """Release nodes cut to what the widget shows: name, live, banner and the instances in state running."""
    import releasenode_hub as rn
    out = []
    for n in rn.list_nodes():
        run = [{k: i.get(k) for k in ("id", "name", "bundle", "started", "state")}
               for i in (n.get("instances") or []) if isinstance(i, dict) and i.get("state") == "running"]
        out.append({"host": n.get("host"), "live": n.get("live"), "banner": n.get("banner"), "instances": run})
    return out


def _widget_shared():
    """Cluster activity, release nodes and the newest errors, rebuilt at most once per WIDGET_TTL."""
    now = time.monotonic()
    with _widget_lock:
        c = _widget_cache
        if c["data"] is not None and now - c["at"] < WIDGET_TTL:
            return c["data"]
        if now - c["err_at"] >= WIDGET_ERR_TTL:
            try:
                c["errors"] = errorlog.read(level="error", acked=False, limit=3)
            except Exception as e:
                print(f"widget: error log read failed: {type(e).__name__}: {e}", flush=True)
            c["err_at"] = now
        try:
            rel = _widget_release_nodes()
        except Exception as e:
            print(f"widget: release nodes failed: {type(e).__name__}: {e}", flush=True)
            rel = []
        c["data"] = {"cluster": clusterhelper.activity(), "release_nodes": rel, "errors": c["errors"]}
        c["at"] = now
        return c["data"]


@api_v1.route("/widget")
def widget_state():
    """Everything the floating run widget polls, in one gzip reply: this host's run, the same as GET /runs/current,
    plus cluster activity, release nodes with running instances only and the 3 newest unacked errors, those three
    cached for every caller for WIDGET_TTL seconds."""
    import gzip
    resp, _status = runs_current()
    local = (resp.get_json(silent=True) or {}).get("data") or {}
    body = json.dumps({"data": dict(_widget_shared(), local=local)}, default=str, separators=(",", ":")).encode("utf-8")
    from flask import Response
    out = Response(body, mimetype="application/json")
    out.headers["Cache-Control"] = "no-store"
    if "gzip" in (request.headers.get("Accept-Encoding") or "") and len(body) > 1024:
        out.set_data(gzip.compress(body, compresslevel=5))
        out.headers["Content-Encoding"] = "gzip"
        out.headers["Vary"] = "Accept-Encoding"
    return out


@api_v1.route("/runs/current/stop", methods=["POST"])
def stop_current_run():
    """Stop this host's runs: {"run_id"} or ?run_id= stops that one only, none stops every run here."""
    run_id = (request.get_json(silent=True) or {}).get("run_id") or request.args.get("run_id") or None
    stopped = runhelper.request_stop(run_id)
    return ok({"stop_requested": stopped, "run_id": run_id})


@api_v1.route("/runs/<run_id>")
def run_status(run_id):
    row = run_registry.get(run_id)
    if not row:
        queued = _queued_run_status(run_id)
        if queued:
            return queued
        return err("not_found", f"Unknown run: {run_id}", 404)

    links = {"self": f"/api/v1/runs/{run_id}",
             "test": f"/api/v1/tests/{row['test_id']}"}

    if row["status"] == "running":
        ps = runhelper.progress_for(run_id)
        row["progress"] = {
            "step":      ps.step if ps else None,
            "step_name": ps.step_name if ps else None,
            "processes": process_registry.snapshot(run_id),
        }
    elif row.get("report_id"):
        links["report"] = f"/api/v1/reports/{row['report_id']}"
        _attach_failure(row, links)

    return ok(row, links=links)


def _report_failure(report_id):
    """First FAIL/ERROR step of a report: name, status, output tail, OCR screen text, screenshot. None when it passed."""
    try:
        rep = db.get_report_json(int(report_id))
    except (TypeError, ValueError):
        return None
    if not rep:
        return None
    for r in rep.get("results") or []:
        if str(r.get("status") or "").upper() not in ("FAIL", "ERROR"):
            continue
        out = r.get("output") or ""
        screen = None
        i = out.find("screentext:")
        if i >= 0:
            j = len(out)
            for stop in ("--- polarity-normalized pass ---", "ocrlog:"):
                k = out.find(stop, i)
                if k != -1:
                    j = min(j, k)
            screen = out[i + len("screentext:"):j].strip()
            if len(screen) > 3000:
                screen = screen[-3000:]
        main = out[:i] if i > 0 else ("" if i == 0 else out)
        return {"step": r.get("name"), "status": r.get("status"), "duration": r.get("duration"),
                "output_tail": main[-1500:] or None, "screen_text": screen,
                "screenshot": r.get("screenshot"), "report_id": int(report_id)}
    return None


def _attach_failure(row, links):
    """A finished run that did not pass carries `failure`, so one GET explains it."""
    if row.get("status") in ("running", "waiting") or not row.get("report_id"):
        return
    f = _report_failure(row["report_id"])
    if f:
        row["failure"] = f


def _cancel_link(batch_id, container):
    """POST target that cancels a queued batch; the route ignores the container, so a missing one is a placeholder."""
    return f"/api/v1/containers/{container or '_'}/dist-runs/{batch_id}/cancel"


def _queued_run_status(batch_id):
    """GET /runs/<id> for a queued run's handle (its one-item batch id): "running" while queued/running, then "done"/"error"; the real run row once started here, else batch state and report once merged."""
    b = clusterhelper.get_batch(batch_id)
    waiting = b is None
    if waiting:
        b = clusterhelper.get_request(batch_id)
    if not b or len(b.get("items") or []) != 1:
        return None
    item = b["items"][0]
    state = "waiting" if waiting else item.get("state")
    real = item.get("run_id")
    links = {"self": f"/api/v1/runs/{batch_id}", "batch": f"/api/v1/batches/{batch_id}"}
    if state not in clusterhelper.FINAL:
        links["cancel"] = _cancel_link(batch_id, b.get("container"))
        if item.get("host") and real:
            links["stop"] = f"/api/v1/cluster/hosts/{item['host']}/control"
    if real and run_registry.get(real):
        resp = run_status(real)
        data = resp[0].get_json() if isinstance(resp, tuple) else resp.get_json()
        row = dict(data.get("data") or {})
        links.update(data.get("links") or {})
        if row.get("status") != "running" and not row.get("report_id"):
            merged = resultstore.report_for_run(real)
            if merged:
                row["report_id"], row["report_path"] = merged
                links["report"] = f"/api/v1/reports/{merged[0]}"
    else:
        row = {"run_id": real, "test_id": item.get("test_id")}
        if state in clusterhelper.FINAL:
            row["status"] = "done" if state == "pass" else "error"
            row["error"] = item.get("error") or (None if state in ("pass", "fail") else state)
            merged = resultstore.report_for_run(real) if real else None
            if merged:
                row["report_id"], row["report_path"] = merged
                links["report"] = f"/api/v1/reports/{merged[0]}"
        else:
            row["status"] = "running"
    row.update(queued_run=batch_id, queue_state=state, host=item.get("host"),
               manager=clusterhelper.manager_host())
    if "failure" not in row:
        _attach_failure(row, links)
    return ok(row, links=links)


def _session_brief(session):
    if session is None:
        return None
    snap = session.snapshot()
    brief = {k: snap[k] for k in ("run_id", "module", "state", "reason", "mode",
                                   "on_fault", "cursor", "suspend_seconds_left",
                                   "allowed_commands", "follows_draft")}
    brief["next_ordinal"] = len(snap["executed"]) + 1
    brief["next_title"] = (snap["next"] or {}).get("title")
    brief["total"] = len(snap["executed"]) + len(snap["pending"])
    brief["running_step"] = snap["running_step"]
    return brief


def _session_for(run_id):
    if run_id == "current":
        return runsession.sessions.current()
    return runsession.sessions.get(run_id)


def _session_links(run_id):
    base = f"/api/v1/runs/{run_id}"
    return {"self": f"{base}/session", "control": f"{base}/control",
            "run": base}


@api_v1.route("/runs/<run_id>/session")
def run_session(run_id):
    """Interactive run state: what ran, what is pending (stable uids), why suspended, what may be done next."""
    session = _session_for(run_id)
    if session is None:
        return err("not_found", f"No session for run: {run_id}", 404)
    return ok(session.snapshot(), links=_session_links(session.run_id))


@api_v1.route("/runs/<run_id>/control", methods=["POST"])
def run_control(run_id):
    """Body: {"command": step|resume|pause|run_to|retry|stop|abandon|continue_in_memory|set_timeout|goto_snap|seek|timeline|snapshots, ...args}
    step/resume/run_to/retry may answer 409 "timeline_choice": re-send with "timeline": reform|fork, optional "sync_guest": true. timeline takes "mode": reform|fork|view|live.
    run_to, seek: "uid" or "pos". set_timeout: "minutes" (0 = never), optional "action" (stop|abandon).
    goto_snap: "snap" (timeline id), optional "steps" (default true; false = guest only), "land" (auto|on|after).
    snapshots: "enabled" and/or "every_step" (bools). Returns the session snapshot after the command is queued.
    """
    session = _session_for(run_id)
    if session is None:
        return err("not_found", f"No session for run: {run_id}", 404)
    body = request.get_json(silent=True) or {}
    command = body.pop("command", None)
    if not command:
        return err("bad_request", "body must contain 'command'", 400)
    if command == "stop" and session.state != "finished":
        runhelper.request_stop(session.run_id)
        return ok(session.snapshot(), links=_session_links(session.run_id))
    try:
        snap = session.control(command, **body)
    except runsession.TimelineChoiceNeeded as e:
        return err("timeline_choice", str(e), 409)
    except runsession.SessionError as e:
        return err("bad_state", str(e), 409)
    return ok(snap, links=_session_links(session.run_id))


@api_v1.route("/runs/<run_id>/adhoc", methods=["POST"])
def run_adhoc(run_id):
    """Run ONE step now inside a suspended run -> its result.
    Body: {"step": {action, param, title?}, "record": false}; runs a real pc.type_text through the dispatch path.
    record=true inserts the step into the draft after the last executed step and counts it as executed.
    """
    session = _session_for(run_id)
    if session is None:
        return err("not_found", f"No session for run: {run_id}", 404)
    body = request.get_json(silent=True) or {}
    step = body.get("step")
    if not isinstance(step, dict) or not step.get("action"):
        return err("bad_request", "body needs 'step' with an 'action'", 400)
    step = {"param": {}, "subaction": "", **step}
    step.pop(stepplan.ORIGIN_KEY, None)
    record = bool(body.get("record"))
    notes = []
    if record and not session.follows_draft:
        return err("conflict", "this run isn't following a draft (an inactive draft "
                               "exists) -- send without 'record as step'", 409)
    if record:
        if session.state != "suspended":
            return err("bad_state", "manual steps need a suspended run", 409)
        if session.cursor == 0:
            return err("bad_state", "nothing has run yet -- record after the emulator is up", 409)
        anchor = session.plan[session.cursor - 1][drafthelper.UID_KEY]
        step[drafthelper.UID_KEY] = drafthelper.new_uid()
        full_path = _full_path_reloading(session.module)
        doc = drafthelper.seed(full_path, session.lkg_steps, module=session.module)
        dispatch, _ = _dispatch_and_schemas()
        try:
            raw, notes = drafthelper.apply_ops(
                doc["steps"], [{"op": "insert", "after": anchor, "steps": [step]}],
                session.config, session.plan_def,
                known_actions={k for k, f in dispatch.items()
                               if getattr(f, "_is_teststep", False)})
            drafthelper.save(full_path, raw, module=session.module,
                             expected_revision=doc["revision"],
                             note=f"recorded manual step: {step.get('title') or step['action']}")
        except (drafthelper.DraftError, stepplan.PlanError, KeyError) as e:
            return _draft_err(e)
    try:
        result = session.adhoc(step, record=record,
                               timeout=float(body.get("timeout") or 900))
    except runsession.SessionError as e:
        return err("bad_state", str(e), 409)
    return ok({"result": result, "recorded": record, "notes": notes,
               "session": session.snapshot()}, links=_session_links(session.run_id))


# live-edit drafts (last-known-good = the .py file; draft = the working copy)

def _full_path_reloading(test_id):
    """_full_path, reloading the registry once on a miss (run_testfile() leaves only the module it ran)."""
    full_path = _full_path(test_id)
    if not full_path:
        test_runner.reload_tests()
        full_path = _full_path(test_id)
    return full_path


def _draft_context(test_id):
    """(full_path, modname, lkg_steps, config, plan, session) for draft routes; during a live run, edits map through the config/plan it started with and are checked against its frozen region."""
    full_path = _full_path_reloading(test_id)
    if not full_path:
        return None
    modname = _resolve(test_id) or test_id
    session = runsession.sessions.for_module(modname)
    cfg = _extract_config(full_path)
    lkg = cfg.get("steps") or []
    if session is not None and session.follows_draft:
        return full_path, modname, lkg, session.config, session.plan_def, session
    plan = stepplan.load_plan(os.path.dirname(os.path.abspath(full_path)))
    return full_path, modname, lkg, {k: v for k, v in cfg.items() if k != "steps"}, plan, None


def _draft_payload(full_path, lkg, config, plan, session, doc=None, notes=None):
    doc = doc if doc is not None else drafthelper.load(full_path)
    data = {"draft": drafthelper.summary(doc, lkg)}
    if doc is not None:
        expanded, exp_notes = drafthelper.expand(doc["steps"], config, plan, strict=False)
        data["steps"] = doc["steps"]
        data["steps_expanded"] = expanded
        data["expansion_notes"] = exp_notes
    if session is not None:
        data["live_run"] = {"run_id": session.run_id, "state": session.state,
                            "frozen_uids": sorted(session.frozen_uids()),
                            "edit_locked_uids": sorted(session.edit_locked_uids()),
                            "retry_uid": session.retry_uid(),
                            "executed_uids": sorted(session.executed_uids()),
                            "boot_line": session.boot_line,
                            "cursor": session.cursor}
    if notes:
        data["notes"] = notes
    return data


def _draft_err(e):
    if isinstance(e, (drafthelper.DraftConflict, drafthelper.DraftLocked)):
        return err("conflict", str(e), 409)
    return err("bad_request", str(e), 400)


@api_v1.route("/tests/<path:test_id>/draft", methods=["GET", "PUT", "DELETE"])
def test_draft(test_id):
    """GET: draft (steps, expanded steps with uids, whether the LKG moved, live-run freeze info). PUT {steps, expected_revision?, note?}: save a new revision (frozen-step edits are saved but ignored by the live run). DELETE: discard."""
    ctx = _draft_context(test_id)
    if ctx is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    full_path, modname, lkg, config, plan, session = ctx
    links = {**_test_links(test_id), "draft": f"/api/v1/tests/{test_id}/draft"}

    if request.method == "GET":
        return ok(_draft_payload(full_path, lkg, config, plan, session), links=links)

    if request.method == "DELETE":
        return ok({"discarded": drafthelper.discard(full_path)}, links=links)

    body = request.get_json(silent=True) or {}
    steps = body.get("steps")
    if not isinstance(steps, list):
        return err("bad_request", "PUT body must contain 'steps' (a list)", 400)
    base = session.lkg_steps if session is not None else lkg
    try:
        doc = drafthelper.save(full_path, steps, module=modname, base_steps=base,
                               expected_revision=body.get("expected_revision"),
                               note=body.get("note") or "edited")
    except drafthelper.DraftError as e:
        return _draft_err(e)
    data = _draft_payload(full_path, lkg, config, plan, session, doc=doc)
    try:
        expanded_cfg = {**config, "steps": data.get("steps_expanded") or []}
        results = validate_config_steps(expanded_cfg, TESTSRC_HELPERDIR)
        data["validation"] = {"has_errors": has_blocking_issues(results),
                              "summary": format_results_text(results)}
    except Exception as e:
        data["validation"] = {"has_errors": None, "summary": f"validator failed: {e}"}
    return ok(data, links=links)


@api_v1.route("/tests/<path:test_id>/draft/ops", methods=["POST"])
def test_draft_ops(test_id):
    """Edit the draft by EXPANDED-step uid. Body: {"ops": [...], "expected_revision"?, "note"?} (drafthelper.apply_ops). Creates the draft from the LKG (or the live run's starting steps) if none. Ops on frozen steps: 409."""
    ctx = _draft_context(test_id)
    if ctx is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    full_path, modname, lkg, config, plan, session = ctx
    live = runsession.sessions.for_module(modname)
    if live is not None and not live.follows_draft:
        return err("conflict",
                   f"run {live.run_id} is running the .py while an inactive draft "
                   f"exists -- a live edit would go to a draft this run doesn't "
                   f"use. Make the draft active (or discard it) and re-run.", 409)
    body = request.get_json(silent=True) or {}
    ops = body.get("ops")
    if not isinstance(ops, list) or not ops:
        return err("bad_request", "body must contain a non-empty 'ops' list", 400)

    base = session.lkg_steps if session is not None else lkg
    doc = drafthelper.seed(full_path, base, module=modname)
    dispatch, _schemas = _dispatch_and_schemas()
    try:
        raw, notes = drafthelper.apply_ops(
            doc["steps"], ops, config, plan,
            locked=session.edit_locked_uids() if session is not None else (),
            pause_locked=(session.executed_uids() - {session.retry_uid()}
                          if session is not None else ()),
            known_actions={k for k, f in dispatch.items()
                           if getattr(f, "_is_teststep", False)})
        doc = drafthelper.save(full_path, raw, module=modname,
                               expected_revision=body.get("expected_revision", doc["revision"]),
                               note=body.get("note") or "; ".join(
                                   o.get("op", "?") for o in ops))
    except (drafthelper.DraftError, stepplan.PlanError, KeyError) as e:
        return _draft_err(e)
    return ok(_draft_payload(full_path, lkg, config, plan, session, doc=doc, notes=notes),
              links={**_test_links(test_id), "draft": f"/api/v1/tests/{test_id}/draft"})


@api_v1.route("/tests/<path:test_id>/draft/revisions")
def test_draft_revisions(test_id):
    full_path = _full_path_reloading(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    doc = drafthelper.load(full_path)
    if doc is None:
        return err("not_found", f"{test_id} has no draft", 404)
    full = request.args.get("full") in ("1", "true", "yes")
    revs = [{"revision": h["revision"], "at": h.get("at"), "note": h.get("note", ""),
             "step_count": len(h.get("steps") or []),
             **({"steps": h.get("steps")} if full else {})}
            for h in doc.get("history", [])]
    revs.append({"revision": doc["revision"], "at": doc.get("updated_at"),
                 "note": doc.get("note", ""), "step_count": len(doc["steps"]),
                 "current": True, **({"steps": doc["steps"]} if full else {})})
    return ok({"id": test_id, "revisions": revs})


@api_v1.route("/tests/<path:test_id>/draft/revert", methods=["POST"])
def test_draft_revert(test_id):
    """Body: {revision, expected_revision?}. Saves that revision's steps as a NEW revision."""
    ctx = _draft_context(test_id)
    if ctx is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    full_path, modname, lkg, config, plan, session = ctx
    body = request.get_json(silent=True) or {}
    if body.get("revision") is None:
        return err("bad_request", "body must contain 'revision'", 400)
    try:
        doc = drafthelper.revert(full_path, body["revision"],
                                 expected_revision=body.get("expected_revision"))
    except drafthelper.DraftError as e:
        return _draft_err(e)
    return ok(_draft_payload(full_path, lkg, config, plan, session, doc=doc))


def _test_is_running(modname):
    return (runsession.sessions.for_module(modname) is not None
            or progress_state.testname == modname)


@api_v1.route("/tests/<path:test_id>/draft/activate", methods=["POST"])
def test_draft_activate(test_id):
    """Body: {"active": true|false}: which version a plain Run and the offline editor use (draft true / .py false). Refused while the test is running."""
    full_path = _full_path_reloading(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    modname = _resolve(test_id) or test_id
    if _test_is_running(modname):
        return err("conflict", f"{test_id} is running -- switch versions after it ends", 409)
    body = request.get_json(silent=True) or {}
    try:
        doc = drafthelper.set_active(full_path, bool(body.get("active", True)))
    except drafthelper.DraftError as e:
        return _draft_err(e)
    cfg = _extract_config(full_path)
    return ok({"id": test_id, "draft": drafthelper.summary(doc, cfg.get("steps") or [])},
              links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/draft/promote", methods=["POST"])
def test_draft_promote(test_id):
    """Write the draft's steps into the .py (new LKG) and drop the draft. Body: {expected_revision?, force?, allow_flatten?}.
    409 "refs_dropped": draft holds a .py reference as plain steps (allow_flatten: true overrides). 409 "lkg_changed": .py edited after the fork (force: true overrides). Refused while a run is live.
    """
    ctx = _draft_context(test_id)
    if ctx is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    full_path, modname, lkg, config, plan, session = ctx
    if session is not None:
        return err("conflict", f"run {session.run_id} of this test is still live", 409)
    body = request.get_json(silent=True) or {}
    try:
        doc = drafthelper.promote(full_path, expected_revision=body.get("expected_revision"),
                                  lkg_steps=lkg, force=bool(body.get("force")),
                                  allow_flatten=bool(body.get("allow_flatten")))
    except drafthelper.DraftLkgChanged as e:
        return err("lkg_changed", str(e), 409)
    except drafthelper.DraftRefsDropped as e:
        return err("refs_dropped", str(e), 409)
    except drafthelper.DraftError as e:
        return _draft_err(e)
    test_runner.reload_tests()
    return ok({"id": test_id, "promoted_revision": doc["revision"],
               "written_to": full_path}, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/ocr-preview", methods=["POST"])
def test_ocr_preview(test_id):
    """One OCR pass of a step against the live instance (dispatch_functions.ocr_preview), no waiting.
    Body: {"param": {...}} (editor params, {tokens} allowed) or {"uid": U} (live run / draft step). Tokens resolve against the live run's CONFIG.
    Only while no step is executing: run SUSPENDED, or instances left up after the run ended.
    """
    modname = _resolve(test_id) or test_id
    body = request.get_json(silent=True) or {}
    session = runsession.sessions.for_module(modname)
    if session is not None:
        if session.state != "suspended":
            return err("bad_state",
                       f"run {session.run_id} is executing a step -- preview "
                       f"needs it suspended (Pause, or a breakpoint)", 409)
        context, config = session.context, session.config
    else:
        import appstate
        context = next((ctx for _rid, mod, ctx in reversed(appstate.live_context.all()) if mod == modname), None)
        if context is None:
            return err("not_found",
                       f"no live instances from {test_id}: run it (with a "
                       f"breakpoint) first", 404)
        full_path = _full_path_reloading(test_id)
        cfg = _extract_config(full_path) if full_path else {}
        config = {k: v for k, v in cfg.items() if k != "steps"}

    param = body.get("param")
    if param is None and body.get("uid"):
        step = None
        if session is not None:
            step = next((s for s in session.plan if s.get(drafthelper.UID_KEY) == body["uid"]), None)
        if step is None:
            return err("not_found", f"no step {body['uid']!r} in the live run", 404)
        param = step.get("param") or {}
    if not isinstance(param, dict):
        return err("bad_request", "body needs 'param' (a dict) or 'uid'", 400)

    dispatch, _ = _dispatch_and_schemas()
    step_fn = dispatch.get("screen.find_text")
    preview = getattr(getattr(step_fn, "__wrapped__", None), "__globals__", {}).get("ocr_preview")
    if preview is None:
        return err("not_supported", "dispatch_functions has no ocr_preview()", 501)

    okflag, res = preview(context, config, **param)
    if not okflag:
        return err("preview_failed", res, 409)

    import base64
    for r in res:
        shot = r.pop("screenshot", None)
        r["image"] = None
        if shot and os.path.exists(shot):
            try:
                from PIL import Image
                with Image.open(shot) as im:
                    r["image_size"] = list(im.size)
            except Exception:
                pass
            with open(shot, "rb") as f:
                r["image"] = "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
        # crop coords in the step are NATIVE pixels; the image is native*scale
        r["crop"] = {k: param.get(k) for k in ("startx", "starty", "stopx", "stopy")}
    return ok({"id": test_id, "run_id": session.run_id if session else None,
               "results": res})


def _failed_container_children(children):
    """Module names whose latest run had a FAIL/ERROR for at least one test type."""
    with apphelpers.registry_lock:
        meta        = apphelpers.testfile_registry[children[0]]
        human_label = meta["id"]

        summary_by_type = {}
        for s in db.get_latest_namedteststatus(human_label):
            if s["testparentname"] != human_label:
                continue
            types_field = s.get("types")
            types = types_field if isinstance(types_field, list) else [
                t.strip() for t in (types_field or "").split(",") if t.strip()
            ]
            for type_name in types:
                summary_by_type.setdefault(type_name, []).append(s)

        failed = []
        for modname in children:
            info = apphelpers.testfile_registry[modname]
            for type_name in info.get("types", {}):
                type_summary = summary_by_type.get(type_name, [])
                if any(s["status"] in ("FAIL", "ERROR") for s in type_summary):
                    failed.append(modname)
                    break
    return failed


def _container_dir(container):
    """(children, directory) for a container id, or (None, None)."""
    import containercache
    return containercache.lookup(container)


def _activity_args(src):
    """(since, until, bucket) from query args or a JSON body; ValueError on an unreadable value."""
    out = []
    for key in ("since", "until"):
        raw = src.get(key)
        v = apphelpers.parse_since(raw) if raw not in (None, "") else None
        if raw not in (None, "") and v is None:
            raise ValueError(f"{key}: {raw!r} is not epoch seconds, ISO 8601 or 20261119_101752")
        out.append(v)
    return out[0], out[1], (src.get("bucket") or None)


def _activity_container(container):
    """(canonical container id, PARENT name, registry copy) or None."""
    _ensure_registry()
    with apphelpers.registry_lock:
        children = testid.resolve_container(container, apphelpers.testfile_registry)
        if not children:
            return None
        meta = apphelpers.testfile_registry[children[0]]
        reg = {m: dict(apphelpers.testfile_registry[m]) for m in children}
    return apphelpers.container_id(meta["id"], meta.get("system")), meta["id"], reg


@api_v1.route("/containers/<path:container>/dependencies", methods=["GET"])
def container_dependencies(container):
    """PARENT depends_on, both ways: parents = the containers this one takes lanes and tools from, with what each slot
    resolves to on ?platform= (default this host); children = containers that depend on this one, with their newest
    A/B results and how many tests ran on an older parent build than their slot now resolves to; stale = this
    container's own such tests, {test_id: {slot: {lane, owner, ran, now}}}."""
    found = _activity_container(container)
    if not found:
        return err("not_found", f"Unknown container: {container}", 404)
    cid = found[0]
    view = buildhelper.dependency_view(cid, request.args.get("platform") or None)
    return ok({"container": cid, **view, "stale": buildhelper.dependency_staleness(cid)})


@api_v1.route("/containers/<path:container>/activity", methods=["GET"])
def container_activity(container):
    """Build runs vs test runs and test minutes per node over ?since=&until= (default the last 30 days),
    per ?bucket=hour|day|week|month (default from the span). Numbers only; .../activity/charts draws them."""
    import activityreport
    found = _activity_container(container)
    if not found:
        return err("not_found", f"Unknown container: {container}", 404)
    try:
        since, until, bucket = _activity_args(request.args)
        return ok(activityreport.collect(found[0], found[1], found[2], since, until, bucket))
    except ValueError as e:
        return err("bad_request", str(e), 400)


@api_v1.route("/containers/<path:container>/activity/charts", methods=["GET", "POST"])
def container_activity_charts(container):
    """GET: generated activity charts, newest first. POST {since, until, bucket}: draw one, a PNG and a thumbnail."""
    import activityreport
    found = _activity_container(container)
    if not found:
        return err("not_found", f"Unknown container: {container}", 404)
    if request.method == "GET":
        return ok({"charts": activityreport.list_charts(found[0])})
    try:
        since, until, bucket = _activity_args(request.get_json(silent=True) or {})
        record, _ = activityreport.generate(found[0], found[1], found[2], since, until, bucket)
    except ValueError as e:
        return err("bad_request", str(e), 400)
    return ok(record, status=201)


@api_v1.route("/containers/<path:container>/activity/charts/<chart_id>", methods=["DELETE"])
def container_activity_chart_delete(container, chart_id):
    import activityreport
    found = _activity_container(container)
    if not found:
        return err("not_found", f"Unknown container: {container}", 404)
    if not activityreport.delete_chart(found[0], chart_id):
        return err("not_found", f"No chart {chart_id}", 404)
    return ok({"deleted": chart_id})


@api_v1.route("/containers/<path:container>/parent", methods=["GET", "PUT"])
def container_parent(container):
    """Read/edit the optional keys of a container's __testparent__.py. name/archtype/platform (container identity) are not writable."""
    _ensure_registry()
    children, dirpath = _container_dir(container)
    if children is None:
        return err("not_found", f"Unknown container: {container}", 404)
    if not dirpath:
        return err("not_found", f"{container} has no directory on disk", 404)

    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        unknown = sorted(set(body) - set(apphelpers.OPTIONAL_PARENT_KEYS))
        if unknown:
            return err("bad_request",
                       "not editable here: %s (writable: %s)"
                       % (", ".join(unknown),
                          ", ".join(apphelpers.OPTIONAL_PARENT_KEYS)), 400)

        updates = {}
        if "description" in body:
            desc = body["description"]
            if desc is not None and not isinstance(desc, str):
                return err("bad_request", "description must be a string", 400)
            updates["description"] = desc or None
        for key in ("batch_run_all", "batch_run_failed", "batch_run_tools",
                    "build_tracker", "ab_testing", "tool_registry", "status_by_platform",
                    "status_hide_unreported", "host_arch_gating", "distributed_batch",
                    "ab_follow_latest", "home_tiles", "activity_thumbnails"):
            if key in body:
                updates[key] = bool(body[key])
        if "depends_on" in body:
            try:
                deps = buildhelper.parse_dependencies(body["depends_on"], container)
            except ValueError as e:
                return err("bad_request", str(e), 400)
            for d in deps:
                owner_children, _ = _container_dir(d["container"])
                if not owner_children:
                    return err("bad_request", f"depends_on: unknown container {d['container']}", 400)
                bad = [x for x in d["slots"] if x not in buildhelper.container_slots(container)]
                if bad:
                    return err("bad_request", f"depends_on {d['container']}: {', '.join(bad)} is not one of "
                                              f"{container}'s slots; add it to build_slots first", 400)
            updates["depends_on"] = deps or None
        if "collapsed_sections" in body:
            raw = body["collapsed_sections"]
            if raw is None:
                raw = []
            if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
                return err("bad_request", "collapsed_sections must be a list of section ids", 400)
            updates["collapsed_sections"] = sorted(set(raw)) or None
        if "home_cards" in body:
            raw = body["home_cards"]
            if isinstance(raw, str):
                raw = [x for x in re.split(r"[,\s]+", raw) if x]
            if raw is None:
                raw = []
            if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
                return err("bad_request", "home_cards must be a list of testlist id substrings (empty = release defaults)", 400)
            updates["home_cards"] = list(dict.fromkeys(raw)) or None
        if "shown_sections" in body:
            raw = body["shown_sections"]
            if raw is None:
                raw = []
            if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
                return err("bad_request", "shown_sections must be a list of section ids (empty = show all)", 400)
            updates["shown_sections"] = list(dict.fromkeys(raw)) or None
        if "batch_presets" in body:
            try:
                updates["batch_presets"] = _clean_batch_presets(body["batch_presets"])
            except ValueError as e:
                return err("bad_request", str(e), 400)
        if "build_slots" in body:
            raw = body["build_slots"]
            if isinstance(raw, str):
                raw = [x for x in re.split(r"[,\s]+", raw) if x]
            if raw in (None, [], ()):
                updates["build_slots"] = None
            else:
                slots = buildhelper.parse_slots(raw)
                if not slots:
                    return err("bad_request",
                               "build_slots must be 1-%d distinct names of 1-4 letters/digits "
                               "starting with a letter, e.g. [\"A\", \"B\", \"C\"]"
                               % buildhelper.MAX_SLOTS, 400)
                updates["build_slots"] = list(slots)
        if "slot_labels" in body:
            raw = body["slot_labels"]
            if raw in (None, {}):
                updates["slot_labels"] = None
            elif not isinstance(raw, dict):
                return err("bad_request", "slot_labels must be an object of {slot: nickname}", 400)
            else:
                cleaned = {}
                for s, v in raw.items():
                    s = str(s).strip().upper()
                    if not buildhelper._SLOT_RE.match(s):
                        return err("bad_request", f"slot_labels key {s!r} is not a valid slot name", 400)
                    if v is None:
                        continue
                    if not isinstance(v, str):
                        return err("bad_request", f"slot_labels[{s!r}] must be a string", 400)
                    v = v.strip()
                    if v:
                        cleaned[s] = v
                updates["slot_labels"] = cleaned or None
        if "demo_playlists" in body:
            try:
                updates["demo_playlists"] = _clean_demo_playlists(body["demo_playlists"], children)
            except ValueError as e:
                return err("bad_request", str(e), 400)
        if "view" in body:
            view = str(body["view"] or "").strip().lower()
            if view not in apphelpers.CONTAINER_VIEWS:
                return err("bad_request",
                           "view must be one of: %s"
                           % ", ".join(apphelpers.CONTAINER_VIEWS), 400)
            updates["view"] = view

        if updates:
            try:
                update_parent_in_file(dirpath, updates)
            except ValueError as e:
                return err("bad_request", str(e), 400)
            test_runner.reload_tests()
            # following latest: drop the stored pins too, so turning it off later doesn't revive stale ones
            if updates.get("ab_follow_latest"):
                buildhelper.unpin_all(container)

    try:
        parent = apphelpers.load_parent(dirpath) or {}
    except apphelpers.ParentError as e:
        return err("bad_request", str(e), 400)
    literal, computed = parent_literal_keys(dirpath)

    return ok({
        "container": container,
        "dir": os.path.relpath(dirpath, apphelpers.TESTSRC_BASE),
        "stub": os.path.join(os.path.relpath(dirpath, apphelpers.TESTSRC_BASE),
                             apphelpers.TESTPARENT_FILE),
        "children": children,
        "child_tests": [{"test": _slug(m), "function": (apphelpers.testfile_registry.get(m) or {}).get("function") or ""}
                        for m in children],
        "parent": {k: parent.get(k) for k in
                   apphelpers.REQUIRED_PARENT_KEYS + apphelpers.OPTIONAL_PARENT_KEYS},
        "view": apphelpers.parent_view(parent),
        "views": list(apphelpers.CONTAINER_VIEWS),
        "editable_keys": list(apphelpers.OPTIONAL_PARENT_KEYS),
        "computed_keys": sorted(computed),
        "page_sections": apphelpers.page_sections(parent),
    }, links={"container": f"/test/{container}",
              "batch-runs": f"/api/v1/containers/{container}/batch-runs"})


@api_v1.route("/containers/<path:container>/plan", methods=["GET", "PUT"])
def container_plan(container):
    """Read/write a container's __testplan__.py. GET: whole PLAN plus, per template and matrix, the testlists referencing it."""
    _ensure_registry()
    children, dirpath = _container_dir(container)
    if children is None:
        return err("not_found", f"Unknown container: {container}", 404)
    if not dirpath:
        return err("not_found", f"{container} has no directory on disk", 404)

    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        plan = body.get("plan")
        if not isinstance(plan, dict):
            return err("bad_request", "PUT body must contain a 'plan' object", 400)
        try:
            ok_msg = _write_plan(dirpath, plan)
        except (stepplan.PlanError, ValueError) as e:
            return err("bad_request", str(e), 400)
        test_runner.reload_tests()
        if ok_msg:
            pass

    try:
        plan = stepplan.load_plan(dirpath)
    except stepplan.PlanError as e:
        return err("bad_request", str(e), 400)

    return ok({
        "container": container,
        "dir":  os.path.relpath(dirpath, apphelpers.TESTSRC_BASE),
        "file": os.path.relpath(stepplan.plan_path(dirpath), apphelpers.TESTSRC_BASE),
        "exists": os.path.exists(stepplan.plan_path(dirpath)),
        "plan": plan or {},
        "used_by": _plan_usage(children),
    }, links={"container": f"/test/{container}"})


def _plan_usage(children):
    """Which testlists reference each template / matrix, and how many times."""
    usage = {"templates": {}, "matrices": {}}
    for modname in children:
        full_path = None
        with apphelpers.registry_lock:
            info = apphelpers.testfile_registry.get(modname) or {}
            full_path = info.get("__full_path__")
        if not full_path or not os.path.exists(full_path):
            continue
        try:
            cfg = _extract_config(full_path)
        except Exception:
            continue
        for entry in (cfg.get("steps") or []):
            kind = stepplan.entry_kind(entry)
            if kind == "template":
                usage["templates"].setdefault(entry["use"], []).append(modname)
            elif kind == "matrix" and entry.get("matrix"):
                usage["matrices"].setdefault(entry["matrix"], []).append(modname)
    return usage


def _write_plan(dirpath, plan):
    """Write a PLAN dict into __testplan__.py, validated by loading it back."""
    stepplan._validate_plan(plan, stepplan.plan_path(dirpath))
    path = stepplan.plan_path(dirpath)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_NEW_PLAN_STUB)
    update_config_in_file(path, dict(plan), dict_name="PLAN")
    stepplan.clear_plan_cache()
    stepplan.load_plan(dirpath)
    return True


_NEW_PLAN_STUB = '''"""Shared step plan for this container.

Step-group templates and step matrices the testlists here reference instead
of repeating. stepplan.expand_steps() resolves them into ordinary steps
before anything runs, so the runner, the editor and the report all see one
flat numbered list.
"""

PLAN = {
    "machines": {},
    "templates": {},
    "matrices": {},
}
'''


@api_v1.route("/tests/<path:test_id>/promote", methods=["POST"])
def promote_steps(test_id):
    """Lift steps out of a testlist into a container template.
    Body: {"from": 1, "to": 12, "template_id": "boot_dos_pair", "label": ..., "overridable": {"<step_id>": [...]}, "dry_run": false}
    from/to: 1-based inclusive positions in the ON-DISK steps; replaced by one {"use": ...} entry. The expansion is compared to the original before writing; a mismatch is refused.
    """
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    full_path = _full_path(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)

    body  = request.get_json(silent=True) or {}
    tid   = (body.get("template_id") or "").strip()
    start = body.get("from")
    end   = body.get("to")
    if not tid:
        return err("bad_request", "template_id is required", 400)
    if not isinstance(start, int) or not isinstance(end, int):
        return err("bad_request", "'from' and 'to' must be 1-based integers", 400)

    cfg = _extract_config(full_path)
    steps = list(cfg.get("steps") or [])
    if not 1 <= start <= end <= len(steps):
        return err("bad_request",
                   f"range {start}-{end} is outside this testlist's "
                   f"{len(steps)} entries", 400)

    chunk = steps[start - 1:end]
    bad = [i for i, s in enumerate(chunk, start) if stepplan.entry_kind(s) != "step"]
    if bad:
        return err("bad_request",
                   f"entries {bad} are already template/matrix references; "
                   f"flatten them first if you want them in a template", 400)

    dirpath = os.path.dirname(os.path.abspath(full_path))
    try:
        plan = stepplan.load_plan(dirpath) or {}
    except stepplan.PlanError as e:
        return err("bad_request", str(e), 400)
    plan = copy.deepcopy(plan)
    plan.setdefault("templates", {})
    if tid in plan["templates"] and not body.get("replace"):
        return err("conflict",
                   f"template {tid!r} already exists in this container's plan; "
                   f"pass replace=true to overwrite it", 409)

    overridable = body.get("overridable") or {}
    tpl_steps = []
    for i, step in enumerate(chunk, 1):
        tstep = copy.deepcopy(step)
        for key in ("group", "subgroup", "phase", stepplan.ORIGIN_KEY):
            tstep.pop(key, None)
        sid = (body.get("step_ids") or {}).get(str(i)) or f"s{i}"
        tstep["id"] = sid
        if overridable.get(sid):
            tstep["overridable"] = sorted(overridable[sid])
        tpl_steps.append(tstep)

    plan["templates"][tid] = {
        "label": body.get("label") or tid,
        "description": body.get("description") or "",
        "steps": tpl_steps,
    }

    use_entry = {"use": tid}
    for key in ("group", "phase"):
        seen = {s.get(key) for s in chunk if s.get(key)}
        if len(seen) == 1:
            use_entry[key] = seen.pop()
    new_steps = steps[:start - 1] + [use_entry] + steps[end:]

    # new list must expand to the same steps as the old (group/phase labels ignored); only steps are written back
    vm_cfg = _vm_cell_config(test_id, cfg)
    try:
        old_plan = stepplan.load_plan(dirpath)
        before, _ = stepplan.expand_steps(vm_cfg, old_plan, strict=True)
    except stepplan.PlanError as e:
        return err("bad_request", f"this testlist does not expand cleanly today: {e}", 400)
    expanded, notes = stepplan.expand_steps({**vm_cfg, "steps": new_steps}, plan, strict=False)
    for s in before + expanded:
        s.pop(stepplan.ORIGIN_KEY, None)
    if not _same_steps(expanded, before):
        return err("conflict",
                   "promoting these steps would change what the test runs, so "
                   "nothing was written. This is a bug in the promotion, not "
                   "in your selection -- report the step range.", 409)

    if body.get("dry_run"):
        return ok({"id": test_id, "template_id": tid, "dry_run": True,
                   "template": plan["templates"][tid], "steps": new_steps,
                   "expansion_notes": notes})

    try:
        _write_plan(dirpath, plan)
    except (stepplan.PlanError, ValueError) as e:
        return err("bad_request", str(e), 400)
    update_config_in_file(full_path, {"steps": new_steps})
    test_runner.reload_tests()
    return ok({"id": test_id, "template_id": tid, "promoted": len(chunk),
               "steps": new_steps, "expansion_notes": notes},
              links=_test_links(test_id))


def _same_steps(a, b):
    """Equal ignoring group/subgroup/phase, which are display labels only."""
    meta = ("group", "subgroup", "phase")
    strip = lambda s: {k: v for k, v in s.items() if k not in meta}
    return [strip(s) for s in a] == [strip(s) for s in b]


@api_v1.route("/tests/<path:test_id>/flatten", methods=["POST"])
def flatten_steps(test_id):
    """Break a template/matrix reference out into plain steps in this testlist (inverse of promote).
    Body: {"position": 3, "dry_run": false} (1-based into the on-disk steps).
    """
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    full_path = _full_path(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)

    body = request.get_json(silent=True) or {}
    position = body.get("position")
    if not isinstance(position, int):
        return err("bad_request", "'position' must be a 1-based integer", 400)

    cfg = _extract_config(full_path)
    dirpath = os.path.dirname(os.path.abspath(full_path))
    vm_cfg = _vm_cell_config(test_id, cfg)
    try:
        plan = stepplan.load_plan(dirpath)
        before, _ = stepplan.expand_steps(vm_cfg, plan, strict=True)
        new_steps = stepplan.flatten_reference(cfg, plan, position)
        after, _  = stepplan.expand_steps({**vm_cfg, "steps": new_steps}, plan, strict=True)
    except stepplan.PlanError as e:
        return err("bad_request", str(e), 400)

    for s in before + after:
        s.pop(stepplan.ORIGIN_KEY, None)
    if before != after:
        return err("conflict",
                   "flattening would change what the test runs, so nothing "
                   "was written", 409)

    if body.get("dry_run"):
        return ok({"id": test_id, "position": position, "dry_run": True,
                   "steps": new_steps, "step_count": len(new_steps)})

    update_config_in_file(full_path, {"steps": new_steps})
    test_runner.reload_tests()
    return ok({"id": test_id, "position": position, "steps": new_steps,
               "step_count": len(new_steps)}, links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/use", methods=["POST"])
def use_template(test_id):
    """Insert a reference to an EXISTING container template. Body: {"template_id": "ndiags_steps", "position": 9, "with": {...}?}; position = 1-based on-disk index (len+1 = end). Checked to expand (default VM config cell) before writing."""
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    full_path = _full_path(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)

    body = request.get_json(silent=True) or {}
    tid = (body.get("template_id") or "").strip()
    position = body.get("position")
    with_ = body.get("with") or {}
    if not tid:
        return err("bad_request", "'template_id' is required", 400)
    if not isinstance(with_, dict):
        return err("bad_request", "'with' must be an object", 400)

    cfg = _extract_config(full_path)
    steps = list(cfg.get("steps") or [])
    if not isinstance(position, int) or not 1 <= position <= len(steps) + 1:
        return err("bad_request", f"'position' must be 1..{len(steps) + 1}", 400)
    entry = {"use": tid}
    if with_:
        entry["with"] = with_
    new_steps = steps[:position - 1] + [entry] + steps[position - 1:]

    dirpath = os.path.dirname(os.path.abspath(full_path))
    vm_cfg = _vm_cell_config(test_id, {**cfg, "steps": new_steps})
    try:
        plan = stepplan.load_plan(dirpath)
        expanded, _ = stepplan.expand_steps(vm_cfg, plan, strict=True)
    except stepplan.PlanError as e:
        return err("bad_request", str(e), 400)

    update_config_in_file(full_path, {"steps": new_steps})
    test_runner.reload_tests()
    return ok({"id": test_id, "position": position, "entry": entry,
               "step_count": len(expanded)}, links=_test_links(test_id))


def _clean_batch_presets(raw):
    """Validate a PUT's batch_presets; None (drop the key) when empty."""
    if raw in (None, []):
        return None
    if not isinstance(raw, list) or len(raw) > apphelpers.MAX_BATCH_PRESETS:
        raise ValueError("batch_presets must be a list of at most %d presets"
                         % apphelpers.MAX_BATCH_PRESETS)
    out = []
    for n, p in enumerate(raw, 1):
        if not isinstance(p, dict):
            raise ValueError(f"batch preset {n} must be an object")
        label = str(p.get("label") or "").strip()
        archs = sorted({hostflags.normalize_arch(a) for a in (p.get("archs") or [])})
        if not label:
            raise ValueError(f"batch preset {n} needs a label")
        if not archs:
            raise ValueError(f"batch preset {n} ({label}) needs at least one host arch")
        out.append({"label": label, "archs": archs, "enabled": bool(p.get("enabled", True))})
    return out


def _clean_demo_playlists(raw, children):
    """Validate a PUT's demo_playlists: [{name, tests: [testlist id, ...], shown}]; None (drop the key) when empty."""
    if raw in (None, []):
        return None
    if not isinstance(raw, list):
        raise ValueError("demo_playlists must be a list of playlists")
    out, names = [], set()
    for n, p in enumerate(raw, 1):
        if not isinstance(p, dict):
            raise ValueError(f"demo playlist {n} must be an object")
        name = str(p.get("name") or "").strip()
        if not name:
            raise ValueError(f"demo playlist {n} needs a name")
        if name.lower() in names:
            raise ValueError(f"demo playlist name {name!r} is used twice")
        names.add(name.lower())
        tests = p.get("tests") or []
        if not isinstance(tests, list) or not all(isinstance(x, str) for x in tests):
            raise ValueError(f"demo playlist {name!r}: tests must be a list of testlist ids")
        slugs = []
        for x in tests:
            mod = _resolve(x.strip())
            if mod not in children:
                raise ValueError(f"demo playlist {name!r}: {x!r} is not a testlist of this container")
            if _slug(mod) not in slugs:
                slugs.append(_slug(mod))
        out.append({"name": name, "tests": slugs, "shown": bool(p.get("shown", True))})
    return out


def _demo_playlists(cdir, children):
    """PARENT demo_playlists for the container page: each test with the one cell it plays
    (its vm_matrix default, else a plain run "") and that cell's newest result."""
    try:
        raw = (apphelpers.load_parent(cdir) or {}).get("demo_playlists") or []
    except apphelpers.ParentError:
        return []
    out = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        rows = []
        for t in p.get("tests") or []:
            mod = _resolve(t)
            meta = apphelpers.testfile_registry.get(mod) or {}
            if mod not in children or not meta.get("__full_path__"):
                rows.append({"test": t, "error": "not a testlist of this container"})
                continue
            cfg = _extract_config(meta["__full_path__"]) or {}
            cell = (cfg.get("vm_matrix") or {}).get("default") or "" if meta.get("vm_matrix") else ""
            latest = db.get_latest_by_cell(mod, [cell, ""])
            rows.append({"test": _slug(mod), "function": cfg.get("function"),
                         "cell": cell, "latest": latest.get(cell) or latest.get(""),
                         "watched": bool(meta.get("watched"))})
        out.append({"name": p.get("name") or "", "shown": p.get("shown", True) is not False, "tests": rows})
    return out


@api_v1.route("/containers/<path:container>/dist-preview", methods=["POST"])
def container_dist_preview(container):
    """Plan a distributed batch without queuing: host per test (by host_flag), counts and estimated time per host. {"mode": "all"|"failed"|"ab", "ab_order": ...} -> plan_id for dist-runs.
    "ab": every variant against slot A and/or B (ab_order "a", "b", or "interleave"/"grouped" for both); slots resolve per target host platform.
    """
    _ensure_registry()
    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "all")
    if mode not in ("all", "failed", "ab"):
        return err("bad_request", "mode must be 'all', 'failed' or 'ab'", 400)
    ab_order = body.get("ab_order", "interleave")
    if mode == "ab" and not _ab_order_ok(container, ab_order):
        return err("bad_request",
                   "ab_order must be one of %s" % ", ".join(buildhelper.AB_ORDERS), 400)
    with apphelpers.registry_lock:
        children = testid.resolve_container(container, apphelpers.testfile_registry)
        if not children:
            return err("not_found", f"Unknown container: {container}", 404)
        # "preset": index into container batch_presets; omitted: every host
        preset = None
        if body.get("preset") is not None:
            _, dirpath = _container_dir(container)
            try:
                parent = apphelpers.load_parent(dirpath) if dirpath else None
            except apphelpers.ParentError:
                parent = None
            presets = dict(apphelpers.batch_presets(parent))
            try:
                preset = presets[int(body["preset"])]
            except (KeyError, ValueError, TypeError):
                return err("bad_request", f"no enabled batch preset {body['preset']!r}", 400)
        if mode in ("all", "ab"):
            items = [m for m in children
                     if not apphelpers.testfile_registry[m].get("batch_exclude")
                     and not apphelpers.testfile_registry[m].get("is_tool")
                     and not apphelpers.testfile_registry[m].get("vm_config")]
        else:
            items = [m for m in _failed_container_children(children)
                     if apphelpers.testfile_registry[m].get("run_group_batch", True)]
    if not items:
        return err("bad_request", "No tests to run for this batch", 400)
    if mode == "ab":
        slots = _ab_slots(container, ab_order)
        tests = [(m, f"{_slug(m)} [{s}]", hostflags.required_flag(m), s)
                 for m in items for s in slots]
    else:
        tests = [(m, _slug(m), hostflags.required_flag(m), None) for m in items]
    resolved = {}

    def resolve(m, slot, platform):
        key = (m, slot, platform)
        if key not in resolved:
            try:
                resolved[key] = (_build_override_for(m, slot=slot, platform=platform,
                                                     local=False), None)
            except buildhelper.BuildError as e:
                resolved[key] = (None, f"{platform}: {e}")
        return resolved[key]

    with apphelpers.registry_lock:
        avoid = {m for m in items if apphelpers.testfile_registry.get(m, {}).get("avoid_manager")}
    p = clusterhelper.plan(tests, resolve=resolve, archs=preset and preset["archs"],
                           avoid_tests=avoid)
    plan_id = clusterhelper.save_plan(container, p)
    return ok({"plan_id": plan_id, "mode": mode, "ab_order": ab_order if mode == "ab" else None,
               "preset": preset,
               "manager": clusterhelper.manager_host(),
               "default_est_seconds": clusterhelper.DEFAULT_EST, **p})


@api_v1.route("/containers/<path:container>/dist-runs", methods=["POST"])
def container_dist_runs(container):
    """Queue a previewed plan: {"plan_id": ...} from dist-preview."""
    body = request.get_json(silent=True) or {}
    try:
        batch_id = clusterhelper.submit(body.get("plan_id") or "", container)
    except ValueError as e:
        return err("bad_request", str(e), 400)
    return ok({"batch_id": batch_id, "manager": clusterhelper.manager_host()},
              links={"status": f"/api/v1/containers/{container}/dist-status"}, status=202)


@api_v1.route("/containers/<path:container>/dist-status")
def container_dist_status(container):
    """Every live worker and this container's latest distributed batch."""
    return ok(clusterhelper.status(container))


@api_v1.route("/containers/<path:container>/dist-runs/<batch_id>/cancel", methods=["POST"])
def container_dist_cancel(container, batch_id):
    """Drop not-yet-started items; running ones finish unless {"stop_running": true}."""
    body = request.get_json(silent=True) or {}
    clusterhelper.cancel(batch_id, stop_running=bool(body.get("stop_running")))
    return ok({"batch_id": batch_id, "cancel": "requested"})


@api_v1.route("/cluster/queue/cancel-all", methods=["POST"])
def cluster_queue_cancel_all():
    """Abandon everything queued, cluster-wide: every run/batch not yet started is dropped; running items finish."""
    act = clusterhelper.activity()
    ids = []
    for b in list(act["batches"]) + list(act["waiting"]):
        if b["batch_id"] not in ids:
            ids.append(b["batch_id"])
    for bid in ids:
        clusterhelper.cancel(bid, stop_running=False)
    return ok({"cancel": "requested", "batches": ids})


def _vmconfigs_distributed(container, items, ab_order):
    """Check VM Configs: spread every VM config over all live LINUX_VIRT workers (dist plan), off the manager while other workers are up."""
    slots = _ab_slots(container, ab_order) if ab_order else [None]
    tests = [(m, f"{_slug(m)} [{s}]" if s else _slug(m),
              hostflags.required_flag(m) or "LINUX_VIRT", s)
             for m in items for s in slots]
    resolved = {}

    def resolve(m, slot, platform):
        key = (m, slot, platform)
        if key not in resolved:
            try:
                resolved[key] = (_build_override_for(m, slot=slot, platform=platform,
                                                     local=False), None)
            except buildhelper.BuildError as e:
                resolved[key] = (None, f"{platform}: {e}")
        return resolved[key]

    p = clusterhelper.plan(tests, resolve=resolve, avoid_manager=True)
    try:
        batch_id = clusterhelper.submit(clusterhelper.save_plan(container, p), container)
    except ValueError as e:
        return err("host_arch_unsupported", f"Batch not queued: {e}", 409)
    import batchreport
    used = sorted({i["host"] for i in p["items"]})
    return ok(
        {"batch_id": batch_id, "status": "queued", "dispatched": True,
         "host": f"{len(used)} LINUX_VIRT hosts", "hosts": used,
         "me": clusterhelper.me(), "manager": clusterhelper.manager_host(),
         "mode": "vmconfigs", "count": len(p["items"]), "container": container,
         "unplaced": p["unplaced"]},
        links={"self": f"/api/v1/batches/{batch_id}",
               "report": batchreport.url_for(batch_id),
               "cancel": f"/api/v1/containers/{container}/dist-runs/{batch_id}/cancel"},
        status=202)


@api_v1.route("/containers/<path:container>/batch-runs", methods=["POST"])
def container_batch_runs(container):
    _ensure_registry()

    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "all")
    if mode not in ("all", "failed", "tools", "ab", "build_ab", "vmconfigs"):
        return err("bad_request",
                   "mode must be 'all', 'failed', 'tools', 'ab', 'build_ab' or 'vmconfigs'", 400)
    ab_order = body.get("ab_order", "interleave")
    if mode == "vmconfigs":
        default_slot = _vm_default_slot(container)
        ab_order = (body.get("ab_order") or default_slot.lower()) if default_slot else None
    if ((mode in ("ab", "build_ab") or (mode == "vmconfigs" and ab_order))
            and not _ab_order_ok(container, ab_order)):
        return err("bad_request",
                   "ab_order must be one of %s" % ", ".join(buildhelper.AB_ORDERS), 400)

    with apphelpers.registry_lock:
        children = testid.resolve_container(container, apphelpers.testfile_registry)
        if not children:
            return err("not_found", f"Unknown container: {container}", 404)

        if mode in ("all", "ab"):
            # "Run Tests": all children except batch_exclude and is_tool
            items = [m for m in children
                     if not apphelpers.testfile_registry[m].get("batch_exclude")
                     and not apphelpers.testfile_registry[m].get("is_tool")
                     and not apphelpers.testfile_registry[m].get("vm_config")]
        elif mode == "tools":
            items = [m for m in children
                     if apphelpers.testfile_registry[m].get("is_tool")]
        elif mode == "vmconfigs":
            # "Check VM Configs": every VM config
            items = [m for m in children
                     if apphelpers.testfile_registry[m].get("vm_config")]
        elif mode == "build_ab":
            # "Build A & B": build_tool subset only
            items = [m for m in children
                     if apphelpers.testfile_registry[m].get("is_tool")
                     and apphelpers.testfile_registry[m].get("build_tool")]
        else:
            items = [m for m in _failed_container_children(children)
                     if apphelpers.testfile_registry[m].get("run_group_batch", True)]
    if not items:
        return err("bad_request",
                   "No tools in this container" if mode == "tools" else
                   "No VM configs in this container" if mode == "vmconfigs" else
                   "No build tools in this container" if mode == "build_ab" else
                   "No failed tests to re-run" if mode == "failed" else
                   "No tests to run for this batch", 400)

    if mode == "vmconfigs":
        return _vmconfigs_distributed(container, items, ab_order)

    items, arch_skipped = (runhelper.arch_filter(items) if hostflags.is_worker()
                           else (items, []))
    if not items:
        return err("host_arch_unsupported",
                   "No test in this batch can run on this host:\n"
                   + "\n".join(r for _, r in arch_skipped), 409)

    slot_run = mode == "ab" or (mode == "vmconfigs" and bool(ab_order))
    if slot_run:
        slots = _ab_slots(container, ab_order)
        pairs, problems = {}, []
        for m in items:
            for slot in slots:
                try:
                    pairs[(m, slot)] = _build_override_for(m, slot=slot)
                except buildhelper.BuildError as e:
                    problems.append(f"{_slug(m)} [{slot}]: {e}")
        if problems:
            return err("bad_request", "A/B batch refused:\n" + "\n".join(problems), 400)
        if ab_order == "grouped":
            order = [(m, s) for s in slots for m in items]
        else:
            order = [(m, s) for m in items for s in slots]
        items = [(m, {"build_override": pairs[(m, s)]},
                  f"{m} [{buildhelper.slot_text({'slot': s, 'builds': [{'output_key': k} for k in pairs[(m, s)]['builds']]})}]")
                 for m, s in order]
    elif mode == "build_ab":
        slots = _ab_slots(container, ab_order)
        if ab_order == "grouped":
            order = [(m, s) for s in slots for m in items]
        else:
            order = [(m, s) for m in items for s in slots]
        # a build tool with one Build button (CONFIG build_buttons) is queued once, as that button launches it
        single = {m: apphelpers.testfile_registry[m].get("build_single_slot") for m in items}
        order = [(m, s) for m, s in order
                 if single[m] is None or s == (single[m] or slots[0])]
        items = [(m, {"build_input_slot": single[m] if single[m] is not None else s} if single[m] != "" else {},
                  f"{m} [{single[m] if single[m] is not None else s}]" if single[m] != "" else None)
                 for m, s in order]

    # queued as one batch on one host (clusterhelper.dispatch_batch)
    queued = []
    for item in items:
        t, extra, label = item if isinstance(item, tuple) else (item, {}, None)
        t = _resolve(t) or t
        queued.append((t, extra or {}, label or _slug(t), hostflags.required_flag(t) or None))
    try:
        batch_id, host = clusterhelper.dispatch_batch(
            container, mode, queued,
            platform=buildhelper.host_platform() if slot_run else None,
            avoid_manager=mode in ("tools", "build_ab", "vmconfigs") or any(
                (apphelpers.testfile_registry.get(t) or {}).get("avoid_manager")
                for t, *_ in queued))
    except ValueError as e:
        return err("host_arch_unsupported", f"Batch not queued: {e}", 409)

    import batchreport
    return ok(
        {"batch_id": batch_id, "status": "queued", "dispatched": True, "host": host,
         "me": clusterhelper.me(), "manager": clusterhelper.manager_host(),
         "mode": mode, "count": len(queued), "container": container,
         "arch_skipped": [{"test": _slug(t), "reason": r} for t, r in arch_skipped]},
        links={"self": f"/api/v1/batches/{batch_id}",
               "report": batchreport.url_for(batch_id),
               "cancel": f"/api/v1/containers/{container}/dist-runs/{batch_id}/cancel"},
        status=202,
    )


@api_v1.route("/batches/<batch_id>")
def batch_status(batch_id):
    row = batch_registry.get(batch_id)
    if row:
        return ok(row)
    # queued batch: manager's file once picked up, else the submit request
    b = clusterhelper.get_batch(batch_id)
    if b:
        brief = clusterhelper.batch_brief(b)
        return ok(brief, links={"cancel": _cancel_link(batch_id, brief.get("container"))}
                  if brief.get("state") != "done" else None)
    req = clusterhelper.get_request(batch_id)
    if req:
        brief = clusterhelper.batch_brief(req, waiting=True)
        return ok(brief, links={"cancel": _cancel_link(batch_id, brief.get("container"))})
    return err("not_found", f"Unknown batch: {batch_id}", 404)


# build objects & A/B -- see buildhelper.py

def _container_of(modname):
    with apphelpers.registry_lock:
        meta = apphelpers.testfile_registry.get(modname) or {}
    return testid.container_id(meta.get("id"), meta.get("system")), meta


def _variant_config(modname, meta):
    """(CONFIG, full path) of a testlist, read from disk."""
    full_path = meta.get("__full_path__") or _full_path_reloading(modname)
    cfg = _extract_config(full_path) if full_path else None
    if not cfg:
        cfg = test_runner.load_config_from_path(full_path)
    return cfg, full_path


def _build_override_for(modname, slot=None, build_id=None, platform=None, local=True, cell=None):
    """Run option for a variant against slot A/B (or one build id), resolved for `platform` (default this host). Raises BuildError for a tool or a testlist without the build's CONFIG key.
    cell: the cascade cell the run takes; its ab_target and keys are the ones resolved."""
    modname = _resolve(modname) or modname
    container, meta = _container_of(modname)
    if meta.get("is_tool"):
        raise buildhelper.BuildError("tools build the objects; they aren't A/B run")
    if isinstance(slot, str):
        slot = slot.strip().upper()
    cfg, full_path = _variant_config(modname, meta)
    if cell and cfg:
        try:
            cfg, _ = cascade.apply(cfg, cascade.parent_for(full_path), str(cell),
                                   container_dir=os.path.dirname(full_path))
        except (cascade.CascadeError, apphelpers.ParentError) as e:
            raise buildhelper.BuildError(f"cell: {e}")
    keys = buildhelper.variant_lanes(container, cfg or {}, full_path) if build_id is None else None
    override = buildhelper.override_for(container, slot=slot, build_id=build_id,
                                        platform=platform, keys=keys, local=local,
                                        target=(cfg or {}).get("ab_target"))
    buildhelper.check_variant_accepts(cfg or {}, override)
    return override


def _container_or_404(container):
    _ensure_registry()
    children, dirpath = _container_dir(container)
    if children is None:
        return None, err("not_found", f"Unknown container: {container}", 404)
    return children, None


def _ab_order_ok(container, ab_order):
    return (ab_order in buildhelper.AB_ORDERS
            or str(ab_order).upper() in buildhelper.container_slots(container))


def _ab_slots(container, ab_order):
    """Slots a batch runs: ab_order naming one slot ("a", "c"...) = that slot; "interleave"/"grouped" = every slot."""
    every = list(buildhelper.container_slots(container))
    one = str(ab_order or "").upper()
    return [one] if one in every else every


def _ab_brief(container):
    """{lane: {"A": num|"owner@num"|None, "B": ...}}"""
    return {k: {s: ((st["build"]["num"] if st["build"]["container"] == container else st["build"]["ref"])
                    if st["build"] else None) for s, st in lane.items()}
            for k, lane in buildhelper.lane_state(container).items()}


@api_v1.route("/containers/<path:container>/builds", methods=["GET", "POST"])
def container_builds(container):
    """GET: container's registered builds newest first plus the A/B selection on this host.
    POST: register a build ({path, output_key, repo?, label?, platform?, slot?}; platform detected if omitted) or a system install ({system: true, command, output_key, label?, platform?, slot?}).
    """
    children, e = _container_or_404(container)
    if e:
        return e
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("system"):
            # see buildhelper.register_system
            try:
                bid = buildhelper.register_system(
                    container, body.get("command"), (body.get("output_key") or "").strip(),
                    label=(body.get("label") or "").strip() or None,
                    platform=(body.get("platform") or "").strip() or None,
                    slot=(body.get("slot") or "").strip().upper() or None)
            except buildhelper.BuildError as ex:
                return err("bad_request", str(ex), 400)
            return ok({"build": buildhelper.get_build(bid),
                       "warning": buildhelper.check_new_build(bid)}, status=201,
                      links={"self": f"/api/v1/containers/{container}/builds/{buildhelper.get_build(bid)['num']}"})
        try:
            bid = buildhelper.register_manual(
                container, body.get("path"), (body.get("output_key") or "").strip(),
                repo=(body.get("repo") or "").strip() or None,
                label=(body.get("label") or "").strip() or None,
                platform=(body.get("platform") or "").strip() or None,
                slot=(body.get("slot") or "").strip().upper() or None)
        except (buildhelper.BuildError, OSError) as ex:
            return err("bad_request", str(ex), 400)
        return ok({"build": buildhelper.get_build(bid),
                   "warning": buildhelper.check_new_build(bid)}, status=201,
                  links={"self": f"/api/v1/containers/{container}/builds/{buildhelper.get_build(bid)['num']}"})
    try:
        limit = max(1, min(500, int(request.args.get("limit", 25))))
    except ValueError:
        limit = 25
    return ok({
        "container":   container,
        "builds":      buildhelper.list_builds(
                           container, limit,
                           include_hidden=request.args.get("hidden") in ("1", "true")),
        "ab":          _ab_brief(container),
        "platform":    buildhelper.host_platform(),
        "output_keys": buildhelper.output_keys_for(container),
        "system_presets": buildhelper.SYSTEM_PRESETS,
        # tool outputs (tool_build testlists, SC2VIEW.EXE style) are a separate registry: newest per token, with stale
        "tools":       _tools_brief(container),
    }, links={"ab": f"/api/v1/containers/{container}/ab",
              "runs": f"/api/v1/containers/{container}/build-runs",
              "tools": f"/api/v1/containers/{container}/tools"})


def _tools_brief(container):
    """[{token, builder, id, md5, file_size, created_at, stale, store_path, borrowed_from}] newest per tool token, own and borrowed."""
    children, _ = _container_dir(container)
    out = []
    try:
        for t in buildhelper.tool_registry(container, _declared_tools(container, children or [])):
            latest = t.get("latest") or {}
            out.append({"token": t.get("name"), "builder": t.get("builder"), "borrowed_from": t.get("owner"),
                        **{k: latest.get(k) for k in ("id", "md5", "file_size", "created_at", "stale",
                                                      "store_path", "src_hash")}})
    except Exception as e:
        out.append({"error": f"{type(e).__name__}: {e}"})
    return out


@api_v1.route("/containers/<path:container>/builds/<build_id>", methods=["GET", "PATCH"])
def container_build(container, build_id):
    children, e = _container_or_404(container)
    if e:
        return e
    if request.method == "PATCH":
        body = request.get_json(silent=True) or {}
        label = body.get("label")
        if label is not None and not isinstance(label, str):
            return err("bad_request", "label must be a string", 400)
        # "slot": "A"/"B" files the build into that list, null takes it out.
        kw = {}
        if "slot" in body:
            kw["slot"] = (body["slot"] or "").strip().upper() or None
        if body.get("platform"):
            kw["platform"] = body["platform"]
        existing = buildhelper.get_build_ref(container, build_id)
        if not existing or existing["container"] != container:
            return err("not_found", f"build {build_id} is not in {container}", 404)
        try:
            build = buildhelper.update_build(
                existing["num"], container, label=label,
                hidden=(bool(body["hidden"]) if "hidden" in body else None), **kw)
        except buildhelper.BuildError as ex:
            return err("bad_request", str(ex), 400)
        return ok({"build": build, "ab": _ab_brief(container)})
    build = buildhelper.get_build_ref(container, build_id)
    # project peers may read a build they borrow; only its owner PATCHes it
    if not buildhelper.build_visible(container, build):
        return err("not_found", f"build {build_id} is not in {container}", 404)
    return ok({"build": build, "borrowed": build["container"] != container})


def _serve_stored(path, filename):
    from flask import send_file
    if not path or not os.path.isfile(path):
        return err("not_found", "the stored file is missing from the build store", 404)
    return send_file(path, as_attachment=True, download_name=filename)


@api_v1.route("/containers/<path:container>/builds/<build_id>/download")
def container_build_download(container, build_id):
    """The registered build's stored file (system installs have none); a project peer's build too."""
    build = buildhelper.get_build_ref(container, build_id)
    if not buildhelper.build_visible(container, build):
        return err("not_found", f"build {build_id} is not in {container}", 404)
    if buildhelper.is_system(build):
        return err("not_found", "system install only accepts command & args", 404)
    return _serve_stored(build["store_path"], build["filename"])


@api_v1.route("/containers/<path:container>/builds/by-md5/<md5>/download")
def container_build_download_md5(container, md5):
    """Registered build or tool output by content hash (the link a report carries)."""
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return err("bad_request", "md5 must be 32 hex characters", 400)
    path = buildhelper.find_stored(container, md5)
    return _serve_stored(path, os.path.basename(path) if path else md5)


@api_v1.route("/containers/<path:container>/tools/<int:tool_id>/download")
def container_tool_download(container, tool_id):
    """A registered tool output's stored file."""
    rows = [t for t in buildhelper.list_tools(container, limit=100000, include_hidden=True)
            if t["id"] == tool_id]
    if not rows:
        return err("not_found", f"tool output {tool_id} is not in {container}", 404)
    return _serve_stored(rows[0]["store_path"], rows[0]["filename"])


def _declared_tools(container, children):
    """{token: building testlist module} for the container's tool_build testlists."""
    return {n: m for m in children
            for n in (apphelpers.testfile_registry[m].get("tool_outputs") or [])
            if apphelpers.testfile_registry[m].get("tool_build")}


@api_v1.route("/containers/<path:container>/tools", methods=["GET"])
def container_tools(container):
    """Container's tool registry: per token the newest registered output (None until built) with `stale` (source changed since), plus history (?history=1)."""
    children, e = _container_or_404(container)
    if e:
        return e
    out = {"tools": buildhelper.tool_registry(container, _declared_tools(container, children))}
    if request.args.get("history"):
        out["history"] = buildhelper.list_tools(container, limit=100)
    return ok(out)


@api_v1.route("/containers/<path:container>/tools/<int:tool_id>", methods=["PATCH"])
def container_tool(container, tool_id):
    """{label?, hidden?} on one registered tool output."""
    children, e = _container_or_404(container)
    if e:
        return e
    body = request.get_json(silent=True) or {}
    if body.get("label") is not None and not isinstance(body["label"], str):
        return err("bad_request", "label must be a string", 400)
    buildhelper.update_tool(tool_id, container, label=body.get("label"),
                            hidden=(bool(body["hidden"]) if "hidden" in body else None))
    return ok({"tools": buildhelper.tool_registry(container, _declared_tools(container, children))})


@api_v1.route("/containers/<path:container>/tool-refs", methods=["GET", "PUT", "DELETE"])
def container_tool_refs(container):
    """Tool tokens this container borrows from a project peer instead of building (projecthelper.container_tool_ref).
    PUT {"token", "owner"}: bind {token} to the owner's tool registry; both containers must share a project, and this container must not build the token itself.
    DELETE ?token=: stop borrowing it. Response: {"refs": [{token, owner, shared, latest}]}
    """
    children, e = _container_or_404(container)
    if e:
        return e
    try:
        if request.method == "PUT":
            body = request.get_json(silent=True) or {}
            token = str(body.get("token") or "").strip().strip("{}")
            owner = str(body.get("owner") or "").strip()
            owner_children, oe = _container_or_404(owner)
            if oe:
                return oe
            if token in _declared_tools(container, children):
                return err("bad_request", f"{container} builds {{{token}}} itself; "
                                          f"it can't also borrow it", 400)
            if (token not in _declared_tools(owner, owner_children)
                    and not buildhelper.list_tools(owner, name=token, limit=1)):
                return err("not_found", f"{owner} has no tool output {{{token}}}", 404)
            projecthelper.set_tool_ref(container, token, owner)
        elif request.method == "DELETE":
            projecthelper.remove_tool_ref(container, request.args.get("token"))
    except projecthelper.ProjectError as ex:
        return err("bad_request", str(ex), 400)
    refs = []
    for token, owner in sorted(projecthelper.tool_refs(container).items()):
        got = buildhelper.list_tools(owner, name=token, limit=1)
        refs.append({"token": token, "owner": owner,
                     "shared": projecthelper.may_borrow(container, owner, token=token),
                     "latest": got[0] if got else None})
    return ok({"container": container, "refs": refs})


# ---------------------------------------------------------------- staleness

MAX_STATUS_IDS = 100


def _object_status(oid):
    """One "kind:id" -> status dict (buildhelper.build_status / tool_status / system_status)."""
    kind, _, ref = oid.partition(":")
    if kind == "system" and ref:
        return {"kind": "system", "command": ref, **buildhelper.system_status(ref)}
    if kind in ("build", "tool") and ref.isdigit():
        if kind == "build":
            b = buildhelper.get_build(int(ref))
            if b:
                return {"kind": "build", "id": b["id"], "container": b["container"],
                        "output_key": b["output_key"], "label": b.get("label"),
                        "git_sha": b.get("git_sha"), "git_dirty": b.get("git_dirty"),
                        **buildhelper.build_status(b)}
        else:
            t = buildhelper.get_tool(int(ref))
            if t:
                return {"kind": "tool", "id": t["id"], "container": t["container"],
                        "token": t["name"], "label": t.get("label"), **buildhelper.tool_status(t)}
        return {"kind": kind, "state": "not_found", "why": f"no {kind} {ref}"}
    return {"kind": kind, "state": "bad_id",
            "why": "ids look like build:<id>, tool:<id> or system:<command>"}


@api_v1.route("/objects/status")
def objects_status():
    """Is each object still current? ?ids=build:125,tool:67,system:86box (at most 100).
    state: current | stale | missing | unknown (| not_found | bad_id), with "why". Judged on the answering host:
    a build is stale when its repo's HEAD moved, a tracked file with uncommitted changes was modified after it, or its
    output path now holds a different file; a tool output when a tool_sources file changed; a system command when it's not installed.
    """
    ids = [i.strip() for i in (request.args.get("ids") or "").split(",") if i.strip()]
    if not ids:
        return err("bad_request", "ids is required, e.g. ?ids=build:125,tool:67", 400)
    if len(ids) > MAX_STATUS_IDS:
        return err("bad_request", f"at most {MAX_STATUS_IDS} ids per call", 400)
    return ok({"host": clusterhelper.me(), "platform": buildhelper.host_platform(),
               "status": {i: _object_status(i) for i in ids}})


@api_v1.route("/containers/<path:container>/refs")
def container_refs(container):
    """Every pinned build (own and borrowed) and borrowed tool output of a container, each with its status. ?platform= picks the pin lane platform (default: this host)."""
    children, e = _container_or_404(container)
    if e:
        return e
    platform = request.args.get("platform") or buildhelper.host_platform()
    pins = []
    for lane, slots in buildhelper.lane_state(container, platform).items():
        for slot, st in slots.items():
            if not (st["pinned"] or st["revoked"]):
                continue
            b = st["build"] if st["pinned"] else None
            pins.append({"lane": lane, "slot": slot, "build_id": b["id"] if b else None,
                         "build_num": b["num"] if b else None, "build_ref": b["ref"] if b else None,
                         "owner": (b or {}).get("container"), "borrowed": st["borrowed"],
                         "revoked": st["revoked"],
                         **(buildhelper.build_status(b) if b else
                            {"state": "unknown", "why": "borrowed pin ignored: no shared project"})})
    tools = []
    for token, owner in sorted(projecthelper.tool_refs(container).items()):
        got = buildhelper.list_tools(owner, name=token, limit=1)
        shared = projecthelper.may_borrow(container, owner, token=token)
        tools.append({"token": token, "owner": owner, "shared": shared,
                      "tool_id": got[0]["id"] if got else None,
                      **(buildhelper.tool_status(got[0]) if got and shared else
                         {"state": "unknown" if got else "missing",
                          "why": ("no shared project with " + owner) if got
                          else f"{owner} has not built {{{token}}} yet"})})
    return ok({"container": container, "platform": platform, "host": clusterhelper.me(),
               "pins": pins, "tool_refs": tools})


# ---------------------------------------------------------------- compose (the archived /cloneproj page, and /newproj)

def _composition(container):
    """(graph, error response) for a source container (composehelper.composition)."""
    children, e = _container_or_404(container)
    if e:
        return None, e
    _, dirpath = _container_dir(container)
    if not dirpath:
        return None, err("not_found", f"{container} has no directory on disk", 404)
    _, mod_to_slug = _slug_maps()
    return composehelper.composition(container, dirpath, children, mod_to_slug), None


@api_v1.route("/containers/<path:container>/composition")
def container_composition(container):
    """The container as a graph for the compose page: nodes (vm, tool, list, setting, binary) and edges dependency -> dependent
    (kind tok | boot | hw | set | bin). Binaries and pins carry ref (pin | src | other | sys) and, for pins, build status.
    """
    graph, e = _composition(container)
    return e or ok(graph)


def _compose_plan(body):
    source = str(body.get("source") or "").strip()
    if not source:
        return None, None, err("bad_request", "source is required", 400)
    graph, e = _composition(source)
    if e:
        return None, None, e
    return graph, composehelper.plan(graph, body, _known_containers()), None


@api_v1.route("/compose/preview", methods=["POST"])
def compose_preview():
    """What composing a new container would do; writes nothing.
    Body: {source, target: {name}, items: [node id], own_tools?: [tool node id], seed_off?: [vm node id],
           project?: {id} | {new: name} | null}
    Response: {target, copied, pulled, borrowed_tools, referenced, files, rewrites, kept, parent, pins, tool_refs, binaries, checks, ok}
    """
    graph, p, e = _compose_plan(request.get_json(silent=True) or {})
    return e or ok(composehelper.public(p))


@api_v1.route("/compose", methods=["POST"])
def compose():
    """Create the container compose/preview describes (same body). 201 with the new container id and links; 400 with the blocking checks."""
    body = request.get_json(silent=True) or {}
    graph, p, e = _compose_plan(body)
    if e:
        return e
    if not p["ok"]:
        return err("bad_request", "; ".join(c["text"] for c in p["checks"] if c["level"] == "error"), 400)
    try:
        out = composehelper.apply(p, graph["container"], lambda: test_runner.reload_tests())
    except composehelper.ComposeError as ex:
        return err("compose_failed", str(ex), 500)
    tid = out["container"]
    new_dir = os.path.abspath(out["dir"])
    with apphelpers.registry_lock:
        loaded = sorted(m for m, i in apphelpers.testfile_registry.items()
                        if testid.container_id(i.get("id"), i.get("system")) == tid)
    out["loaded"] = len(loaded)
    out["failed_loads"] = [f for f in test_runner.failed_loads
                           if os.path.abspath(os.path.join(testsrcpaths.SOURCEDIR,
                                                           *f["module"].split(".")[:-1])) == new_dir]
    return ok(out, status=201, links={"container": f"/test/{tid}",
                                      "refs": f"/api/v1/containers/{tid}/refs"})


# ---------------------------------------------------------------- patterns and the /newproj page

_patterns_cache = {}  # "facts" -> (registry key, fact rows, {dir: PARENT})


def _pattern_facts():
    """(fact rows, parents) of the live registry for patterns.py. The rows are cached until a testlist is added,
    removed or reloaded; each call refreshes their status from the newest results."""
    test_runner.reload_tests()
    with apphelpers.registry_lock:
        reg = {m: dict(i) for m, i in apphelpers.testfile_registry.items()}
    key = (test_runner._last_load[0] if test_runner._last_load else None, frozenset(reg))
    hit = _patterns_cache.get("facts")
    if not (hit and hit[0] == key and key[0] is not None):
        _, mod_to_slug = _slug_maps()
        rows, parents = [], {}
        for m, info in reg.items():
            fp = info.get("__full_path__")
            if not fp or not os.path.exists(fp):
                continue
            try:
                cfg = _extract_config(fp, shared=True)
            except Exception:
                continue
            d = os.path.dirname(os.path.abspath(fp))
            if d not in parents:
                try:
                    parents[d] = apphelpers.load_parent(d) or {}
                except Exception:
                    parents[d] = {}
            try:
                steps = stepplan.expand_steps(cfg, stepplan.load_plan(d), strict=False)[0]
            except Exception:
                steps = None
            rows.append({"id": mod_to_slug.get(m, m), "container_id": testid.container_id(info.get("id"), info.get("system")),
                         "container": info.get("id"), "arch": info.get("system"), "platform": info.get("platform"),
                         "function": next((t for t, mm in (info.get("types") or {}).items() if mm == m), ""),
                         "tags": info.get("tags") or [], "info": info, "config": cfg, "steps": steps, "dir": d,
                         "generated": bool(composehelper._generated_by(fp)),
                         "literal": composehelper._literal(fp) is not None})
        hit = _patterns_cache["facts"] = (key, patterns.facts(rows, parents), parents)
    status = {}
    try:
        for r in db.get_latest_namedteststatus():
            status[(r["testparentname"], r["types"])] = r["status"]
    except dbhelper.sqlite3.OperationalError:
        pass                                    # a runner with no results yet has no result table
    for f in hit[1]:
        f["status"] = status.get((f["container"], f["function"]), "")
    return hit[1], hit[2]


def _csv_arg(name):
    return [x.strip() for x in (request.args.get(name) or "").split(",") if x.strip()]


@api_v1.route("/patterns")
def patterns_overview():
    """Start here to plan a new project. What the registered testlists are made of, counted: testlists per arch
    with the platforms and emulators in use, the code roles a project can have, the needs a guest can have, and
    the known project patterns, which are containers grouped by their parts. A part is a kind of testlist, the
    container page section it is listed in, or a mechanism such as vm_matrix. Next: /patterns/options."""
    fs, parents = _pattern_facts()
    out = patterns.overview(fs, parents)
    out["next"] = {"options": "/api/v1/patterns/options?arch=i386&platform=msdos&need=sound,cdrom&role=subject",
                   "targets": "/api/v1/patterns/targets?arch=i386&need=sound,cdrom&backend=86box",
                   "uses": "/api/v1/patterns/uses?arch=i386&backend=qemu&need=sound",
                   "census": "/api/v1/patterns/census?prefix=box_cfg.Sound",
                   "containers": "/api/v1/patterns/containers?size=complex",
                   "create": "POST /api/v1/newproj/preview, then POST /api/v1/newproj, then POST /api/v1/runs check_run"}
    return _ordered(out)


@api_v1.route("/patterns/options")
def patterns_options():
    """Which emulator fits a new project, and which testlists to start it from.
    ?arch=<archtype> is required; ?platform=<text> picks the stated rules that apply and puts examples of a
    like platform first; ?need=a,b from the needs of GET /patterns; ?role=<code role id>; ?backend=<chosen emulator>;
    ?near=<target test id> lists starters from that unit's container first, since copies from two containers that
    share a file layout collide.
    backends: every emulator in use on that arch, fitting ones first. Per need, by is rule when a stated rule
    names the emulator, count when testlists use it, none otherwise; tests and passing are the counts.
    fits is false when a need is none or a rule leaves the emulator out, and why says which.
    Each backend's examples are testlists that start it, the ones using most of the asked needs first; with
    ?role, role_examples are testlists of that role's kind, the starter choices of POST /newproj. The boot units
    to launch are in /patterns/targets; the testlists behind a count are in /patterns/uses."""
    arch = (request.args.get("arch") or "").strip()
    if not arch:
        fs, parents = _pattern_facts()
        return err("bad_request", "?arch= is required", 400, archs=sorted(patterns.overview(fs, parents)["archs"]))
    fs, _ = _pattern_facts()
    needs = _csv_arg("need")
    unknown = [n for n in needs if n not in patterns.table()["needs"]]
    if unknown:
        return err("bad_request", f"unknown need: {', '.join(unknown)}", 400, needs=sorted(patterns.table()["needs"]))
    out = patterns.options(fs, arch, (request.args.get("platform") or "").strip(), needs)
    role_id = (request.args.get("role") or "").strip()
    if role_id:
        if not patterns.role(role_id):
            return err("bad_request", f"unknown role: {role_id}", 400, roles=[r["id"] for r in patterns.table()["roles"]])
        out["role"] = role_id
        near = next((f["container_id"] for f in fs if f["id"] == (request.args.get("near") or "").strip()), "")
        out["role_examples"] = patterns.role_examples(fs, role_id, arch, (request.args.get("backend") or "").strip(), needs,
                                                      (request.args.get("platform") or "").strip(), container=near)
    return _ordered(out)


@api_v1.route("/patterns/targets")
def patterns_targets():
    """What the new project's launch testlist can start, the same rows xp5-studio reads from /vms.
    ?arch= is required; ?need=a,b puts units using most of them first; ?backend=a,b keeps those emulators.
    units: VM configs and testlists that start an emulator, with machine, status, health and the needs they use.
    Pass a unit's test as target {test} to POST /newproj; a testlist is cut down to its launch steps, a VM
    config is copied as it is. templates: each emulator's VM_TEMPLATE with its fields, for target
    {template: backend, values: {field key: value}} when nothing boots that machine yet."""
    arch = (request.args.get("arch") or "").strip()
    if not arch:
        return err("bad_request", "?arch= is required", 400)
    fs, _ = _pattern_facts()
    needs, backends = _csv_arg("need"), _csv_arg("backend")
    units = patterns.targets(fs, _vm_rows(), arch, needs, backends)
    in_use = {b for f in fs if patterns._same_arch(f, arch) for b in f["backends"]}
    tpls = [vmtemplates.summary(t) for b, t in sorted(vmtemplates.registered().items())
            if (b in backends if backends else (b in in_use or not in_use))]
    return _ordered({"asked": {"arch": arch, "need": needs, "backend": backends},
                     "units": units, "templates": tpls})


@api_v1.route("/patterns/uses")
def patterns_uses():
    """The testlists behind one count of /patterns/options: ?arch= and ?backend= are required, host for none;
    ?need= keeps those using that need."""
    arch, backend = (request.args.get("arch") or "").strip(), (request.args.get("backend") or "").strip()
    if not arch or not backend:
        return err("bad_request", "?arch= and ?backend= are required", 400)
    fs, _ = _pattern_facts()
    need = (request.args.get("need") or "").strip()
    rows = patterns.uses(fs, arch, backend, need)
    return _ordered({"asked": {"arch": arch, "backend": backend, "need": need}, "count": len(rows), "tests": rows})


@api_v1.route("/patterns/census")
def patterns_census():
    """Which testlists set what: one row per path in use, with tests, containers, passing, the five most used
    values and example tests. A path is a CONFIG key path such as box_cfg.Sound.sndcard, step.<action>.<param>
    with {tokens} expanded, use.<template> or tag.<tag>. ?prefix= keeps paths starting with it, ?min=N keeps
    paths used in N containers or more, ?limit=N rows, default 60. Rows used by most containers come first."""
    fs, _ = _pattern_facts()
    try:
        rows = patterns.census(fs, request.args.get("prefix") or "", int(request.args.get("min") or 1),
                               int(request.args.get("limit") or 60))
    except ValueError:
        return err("bad_request", "min and limit are numbers", 400)
    return _ordered({"prefix": request.args.get("prefix") or "", "count": len(rows), "paths": rows})


@api_v1.route("/patterns/containers")
def patterns_containers():
    """One row per container: tests, passing, kinds, backends, PARENT switches, parts and size.
    size is simple for plain tests on one emulator, complex for four parts or more, mixed for the rest.
    ?size=simple|mixed|complex, ?part=a,b keeps containers holding every listed part, ?q=<words> in id or platform."""
    fs, parents = _pattern_facts()
    size, parts, q = (request.args.get("size") or "").strip(), _csv_arg("part"), (request.args.get("q") or "").lower().split()
    rows = [c for c in patterns.shapes(fs, parents)
            if (not size or c["size"] == size) and all(p in c["parts"] for p in parts)
            and all(w in (c["container_id"] + " " + str(c["platform"])).lower() for w in q)]
    return _ordered({"count": len(rows), "containers": rows})


def _newproj_plan(body):
    fs, _ = _pattern_facts()
    by_test = {f["id"]: f for f in fs}

    def graph_of(container):
        graph, e = _composition(container)
        return None if e else graph

    return newproj.plan(body, graph_of, lambda t: (by_test.get(t) or {}).get("container_id"),
                        lambda t: (by_test.get(t) or {}).get("kind"), _known_containers())


@api_v1.route("/newproj/preview", methods=["POST"])
def newproj_preview():
    """What creating a new project would do; writes nothing.
    Body: {name, archtype, platform: the home page section, description?, project?: {id} | {new: name},
           target?: {test: unit of GET /patterns/targets, machine?} | {template: backend, values?},
           role?: code role id of GET /patterns, starter?: a role example of GET /patterns/options?role=,
           source?: {git: token of POST /git/inspect} | {empty: true} | {path},
           examples?: [test id copied whole]}
    Response: {target, launch, starter, src_dir, sources, role, parent, files, rewrites, kept, pins, tool_refs,
    binaries, checks, ok}. launch is the mock launch testlist: its test id, where it is cut from and its steps.
    Emulator builds and tool outputs stay with their owner and are borrowed, which needs a shared project."""
    p = composehelper.public(_newproj_plan(request.get_json(silent=True) or {}))
    p["files"] = [{k: v for k, v in f.items() if k != "text"} for f in p["files"]]
    return ok(p)


@api_v1.route("/newproj", methods=["POST"])
def newproj_create():
    """Create the project newproj/preview describes, same body. 201 with the new container id, the test ids
    that loaded, launch and check_run: the POST /api/v1/runs body that starts the launch testlist, to see the
    emulator come up before the project is handed over. 400 with the blocking checks."""
    p = _newproj_plan(request.get_json(silent=True) or {})
    if not p["ok"]:
        return err("bad_request", "; ".join(c["text"] for c in p["checks"] if c["level"] == "error"), 400,
                   checks=p["checks"])
    try:
        out = newproj.apply(p, lambda: test_runner.reload_tests())
    except composehelper.ComposeError as ex:
        return err("compose_failed", str(ex), 500)
    tid = out["container"]
    new_dir = os.path.abspath(out["dir"])
    _, mod_to_slug = _slug_maps()
    with apphelpers.registry_lock:
        out["tests"] = sorted(mod_to_slug.get(m, m) for m, i in apphelpers.testfile_registry.items()
                              if testid.container_id(i.get("id"), i.get("system")) == tid)
    out["failed_loads"] = [f for f in test_runner.failed_loads
                           if os.path.abspath(os.path.join(testsrcpaths.SOURCEDIR, *f["module"].split(".")[:-1])) == new_dir]
    out["launch"], out["starter"] = p["launch"], p["starter"]
    out["check_run"] = None
    if p["launch"] and p["launch"]["test"] in out["tests"]:
        out["check_run"] = {"test": p["launch"]["test"], **({"cell": p["launch"]["cell"]} if p["launch"]["cell"] else {})}
    return ok(out, status=201, links={"container": f"/test/{tid}", "refs": f"/api/v1/containers/{tid}/refs",
                                      "run": "POST /api/v1/runs with check_run"})


# ---------------------------------------------------------------- container registry + projects

def _known_containers():
    """Container ids of every loaded testlist's parent."""
    _ensure_registry()
    with apphelpers.registry_lock:
        return {testid.container_id(i.get("id"), i.get("system"))
                for i in apphelpers.testfile_registry.values()}


@api_v1.route("/containers/scan", methods=["POST"])
def containers_scan():
    """Find container directories under sourcedir (a dir holding __testparent__.py) and register them; reload_tests() reads only registered dirs.
    Copy or git-clone a container dir into sourcedir, then scan. A registered dir that's gone is dropped.
    Response: {added: [{dir, container, error}], removed: [{dir, container}], kept: n, errors: [...],
               orphans: [dirs with __testlist__*.py but no __testparent__.py], took_ms}
    """
    try:
        summary = projecthelper.scan()
    except projecthelper.ProjectError as ex:
        return err("bad_request", str(ex), 400)
    test_runner.reload_tests()
    summary["failed_loads"] = len(test_runner.failed_loads)
    return ok(summary)


@api_v1.route("/git/inspect", methods=["POST"])
def git_inspect():
    """Stage a no-checkout clone of a git URL and report what adding it would cost. Writes nothing under sourcedir.
    Body: {url, name?, depth?: 1 (default) | 0 for full history}
    Response: {token, url, name, dest, dest_exists, download_bytes, file_count, tree_bytes, branch, commit, depth, has_testparent, took_ms}
    """
    body = request.get_json(silent=True) or {}
    try:
        depth = int(body.get("depth", 1) or 0)
        return ok(githelper.inspect(body.get("url"), depth, body.get("name")), status=201)
    except (githelper.GitError, ValueError) as ex:
        return err("bad_request", str(ex), 400)


@api_v1.route("/git/clone", methods=["POST"])
def git_clone():
    """Finish a /git/inspect: check the staged clone out into sourcedir/<name>, then scan for the new container.
    Body: {token, name}. Response: {dest, name, scan: containers/scan summary}
    """
    body = request.get_json(silent=True) or {}
    try:
        out = githelper.clone(body.get("token"), (body.get("name") or "").strip())
    except githelper.GitError as ex:
        return err("bad_request", str(ex), 400)
    try:
        out["scan"] = projecthelper.scan()
    except projecthelper.ProjectError as ex:
        out["scan"] = {"error": str(ex)}
    test_runner.reload_tests()
    return ok(out, status=201)


@api_v1.route("/git/stage/<token>", methods=["DELETE"])
def git_discard(token):
    """Drop a staged clone."""
    try:
        githelper.discard(token)
    except githelper.GitError as ex:
        return err("bad_request", str(ex), 400)
    return ok({"discarded": token})


@api_v1.route("/containers/registry")
def containers_registry():
    """Registered container directories (empty until the first reload seeds them or a scan runs)."""
    return ok({"containers": projecthelper.list_registered()})


def _bad_members(names):
    known = _known_containers()
    return sorted(n for n in names if n not in known)


@api_v1.route("/projects", methods=["GET", "POST"])
def projects():
    """GET: every project with its member containers. POST {name, description?, members?: [container id]}: create one.
    Members share registered objects: borrowed A/B pins (PUT /containers/<c>/ab with a peer's build id) and tool refs (PUT /containers/<c>/tool-refs).
    """
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        members = body.get("members") or []
        if not isinstance(members, list):
            return err("bad_request", "members must be a list of container ids", 400)
        bad = _bad_members(members)
        if bad:
            return err("not_found", f"unknown container(s): {', '.join(bad)}", 404)
        try:
            p = projecthelper.create_project(body.get("name"), body.get("description"), members)
        except projecthelper.ProjectError as ex:
            return err("bad_request", str(ex), 400)
        return ok({"project": p}, status=201, links={"self": f"/api/v1/projects/{p['id']}"})
    return ok({"projects": projecthelper.list_projects()})


@api_v1.route("/projects/<int:pid>", methods=["GET", "PATCH", "DELETE"])
def project(pid):
    """GET one project; PATCH {name?, description?}; DELETE drops it (borrowed pins and tool refs between its members stop resolving)."""
    p = projecthelper.get_project(pid)
    if not p:
        return err("not_found", f"no project {pid}", 404)
    try:
        if request.method == "PATCH":
            body = request.get_json(silent=True) or {}
            p = projecthelper.update_project(pid, name=body.get("name"),
                                             description=body.get("description"))
        elif request.method == "DELETE":
            projecthelper.delete_project(pid)
            return ok({"deleted": pid})
    except projecthelper.ProjectError as ex:
        return err("bad_request", str(ex), 400)
    return ok({"project": p})


@api_v1.route("/projects/<int:pid>/members", methods=["PUT"])
def project_members(pid):
    """{add?: [container id], remove?: [container id]}"""
    if not projecthelper.get_project(pid):
        return err("not_found", f"no project {pid}", 404)
    body = request.get_json(silent=True) or {}
    add, remove = body.get("add") or [], body.get("remove") or []
    if not isinstance(add, list) or not isinstance(remove, list):
        return err("bad_request", "add and remove must be lists of container ids", 400)
    bad = _bad_members(add)
    if bad:
        return err("not_found", f"unknown container(s): {', '.join(bad)}", 404)
    return ok({"project": projecthelper.set_members(pid, add=add, remove=remove)})


@api_v1.route("/containers/<path:container>/projects")
def container_projects(container):
    """Projects the container belongs to, and the peers it can borrow builds and tool outputs from."""
    children, e = _container_or_404(container)
    if e:
        return e
    ps = projecthelper.projects_of(container)
    peers = sorted({m for p in ps for m in p["members"]} - {container})
    return ok({"container": container, "projects": ps, "peers": peers})


def _vm_brief(entry, mod_by_path=None, latest_by_mod=None):
    """VM config entry for the API: no raw CONFIG, plus test id, seed state, newest status. latest_by_mod = db.get_latest_by_cell_many result, else one query per entry."""
    cfg = entry["config"]
    seed = vmconfig.resolve(cfg.get("vm_seed"), cfg) if cfg.get("vm_seed") else None
    nvr = os.path.join(seed, "nvr") if seed else None
    mod = (mod_by_path or {}).get(os.path.abspath(entry["file"]))
    if not mod:
        latest = None
    elif latest_by_mod is not None:
        latest = latest_by_mod.get(mod, {}).get("")
    else:
        latest = db.get_latest_by_cell(mod).get("")
    return {
        "vm_id": entry["vm_id"], "function": entry["function"],
        "test": _slug(mod) if mod else None, "module": mod,
        "file": entry["file"], "container_dir": entry.get("container_dir"),
        "tags": entry["tags"], "vm_meta": entry["vm_meta"], "box_cfg": entry["box_cfg"],
        "boot_steps": entry["boot_steps"],
        "boot_waits": _boot_waits(vmconfig.boot_steps(cfg)),
        "hw": vmconfig.hw_facts(entry),
        "vm_seed": seed,
        "seed_files": (sorted(os.listdir(nvr)) if nvr and os.path.isdir(nvr) else []),
        "latest": latest,
    }


def _boot_waits(steps):
    """What a VM config's boot unit waits for on screen, in order: the text a consumer must leave visible.
    A consumer whose boot floppy clears the screen or prints over these before the wait sees them fails in the boot unit."""
    out = []
    for st in steps or []:
        if dispatchhelper.canonical(st.get("action")) not in ("screen.find_text", "vice.find_text"):
            continue
        prm = st.get("param") or {}
        out.append({"id": st.get("id"), "title": st.get("title"), "successphrase": prm.get("successphrase"),
                    "failphrase": prm.get("failphrase"), "required": bool(prm.get("require_success", True))})
    return out


def _mods_by_path():
    with apphelpers.registry_lock:
        return {os.path.abspath(m["__full_path__"]): mod
                for mod, m in apphelpers.testfile_registry.items() if m.get("__full_path__")}


def _vm_filter_args():
    """where / tags_all / tags_any from query args: ?where=key=value (repeat; a,b = any of), ?tag=t (all of), ?any=t (any of)."""
    where = {}
    for w in request.args.getlist("where"):
        if "=" not in w:
            raise ValueError(f"where {w!r} is not key=value")
        k, v = w.split("=", 1)
        where[k.strip()] = [x for x in v.split(",")] if "," in v else v
    return where, request.args.getlist("tag"), request.args.getlist("any")


@api_v1.route("/vmconfigs", methods=["GET"])
def vmconfigs_query():
    """Registered VM configs matching a filter across containers (?container=<id> narrows). See _vm_filter_args."""
    _ensure_registry()
    try:
        where, tags_all, tags_any = _vm_filter_args()
    except ValueError as e:
        return err("bad_request", str(e), 400)
    cdir = None
    if request.args.get("container"):
        children, cdir = _container_dir(request.args["container"])
        if children is None:
            return err("not_found", f"Unknown container: {request.args['container']}", 404)
    mods = _mods_by_path()
    entries, errors = vmconfig.query(where, tags_all, tags_any, container_dir=cdir,
                                     dirs=sorted({os.path.dirname(p) for p in mods}))
    return ok({"vmconfigs": [_vm_brief(e, mods) for e in entries], "errors": errors,
               "filter": {"where": where, "tag": tags_all, "any": tags_any}})


# Step actions that start an emulator, and the backend each starts. GET /vms lists one VM per such step.
VM_START_ACTIONS = {a: b for a, (b, _keys) in vminputs.STEPS.items()}
# Start-step params that name a disk, ROM or config file, listed as the VM's media.
VM_MEDIA_KEYS = ("vm_path", "vm_template", "floppy1_path", "floppy2_path", "hdd1_qcow_path", "hdd1_template",
                 "hdd2_path", "cdrom_path", "cdrom2_path", "bios_path", "kernel_path", "rom", "boot_disk",
                 "config_path", "disk_image_path", "iso_path", "elf_path", "dvd_path", "hdd_path", "binary",
                 "script_path", "disk8_path", "disk9_path", "tape_path", "autostart_path", "disk1_path", "disk2_path")
VM_HEALTH_TTL = 60.0   # seconds a row's health is reused: files on the share change without a registry reload
_vms_cache = {}   # "all" -> registry key and rows


def _vm_machine(backend, prm, box_cfg=None, cfg=None):
    """One line naming the emulated machine: board or arch, CPU, memory. Tokens resolve against cfg; a value
    still holding an unresolved token is left out."""
    def val(v):
        v = str(v)
        if "{" in v and cfg is not None:
            v = str(vmconfig.resolve(v, cfg))
        return None if "{" in v or v in ("None", "") else v
    if box_cfg:
        m = box_cfg.get("Machine") or {}
        mem = m.get("mem_size")
        return " ".join(x for x in (m.get("machine"), m.get("cpu_family"),
                                    f"{int(mem) // 1024} MB" if str(mem or "").isdigit() and int(mem) >= 1024
                                    else (f"{mem} KB" if mem else None)) if x)
    if backend == "qemu":
        vals = (prm.get("cpuarch"), prm.get("machine"), prm.get("cpu"), prm.get("memory"))
    else:
        vals = (prm.get("machine"), prm.get("memory"))
    return " ".join(x for x in (val(v) for v in vals if v) if x)


def _box86_dir_health(vm_dir, box_cfg):
    """Health of a testlist's own 86Box VM dir: the images its 86box.cfg names."""
    problems = []
    for sec, kv in (box_cfg or {}).items():
        for k, v in kv.items():
            if not isinstance(v, str) or not v or not k.endswith(("_fn", "_image_path")):
                continue
            p = v[len("wp://"):] if v.startswith("wp://") else v
            p = p if os.path.isabs(p) else os.path.join(vm_dir, p)
            if not os.path.isfile(p):
                problems.append(f"86box.cfg [{sec}] {k}: {p} is missing")
    return {"state": "broken" if problems else "ok", "problems": problems, "notes": []}


def _vm_rows():
    """Every VM the registered testlists define: each 86Box VM config testlist, each emulator start step of the
    other testlists, templates expanded, and each non-86Box node of a project file a testlist opens. Every row
    carries health, and xfer_id when /vmxfer can serve it. Cached until a testlist, parent or plan changes, and
    for VM_HEALTH_TTL at most."""
    test_runner.reload_tests()
    with apphelpers.registry_lock:
        reg = {m: dict(i) for m, i in apphelpers.testfile_registry.items()}
    key = (test_runner._last_load[0] if test_runner._last_load else None, frozenset(reg))
    hit = _vms_cache.get("all")
    if hit and hit[0] == key and key[0] is not None:
        if time.time() - _vms_cache.get("at", 0) >= VM_HEALTH_TTL:
            _vm_recheck(hit[1])
        return hit[1]
    _, mod_to_slug = _slug_maps()
    by_path = {os.path.abspath(i["__full_path__"]): m for m, i in reg.items() if i.get("__full_path__")}

    def base(mod):
        info = reg[mod]
        return {"container_id": testid.container_id(info.get("id"), info.get("system")),
                "container": info.get("id"), "system": info.get("system"), "platform": info.get("platform"),
                "test": mod_to_slug.get(mod, mod), "module": mod, "tags": info.get("tags") or []}

    rows, done = [], set()
    entries, _errors = vmconfig.query(dirs=sorted({os.path.dirname(p) for p in by_path}))
    for e in entries:
        path = os.path.abspath(e["file"])
        mod = by_path.get(path)
        if not mod:
            continue
        done.add(path)
        media = []
        for sec in (e.get("box_cfg") or {}).values():
            for k, v in sec.items():
                if isinstance(v, str) and (k.endswith("_fn") or k.endswith("_image_path")) and v:
                    media.append(v)
        h = vmpackage.vm_config_health(path)
        rows.append(dict(base(mod), **vmpackage.vm_config_contents(path), name=e["vm_id"], backend="86box", kind="vm config",
                         _xid=vmpackage.xfer_id(mod), _recheck=lambda path=path: vmpackage.vm_config_health(path),
                         xfer_id=vmpackage.xfer_id(mod) if h["state"] != "broken" else None,
                         function=e["function"], instance=None,
                         machine=_vm_machine("86box", {}, e.get("box_cfg")), media=media, health=h, inputs=[],
                         box_cfg=e.get("box_cfg"), vm_meta=e.get("vm_meta")))
    projects = {}                                   # project file: module and CONFIG of the first testlist naming it
    for path, mod in sorted(by_path.items()):
        if path in done or not os.path.exists(path):
            continue
        try:
            cfg = _extract_config(path, shared=True)
        except Exception:
            continue
        for ref in vminputs.project_refs(cfg):
            projects.setdefault(ref, (mod, cfg))
        info = reg[mod]
        own = [t for t, m in (info.get("types") or {}).items() if m == mod]
        func = cfg.get("function") or (own[0] if own else mod.rsplit(".", 1)[-1])
        try:
            steps = stepplan.expand_steps(cfg, plan=stepplan.load_plan(os.path.dirname(path)), strict=False)[0]
        except Exception:
            steps = cfg.get("steps") or []
        starts = [(i, st) for i, st in enumerate(steps)
                  if isinstance(st, dict) and dispatchhelper.canonical(st.get("action")) in VM_START_ACTIONS]
        for idx, st in starts:
            prm = st.get("param") or {}
            inst = prm.get("name")
            media = []
            for k in VM_MEDIA_KEYS:
                v = prm.get(k)
                if isinstance(v, str) and v:
                    media.append(vmconfig.resolve(v, cfg) if "{" in v else v)
            backend = VM_START_ACTIONS[dispatchhelper.canonical(st["action"])]
            ins = vminputs.inputs(st["action"], prm, cfg)
            earlier = vminputs.earlier_steps(steps, idx, cfg)
            h = vminputs.health(ins, earlier)
            recheck = lambda ins=ins, earlier=earlier: vminputs.health(ins, earlier)
            box_cfg, xid, package = None, None, None
            name = func if len(starts) == 1 or not inst else f"{func}/{inst}"
            if backend == "86box":
                for d in media[:2]:
                    f = d if str(d).endswith(".cfg") else os.path.join(str(d), "86box.cfg")
                    if os.path.isfile(f):
                        try:
                            box_cfg = vmconfig.parse_86box_cfg(f)
                        except (OSError, ValueError):
                            box_cfg = None
                        if box_cfg is not None:
                            h = vminputs.merge_health(h, _box86_dir_health(os.path.dirname(f), box_cfg))
                            recheck = (lambda ins=ins, earlier=earlier, d=os.path.dirname(f), bc=box_cfg:
                                       vminputs.merge_health(vminputs.health(ins, earlier), _box86_dir_health(d, bc)))
                        break
                if box_cfg is None:
                    h = vminputs.merge_health(h, {"state": "warn", "problems": [],
                                                  "notes": ["no VM dir with an 86box.cfg yet: run the testlist once"]})
                xid = vmpackage.xfer_id(mod, inst) if box_cfg and h["state"] != "broken" else None
                if box_cfg is None:
                    recheck = None                  # a VM dir that appears is seen at the next registry load
            elif not any(e["kind"] in ("in", "dir") and not os.path.exists(e["path"]) for e in ins):
                media_map = vminputs.Media()
                try:
                    node = vminputs.node(st["action"], prm, cfg, ins, media_map)
                except Exception as e:      # a start step the node builder cannot read still downloads as files
                    node = None
                    h = vminputs.merge_health(h, {"state": "ok", "problems": [], "notes": [f"no studio node: {e}"]})
                for e in ins:
                    if e["kind"] == "in" and os.path.isfile(e["path"]):
                        media_map.add(e["path"])
                xid = vmpackage.xfer_id(mod, inst or str(idx))
                package = {"node": node, "files": media_map.files,
                           "start": {"action": st["action"], "param": prm}}
            rows.append(dict(base(mod), name=name, backend=backend, kind="testlist", function=func,
                             _recheck=recheck, _xid=xid if xid else None, xfer_id=xid, instance=inst, machine=_vm_machine(backend, prm, box_cfg, cfg),
                             media=media, health=h, inputs=ins, box_cfg=box_cfg, vm_meta=None,
                             studio=backend in vminputs.STUDIO_BACKENDS, _package=package))
    def proj_tag(ref, mod):
        """Where a project file lives, by the first folder under the container that is not GIT_SRC_DIR."""
        cdir = os.path.dirname(_vms_cache_paths.get(mod, ""))
        rel = os.path.relpath(os.path.dirname(ref), cdir) if cdir else os.path.dirname(ref)
        parts = [x for x in rel.split(os.sep) if x not in ("GIT_SRC_DIR", "..", ".")]
        return parts[0] if parts else os.path.basename(os.path.dirname(ref))

    _vms_cache_paths = {m: p for p, m in by_path.items()}
    seen_proj = {}
    for ref, (mod, cfg) in projects.items():
        stem = os.path.basename(ref).split(".")[0]
        seen_proj.setdefault((base(mod)["container_id"], stem), []).append(ref)
    for ref, (mod, cfg) in sorted(projects.items()):
        b = base(mod)
        dup = len(seen_proj[(b["container_id"], os.path.basename(ref).split(".")[0])]) > 1
        tag = f"@{proj_tag(ref, mod)}" if dup else ""
        try:
            pns = vminputs.project_nodes(ref)
        except (OSError, ValueError) as e:
            rows.append(dict(b, name=os.path.basename(ref), backend="project", kind="project", function=cfg.get("function"),
                             xfer_id=None, instance=None, machine="", media=[ref], inputs=[],
                             health={"state": "broken", "problems": [f"project file {ref}: {e}"], "notes": []},
                             box_cfg=None, vm_meta=None, studio=False, _package=None))
            continue
        for pn in pns:
            h = vminputs.project_node_health(pn)
            media_map, xid, package = vminputs.Media(), None, None
            if h["state"] != "broken":
                node = vminputs.project_node(pn, media_map)
                xid = vmpackage.xfer_id(ref, pn["name"])
                package = {"node": node, "files": media_map.files, "start": {"project": ref, "node": pn["name"]}}
            rows.append(dict(b, name=f"{pn['project']}{tag}/{pn['name']}", backend=pn["backend"], kind="project node",
                             _recheck=lambda pn=pn: vminputs.project_node_health(pn), _xid=xid,
                             function=pn["title"], xfer_id=xid, instance=pn["name"], machine=pn["title"],
                             media=[p for _w, p in pn["files"]], project=ref, health=h,
                             inputs=[{"param": f"{w[0]}:{w[1]}", "path": p, "kind": "in"} for w, p in pn["files"]],
                             box_cfg=None, vm_meta=None, studio=pn["backend"] in vminputs.STUDIO_BACKENDS,
                             _package=package))
    for r in rows:
        r.setdefault("studio", r["backend"] in vminputs.STUDIO_BACKENDS)
        r.setdefault("_package", None)
    rows.sort(key=lambda r: (r["container_id"] or "", r["name"].lower()))
    _vms_cache["all"] = (key, rows)
    _vms_cache["at"] = time.time()
    _vms_cache["paths"] = {mod: path for path, mod in by_path.items()}
    return rows


def _vm_recheck(rows):
    """Health again from the files on the share, without rebuilding the rows: a disk that appeared or went away.
    A row turns downloadable again only when it was downloadable at build time; others wait for a registry load."""
    for r in rows:
        fn = r.get("_recheck")
        if fn is None:
            continue
        try:
            r["health"] = fn()
        except Exception as e:
            r["health"] = {"state": "broken", "problems": [f"health check failed: {e}"], "notes": []}
        r["xfer_id"] = r.get("_xid") if r["health"]["state"] != "broken" else None
    _vms_cache["at"] = time.time()


def _xfer_source(vid):
    """(row, VM folder) of a downloadable VM by its xfer_id. Raises KeyError or vmpackage.PackageError."""
    row = next((r for r in _vm_rows() if r.get("xfer_id") == vid), None)
    if row is None:
        raise KeyError(vid)
    return row, vmpackage.source_dir(row, _vms_cache["paths"][row["module"]])


def _xfer_call(fn):
    X = vmpackage.vmxfer()
    try:
        return fn()
    except KeyError as e:
        return jsonify({"error": f"no downloadable VM {e.args[0]!r}"}), 404
    except X.SourceChanged as e:
        return jsonify({"error": str(e)}), 409
    except (vmpackage.PackageError, X.XferError, OSError, ValueError) as e:
        return jsonify({"error": str(e)}), 400


# vmxfer's source protocol, so xp5-studio pulls a VM with vmxfer.pull(<api>/vmxfer, xfer_id, dest): the same
# resumable, block-checked transfer as from another studio. Replies are bare. Errors
# are {"error": text}, as vmxfer.Http reads them; 409 means the file changed, fetch the manifest again.
@api_v1.route("/vmxfer/info", methods=["GET"])
def vmxfer_info():
    import socket
    X = vmpackage.vmxfer()
    return jsonify({"host": socket.gethostname(), "version": X.VERSION, "block": X.BLOCK, "allow_push": False,
                    "incoming": None, "open": False})


@api_v1.route("/vmxfer/vms", methods=["GET"])
def vmxfer_vms():
    """The downloadable VMs of every backend: id, name, kind, backend, machine, container_id, test, health state.
    No sizes: see /vmxfer/vms/<id>."""
    _ensure_registry()
    import socket
    vms = [{"id": r["xfer_id"], "name": vmpackage.safe_name(r["name"]), "kind": r["kind"], "machine": r["machine"],
            "backend": r["backend"], "container_id": r["container_id"], "test": r["test"], "running": False,
            "health": r["health"]["state"]}
           for r in _vm_rows() if r.get("xfer_id")]
    return jsonify({"host": socket.gethostname(), "vms": vms})


@api_v1.route("/vmxfer/vms/<vid>", methods=["GET"])
def vmxfer_vm(vid):
    """One downloadable VM without hashing: name, files with path, size and role, size in bytes."""
    _ensure_registry()

    def go():
        row, d = _xfer_source(vid)
        files, size = vmpackage.files(d)
        return jsonify({"id": vid, "name": vmpackage.safe_name(row["name"]), "test": row["test"], "files": files,
                        "size": size})
    return _xfer_call(go)


@api_v1.route("/vmxfer/vms/<vid>/manifest", methods=["GET"])
def vmxfer_manifest(vid):
    """Every file of the VM with its block hashes. The first call on a large disk hashes it; later calls read the cache."""
    _ensure_registry()

    def go():
        row, d = _xfer_source(vid)
        return jsonify(vmpackage.manifest(vid, d, row["name"]))
    return _xfer_call(go)


@api_v1.route("/vmxfer/vms/<vid>/blocks", methods=["GET"])
def vmxfer_blocks(vid):
    """Raw bytes of blocks start .. start+count-1 of path, count 1 to 64, from the last manifest of this VM."""
    from flask import Response

    def go():
        count = int(request.args.get("count", 1))
        if not 1 <= count <= 64:
            raise ValueError("count is 1 to 64")
        data = vmpackage.blocks(vid, request.args["path"], int(request.args["start"]), count)
        return Response(data, mimetype="application/octet-stream")
    return _xfer_call(go)


@api_v1.route("/vms", methods=["GET"])
def vms_index():
    """Every emulator VM across containers and backends: 86Box VM config testlists, plus one row per emulator
    start step, such as qemu.start_emu, in the other testlists.
    ?q=<words>       all words in name, function, container, machine, backend, platform or tags
    ?container=<id>  only that container
    ?backend=a,b     86box, qemu, simh, vice, apple2, hatari, dosbox, basilisk, pcsx2, xemu, verilator, project
    ?health=a,b      ok, warn, broken
    ?fields=compact  without box_cfg and vm_meta
    Rows carry name, backend, kind, which is "vm config", "testlist", "project node" or "project", container_id,
    container, system, platform, test, function, instance, machine, media, tags, inputs, health, studio, and xfer_id
    on a VM that /vmxfer serves for download. A VM config with an installed.json in its media folder adds games,
    [{id, title}], and contents, its state line; ?q matches both.
    health: {state, problems, notes}. ok = every input file is on the share; warn = an input an earlier step makes is
    not there yet, or a binary is not built; broken = an input nothing makes is missing, or holds an unresolved token.
    inputs: [{param, path, kind}], kind in = must exist, dir = folder, out = the run makes it, bin = executable.
    studio: xp5-studio has a launcher for the backend; other backends download as their files.
    by_container counts rows per container, by_health rows per health state."""
    _ensure_registry()
    a = request.args
    q = (a.get("q") or "").strip().lower().split()
    container = (a.get("container") or "").strip()
    backends = {b.strip().lower() for b in (a.get("backend") or "").split(",") if b.strip()}
    states = {b.strip().lower() for b in (a.get("health") or "").split(",") if b.strip()}
    out = []
    for r in _vm_rows():
        if container and r["container_id"] != container:
            continue
        if backends and r["backend"] not in backends:
            continue
        if states and r["health"]["state"] not in states:
            continue
        if q:
            hay = " ".join(str(x) for x in (r["name"], r["function"], r["container"], r["container_id"],
                                             r["machine"], r["backend"], r["platform"], r["system"],
                                             " ".join(map(str, r["tags"])), r.get("contents") or "",
                                             " ".join(f"{g['id']} {g['title']}" for g in r.get("games") or []))).lower()
            if not all(w in hay for w in q):
                continue
        drop = ("box_cfg", "vm_meta") if a.get("fields") == "compact" else ()
        out.append({k: v for k, v in r.items() if k not in drop and not k.startswith("_")})
    counts, by_health = {}, {}
    for r in out:
        counts[r["container_id"]] = counts.get(r["container_id"], 0) + 1
        by_health[r["health"]["state"]] = by_health.get(r["health"]["state"], 0) + 1
    return ok({"vms": out, "count": len(out), "by_container": counts, "by_health": by_health,
               "backends": sorted(set(VM_START_ACTIONS.values()) | {"project"})})


@api_v1.route("/vmconfigs/import", methods=["GET"])
def vmconfigs_import():
    """{section: {key: value}} from a VM dir's 86box.cfg (?vm_dir=, under sourcedir) minus host/window entries."""
    vm_dir = request.args.get("vm_dir") or ""
    path = vm_dir if vm_dir.endswith(".cfg") else os.path.join(vm_dir, "86box.cfg")
    path = os.path.abspath(path)
    if not testsrcpaths.under_sourcedir(path):
        return err("bad_request", "vm_dir must be under sourcedir", 400)
    if not os.path.isfile(path):
        return err("not_found", f"no 86box.cfg at {path}", 404)
    nvr = os.path.join(os.path.dirname(path), "nvr")
    return ok({"cfg_path": path, "box_cfg": vmconfig.parse_86box_cfg(path),
               "nvr_files": sorted(os.listdir(nvr)) if os.path.isdir(nvr) else []})


@api_v1.route("/vmconfigs/<path:test_id>/seed", methods=["POST"])
def vmconfig_save_seed(test_id):
    """Copy a VM config's VM dir nvr/ into its vm_seed. Stop the VM first (86Box writes nvr/ on exit). Body {"from_dir"?} overrides the VM dir from the cfg/start step."""
    _vmconfigs_clear()
    full_path = _full_path_reloading(test_id)
    if not full_path:
        return err("not_found", f"Unknown test: {test_id}", 404)
    cfg = _extract_config(full_path) or {}
    if not cfg.get("vm_config"):
        return err("bad_request", f"{test_id} is not a VM config", 400)
    body = request.get_json(silent=True) or {}
    src = os.path.abspath(body.get("from_dir") or vmconfig.vm_dir_of(cfg) or "")
    seed = vmconfig.resolve(cfg.get("vm_seed") or "", cfg)
    if not seed or "{" in seed:
        return err("bad_request", f"vm_seed does not resolve: {seed!r}", 400)
    seed = os.path.abspath(seed)
    for p in (src, seed):
        if not testsrcpaths.under_sourcedir(p):
            return err("bad_request", f"{p} is not under sourcedir", 400)
    src_nvr = os.path.join(src, "nvr")
    if not os.path.isdir(src_nvr) or not os.listdir(src_nvr):
        return err("not_found", f"no nvr files in {src_nvr} (has the VM run and exited?)", 404)
    running = []
    try:
        import subprocess
        ps = subprocess.run(["pgrep", "-af", "--", f"-P {re.escape(src)}([[:space:]]|$)"],
                            capture_output=True, text=True, timeout=5)
        running = [l for l in ps.stdout.splitlines() if "pgrep" not in l]
    except Exception:
        pass
    if running and not body.get("force"):
        return err("conflict", "86Box is still running on that VM dir; it writes nvr/ when it "
                   "exits, so stop it first (or pass force: true)", 409)
    import shutil
    dst_nvr = os.path.join(seed, "nvr")
    if os.path.isdir(dst_nvr):
        shutil.rmtree(dst_nvr)
    os.makedirs(seed, exist_ok=True)
    shutil.copytree(src_nvr, dst_nvr)
    files = sorted(os.listdir(dst_nvr))
    return ok({"vm_id": cfg.get("vm_id"), "from": src_nvr, "seed": dst_nvr, "files": files})


@api_v1.route("/containers/<path:container>/vmconfigs", methods=["GET", "POST"])
def container_vmconfigs(container):
    """GET: container's VM configs and the tests running on them (vm_matrix cells with newest status). POST {backend, vm_id, function?, values?, from_vm_dir?, tags?, vm_meta?}: write a new VM config testlist from that backend's VM_TEMPLATE, see GET /vmtemplates."""
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is not None and not cdir:
        test_runner.reload_tests()
        children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container}", 404)
    if request.method == "POST":
        _vmconfigs_clear()
        return _create_vmconfig(container, cdir)
    # Reused until one of this container's .py files changes, it gets a new result, or the live hosts change.
    # Seed saves clear it.
    import containercache
    key = (container, containercache.stamp(container), tuple(sorted(clusterhelper.live_workers())))
    hit = _vmconfigs_cache.get(container)
    if hit and hit[0] == key and key[1] is not None:
        return ok(hit[1])
    payload = _vmconfigs_payload(cdir, children, container)
    _vmconfigs_cache[container] = (key, payload)
    return ok(payload)


_vmconfigs_cache = {}  # container -> (key, payload)


def _vmconfigs_clear():
    """Forget every VM configs payload and its file part; a seed save changes seed_files without a .py edit."""
    import containercache
    _vmconfigs_cache.clear()
    for cid in containercache.info():
        containercache.drop(cid, "vmconfigs.static")
        containercache.drop(cid, "vmgrid.static")


def _vmconfigs_static(cdir, children):
    """The part of the VM configs payload read from testlist files only: VM configs, consumers and their cells,
    run groups. A new result leaves it valid, so only the newest-status lookups run again."""
    entries, errors = vmconfig.scan(cdir)
    mods = _mods_by_path()
    registry = vmconfig.modifiers_of(cdir)
    wanted = {mods[os.path.abspath(e["file"])] for e in entries.values()
              if os.path.abspath(e["file"]) in mods}
    wanted |= {m for m in children if (apphelpers.testfile_registry.get(m) or {}).get("vm_matrix")}
    try:
        groups = apphelpers.run_groups(apphelpers.load_parent(cdir))
    except apphelpers.ParentError:
        groups = {}
    consumers = []
    for mod in sorted(children):
        meta = apphelpers.testfile_registry.get(mod) or {}
        if not meta.get("vm_matrix") or not meta.get("__full_path__"):
            continue
        cfg = _extract_config(meta["__full_path__"]) or {}
        group = {"run_group": meta.get("run_group", ""), "watched": bool(meta.get("watched"))}
        try:
            ids = [c for c, _ in vmconfig.cells(cfg, cdir, registry, entries)]
            dropped = vmconfig.excluded(cfg["vm_matrix"], entries, registry, cfg.get("guest_hw_req"))
        except vmconfig.VmConfigError as e:
            consumers.append({"test": _slug(mod), "error": str(e), **group})
            continue
        consumers.append({"module": mod, "test": _slug(mod), "function": cfg.get("function"),
                          "description": cfg.get("description"),
                          "default": (cfg.get("vm_matrix") or {}).get("default"),
                          "guest_hw_req": cfg.get("guest_hw_req"),
                          "excluded": [{"cell": c, "why": why} for c, why in dropped],
                          "ids": ids, **group})
    briefs = [_vm_brief({**entries[v], "container_dir": cdir}, mods, {}) for v in sorted(entries)]
    return {"briefs": briefs, "wanted": wanted, "consumers": consumers, "errors": errors,
            "run_groups": [{"name": k, "label": g.get("label") or k,
                            "description": g.get("description") or "",
                            "batch": g.get("batch") is not False,
                            "watched": bool(g.get("watched"))} for k, g in groups.items()]}


def _vmconfigs_payload(cdir, children, container=None):
    import containercache
    fkey = containercache.files_stamp(container) if container else None
    st = containercache.get(container, "vmconfigs.static", fkey, lambda: _vmconfigs_static(cdir, children))
    latest_all = db.get_latest_by_cell_many(st["wanted"])
    consumers = []
    for c in st["consumers"]:
        if "ids" not in c:
            consumers.append(c)
            continue
        c = dict(c)
        mod, ids = c.pop("module"), c.pop("ids")
        latest = {cell: r for cell, r in latest_all.get(mod, {}).items() if cell in ids or cell == ""}
        default = c.get("default")
        if default and default not in latest and "" in latest:
            latest[default] = latest[""]
        cells = [{"cell": cell, "latest": latest.get(cell)} for cell in ids]
        c = {**{k: v for k, v in c.items() if k not in ("run_group", "watched")}, "cells": cells,
             "run_group": c.get("run_group", ""), "watched": c.get("watched", False)}
        consumers.append(c)
    vms = [{**b, "latest": latest_all.get(b["module"], {}).get("") if b.get("module") else None}
           for b in st["briefs"]]
    return ({"vmconfigs": vms, "run_groups": st["run_groups"],
               "consumers": consumers, "errors": st["errors"],
               "demo_playlists": _demo_playlists(cdir, children),
               "hosts": sorted(clusterhelper.live_workers()),
               "archs": [a for a in hostflags.ARCH_TYPES if a != "NONE"]})


@api_v1.route("/containers/<path:container>/summary")
def container_summary(container):
    """One read of what a container is and makes.
    testlists   id, function, own newest status, kind (service | tool_build | build_tool | is_tool | vm_config | consumer | test),
                run_group, tags
    tools       newest output per tool token, own and borrowed, with stale; tool_outputs resolved per building testlist
    builds      newest registered build per output key (build_tool testlists and manual / system builds)
    vmconfigs   vm_id, test, function, tags, hw facts, boot_waits (the boot unit's on-screen waits)
    consumers   vm_matrix testlists: default cell, cell count, excluded cells
    projects    shared projects, which is what lets a container borrow another's tool outputs"""
    import configresolve
    import projecthelper
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container} (ids carry an arch suffix)", 404)
    status = {}
    with apphelpers.registry_lock:
        metas = {m: dict(apphelpers.testfile_registry.get(m) or {}) for m in children}
    any_meta = next(iter(metas.values()), {})
    for r in db.get_latest_namedteststatus(any_meta.get("id")):
        status[r["types"]] = r["status"]
    testlists, tool_paths = [], {}
    for mod in sorted(children):
        meta = metas[mod]
        fn = next((t for t, m in (meta.get("types") or {}).items() if m == mod), None)
        kind = ("service" if meta.get("service") else "tool_build" if meta.get("tool_build") else "build_tool" if meta.get("build_tool")
                else "is_tool" if meta.get("is_tool") else "vm_config" if meta.get("vm_config")
                else "consumer" if meta.get("vm_matrix") else "test")
        testlists.append({"id": _slug(mod), "function": fn, "status": status.get(fn, ""), "kind": kind,
                          "run_group": meta.get("run_group") or "", "tags": meta.get("tags") or []})
        if meta.get("tool_build") and meta.get("__full_path__"):
            try:
                cfg = _extract_config(meta["__full_path__"]) or {}
                res, _, _ = configresolve.resolve_config(cfg, meta["__full_path__"],
                                                         keys=set(cfg.get("tool_outputs") or {}))
                tool_paths[_slug(mod)] = {k: v.get("value") for k, v in res["values"].items()}
            except Exception as e:
                tool_paths[_slug(mod)] = {"error": f"{type(e).__name__}: {e}"}
    newest_build = {}
    for b in buildhelper.list_builds(container, 100):
        newest_build.setdefault(b.get("output_key") or "", {k: b.get(k) for k in (
            "num", "ref", "label", "filename", "md5", "platform", "git_sha", "git_branch", "created_at",
            "source", "store_exists")})
    payload = _vmconfigs_payload(cdir, children, container)
    vms = [{k: v.get(k) for k in ("vm_id", "test", "function", "tags", "hw", "boot_waits", "latest")}
           for v in payload["vmconfigs"]]
    consumers = [{"test": c.get("test"), "default": c.get("default"), "cells": len(c.get("cells") or []),
                  "excluded": c.get("excluded") or [], **({"error": c["error"]} if c.get("error") else {})}
                 for c in payload["consumers"]]
    parent = apphelpers.load_parent(cdir) or {}
    return ok({
        "container": container, "dir": os.path.relpath(cdir, TESTLIST_ROOT),
        "name": parent.get("name"), "platform": parent.get("platform"), "archtype": parent.get("archtype"),
        "projects": [{"id": p.get("id"), "name": p.get("name"), "members": p.get("members")}
                     for p in projecthelper.projects_of(container)],
        "testlists": testlists, "tools": _tools_brief(container), "tool_output_paths": tool_paths,
        "builds": newest_build, "vmconfigs": vms, "consumers": consumers,
        "run_groups": payload.get("run_groups"),
    }, links={"tests": f"/api/v1/tests?container={container}&fields=compact",
              "vmconfigs": f"/api/v1/containers/{container}/vmconfigs",
              "tools": f"/api/v1/containers/{container}/tools",
              "builds": f"/api/v1/containers/{container}/builds"})


def _container_tests(container):
    """[(test_id, path, meta, cfg)] of one container id, or (None, error response)."""
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is None or not cdir:
        return None, err("not_found", f"Unknown container: {container} (ids carry an arch suffix)", 404)
    with apphelpers.registry_lock:
        metas = {m: dict(apphelpers.testfile_registry.get(m) or {}) for m in children}
    tests = []
    for mod in sorted(children):
        path = metas[mod].get("__full_path__")
        try:
            cfg = _extract_config(path, shared=True) if path else {}
        except Exception:
            cfg = {}
        tests.append((_slug(mod), path, metas[mod], cfg))
    return tests, None


def _prereq_audit(container, args):
    """prereqaudit.audit for one container id, or (None, error response)."""
    import prereqaudit
    tests, e = _container_tests(container)
    if e:
        return None, e
    only = {t for t in (args.get("test") or "").split(",") if t} or None
    check = str(args.get("check") or "") in ("1", "true")
    return prereqaudit.audit(container, tests, args.get("target") or None, only, check), None


@api_v1.route("/containers/<path:container>/prereqs")
def container_prereqs(container):
    """Prereqs audit of one container: what its testlists declare, which declare nothing, the tools their host steps
    run undeclared, the runtime prereqs of the builds they run, own and lent by depends_on parents, and the deploy
    plan for all of it. ?target=docker|kvm|linux|<host flag> keeps the testlists that can run there; ?test=a,b
    only those; ?check=1 checks each entry on this host; ?detail=0 drops the per-testlist rows."""
    a, e = _prereq_audit(container, request.args)
    if e:
        return e
    a.pop("_builds", None)
    if request.args.get("detail") in ("0", "false"):
        a["testlists"] = [r for r in a["testlists"] if r["undeclared_tools"] or not r["declares"]]
    return ok(a, links={"plan": f"/api/v1/prereqs/plan?containers={container}&target={a['target']}"})


def _prereq_plan(src):
    import prereqaudit
    raw = src.get("containers") or ""
    cids = [c.strip() for c in (raw if isinstance(raw, list) else str(raw).split(",")) if str(c).strip()]
    if not cids:
        return None, err("bad_request", "containers: comma-separated container ids", 400)
    audits = []
    for c in cids:
        a, e = _prereq_audit(c, {"target": src.get("target"), "check": src.get("check")})
        if e:
            return None, e
        audits.append(a)
    check = str(src.get("check") or "") in ("1", "true")
    merged = prereqaudit.merge(audits, check)
    return {"containers": cids, "target": src.get("target") or "all", "audits": audits, "plan": merged}, None


@api_v1.route("/prereqs/plan")
def prereqs_plan():
    """One deploy plan over several containers: ?containers=a,b&target=docker, with each container's coverage and
    the image settings it implies. The container's depends_on parents' builds are included."""
    p, e = _prereq_plan(request.args)
    if e:
        return e
    comps = list(p["plan"]["docker_components"])
    return ok({"containers": p["containers"], "target": p["target"],
               "host": os.uname().nodename if request.args.get("check") in ("1", "true") else None,
               "coverage": {a["container"]: a["coverage"] | {"undeclared_tools": sorted(a["gaps"]["undeclared_tools"])}
                            for a in p["audits"]},
               "builds": list({(b["ref"], b["lane"]): b for a in p["audits"] for b in a["builds"]}.values()),
               "borrowed_tools": [t for a in p["audits"] for t in a["borrowed_tools"]],
               "plan": p["plan"],
               "image": {"COMPONENTS": ",".join(comps),
                         "extra_apt": p["plan"]["apt_extra"],
                         "pip": [r["dist"] for r in p["plan"]["pip"]]}})


@api_v1.route("/prereqs/order")
def prereqs_order():
    """The tool and build testlists a fresh host runs first, in order: ?containers=a,b&target=docker. Each row says
    what it produces and which testlists want it; off_target lists needs only a producer outside the target meets,
    unmade_shared_paths the /testsrc paths no testlist makes and this host lacks, data a deploy copies."""
    import prereqaudit
    cids = [c.strip() for c in (request.args.get("containers") or "").split(",") if c.strip()]
    if not cids:
        return err("bad_request", "containers: comma-separated container ids", 400)
    by = {}
    for c in cids:
        tests, e = _container_tests(c)
        if e:
            return e
        by[c] = tests
    return ok(prereqaudit.deploy_order(by, request.args.get("target") or None) | {"containers": cids})


@api_v1.route("/prereqs/export", methods=["POST"])
def prereqs_export():
    """Write a plan as docker/pkgs/project-<name>.apt and .pip for the image's PROJECTS build arg.
    Body {containers: "a,b" or [a, b], target, name, implied: true}; implied false leaves out bins only an undeclared tool
    word suggests."""
    import prereqaudit
    body = request.get_json(silent=True) or {}
    p, e = _prereq_plan(body)
    if e:
        return e
    try:
        files = prereqaudit.export(body.get("name") or "", p["plan"], p["containers"], p["target"],
                                   body.get("implied", True) is not False)
    except ValueError as x:
        return err("bad_request", str(x), 400)
    comps = ",".join(p["plan"]["docker_components"])
    return ok({"files": files, "components": comps,
               "bake": f"COMPONENTS={comps} PROJECTS={body.get('name')} docker buildx bake -f docker/docker-bake.hcl"})


@api_v1.route("/containers/<path:container>/group-tests", methods=["GET"])
def container_group_tests(container):
    """The container's distributed test groups (testlists with CONFIG["group"]) for the Group Tests section: per test its members,
    flag, timeouts, description, tags and the newest group run of it; plus the live workers (name, flags) a group can be placed on."""
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container}", 404)
    try:
        recent = grouphelper.listing(container, limit=200)
    except OSError:
        recent = []
    import containercache
    cfgs = containercache.get(container, "raw_configs", containercache.files_stamp(container),
                              lambda: {m: _raw_config(_slug(m)) or {} for m in children})
    out = []
    for mod in sorted(children):
        cfg = cfgs.get(mod) or {}
        spec = cfg.get("group")
        if not isinstance(spec, dict):
            continue
        try:
            members = grouphelper.parse_members(spec, {})
            timeouts = grouphelper.timeouts_of(spec, {})
        except ValueError as e:
            out.append({"test": _slug(mod), "function": cfg.get("function"), "error": str(e)})
            continue
        last = next((g for g in recent if g["test_id"] == mod), None)
        try:
            ab = bool(buildhelper.variant_lanes(container, cfg, _full_path(_slug(mod))))
        except Exception:
            ab = False
        out.append({"test": _slug(mod), "function": cfg.get("function"), "description": cfg.get("description"),
                    "slots": list(buildhelper.container_slots(container)) if ab else [],
                    "latest_by_slot": {s: next((g for g in recent if g["test_id"] == mod and g.get("slot") == s), None)
                                       for s in (buildhelper.container_slots(container) if ab else [])},
                    "tags": cfg.get("tags") or [], "members": [m["name"] for m in members],
                    "host_flag": spec.get("host_flag") or cfg.get("host_flag"), "timeouts": timeouts,
                    "session_s": cfg.get("session_s"), "mode": cfg.get("ham_mode"), "latest": last})
    hosts = []
    for h, info in sorted(clusterhelper.live_workers().items()) if isinstance(clusterhelper.live_workers(), dict) else []:
        hosts.append({"host": h, "flags": (info or {}).get("flags", []) if isinstance(info, dict) else []})
    return ok({"group_tests": out, "hosts": hosts})


@api_v1.route("/containers/<path:container>/vm-grid", methods=["GET"])
def container_vm_grid(container):
    """Newest report of every vm_matrix test per VM config (cell) and system type (host_arch):
    {systems: [...], vm_types: [...], slots: [A, B, ...], tests: [{test, module, label, default, cells: {vm_id: {system: run}}, slot_cells: {slot: {vm_id: {system: run}}}}]}, run = {report_id, path, status, start, host}.
    cells = newest run on any build; slot_cells = newest run against each build slot.
    """
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is not None and not cdir:
        test_runner.reload_tests()
        children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container}", 404)
    import containercache
    key = containercache.stamp(container)
    return ok(containercache.get(container, "vmgrid", key, lambda: _vm_grid_payload(container, cdir, children)))


def _vm_grid_static(cdir, children):
    """One tuple per vm_matrix consumer of a container, read from its files: module, label, default cell, cell ids, error."""
    labels = _variant_labels(children)
    entries, _errors = vmconfig.scan(cdir)
    registry = vmconfig.modifiers_of(cdir)
    out = []
    for mod in sorted(children):
        meta = apphelpers.testfile_registry.get(mod) or {}
        if not meta.get("vm_matrix") or not meta.get("__full_path__"):
            continue
        cfg = _extract_config(meta["__full_path__"]) or {}
        default = (cfg.get("vm_matrix") or {}).get("default")
        try:
            ids = [c for c, _ in vmconfig.cells(cfg, cdir, registry, entries)]
        except vmconfig.VmConfigError as e:
            out.append((mod, labels.get(mod, mod), default, None, str(e)))
            continue
        out.append((mod, labels.get(mod, mod), default, ids, None))
    return out


def _vm_grid_payload(container, cdir, children):
    import containercache
    static = containercache.get(container, "vmgrid.static", containercache.files_stamp(container),
                                lambda: _vm_grid_static(cdir, children))
    tests, systems, vm_types = [], set(), set()
    slot_of = buildhelper.report_slots(container)
    for mod, label, default, ids, error in static:
        if error is not None:
            tests.append({"test": _slug(mod), "module": mod, "label": label,
                          "error": error, "cells": {}})
            continue
        latest = db.get_latest_by_cell_system(mod, ids + [""])
        for system, run in latest.pop("", {}).items():
            if not default:
                break
            cur = latest.setdefault(default, {}).get(system)
            if not cur or run["report_id"] > cur["report_id"]:
                latest[default][system] = run
        by_slot = db.get_latest_by_cell_system_slot(mod, ids + [""], slot_of)
        for slot, sl in by_slot.items():
            for system, run in sl.pop("", {}).items():
                if not default:
                    break
                cur = sl.setdefault(default, {}).get(system)
                if not cur or run["report_id"] > cur["report_id"]:
                    sl[default][system] = run
        vm_types.update(ids)
        for c in ids:
            systems.update(latest.get(c, {}))
        tests.append({"test": _slug(mod), "module": mod, "label": label,
                      "default": default, "cells": {c: latest.get(c, {}) for c in ids},
                      "slot_cells": {sl: {c: cells.get(c, {}) for c in ids} for sl, cells in by_slot.items()}})
    return {"systems": sorted(systems), "vm_types": sorted(vm_types), "tests": tests,
            "slots": list(buildhelper.container_slots(container))}


@api_v1.route("/vmtemplates", methods=["GET"])
def vmtemplates_index():
    """New VM config templates: one per emulator helper in /testsrc/pyhelpers declaring a VM_TEMPLATE, with its form fields."""
    return ok({"templates": [vmtemplates.summary(t) for _b, t in sorted(vmtemplates.registered().items())]})


@api_v1.route("/containers/<path:container>/vmdirs", methods=["GET"])
def container_vmdirs(container):
    """Dirs one level down in the container a new VM config of ?backend= can import from: those holding its template's import marker, such as 86box.cfg."""
    _ensure_registry()
    children, cdir = _container_dir(container)
    if children is None or not cdir:
        return err("not_found", f"Unknown container: {container}", 404)
    try:
        tpl = vmtemplates.get(request.args.get("backend") or "86box")
    except KeyError as e:
        return err("bad_request", str(e), 400)
    return ok({"backend": tpl["backend"], "dirs": vmtemplates.import_dirs(tpl, cdir)})


def _create_vmconfig(container, cdir):
    body = request.get_json(silent=True) or {}
    try:
        tpl = vmtemplates.get(str(body.get("backend") or "").strip())
    except KeyError as e:
        return err("bad_request", str(e), 400)
    vm_id = str(body.get("vm_id") or "").strip()
    problems = vmconfig.validate({"vm_id": vm_id, "vm_meta": body.get("vm_meta") or {},
                                  "steps": [{"action": tpl["start_action"]}, {"id": "boot"}]})
    if problems:
        return err("bad_request", "; ".join(problems), 400)
    entries, _ = vmconfig.scan(cdir)
    if vm_id in entries:
        return err("conflict", f"vm_id {vm_id!r} already exists ({entries[vm_id]['file']})", 409)
    path = os.path.join(cdir, f"__testlist__vm_{vm_id.replace('-', '_').replace('.', '_')}.py")
    if os.path.exists(path):
        return err("conflict", f"{path} already exists", 409)
    imported = None
    seed_from = None
    if body.get("from_vm_dir"):
        imp = tpl.get("import")
        if not imp:
            return err("bad_request", f"the {tpl['backend']} template has no import", 400)
        src = os.path.abspath(body["from_vm_dir"])
        marker = os.path.join(src, imp["marker"])
        if not testsrcpaths.under_sourcedir(src) or not os.path.isfile(marker):
            return err("bad_request", f"from_vm_dir {src} has no {imp['marker']} under sourcedir", 400)
        imported = vmtemplates.parse_ini(marker, imp.get("drop") or (), imp.get("drop_prefix") or ())
        if imp.get("seed") and os.path.isdir(os.path.join(src, imp["seed"])):
            seed_from = os.path.join(src, imp["seed"])
    parent = apphelpers.load_parent(cdir)
    cfg = vmtemplates.build_config(tpl, cdir, parent["name"], vm_id, function=body.get("function"),
                                   values=body.get("values") or {}, tags=body.get("tags"),
                                   vm_meta=body.get("vm_meta"), imported=imported)
    problems = vmconfig.validate(cfg)
    if problems:
        return err("bad_request", f"the {tpl['backend']} template makes an invalid VM config: "
                   + "; ".join(problems), 400)
    with open(path, "w", encoding="utf-8") as f:
        f.write(vmconfig.stub_source(cfg, vm_id))
    seed = vmconfig.resolve(cfg["vm_seed"], cfg)
    for d in tpl.get("seed_dirs") or []:
        os.makedirs(os.path.join(seed, d), exist_ok=True)
    copied = []
    if seed_from:
        import shutil
        dst = os.path.join(seed, tpl["import"]["seed"])
        os.makedirs(dst, exist_ok=True)
        for name in sorted(os.listdir(seed_from)):
            shutil.copy2(os.path.join(seed_from, name), os.path.join(dst, name))
            copied.append(name)
    test_runner.reload_tests()
    mod = _mods_by_path().get(os.path.abspath(path))
    slug = _slug(mod) if mod else None
    return ok({"vm_id": vm_id, "backend": tpl["backend"], "file": path, "test": slug, "seed": seed,
               "seed_files": copied, "testbuilder": f"/testbuilder/{slug}" if slug else None}, status=201)


@api_v1.route("/containers/<path:container>/ab", methods=["GET", "PUT"])
def container_ab(container):
    """Which build slot A and B resolve to on a platform (?platform=, default this host): the pinned build, else the newest in the slot's list that runs there.
    PUT {"A": num|"owner@num"|null, "B": ..., "platform"?, "output_key"?}: id pins in its own lane; null unpins that slot in lane output_key (every lane if omitted).
    Response: {"ab": {lane: {"A": build, "B": build}}, "pinned": {lane: {"A": bool, ...}}, "lanes": {lane: display name},
    "warnings": {lane: {"A": text}}, "follow_latest": bool}; warnings lists only slots whose newest build (or pin) has no stored file.
    follow_latest: PARENT["ab_follow_latest"] -- every slot is its newest build and PUT refuses pins (null still unpins).
    """
    children, e = _container_or_404(container)
    if e:
        return e
    platform = request.args.get("platform")
    if request.method == "PUT":
        body = dict(request.get_json(silent=True) or {})
        platform = body.pop("platform", None) or platform
        output_key = (body.pop("output_key", None) or "").strip() or None
        unknown = sorted(set(body) - set(buildhelper.container_slots(container)))
        if unknown:
            return err("bad_request", f"unknown slot(s): {', '.join(unknown)}", 400)
        try:
            for slot, bid in body.items():
                buildhelper.set_ab(container, slot, bid, platform=platform,
                                   output_key=output_key)
        except (buildhelper.BuildError, ValueError) as ex:
            return err("bad_request", str(ex), 400)
    platform = platform or buildhelper.host_platform()
    state = buildhelper.lane_state(container, platform)
    return ok({"platform": platform,
               "follow_latest": buildhelper.follows_latest(container),
               "lanes": {k: buildhelper.lane_label(k) for k in state},
               "ab": {k: {s: st["build"] for s, st in lane.items()} for k, lane in state.items()},
               "pinned": {k: {s: st["pinned"] for s, st in lane.items()}
                          for k, lane in state.items()},
               "warnings": {k: {s: st["warning"] for s, st in lane.items() if st["warning"]}
                            for k, lane in state.items()
                            if any(st["warning"] for st in lane.values())}})


@api_v1.route("/containers/<path:container>/build-input", methods=["GET", "PUT"])
def container_build_input(container):
    """Per-slot CONFIG overrides merged into a build_tool run launched as "Build A"/"Build B" (e.g. {"target_branch": "some-other-branch"}).
    GET: {"build_input": {"A": {...}, "B": {...}}}. PUT: {"A": {key: value}?, "B": {...}?}; empty object clears that slot.
    build_mode (asis|pull), build_src_kind (git|dir), build_src_path, build_remote, build_ref are validated (buildhelper.SOURCE_INPUT_KEYS); blanks dropped.
    """
    children, e = _container_or_404(container)
    if e:
        return e
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        unknown = sorted(set(body) - set(buildhelper.container_slots(container)))
        if unknown:
            return err("bad_request", f"unknown slot(s): {', '.join(unknown)}", 400)
        # a slot's build_workdir is written by the build: it must stay inside this container
        _, dirpath = _container_dir(container)
        for slot, overrides in body.items():
            workdir = str((overrides or {}).get("build_workdir") or "").strip()
            if dirpath and workdir and "{" not in workdir:
                if projecthelper.outside_writes(dirpath, [("build_workdir", workdir)]):
                    return err("bad_request",
                               f"slot {slot}: build_workdir {workdir} is outside {dirpath}; "
                               f"a container builds only inside its own directory "
                               f"(or a host-local path outside /testsrc)", 400)
        for slot, overrides in body.items():
            try:
                buildhelper.set_build_input(container, slot, overrides or {})
            except buildhelper.BuildError as ex:
                return err("bad_request", str(ex), 400)
    return ok({"build_input": buildhelper.get_build_inputs(container)})


@api_v1.route("/containers/<path:container>/slots/compose", methods=["POST"])
def container_slot_compose(container):
    """Compose a stacked slot's tree here, for a node that must not run git on the share itself: a Windows runner
    posts the "_slot_stack" its apply_slot_stack made, buildhelper.compose_slot_stack runs on this host and the reply
    carries ok and the script output. Every path must be under the shared sourcedir."""
    _children, e = _container_or_404(container)
    if e:
        return e
    stack = (request.get_json(silent=True) or {}).get("stack") or {}
    paths = [stack.get("base_tree"), stack.get("workdir")] + [l.get("tree") for l in stack.get("layers") or []] \
        + list(stack.get("glue") or [])
    if not stack.get("base_slot") or not stack.get("fork_base") or not stack.get("layers") \
            or not all(isinstance(x, str) and testsrcpaths.under_sourcedir(x) for x in paths):
        return err("bad_request", "stack needs base_slot, fork_base, layers and paths under the shared sourcedir", 400)
    good, out = buildhelper.compose_slot_stack(stack, remote=False)
    return ok({"ok": good, "output": out, "host": clusterhelper.me()})


@api_v1.route("/containers/<path:container>/slots")
def container_slots_map(container):
    """How the build slots relate, buildhelper.slot_map: label, source dir, branch, stacked_on and builds_in from
    PARENT slot_stacks, and each slot's master base against the fork's current master, with same_fork and
    all_on_master for the set."""
    children, e = _container_or_404(container)
    if e:
        return e
    tool_cfgs = []
    for modname in children:
        meta = apphelpers.testfile_registry.get(modname) or {}
        if meta.get("build_tool"):
            cfg, _ = _variant_config(modname, meta)
            if cfg:
                tool_cfgs.append((modname, cfg))
    return ok(buildhelper.slot_map(container, tool_cfgs))


@api_v1.route("/containers/<path:container>/build-runs")
def container_build_runs(container):
    """Reports of this container by build: ?group_by=commit (git sha, dirty kept apart) | md5; omitted = flat newest-first list."""
    children, e = _container_or_404(container)
    if e:
        return e
    labels = _variant_labels(children)
    group_by = request.args.get("group_by")
    if group_by:
        try:
            groups = buildhelper.grouped_runs(container, group_by, labels)
        except buildhelper.BuildError as ex:
            return err("bad_request", str(ex), 400)
        return ok({"container": container, "group_by": group_by, "groups": groups})
    runs = buildhelper.container_runs(container)
    for r in runs:
        r["variant"] = labels.get(r["test_id"], r["test_id"])
    return ok({"container": container, "runs": runs})


def _variant_labels(children):
    """test_id -> the variant's button label (its CONFIG "function")."""
    out = {}
    with apphelpers.registry_lock:
        for m in children:
            types = (apphelpers.testfile_registry.get(m) or {}).get("types") or {}
            out[m] = next(iter(types), m)
    return out


@api_v1.route("/tests/<path:test_id>/cells")
def test_cells(test_id):
    """Cascade cells this testlist can be queued as (POST /runs "cell"); empty without CONFIG["cascade"]."""
    if not _meta(test_id):
        return err("not_found", f"Unknown test: {test_id}", 404)
    cfg = _raw_config(test_id)
    if cfg is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)
    try:
        parent = cascade.parent_for(_full_path(test_id))
        name, spec = cascade.cascade_of(cfg, parent)
        cells = cascade.cells(cfg, parent, os.path.dirname(_full_path(test_id)))
    except (cascade.CascadeError, apphelpers.ParentError) as e:
        return err("bad_request", str(e), 400)
    latest = db.get_latest_by_cell(_resolve(test_id), [c for c, _ in cells] + [""])
    if cascade.is_vm_matrix(cfg):
        name, spec = "vm_matrix", cfg["vm_matrix"]
        if spec.get("default") and spec["default"] not in latest and "" in latest:
            latest[spec["default"]] = latest[""]
    return ok({"id": test_id, "cascade": name, "default": (spec or {}).get("default"),
               "cells": [{"cell": c, "description": d, "latest": latest.get(c)}
                         for c, d in cells]},
              links=_test_links(test_id))


@api_v1.route("/tests/<path:test_id>/matrix")
def test_matrix(test_id):
    """Step-matrix view: CONFIG["steps"] numbered 1..N (as test_runner.run_tests) joined with the latest report's per-step status and optional grouping labels
    (CONFIG["step_matrix"], step "group"/"subgroup"/"phase"; step_matrix null and fields null when absent).
    Reloads the registry only once, on a lookup miss (polled every ~2s).
    """
    meta = _meta(test_id)
    if not meta:
        test_runner.reload_tests()
        meta = _meta(test_id)
        if not meta:
            return err("not_found", f"Unknown test: {test_id}", 404)

    cfg = _raw_config(test_id)
    if cfg is None:
        test_runner.reload_tests()
        cfg = _raw_config(test_id)
    if cfg is None:
        return err("not_found", f"No config file on disk for: {test_id}", 404)

    expanded, _notes = stepplan.resolve_config(cfg, _full_path(test_id), strict=False)
    raw_steps = expanded.get("steps", [])
    modname = _resolve(test_id) or test_id

    report_summary = None
    status_by_index = {}
    reports = db.get_reports_by_test_id(modname)
    if reports:
        report_id = db.get_report_id_for_path(reports[0]["filepath"])
        report = db.get_report_json(report_id) if report_id else None
        if report:
            report_summary = {
                "report_id": report["report_id"],
                "timestamp": report["timestamp"],
                "status":    report["status"],
            }
            for r in report["results"]:
                status_by_index[r["index"]] = r

    steps = []
    for i, step in enumerate(raw_steps, start=1):
        live = status_by_index.get(i, {})
        steps.append({
            "index":        i,
            "title":        step.get("title") or step.get("description") or step.get("action"),
            "action":       step.get("action"),
            "phase":        step.get("phase"),        # "build" | "run" | "postprocess" | None
            "group":        step.get("group"),
            "subgroup":     step.get("subgroup"),
            "rerun_anchor": step.get("rerun_anchor"),
            "status":       live.get("status"),
            "duration":     live.get("duration"),
            "pause_on":     bool(test_runner._pause_flag(step.get("pause_on", False))),
            "origin":       step.get(stepplan.ORIGIN_KEY) or {},
        })

    return ok({
        "id":          test_id,
        "module":      modname,  # resolved dot-path (matches progress_state.testname)
        "step_matrix": cfg.get("step_matrix"),
        "steps":       steps,
        "report":      report_summary,
    }, links=_test_links(test_id))


def _prune_override(container, key):
    """Drop an override that has nothing left in it, and the block with it."""
    if container.get(key) == {}:
        container.pop(key)


_pause_target = stepplan.step_target


@api_v1.route("/tests/<path:test_id>/steps/<int:index>/pause", methods=["POST"])
def set_step_pause(test_id, index):
    """Set/clear pause_on for ONE step of the EXPANDED list. Body: {"pause_on": true|false}. `index` = 1-based runner/report number, mapped to the controlling key in the on-disk entry (_pause_target).
    Verified by re-expanding and reading the flag back off step `index` before success.
    """
    meta = _meta(test_id)
    if not meta:
        return err("not_found", f"Unknown test: {test_id}", 404)
    full_path = _full_path(test_id)
    if not full_path:
        return err("not_found", f"No config file on disk for: {test_id}", 404)

    want = bool((request.get_json(silent=True) or {}).get("pause_on", True))
    cfg = _extract_config(full_path)
    expanded, _notes = stepplan.resolve_config(cfg, full_path, strict=False)
    steps = expanded.get("steps", [])
    if not 1 <= index <= len(steps):
        return err("bad_request",
                   f"step {index} is out of range: this test expands to "
                   f"{len(steps)} steps", 400)

    origin = steps[index - 1].get(stepplan.ORIGIN_KEY) or {}
    pos = origin.get("entry")
    entries = cfg.get("steps") or []
    if not pos or not 1 <= pos <= len(entries):
        return err("bad_request",
                   f"step {index} carries no usable provenance "
                   f"({origin.get('error') or 'unexpanded reference'})", 400)

    try:
        target = _pause_target(entries[pos - 1], origin, pause=True)
    except (KeyError, stepplan.PlanError) as e:
        return err("bad_request", str(e), 400)

    if want:
        target["pause_on"] = True
    else:
        target.pop("pause_on", None)
        entry = entries[pos - 1]
        for block in ("override", "cell_override"):
            for key, val in list((entry.get(block) or {}).items()):
                if isinstance(val, dict):
                    for k2 in list(val):
                        if val[k2] == {}:
                            val.pop(k2)
                if val == {}:
                    entry[block].pop(key)
            _prune_override(entry, block)

    update_config_in_file(full_path, {"steps": entries})
    stepplan.clear_plan_cache()
    test_runner.reload_tests()

    check = _extract_config(full_path)
    rechecked, _n = stepplan.resolve_config(check, full_path, strict=False)
    got = (rechecked.get("steps") or [])[index - 1] if index <= len(
        rechecked.get("steps") or []) else {}
    effective = bool(test_runner._pause_flag(got.get("pause_on", False)))
    if effective != want:
        return err("conflict",
                   f"step {index} still reads pause_on={effective} after "
                   f"writing {want} -- the override did not land where it "
                   f"was aimed; check {os.path.basename(full_path)} by hand",
                   409)

    return ok({"id": test_id, "index": index, "pause_on": effective,
               "origin": origin, "written_to": full_path},
              links=_test_links(test_id))


@api_v1.route("/reports")
def list_reports():
    limit = request.args.get("limit", default=50, type=int)
    reports = db.list_reports(limit=limit)
    for r in reports:
        r["links"] = {
            "self": f"/api/v1/reports/{r['report_id']}",
            "html": f"/api/v1/reports/{r['report_id']}/html",
        }
    return ok({"reports": reports, "count": len(reports)})


_parse_since = apphelpers.parse_since


@api_v1.route("/results")
def results_since():
    """Test runs that FAILED / PASSED since a timestamp, for one testlist or a whole container.

    GET /api/v1/results?since=<ts>&test=<testlist id>   or   &container=<container id, with arch suffix>
        status=failed|passed|warn|skip|all (default failed)   detail=1 adds each bad step's output
        limit=<n> (default 200, max 2000)
    since: epoch seconds, ISO 8601 (no zone = host local time) or 20261119_101752.
    Without test/container it spans every test. One row per run (report) of each testlist.
    """
    since = _parse_since(request.args.get("since"))
    if since is None:
        return err("bad_request", "'since' is required: epoch seconds, ISO 8601 or YYYYMMDD_HHMMSS", 400)
    status = (request.args.get("status") or "failed").strip().lower()
    wanted = {"failed": "FAIL", "fail": "FAIL", "passed": "PASS", "pass": "PASS",
              "warn": "WARN", "skip": "SKIP", "skipped": "SKIP", "all": "ALL"}.get(status)
    if wanted is None:
        return err("bad_request", "'status' must be failed, passed, warn, skip or all", 400)
    limit = max(1, min(request.args.get("limit", default=200, type=int), 2000))
    test, container = request.args.get("test"), request.args.get("container")
    if test and container:
        return err("bad_request", "give 'test' or 'container', not both", 400)

    _ensure_registry()
    test_ids, scope = None, {"kind": "all"}
    if test:
        mod = _resolve(test)
        if not mod:
            return err("not_found", f"Unknown test: {test}", 404)
        test_ids, scope = (mod,), {"kind": "test", "id": test, "module": mod}
    elif container:
        with apphelpers.registry_lock:
            mods = testid.resolve_container(container, apphelpers.testfile_registry)
        if not mods:
            return err("not_found", f"Unknown container: {container} (ids carry an arch suffix, e.g. foo--i386)", 404)
        test_ids, scope = tuple(mods), {"kind": "container", "id": container, "tests": len(mods)}

    rows = db.get_results_since(since, test_ids=test_ids, status=wanted,
                                include_steps=request.args.get("detail") in ("1", "true"), limit=limit)
    for r in rows:
        r["links"] = {"self": f"/api/v1/reports/{r['report_id']}",
                      "html": f"/api/v1/reports/{r['report_id']}/html"}
    return ok({"since": since, "status": wanted, "scope": scope,
               "count": len(rows), "truncated": len(rows) >= limit, "results": rows})


@api_v1.route("/reports/<int:report_id>")
def get_report(report_id):
    report = db.get_report_json(report_id)
    if report is None:
        return err("not_found", f"Unknown report: {report_id}", 404)
    return ok(report, links={
        "self": f"/api/v1/reports/{report_id}",
        "html": f"/api/v1/reports/{report_id}/html",
    })


@api_v1.route("/reports/<int:report_id>/html")
def get_report_html(report_id):
    report = db.get_report_json(report_id)
    if report is None:
        return err("not_found", f"Unknown report: {report_id}", 404)
    path = report["path"]
    try:
        return redirect(url_for("view_report", filepath=path))
    except Exception:
        return redirect(f"/reports/{path}")


@api_v1.route("/tests/<path:test_id>/dirlist", methods=["POST"])
def teststep_dirlist(test_id):
    config = request.get_json(silent=True) or _raw_config(test_id) or {}
    base_dir  = config.get("projbasedir", "")
    proj_dir  = config.get("projdir", "")
    full_path = os.path.abspath(os.path.join(base_dir, proj_dir))

    resolved_paths = apphelpers.resolve_meta(config, config)
    files_found = []
    if os.path.exists(full_path):
        for root, _dirs, files in os.walk(full_path):
            for f in files:
                files_found.append(os.path.relpath(os.path.join(root, f), full_path))

    return ok({
        "project_root":    full_path,
        "exists":          os.path.exists(full_path),
        "files_on_disk":   files_found,
        "resolved_config": resolved_paths,
    })


@api_v1.route("/tests/<path:test_id>/scan-drivers", methods=["POST"])
def scan_drivers(test_id):
    config = request.get_json(silent=True) or _raw_config(test_id) or {}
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
            stem = os.path.splitext(fname)[0]
            drivers.append({
                "filename":   fname,
                "path_token": "{src}" + fname,
                "label":      stem,
                "ext":        ext,
            })

    return ok({"src_dir": src_dir, "exists": exists, "drivers": drivers})


_TEXT_CAPABILITIES = ("ocr", "tty", "screentext")
_WRITE_CAPABILITIES = ("keys",)


def _load_liveview():
    """Refresh once per view for the queried running instance."""
    helper_file = os.path.join(TESTSRC_HELPERDIR, "liveview.py")
    if not os.path.isfile(helper_file):
        return None, ("this project has no pyhelpers/liveview.py, so it cannot "
                      "report running instances")
    import importlib.util
    spec = importlib.util.spec_from_file_location("project_liveview", helper_file)
    mod  = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return None, f"failed to load liveview.py: {type(e).__name__}: {e}"
    return mod, None


def _instance_links(iid, capabilities):
    """limit it to 1 connection per emu or vm instance"""
    links = {"self": f"/api/v1/instances/{iid}"}
    for cap in capabilities or []:
        links[cap] = f"/api/v1/instances/{iid}/{cap}"
    return links


@api_v1.route("/instances")
def list_instances():
    """show everything started by the test framework"""
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)

    instances = mod.list_instances()
    for inst in instances:
        inst["links"] = _instance_links(inst["id"], inst.get("capabilities"))
    try:
        import services
        for row in services.instance_rows():
            row["links"] = {"self": f"/api/v1/instances/{row['id']}", "tty": f"/api/v1/instances/{row['id']}/tty",
                            "service": row["detail"]["service"], "faults": row["detail"]["service"] + "/faults"}
            instances.append(row)
    except Exception as ex:
        print(f"service rows: {ex}")

    return ok({
        "instances": instances,
        "count":     len(instances),
        "sources": {
            "run":  "live objects of the loaded run",
            "scan": "scanns /proc on host container",
            "service": "cluster services on release nodes, status and liveness from their heartbeats; /api/v1/services",
        },
        "capability_reference": getattr(mod, "CAPABILITY_DOC", {}),
    }, links={"self": "/api/v1/instances", "runs": "/api/v1/runs"})


_capture_locks = {}
_capture_locks_guard = __import__("threading").Lock()


def _capture_lock(iid):
    with _capture_locks_guard:
        return _capture_locks.setdefault(iid, __import__("threading").Lock())


@api_v1.route("/instances/<path:iid>/screenshot")
def instance_screenshot(iid):
    """Screen capture as png."""
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)

    with _capture_lock(iid):
        okflag, res = mod.screenshot(iid)
        if not okflag:
            if str(res).startswith("unknown instance"):
                return err("not_found", res, 404)
            return err("capture_failed", res, 409)
        try:
            with open(res, "rb") as f:
                png = f.read()
        except OSError as ex:
            return err("capture_failed", f"capture vanished before it was read: {ex}", 409)

    if request.args.get("format") == "json":
        return ok({"instance": iid, "image": res,
                   "bytes": len(png)},
                  links=_instance_links(iid, ["screenshot", "ocr"]))

    import io
    from flask import send_file
    resp = send_file(io.BytesIO(png), mimetype="image/png", max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@api_v1.route("/instances/<path:iid>/media", methods=["GET", "POST"])
def instance_media(iid):
    """GET: drive slots. POST swaps:
    {"op": "attach", "device": "floppy0", "path": "/testsrc/images/x.img"}
    {"op": "detach", "device": "ide1-cd0"}
    """
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)
    if not hasattr(mod, "media_list"):
        return err("not_supported",
                   "this project exposes no media capability", 501)

    if request.method == "GET":
        okflag, res = mod.media_list(iid)
        if not okflag:
            return err("not_found" if str(res).startswith("unknown instance")
                       else "no_capability", res,
                       404 if str(res).startswith("unknown instance") else 409)
        return ok({"instance": iid, "blocks": res,
                   "allowed_roots": mod.media_sources()
                   if hasattr(mod, "media_sources") else []},
                  links=_instance_links(iid, ["media"]))

    body   = request.get_json(silent=True) or {}
    op     = (body.get("op") or "").lower()
    device = body.get("device")
    if not device:
        return err("bad_request", "body must contain 'device'", 400)

    if op == "attach":
        path = body.get("path")
        if not path:
            return err("bad_request", "attach needs 'path'", 400)
        okflag, res = mod.media_attach(iid, device, path,
                                       read_only=body.get("read_only"))
    elif op == "detach":
        okflag, res = mod.media_detach(iid, device, force=bool(body.get("force")))
    else:
        return err("bad_request", "'op' must be 'attach' or 'detach'", 400)

    if not okflag:
        return err("media_failed", res, 409)
    return ok({"instance": iid, "op": op, "device": device, "result": res},
              links=_instance_links(iid, ["media"]))


@api_v1.route("/instances/<path:iid>/keys", methods=["POST"])
def instance_keys(iid):
    """Type into a running guest; any combination, applied in this order:
        {"text":  "dir /w"}            type a string
        {"key":   "f3"}                one key token (modifiers allowed: "ret", "ctrl-alt-del", "shift-a")
        {"keys":  ["f3", "ret"]}       a sequence: list or "f3, ret"
        {"enter": true}                append a newline/carriage return (not sent by default)
        {"delay": 0.05}                seconds between keys
    """
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)
    if not hasattr(mod, "send_keys"):
        return err("not_supported",
                   "this project exposes no keys capability", 501)

    body = request.get_json(silent=True) or {}
    unknown = set(body) - {"text", "key", "keys", "enter", "delay"}
    if unknown:
        return err("bad_request",
                   f"unknown field(s): {', '.join(sorted(unknown))}. "
                   "Accepted: text, key, keys, enter, delay", 400)

    okflag, res = mod.send_keys(
        iid,
        text=body.get("text"),
        key=body.get("key"),
        keys=body.get("keys"),
        enter=bool(body.get("enter")),
        delay=body.get("delay", 0.05),
    )
    if not okflag:
        msg = str(res)
        if msg.startswith("unknown instance"):
            return err("not_found", msg, 404)
        if "nothing to send" in msg:
            return err("bad_request", msg, 400)
        return err("no_capability" if "capability" in msg else "send_failed",
                   msg, 409)

    inst = mod.get_instance(iid) or {}
    return ok(res, links=_instance_links(iid, inst.get("capabilities")))


@api_v1.route("/instances/<path:iid>/<capability>")
def instance_capability(iid, capability):
    """Text mode from liveview (screen OCR for now)."""
    if iid.startswith("service:"):
        if capability != "tty":
            return err("not_found", "a service offers tty: its log, read from its node", 404)
        import services
        return _svc(lambda: {"instance": iid, "capability": "tty",
                             "text": services.log(iid.split(":", 1)[1], request.args.get("tail", 200))})
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)

    if capability in _WRITE_CAPABILITIES:
        return err("method_not_allowed",
                   f"'{capability}' is a write capability — use "
                   f"POST /api/v1/instances/{iid}/{capability}", 405)

    if capability not in _TEXT_CAPABILITIES or not hasattr(mod, capability):
        return err("not_found",
                   f"unknown capability '{capability}'. This project offers: "
                   f"{', '.join(sorted(set(_TEXT_CAPABILITIES) & set(dir(mod))))}",
                   404)

    kwargs = {}
    if capability == "ocr" and request.args.get("phrase"):
        kwargs["phrase"] = request.args["phrase"]
    if capability == "tty" and request.args.get("tail"):
        kwargs["tail"] = request.args["tail"]

    okflag, res = getattr(mod, capability)(iid, **kwargs)
    if not okflag:
        if str(res).startswith("unknown instance"):
            return err("not_found", res, 404)
        return err("no_capability" if "capability" in str(res) else "read_failed",
                   res, 409)

    payload = {"instance": iid, "capability": capability}
    payload.update(res if isinstance(res, dict) else {"text": res})
    inst = mod.get_instance(iid) or {}
    return ok(payload, links=_instance_links(iid, inst.get("capabilities")))


@api_v1.route("/instances/<path:iid>")
def get_instance(iid):
    """get info about one instance"""
    if iid.startswith("service:"):
        import services
        row = next((r for r in services.instance_rows() if r["id"] == iid), None)
        return ok(row) if row else err("not_found", f"Unknown instance: {iid}", 404)
    mod, e = _load_liveview()
    if e:
        return err("not_supported", e, 501)

    inst = mod.get_instance(iid)
    if not inst:
        return err("not_found", f"Unknown instance: {iid}", 404)

    caps = inst.get("capabilities") or []
    inst["capability_reference"] = {
        c: getattr(mod, "CAPABILITY_DOC", {}).get(c, "") for c in caps
    }
    return ok(inst, links=_instance_links(iid, caps))


_nodestatus_cache = (None, None)   # (mtime, module)


def _load_nodestatus():
    global _nodestatus_cache
    helper_file = os.path.join(TESTSRC_HELPERDIR, "nodestatus.py")
    if not os.path.isfile(helper_file):
        return None, "this project has no pyhelpers/nodestatus.py, so it cannot report hosts"
    try:
        mtime = os.stat(helper_file).st_mtime
    except OSError as e:
        return None, f"cannot stat nodestatus.py: {e}"
    if _nodestatus_cache[0] == mtime:
        return _nodestatus_cache[1], None
    import importlib.util
    spec = importlib.util.spec_from_file_location("project_nodestatus", helper_file)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        return None, f"failed to load nodestatus.py: {type(e).__name__}: {e}"
    _nodestatus_cache = (mtime, mod)
    return mod, None


@api_v1.route("/nodes")
def list_nodes():
    """Hosts syncing with the manager; each one's status rides in its cluster heartbeat (collector: nodestatus.py)."""
    mod, e = _load_nodestatus()
    if e:
        return err("not_supported", e, 501)

    workers = clusterhelper.live_workers()
    nodes = mod.list_nodes(workers)
    hmap = hostflags.load_host_map()
    pri = hostflags.load_priority()
    active = hostflags.load_settings()
    want = hostflags.wanted_settings()
    manager = clusterhelper.manager_host()
    urls = clusterhelper.load_url_overrides()
    plog = hostflags.load_push_log()
    idle, wait = clusterhelper.cluster_idle(workers)
    wait = None if idle else wait
    for n in nodes:
        name = n.get("hostname")
        n["priority"] = hostflags.is_priority(name, pri)
        # ROLE: mapped role, else detected
        hb = clusterhelper._find_worker(name, workers) or {}
        n["worker_name"] = hb.get("host")
        n["role"] = hostflags.role_of(name, active) or hb.get("role")
        n["role_source"] = "manual" if hostflags._key_in(name, active["roles"]) else "auto"
        n["role_wanted"] = hostflags._key_in(name, want["roles"]) and hostflags.role_of(name, want)
        n["ntp"] = hostflags.ntp_on(name, active)
        n["slots"] = hostflags.host_slots(name, active)
        n["native_only"] = hostflags.native_only_on(name, active)
        n["hold"] = hosthold.get(name)
        n["slots_used"] = clusterhelper._hb_used(hb) if hb else None
        n["ntp_wanted"] = hostflags.ntp_on(name, want)
        n["ntp_status"] = hb.get("ntp_status")
        n["ip"] = hb.get("ip")
        n["url"], n["url_source"] = clusterhelper.host_url(name, hb, urls) if hb else (None, "not heartbeating")
        n["url_candidates"] = hb.get("api_candidates") or []
        n["preferred_manager"] = hostflags.is_preferred_manager(name, active)
        n["preferred_manager_wanted"] = hostflags.is_preferred_manager(name, want)
        n["is_manager"] = bool(manager) and hostflags._host_key(manager) == hostflags._host_key(name)
        n["pushes"] = {f: _push_state(name, f, want, active, hb, plog, wait) for f in hostflags.PUSH_FIELDS}
        arch = hmap.get(n.get("hostname"))
        n["host_arch"] = arch
        if arch:
            n["host_flags"] = hostflags.expand(arch)
            if n.get("host_flags_source") != "env":
                n["host_flags_source"] = "manual"
    return ok({
        "nodes": nodes,
        "count": len(nodes),
        "stale_after_seconds": mod.STALE_AFTER,
        "arch_types": list(hostflags.ARCH_TYPES),
        "priority_hosts": pri,
        "avoid_manager": hostflags.avoid_manager_on(),
        "role_types": list(hostflags.ROLE_TYPES),
        "cluster_settings": _cluster_settings_state(),
    }, links={"self": "/api/v1/nodes", "priority": "/api/v1/cluster/priority",
              "settings": "/api/v1/cluster/settings"})


PUSH_CONFIRM_S = 60   # a node that has not reported a setting this long after it went into effect is an error
PUSH_CANCEL_SHOW_S = 900


def _push_state(name, field, want, active, hb, plog, wait):
    """One host setting's push: applied | pending | cancelled | error, with the wanted, active and node-reported values."""
    w, a = hostflags.push_value(name, field, want), hostflags.push_value(name, field, active)
    rep = {"role": hb.get("role"), "slots": hb.get("slots"),
           "native_only": hb.get("native_only")}.get(field) if hb else None
    entry = hostflags.push_entry(name, field, plog) or {}
    out = {"wanted": w, "active": a, "reported": rep, "at": entry.get("at")}
    if w != a:
        why = wait or "the next manager tick"
        if field == "role":
            why = f"held until the cluster is idle -- {wait}" if wait else why
        return {**out, "state": "pending", "detail": f"{hostflags.push_label(a)} -> {hostflags.push_label(w)}: waiting for {why}"}
    confirms = field != "ntp" and not (field == "role" and not a)
    if confirms and not hb:
        return {**out, "state": "error", "detail": "node is not heartbeating, so it cannot confirm the setting"}
    if confirms and rep is None:
        return {**out, "state": "applied", "detail": "in effect; this node's runner does not report it back"}
    if confirms and rep != a:
        since = time.time() - (entry.get("at") or 0)
        if entry.get("state") == "set" and since < PUSH_CONFIRM_S:
            return {**out, "state": "pending", "detail": f"in effect {since:.0f}s ago; waiting for the node to report it"}
        return {**out, "state": "error", "detail": f"in effect as {hostflags.push_label(a)}, but the node still reports {hostflags.push_label(rep)}"}
    if entry.get("state") == "cancelled" and time.time() - entry["at"] < PUSH_CANCEL_SHOW_S:
        return {**out, "state": "cancelled", "detail": entry.get("detail") or "cancelled"}
    return {**out, "state": "applied", "detail": "the node reports it" if confirms else "in effect"}


def _cluster_settings_state():
    req = hostflags.load_settings_request()
    lease = clusterhelper._read(clusterhelper.LEASE_FILE) or {}
    idle, why = clusterhelper.cluster_idle()
    return {"active": hostflags.load_settings(),
            "pending": req,
            "pending_wait": None if not req or idle else why,
            "manager": clusterhelper.manager_host(),
            "handover_wait": lease.get("handover_wait")}


@api_v1.route("/cluster/ntp")
def cluster_ntp():
    """NTP mesh (live NTP-on MANAGER-capable non docker hosts) and per-host-OS join config. ?host=<name> omits that host from its own server list; ?subnet=192.168.1.0/24 sets who servers answer."""
    servers = clusterhelper.ntp_servers()
    me_ = (request.args.get("host") or "").strip()
    others = [s["ip"] for s in servers if hostflags._host_key(s["host"]) != hostflags._host_key(me_)]
    subnet = request.args.get("subnet") or "192.168.1.0/24"
    net, _, bits = subnet.partition("/")
    mask = ".".join(str((0xFFFFFFFF << (32 - int(bits or 24)) >> i) & 0xFF) for i in (24, 16, 8, 0))
    all_ips = [s["ip"] for s in servers]
    cfg = {
        "chrony_server": "\n".join(["# testrunner cluster NTP mesh"] +
                                    [f"server {ip} iburst" for ip in others] +
                                    ["local stratum 10 orphan", f"allow {subnet}"]),
        "chrony_client": "\n".join(["# testrunner cluster NTP mesh"] +
                                    [f"server {ip} iburst" for ip in all_ips]),
        "ntpd_server": "\n".join(["# testrunner cluster NTP mesh"] +
                                  [f"server {ip} iburst" for ip in others] +
                                  ["tos orphan 10", f"restrict {net} mask {mask} nomodify notrap"]),
        "ntpd_client": "\n".join(["# testrunner cluster NTP mesh"] +
                                  [f"server {ip} iburst" for ip in all_ips]),
        "windows_client": "\n".join([
            r'reg add HKLM\SYSTEM\CurrentControlSet\Services\W32Time\Config /v MinPollInterval /t REG_DWORD /d 6 /f',
            r'reg add HKLM\SYSTEM\CurrentControlSet\Services\W32Time\Config /v MaxPollInterval /t REG_DWORD /d 10 /f',
            'w32tm /config /manualpeerlist:"' + " ".join(f"{ip},0x8" for ip in all_ips)
            + '" /syncfromflags:manual /update',
            "net stop w32time", "net start w32time", "w32tm /resync /rediscover"]),
    }
    return ok({"servers": servers, "subnet": subnet, "configs": cfg},
              links={"setup": "/testsrc/ntp_cluster_setup.md"})


@api_v1.route("/cluster/settings", methods=["GET", "PUT"])
def cluster_settings():
    """Roles, preferred manager, per-host NTP and run slots. PUT one change: {"host", "role": "MANAGER+WORKER"|"WORKER"|"MANAGER"|null}, {"host", "ntp": true|false} or {"preferred_manager": host|null}; takes effect when the cluster is idle (shown "pending").
    {"host", "slots": n}: runs that host takes at once, 1..hostflags.MAX_SLOTS, default 1; takes effect on the next cluster tick.
    {"host", "native_only": true|false}: the planner sends that host only runs native to it (hostflags.native_fit) and runs
    pinned to it by name; takes effect on the next plan."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        if "native_only" in body:
            try:
                hostflags.set_native_only(body.get("host"), body["native_only"])
            except ValueError as e:
                return err("bad_request", str(e), 400)
            except OSError as e:
                return err("write_failed", f"could not write {hostflags.SETTINGS_FILE}: {e}", 500)
            return ok(_cluster_settings_state())
        if "slots" in body:
            try:
                hostflags.set_slots(body.get("host"), body["slots"])
            except ValueError as e:
                return err("bad_request", str(e), 400)
            except OSError as e:
                return err("write_failed", f"could not write {hostflags.SETTINGS_FILE}: {e}", 500)
            return ok(_cluster_settings_state())
        change = {k: body[k] for k in ("host", "role", "ntp", "preferred_manager") if k in body}
        if not any(k in change for k in ("role", "ntp", "preferred_manager")):
            return err("bad_request", "give one of 'role', 'ntp' or 'preferred_manager'", 400)
        want = hostflags.wanted_settings()
        workers = clusterhelper.live_workers()
        try:
            if "role" in change:
                role = hostflags.normalize_role(change["role"])
                want["roles"].pop(hostflags._key_in(change.get("host") or "", want["roles"]), None)
                if role:
                    want["roles"][str(change.get("host") or "")] = role
            pm = change.get("preferred_manager") if "preferred_manager" in change else want["preferred_manager"]
            if pm:
                role = hostflags.role_of(pm, want) or (clusterhelper._find_worker(pm, workers) or {}).get("role")
                if not role:
                    raise ValueError(f"{pm} has no known role (not checked in, unmapped)")
                if "MANAGER" not in hostflags.ROLE_TYPES[role]:
                    raise ValueError(f"{pm} is the preferred manager and would have role {role}; "
                                     "give it a MANAGER role or pick another preferred manager first")
            hostflags.request_settings(change, by=clusterhelper.me())
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {hostflags.SETTINGS_REQUEST_FILE}: {e}", 500)
        clusterhelper.apply_pending_settings()
    return ok(_cluster_settings_state())


@api_v1.route("/cluster/manager-policy", methods=["GET", "PUT"])
def cluster_manager_policy():
    """Avoid-manager switch. PUT {"avoid_manager": false} lets every queue path use the manager like any worker; true (default) keeps avoid_manager tests off it while another capable host is up."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("avoid_manager"), bool):
            return err("bad_request", "give 'avoid_manager': true|false", 400)
        try:
            hostflags.set_avoid_manager(body["avoid_manager"])
        except OSError as e:
            return err("write_failed", f"could not write {hostflags.MANAGER_POLICY_FILE}: {e}", 500)
    return ok({"avoid_manager": hostflags.avoid_manager_on(), "manager": clusterhelper.manager_host()})


@api_v1.route("/cluster/priority", methods=["GET", "PUT"])
def cluster_priority():
    """Priority group: hosts (or globs) the planner fills first. PUT {"add": name} or {"remove": name}."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        on = "add" in body
        try:
            hostflags.set_priority(body.get("add") if on else body.get("remove"), on)
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {hostflags.PRIORITY_FILE}: {e}", 500)
    return ok({"hosts": hostflags.load_priority()})


@api_v1.route("/cluster/host-urls", methods=["GET", "PUT"])
def cluster_host_urls():
    """Where a browser reaches each host (clusterhelper.host_url): URL in use, source, advertised. PUT {"host": name, "url": "http://addr:port"} pins one ("" clears)."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        try:
            clusterhelper.set_url_override(body.get("host"), body.get("url"))
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {clusterhelper.URLS_FILE}: {e}", 500)
    urls = clusterhelper.load_url_overrides()
    hosts = {}
    for h, hb in sorted(clusterhelper.live_workers().items()):
        url, source = clusterhelper.host_url(h, hb, urls)
        hosts[h] = {"url": url, "source": source, "public_url": hb.get("public_url"),
                    "candidates": hb.get("api_candidates") or [], "container": bool(hb.get("container"))}
    return ok({"hosts": hosts, "overrides": urls, "me": clusterhelper.me()})


@api_v1.route("/registry/snapshot")
def registry_snapshot():
    """This host's testlist registry as plain data, paths relative to sourcedir; workers install the manager's instead of
    exec'ing every testlist over their mount (test_runner registry feed). gzip when the caller accepts it."""
    import gzip
    import json as _json
    body = _json.dumps({"data": test_runner.registry_snapshot()}, default=str).encode("utf-8")
    from flask import make_response
    resp = make_response(body)
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "no-store"
    if "gzip" in (request.headers.get("Accept-Encoding") or ""):
        resp.set_data(gzip.compress(body, compresslevel=5))
        resp.headers["Content-Encoding"] = "gzip"
    return resp


@api_v1.route("/registry/feed")
def registry_feed():
    """Whether this host's registry is the manager's snapshot, its revision, and the last fetch or fetch error."""
    return ok(test_runner.feed_status())


@api_v1.route("/ping")
def ping():
    """Host name answering at this address (open to any origin; used by the Instances page)."""
    import authz
    resp, status = ok({"host": clusterhelper.me(), "require_token": authz.require_token_active()})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"
    return resp, status


def _worker_proxy(fn, *fields):
    """Run a clusterremote.proxy_* call for a HTTP-transport worker; fields are read from the JSON body."""
    body = request.get_json(silent=True) or {}
    try:
        return ok(fn(*[body.get(f) for f in fields]))
    except (ValueError, TypeError) as e:
        return err("bad_request", str(e), 400)
    except OSError as e:
        return err("write_failed", f"{type(e).__name__}: {e}", 500)


def _hub_call(fn):
    """Run a clusterhub call with the JSON body; ValueError -> 400."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return err("bad_request", "JSON object required", 400)
    try:
        return ok(fn(body))
    except (ValueError, TypeError, KeyError) as e:
        return err("bad_request", f"{type(e).__name__}: {e}", 400)


@api_v1.route("/cluster/hub/join", methods=["POST"])
def cluster_hub_join():
    """Manager hub: a node announces itself after reading the lease-file beacon. {"host", "sent_at"} -> {"active", "epoch", "manager", "clock_skew", ...}; active=false = not the manager."""
    return _hub_call(clusterhub.HUB.join)


@api_v1.route("/cluster/hub/sync", methods=["POST"])
def cluster_hub_sync():
    """Manager hub, once per TICK per node: {"host", "hb", "ready", "done": {key: record}} -> {"item", "stops", "controls", "done_ack", ...}."""
    return _hub_call(clusterhub.HUB.sync)


@api_v1.route("/cluster/hub/workers")
def cluster_hub_workers():
    """Manager hub: live workers {host: heartbeat}, for pages served by other nodes. active=false on a host that is not the manager."""
    if not clusterhub.HUB.active:
        return ok({"active": False, "workers": {}})
    return ok({"active": True, "workers": clusterhelper.live_workers()})


@api_v1.route("/cluster/traffic", methods=["GET", "PUT", "DELETE"])
def cluster_traffic():
    """API calls this runner served, per caller and route: ?minutes=5&by=pair|route|caller&top=50.
    PUT {"log": "off"|"on"|"quiet"} sets the one-line access log; DELETE clears the counts."""
    import apitraffic
    try:
        if request.method == "PUT":
            body = request.get_json(silent=True) or {}
            if "log" in body:
                apitraffic.set_log(body["log"])
        elif request.method == "DELETE":
            apitraffic.reset()
        return ok(apitraffic.summary(request.args.get("minutes", 5, type=int), request.args.get("by", "pair"),
                                     request.args.get("top", 50, type=int)))
    except ValueError as e:
        return err("bad_request", str(e), 400)


@api_v1.route("/cluster/hub/state")
def cluster_hub_state():
    """Manager hub internals: epoch, nodes (seconds since last sync), queued / handed-over items, undelivered done records."""
    return ok(clusterhub.HUB.summary())


@api_v1.route("/cluster/hub/request", methods=["POST"])
def cluster_hub_request():
    """A node forwards a batch submit / cancel: {"name": "submit__<id>.json", "payload"} -> filed in cluster/requests/ on this (manager's) mount."""
    def file_it(body):
        if not clusterhub.HUB.active:
            return {"ok": False}
        name = body.get("name")
        if not isinstance(name, str) or not clusterhub.REQUEST_FILE.fullmatch(name) or not isinstance(body.get("payload"), dict):
            raise ValueError("bad request file")
        clusterhelper._write(os.path.join(clusterhelper.REQUESTS_DIR, name), body["payload"])
        clusterhelper._wake.set()
        return {"ok": True}
    return _hub_call(file_it)


def _to_manager(method, path, body=None, timeout=15):
    """None when this host is the manager; else the manager's answer to the same call, forwarded over the hub link."""
    import switchover
    if clusterhub.HUB.active:
        return None
    base = clusterhub.CLIENT.base
    if not base:
        return err("no_manager", "this host is not linked to a manager", 503)
    data, e = switchover._http(method, f"{base}/api/v1{path}", body, timeout=timeout)
    if e:
        code = int(e.split()[1]) if e.startswith("HTTP ") and e.split()[1].isdigit() else 502
        return err("manager", f"manager at {base}: {e}", code if code in (400, 404, 409, 410) else 502)
    return ok(data)


def _switch_manager_call(method, path, body=None):
    return _to_manager(method, f"/cluster/switchover{path}", body)


@api_v1.route("/cluster/switchover", methods=["GET", "POST", "DELETE"])
def cluster_switchover():
    """Graceful manager switchover while tests run, helpers/switchover.py.  GET -> state: idle, checking, ready, not_ready, stale,
    handing, done, failed or cancelled, with the target's self-checks and each node's ack.  POST {"target": host} starts the check;
    POST {"confirm": id} is the user's yes; DELETE cancels a check.  Any host answers; a non-manager forwards to the manager."""
    import switchover
    body = request.get_json(silent=True) or {}
    fwd = _switch_manager_call(request.method, "", body if request.method != "GET" else None)
    if fwd is not None:
        if request.method == "GET" and fwd[1] != 200:
            return ok(dict(switchover.status(), manager_error=fwd[0].get_json()["error"]["message"]))
        return fwd
    by = clusterhelper.me() + (f" via {request.remote_addr}" if request.remote_addr else "")
    try:
        if request.method == "GET":
            return ok(switchover.status())
        if request.method == "DELETE":
            return ok(switchover.cancel(by))
        if body.get("confirm"):
            return ok(switchover.confirm(body["confirm"], by))
        if body.get("target"):
            return ok(switchover.start(body["target"], by))
        return err("bad_request", "give 'target' to check or 'confirm': <id> to switch", 400)
    except switchover.SwitchError as e:
        return err("switchover", str(e), e.status)


@api_v1.route("/cluster/switchover/<phase>", methods=["POST"])
def cluster_switchover_phase(phase):
    """Host to host: prepare = the target's self-check and node probes, probe = a node acks it can reach the target,
    take = the old manager handed the lease over, abort = it took the lease back."""
    import switchover
    fn = {"prepare": switchover.prepare, "probe": switchover.probe, "take": switchover.take,
          "abort": switchover.abort}.get(phase)
    if not fn:
        return err("not_found", f"no switchover phase {phase}", 404)
    return _hub_call(fn)


@api_v1.route("/cluster/hub/control", methods=["POST"])
def cluster_hub_control():
    """A node forwards a pause/resume/stop for another host's run: {"host", "req": {run_id, command, ...}}."""
    def route(body):
        if not clusterhub.HUB.active:
            return {"ok": False}
        host = clusterhub.safe(body.get("host"), "host")
        req = body.get("req")
        if not isinstance(req, dict) or req.get("command") not in clusterhelper.CONTROL_COMMANDS:
            raise ValueError("bad control request")
        if clusterhub.HUB.knows(host):
            clusterhub.HUB.put_control(host, req)
        else:
            clusterhelper._write(os.path.join(clusterhelper.CONTROL_DIR, host,
                                              f"{time.time():.3f}__{os.urandom(4).hex()}.json"), req)
        return {"ok": True}
    return _hub_call(route)


@api_v1.route("/cluster/worker/heartbeat", methods=["POST"])
def cluster_worker_heartbeat():
    """HTTP transport (clusterremote): file a worker's heartbeat in cluster/workers/ for it, stamped with this host's clock."""
    return _worker_proxy_body(clusterremote.proxy_heartbeat)


def _worker_proxy_body(fn):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return err("bad_request", "JSON object required", 400)
    try:
        return ok(fn(body))
    except (ValueError, TypeError) as e:
        return err("bad_request", str(e), 400)
    except OSError as e:
        return err("write_failed", f"{type(e).__name__}: {e}", 500)


@api_v1.route("/cluster/worker/claim", methods=["POST"])
def cluster_worker_claim():
    """HTTP transport: {"host", "ready", "stop_key"} -> {"item": next inbox item or null, "stop": bool}; both are consumed."""
    return _worker_proxy(clusterremote.proxy_claim, "host", "ready", "stop_key", "controls")


@api_v1.route("/cluster/worker/done", methods=["POST"])
def cluster_worker_done():
    """HTTP transport: {"host", "key", "record"} -> file the item's done record for the manager."""
    return _worker_proxy(clusterremote.proxy_done, "host", "key", "record")


@api_v1.route("/cluster/worker/result", methods=["POST"])
def cluster_worker_result():
    """HTTP transport: {"run_id", "payload", "defer"} -> store result.json (and the pending pointer) for a run on another host."""
    return _worker_proxy(clusterremote.proxy_result, "run_id", "payload", "defer")


@api_v1.route("/results/pending")
def results_pending():
    """Runs with reports/<run_id>/result.json written but not yet merged into report.sqlite."""
    runs = resultstore.pending()
    return ok({"pending": runs, "count": len(runs)},
              links={"ingest": "/api/v1/results/ingest"})


@api_v1.route("/results/ingest", methods=["POST"])
def results_ingest():
    """Merge pending results now ({"run_id": ...} for one). Idempotent: returns the existing report_id if already merged."""
    body = request.get_json(silent=True) or {}
    try:
        if body.get("run_id"):
            merged = [(body["run_id"], resultstore.ingest(body["run_id"]))]
        else:
            merged = resultstore.ingest_pending(limit=body.get("limit"))
    except FileNotFoundError as e:
        return err("not_found", f"no result.json for that run: {e}", 404)
    return ok({"merged": [{"run_id": r, "report_id": v if isinstance(v, int) else None,
                           "error": v if isinstance(v, str) else None} for r, v in merged]})


@api_v1.route("/nodes/<path:hostname>/arch", methods=["PUT"])
def node_arch(hostname):
    """Map a host to an arch type in the shared host map, or {"arch": null} to unmap (back to detection); effective on that host's next run."""
    body = request.get_json(silent=True) or {}
    try:
        hmap = hostflags.set_host_arch(hostname, body.get("arch"))
    except ValueError as e:
        return err("bad_request", str(e), 400)
    except OSError as e:
        return err("write_failed", f"could not write {hostflags.HOST_MAP_FILE}: {e}", 500)
    arch = hmap.get(hostname)
    return ok({"hostname": hostname, "arch": arch,
               "host_flags": hostflags.expand(arch) if arch else None},
              links={"nodes": "/api/v1/nodes"})


@api_v1.route("/settings/theme", methods=["GET", "PUT"])
def settings_theme():
    """GET: saved global UI theme, its CSS and the form choices. PUT: validate, save, return the new CSS."""
    if request.method == "PUT":
        try:
            theme = uitheme.save(request.get_json(silent=True) or {})
        except ValueError as e:
            return err("bad_theme", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {uitheme.THEME_FILE}: {e}", 500)
    else:
        theme = uitheme.load()
    return ok({"theme": theme, "css": uitheme.css_vars(theme), "options": uitheme.options()},
              links={"preview": "/api/v1/settings/theme/preview", "page": "/settings"})


@api_v1.route("/settings/home-view", methods=["GET", "PUT"])
def settings_home_view():
    """GET: the front page mode. PUT {"mode": rows|tiles}: save it for every host."""
    if request.method == "PUT":
        try:
            homeview.save((request.get_json(silent=True) or {}).get("mode"))
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {homeview.VIEW_FILE}: {e}", 500)
    return ok({"mode": homeview.load(), "modes": list(homeview.MODES)}, links={"page": "/settings#homebox", "home": "/"})


@api_v1.route("/settings/process-check", methods=["GET", "PUT"])
def settings_process_check():
    """GET: the global testrun process cleanup check mode. PUT {"mode": off|diff|warn|task}: save it for every host."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        try:
            hostflags.set_process_check(body.get("mode"))
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {hostflags.SETTINGS_FILE}: {e}", 500)
    mode = hostflags.load_settings(fresh=True).get("process_check")
    return ok({"mode": mode, "modes": list(hostflags.PROCESS_CHECK_MODES)},
              links={"page": "/settings", "notes": "/api/v1/notes?kind=review&q=process%20cleanup"})


def _storage_state():
    import storagemove
    st = storagepaths.state()
    st["move"] = storagemove.job()
    st["default_plan"] = storagemove.default_plan()
    return st


_STORAGE_LINKS = {"check": "/api/v1/settings/storage/check", "move": "/api/v1/settings/storage/move",
                  "page": "/settings#storagebox"}


@api_v1.route("/settings/storage", methods=["GET", "PUT"])
def settings_storage():
    """GET: every write location, its path on this host and where it comes from, the running move, the moves that
    reach the defaults. PUT {"key", "path" | null, "host"?, "fresh"?}: set a path without moving data; null drops
    it back to its default. A live key whose current place holds data needs "fresh": true, since the new place
    starts without that data; use the move for that instead."""
    if request.method == "PUT":
        body = request.get_json(silent=True) or {}
        key, new, host = body.get("key"), body.get("path"), body.get("host")
        if key not in storagepaths.KEYS:
            return err("bad_request", f"key is one of {', '.join(storagepaths.KEYS)}", 400)
        spec = storagepaths.KEYS[key]
        cur = storagepaths.path(key)
        has_data = os.path.isfile(cur) if spec["kind"] != "dir" else (
            os.path.isdir(cur) and any(True for _ in os.scandir(cur)))
        target = storagepaths.absolute(new) if new else storagepaths.absolute(spec["default"])
        if spec["live"] and has_data and target != cur and not os.path.exists(target) and not body.get("fresh"):
            return err("has_data", f"{cur} holds data and {target} does not: move it with POST "
                       f"{_STORAGE_LINKS['move']}, or send fresh: true to start empty there", 409)
        try:
            if host:
                storagepaths.save(hosts={host: {key: new}}, note={"key": key, "set": new, "for_host": host})
            else:
                storagepaths.save({key: new}, note={"key": key, "set": new})
        except ValueError as e:
            return err("bad_request", str(e), 400)
        except OSError as e:
            return err("write_failed", f"could not write {storagepaths.CONFIG_FILE}: {e}", 500)
    return ok(_storage_state(), links=_STORAGE_LINKS)


@api_v1.route("/settings/storage/check", methods=["POST"])
def settings_storage_check():
    """POST {"key", "path", "allow_stale"?}: the filesystem checks for path as key's new place on this host, plus
    whether the cluster lets a move start now."""
    import storagemove
    body = request.get_json(silent=True) or {}
    if body.get("key") not in storagepaths.KEYS or not body.get("path"):
        return err("bad_request", f"key, one of {', '.join(storagepaths.KEYS)}, and path are required", 400)
    try:
        res = storagemove.check(body["key"], body["path"])
    except storagemove.MoveError as e:
        return err("bad_request", str(e), 400)
    res["cluster"] = storagemove.cluster_gate(bool(body.get("allow_stale")))
    res["can_move"] = res["ok"] and storagepaths.KEYS[body["key"]]["live"] and all(
        r["ok"] is not False for r in res["cluster"])
    return ok(res, links=_STORAGE_LINKS)


@api_v1.route("/settings/storage/move", methods=["GET", "POST"])
def settings_storage_move():
    """GET: the running or last move. POST {"key", "path"} or {"defaults": true}, "verify": sha256|size,
    "allow_stale"?: start the move in the background; copy, verify, switch, keep the old copy renamed."""
    import storagemove
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("defaults"):
            moves = [{"key": p["key"], "to": p["to"]} for p in storagemove.default_plan()]
            if not moves:
                return err("nothing_to_do", "every live key is at its default already", 409)
        elif body.get("key") in storagepaths.KEYS and body.get("path"):
            moves = [{"key": body["key"], "to": body["path"]}]
        else:
            return err("bad_request", "send key and path, or defaults: true", 400)
        try:
            storagemove.start_job(moves, verify=body.get("verify") or "sha256",
                                  allow_stale=bool(body.get("allow_stale")))
        except storagemove.MoveError as e:
            return err("busy", str(e), 409)
    return ok(storagemove.job(), links=_STORAGE_LINKS)


@api_v1.route("/settings/theme/preview", methods=["POST"])
def settings_theme_preview():
    """CSS for a candidate theme without saving it."""
    try:
        theme = uitheme.validate(request.get_json(silent=True) or {})
    except ValueError as e:
        return err("bad_theme", str(e), 400)
    return ok({"theme": theme, "css": uitheme.css_vars(theme)})
