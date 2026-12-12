"""New project: a new parent container with a mock launch testlist, a starter for its code, and its source.

plan()   what creating it would do, writing nothing: one composehelper.plan per source container, merged
apply()  composehelper.apply on the merged plan

What the body picks:
    target   the boot unit the launch testlist starts: {test} cuts the launch from a testlist or copies a VM config,
             {template: backend, values} writes a new VM config from that emulator's VM_TEMPLATE, launchplan.py
    role     the code role of /testsrc/patterns/newproj.json; starter is the testlist of that role copied as the
             first build, with src_dir set to where source puts the code. When it is the target's testlist, it is
             copied whole and once more as the cut launch, so both share one file layout
    source   {git: token of POST /git/inspect} into GIT_SRC_DIR, {empty: true} for src/, {path} for a folder in place
    examples testlists copied whole
The PARENT takes name, archtype, platform and description from the body, switches from the role and the kinds
copied, and the modifiers, run groups and cascades the copies use. Builds and tool outputs are borrowed.
"""

import copy
import os

import apphelpers
import composehelper
import githelper
import launchplan
import patterns
import stepplan
import testsrcpaths
import vmconfig

CARRIED_PARENT_KEYS = ("modifiers", "run_groups", "cascades")
SRC_DIRS = {"git": "GIT_SRC_DIR", "empty": "src"}      # source kind -> folder in the new project


def _kind_switches(kinds):
    """PARENT switches for a set of testlist kinds: those of every role whose kind is in the set."""
    out = {}
    for r in patterns.table()["roles"]:
        if r.get("kind") in kinds:
            out.update(copy.deepcopy(r.get("parent") or {}))
    return out


def test_id(dirname, filename):
    """The test id a file in a new container gets: folder and file stem, each with _ written as -."""
    stem = filename[len("__testlist__"):-3] if filename.startswith("__testlist__") else filename[:-3]
    return f"{dirname.replace('_', '-')}.{stem.replace('_', '-')}"


def _labels(steps):
    return [{"action": s.get("action") or f"use {s.get('use')}", "title": s.get("title") or s.get("description") or ""}
            for s in steps if isinstance(s, dict)]


def _one_cell(graph, nid, cell):
    """graph with nid booting only the VM config and modifiers of one cell."""
    base, mods = vmconfig.split_cell(cell)
    keep = [e for e in graph["edges"] if not (e["to"] == nid and (
        (e["kind"] == "boot" and e["from"] != f"vm:{base}") or (e["kind"] == "hw" and e["label"] not in mods)))]
    return {**graph, "edges": keep}


def plan(body, graph_of, container_of, kind_of, known):
    """body: see the module doc, plus name, archtype, platform, description?, project?: {id} | {new: name}.
    graph_of(container) -> composehelper.composition graph or None; container_of(test) -> container id or None;
    kind_of(test) -> its kind; known: existing container ids."""
    checks = []

    def check(level, text, detail=""):
        if not any(c["level"] == level and c["text"] == text for c in checks):
            checks.append({"level": level, "text": text, "detail": detail, "items": []})

    name = str(body.get("name") or "").strip()
    archtype = str(body.get("archtype") or "").strip()
    platform = str(body.get("platform") or "").strip()
    role = patterns.role(body.get("role") or "none")
    target = body.get("target") or {}
    starter = str(body.get("starter") or "").strip() if role and role.get("kind") else ""
    source = body.get("source") or {}
    project = body.get("project") or None
    tdir_name = composehelper.target_dirname(name)
    tdir = os.path.join(testsrcpaths.SOURCEDIR, tdir_name)
    tid = apphelpers.container_id(name, archtype) if name and archtype else ""

    if not composehelper.NAME_RE.match(name):
        check("error", "Give the new project a name", "Letters, digits, '_', '-' and '.', starting with a letter or digit.")
    elif os.path.exists(tdir):
        check("error", f"sourcedir/{tdir_name} already exists", "Pick another name.")
    if not archtype or not platform:
        check("error", "Give the archtype and the platform", "The platform is the home page section it is filed under.")
    if tid and tid in known:
        check("error", f"A container {tid} already exists", "Pick another name.")
    if role is None:
        check("error", f"Unknown code role {body.get('role')}", "GET /api/v1/patterns lists the roles.")
    elif role.get("kind") and not starter:
        check("warn", f"No starter testlist for '{role['label']}'",
              "Its PARENT switches are set; pick one of GET /api/v1/patterns/options?role= or add a build testlist later.")
    if not (target.get("test") or target.get("template") or starter or body.get("examples")):
        check("error", "Pick what the project starts", "A boot unit or an emulator template to launch, or a code role.")

    # where the code goes
    files, src_dir = [], None
    if source.get("git"):
        if not githelper.staged(str(source["git"])):
            check("error", "The git clone is not staged", "Inspect the URL again: POST /api/v1/git/inspect.")
        files.append({"dst": os.path.join(tdir, SRC_DIRS["git"]), "git": str(source["git"]), "kind": "source", "size": 0})
        src_dir = "{projbasedir}{projdir}/" + SRC_DIRS["git"]
    elif source.get("empty"):
        files.append({"dst": os.path.join(tdir, SRC_DIRS["empty"]), "mkdir": True, "kind": "source", "size": 0})
        src_dir = "{projbasedir}{projdir}/" + SRC_DIRS["empty"]
    elif source.get("path"):
        src_dir = os.path.abspath(str(source["path"]))
        if not (src_dir.startswith(testsrcpaths.TESTSRC_BASE.rstrip("/") + "/") and os.path.isdir(src_dir)):
            check("error", f"{src_dir} is not a folder under {testsrcpaths.TESTSRC_BASE}")
    if src_dir and not starter:
        check("info", "No starter testlist builds the source", "It is put in place; add a build testlist that uses it.")

    # what each picked testlist becomes
    asks = {}
    for t, as_ in ([(str(target["test"]), "launch")] if target.get("test") else []) \
            + ([(starter, "starter")] if starter else []) + [(str(t), "example") for t in body.get("examples") or []]:
        if asks.get(t) == "launch" and as_ == "starter":
            asks[t] = "both"            # copied whole as the starter, and once more cut to the launch
        elif t in asks:
            check("error", f"{t} is picked twice", f"as the {asks[t]} and as the {as_}; pick another one.")
        else:
            asks[t] = as_
    by_source = {}
    for t in asks:
        src = container_of(t)
        if not src:
            check("error", f"Unknown testlist {t}")
            continue
        by_source.setdefault(src, []).append(t)

    merged = {"files": files, "rewrites": [], "kept": [], "pins": [], "tool_refs": [], "binaries": [], "_updates": {}}
    parent = {"name": name, "archtype": archtype, "platform": platform,
              "description": str(body.get("description") or "").strip() or f"New project {name}."}
    kinds, dst_owner, total, launch, start, both = set(), {}, 0, None, None, None
    for src, src_tests in by_source.items():
        graph = graph_of(src)
        if graph is None:
            check("error", f"{src} has no directory on disk")
            continue
        node_of = {n.get("test"): n for n in graph["nodes"] if n.get("test")}
        configs, rename = {}, {}
        for t in src_tests:
            n = node_of.get(t)
            if not n:
                check("error", f"{t} is not a testlist of {src}")
                continue
            cfg = composehelper._literal(os.path.join(graph["dir"], n["file"])) or {}
            if asks[t] == "launch" and n["kind"] == "vm":
                launch = {"test": test_id(tdir_name, n["file"]), "from": t, "backend": cfg.get("vm_backend") or "86box",
                          "cell": None, "steps": _labels(vmconfig.boot_steps(cfg)) + [{"action": "hold", "title": "then its teardown"}]}
            elif asks[t] == "launch":
                got = launchplan.launch_config(cfg, t, str(target.get("machine") or ""), stepplan.load_plan(graph["dir"]))
                if not got:
                    check("error", f"{t} starts no emulator", "Pick a boot unit from GET /api/v1/patterns/targets.")
                    continue
                configs[n["id"]], cut = got
                rename[n["id"]] = launchplan.LAUNCH_FILE
                cell = (cfg.get("vm_matrix") or {}).get("default")
                if cell:
                    configs[n["id"]]["vm_matrix"] = {**cfg["vm_matrix"], "ids": [vmconfig.split_cell(cell)[0]]}
                    graph = _one_cell(graph, n["id"], cell)
                launch = {"test": test_id(tdir_name, launchplan.LAUNCH_FILE), "from": t, "backend": cut["backend"],
                          "cell": cell, "wait": cut["wait"], "steps": _labels(cut["steps"])}
            elif asks[t] in ("starter", "both"):
                start = {"test": test_id(tdir_name, n["file"]), "from": t, "src_dir": src_dir}
                if src_dir:
                    configs[n["id"]] = {**cfg, "src_dir": src_dir}
                if asks[t] == "both":
                    both = (n["id"], cfg, stepplan.load_plan(graph["dir"]))
        items = [node_of[t]["id"] for t in src_tests if t in node_of]
        if (graph["parent"].get("archtype") or "").lower() != archtype.lower():
            check("warn", f"{src} is a {graph['parent'].get('archtype')} container",
                  f"Its testlists are copied into a {archtype} project; check their start steps.")
        p = composehelper.plan(graph, {"target": {"name": name}, "items": items, "project": project,
                                       "own_tools": [i for i in items if i.startswith("tool:")],
                                       "configs": configs, "rename": rename}, known)
        for c in p["checks"]:
            if c["level"] == "ok" or c["text"].startswith(("A container ", "Give the new container", "sourcedir/")):
                continue
            check(c["level"], c["text"], c["detail"])
        if both:
            nid, on_disk, splan = both
            both = None
            f = next((x for x in p["files"] if x.get("node") == nid), None)
            got = f and launchplan.launch_config({**on_disk, **p["_updates"].get(f["dst"], {})}, starter,
                                                 str(target.get("machine") or ""), splan)
            if not got:
                check("error", f"{starter} starts no emulator", "Pick a boot unit from GET /api/v1/patterns/targets.")
            else:
                lcfg, cut = got
                dst = os.path.join(tdir, launchplan.LAUNCH_FILE)
                p["files"].append({**f, "dst": dst, "kind": "launch"})
                p["_updates"][dst] = {k: v for k, v in lcfg.items() if on_disk.get(k) != v}
                launch = {"test": test_id(tdir_name, launchplan.LAUNCH_FILE), "from": starter, "backend": cut["backend"],
                          "cell": (on_disk.get("vm_matrix") or {}).get("default"), "wait": cut["wait"],
                          "steps": _labels(cut["steps"])}
        for f in p["files"]:
            if dst_owner.setdefault(f["dst"], f["src"]) != f["src"]:
                check("error", f"Two picks write {os.path.relpath(f['dst'], tdir)}",
                      f"{dst_owner[f['dst']]} and {f['src']}. Leave one of them out.")
                continue
            if f not in merged["files"]:
                merged["files"].append(f)
        total += p["total_bytes"]
        merged["_updates"].update(p["_updates"])
        for k in ("rewrites", "kept", "pins", "tool_refs", "binaries"):
            merged[k] += [x for x in p[k] if x not in merged[k]]
        for k in CARRIED_PARENT_KEYS:
            if isinstance(p["parent"].get(k), dict):
                parent[k] = {**copy.deepcopy(p["parent"][k]), **parent.get(k, {})}
        kinds |= {kind_of(n["test"]) for n in graph["nodes"] if n["id"] in p["copied"] and n.get("test")}

    if target.get("template"):
        try:
            cfg, text, seeds = launchplan.from_template(str(target["template"]), tdir, name, target.get("values") or {})
        except KeyError as e:
            check("error", str(e).strip("'\""))
        else:
            fname = f"__testlist__vm_{launchplan.LAUNCH_VM_ID}.py"
            merged["files"] += [{"dst": os.path.join(tdir, fname), "text": text, "kind": "launch", "size": len(text)}]
            merged["files"] += [{"dst": s, "mkdir": True, "kind": "seed", "size": 0} for s in seeds]
            kinds.add("tests-vm")
            launch = {"test": test_id(tdir_name, fname), "from": f"template {target['template']}",
                      "backend": str(target["template"]), "cell": None,
                      "steps": _labels(vmconfig.boot_steps(cfg)) + [{"action": "hold", "title": "then its teardown"}]}
    if not launch and start:
        launch = {**start, "backend": "host", "cell": None, "steps": []}
    if not launch:
        check("info", "Nothing to launch", "No boot unit, template or starter is picked; the check run is skipped.")

    parent.update(_kind_switches(kinds | {(role or {}).get("kind")}))
    if merged["pins"]:
        parent.update({"build_tracker": True, "ab_testing": True})
        parent["build_slots"] = sorted(set(parent.get("build_slots") or ["A", "B"]) | {p["slot"] for p in merged["pins"]})
    if merged["tool_refs"]:
        parent["tool_registry"] = True
    if total > composehelper.SIZE_WARN:
        check("warn", f"Copies {total / 1e6:.0f} MB", "Mostly disk images of the boot unit; a VM config or a template copies less.")
    if not any(c["level"] in ("error", "warn") for c in checks):
        check("ok", "No collisions found")
    return {"target": {"name": name, "container": tid, "dir": tdir, "dirname": tdir_name, "archtype": archtype},
            "sources": sorted(by_source), "role": (role or {}).get("id"), "parent": parent, "total_bytes": total,
            "launch": launch, "starter": start, "src_dir": src_dir,
            **merged, "project": project, "checks": checks,
            "ok": not any(c["level"] == "error" for c in checks)}


def apply(p, reload):
    """Create what plan() describes; composehelper.apply rolls back on failure."""
    return composehelper.apply(p, p["sources"], reload)
