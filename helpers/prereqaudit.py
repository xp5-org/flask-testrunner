"""Container prereqs audit and deploy plan.

audit() reads a container's testlists and reports what they declare a host must have, which testlists declare
nothing, the tools their host steps run without declaring, and the runtime prereqs of the builds they run, their
own and those depends_on parents lend. plan() turns the entries into install work: apt packages, pip modules,
docker components whose docker/pkgs lists cover them, paths the shared mount brings and paths a host must install,
builds the runner places, and notes. export() writes a plan as docker/pkgs/project-<name>.apt and .pip, which the
image's PROJECTS build arg installs. Read only except export; nothing is installed here.
"""

import glob
import os
import re

import buildhelper
import hostflags
import toolaudit

TESTSRC = os.environ.get("TESTSRC") or "/testsrc"
DOCKER_DIR = os.path.join(TESTSRC, "docker")
SHARED_ROOTS = (TESTSRC + "/",)

FLAG_PLATFORM = {"WIN_PHY": "windows", "APPLE_SILICON": "macos", "LINUX_PHY": "linux", "LINUX_VIRT": "linux",
                 "FREEBSD": "freebsd", "OPENSOLARIS": "solaris"}

# Deploy targets: the host flags each provides. A docker container lacks LINUX_PHY, it cannot insmod.
# Shell builtins never need a package; these command words come from a component, not apt.
BUILTINS = {"command", "type", "hash", "ulimit", "umask", "alias", "wait", "jobs", "pushd", "popd", "let"}
BIN_COMPONENT = {"wcl": "watcom", "wcl386": "watcom", "wlink": "watcom", "wasm": "watcom", "wmake": "watcom"}

TARGETS = {"docker": ["LINUX_VIRT"], "kvm": ["LINUX_PHY", "LINUX_VIRT"], "linux": ["LINUX_PHY", "LINUX_VIRT"]}


def target_flags(target):
    """The flags a deploy target provides, None for every testlist."""
    if not target or target == "all":
        return None
    t = str(target)
    if t.lower() in TARGETS:
        return set(TARGETS[t.lower()])
    return set(hostflags.ARCH_TYPES.get(t.upper(), [t.upper()]))


def target_platform(flags):
    plats = {FLAG_PLATFORM.get(f) for f in flags or ()} - {None}
    return plats.pop() if len(plats) == 1 else None


def _flags_of(host_flag):
    if not host_flag:
        return []
    return [f.strip() for f in re.split(r"[,+ ]+", str(host_flag)) if f.strip()]


def runs_on(host_flag, flags):
    """True when a testlist with this host_flag can run on a host providing flags."""
    need = _flags_of(host_flag)
    return flags is None or not need or all(f in flags for f in need)


def _declared_bins(entries):
    out = set()
    for e in entries:
        kind, _, name = str(e).partition(":")
        if kind == "bin":
            out.add(os.path.basename(name.strip()))
    return out


def undeclared_tools(cfg, entries):
    """Command words the host steps run that no bin: entry names; the gap the step-time tools line shows."""
    have = _declared_bins(entries)
    out = []
    for row in toolaudit.audit_config(cfg):
        tool = row["tool"]
        if "/" in tool or "{" in tool or "$" in tool or "=" in tool or not re.match(r"^[A-Za-z0-9_.+-]+$", tool):
            continue
        if tool not in have and tool not in out and tool not in BUILTINS and not toolaudit.essential_bin(tool) \
                and tool not in getattr(toolaudit, "WINDOWS_ONLY_BINS", ()) \
                and toolaudit.BIN_PATHS.get(tool) not in entries:
            out.append(tool)
    return out


def _newest_builds(container, lanes=None, platform=None):
    """Newest registered build per (lane, platform) of a container, optionally only some lanes or one platform."""
    seen, out = set(), []
    for b in buildhelper.list_builds(container, 400):
        key = (b.get("output_key") or "", b.get("platform") or "")
        if key in seen or (lanes is not None and key[0] not in lanes):
            continue
        if platform and key[1] and key[1] != platform:
            continue
        seen.add(key)
        out.append(b)
    return out


def build_prereqs(container, platform=None):
    """[{container, lane, ref, platform, method, prereqs, packages}] for the newest builds a container's runs use:
    its own lanes and the lanes its depends_on parents lend."""
    rows = []
    sources = [(container, None)] + [(d["container"], set(d["lanes"])) for d in buildhelper.dependencies(container)]
    for owner, lanes in sources:
        if lanes is not None and not lanes:
            continue
        for b in _newest_builds(owner, lanes, platform):
            rp = buildhelper.build_runtime_prereqs(b) or {}
            rows.append({"container": owner, "lane": b.get("output_key"), "ref": b.get("ref"),
                         "platform": b.get("platform"), "method": rp.get("method"),
                         "prereqs": list(rp.get("prereqs") or []), "packages": dict(rp.get("packages") or {})})
    return rows


def audit(container, tests, target=None, only=None, check=False):
    """tests = [(test_id, full_path, meta, cfg)] of one container. only = test ids to keep, None for all."""
    flags = target_flags(target)
    platform = target_platform(flags)
    builds = build_prereqs(container, platform)
    build_libs = {e for b in builds for e in b["prereqs"] if e.startswith("lib:")}
    rows, excluded = [], []
    for tid, path, meta, cfg in tests:
        if only and tid not in only:
            continue
        cfg = cfg or {}
        hf = cfg.get("host_flag") or meta.get("host_flag")
        if not runs_on(hf, flags):
            excluded.append({"test": tid, "host_flag": hf})
            continue
        lists = toolaudit.config_prereqs(cfg)
        own = lists.get("", [])
        every = sorted({e for v in lists.values() for e in v})
        kind = ("service" if cfg.get("service") else "tool_build" if cfg.get("tool_build")
                else "build_tool" if cfg.get("build_tool") else "is_tool" if cfg.get("is_tool")
                else "vm_config" if cfg.get("vm_config") else "consumer" if cfg.get("vm_matrix") else "test")
        rows.append({"test": tid, "file": os.path.relpath(path, TESTSRC) if path else None, "kind": kind,
                     "host_flag": hf, "run_group": cfg.get("run_group") or "",
                     "declares": bool(own), "prereqs": own,
                     "prereq_python": toolaudit.prereq_python(cfg) if cfg.get("prereq_python") else None,
                     "members": {m: v for m, v in lists.items() if m},
                     "undeclared_tools": undeclared_tools(cfg, every),
                     "suggested_missing": [e for e in toolaudit.suggest_prereqs(cfg) if e not in every],
                     "hand_listed_build_libs": sorted(e for e in every if e in build_libs)})
    gaps_tools = {}
    for r in rows:
        for t in r["undeclared_tools"]:
            gaps_tools.setdefault(t, []).append(r["test"])
    entries = {}
    for r in rows:
        for e in r["prereqs"] + [x for v in r["members"].values() for x in v]:
            entries.setdefault(e, set()).add(r["test"])
    for b in builds:
        for e in b["prereqs"]:
            entries.setdefault(e, set()).add(b["ref"])
    packages = {k: v for b in builds for k, v in b["packages"].items()}
    tools = [{"container": d["container"], "tools": d["tools"]} for d in buildhelper.dependencies(container) if d["tools"]]
    return {
        "container": container, "target": target or "all", "flags": sorted(flags) if flags else None,
        "platform": platform,
        "coverage": {"testlists": len(rows) + len(excluded), "in_target": len(rows),
                     "declare_prereqs": sum(1 for r in rows if r["declares"]),
                     "no_prereqs": [r["test"] for r in rows if not r["declares"]],
                     "with_undeclared_tools": sum(1 for r in rows if r["undeclared_tools"]),
                     "hand_listing_build_libs": sum(1 for r in rows if r["hand_listed_build_libs"]),
                     "excluded": excluded},
        "gaps": {"undeclared_tools": {t: sorted(v) for t, v in sorted(gaps_tools.items())}},
        "depends_on": [{"container": d["container"], "lanes": d["lanes"], "tools": d["tools"], "slots": d["slots"]}
                       for d in buildhelper.dependencies(container)],
        "builds": [{k: b[k] for k in ("container", "lane", "ref", "platform", "method")} | {"prereqs": len(b["prereqs"])}
                   for b in builds],
        "borrowed_tools": tools,
        "testlists": rows,
        "plan": plan(entries, packages, implied={t: v for t, v in gaps_tools.items()}, check=check,
                     pythons=_pythons(rows)),
        "_builds": builds,
    }


def base_packages():
    """Packages docker/Dockerfile.base apt-installs, plus the ones every Ubuntu image has."""
    out = {"coreutils", "grep", "sed", "bash", "dash", "findutils", "diffutils", "gzip", "tar", "util-linux",
           "procps", "libc-bin", "libstdc++6", "libgcc-s1", "mawk"}
    try:
        text = open(os.path.join(DOCKER_DIR, "Dockerfile.base"), encoding="utf-8").read()
    except OSError:
        return out
    on = False
    for line in text.splitlines():
        raw = line.strip()
        if "apt-get install" in raw:
            on, raw = True, raw.split("apt-get install", 1)[1]
        elif not on or raw.startswith("#"):
            continue
        code = raw.split("#", 1)[0]
        for w in code.replace("\\", " ").split():
            if w == "&&":
                on = False
                break
            if re.match(r"^[a-z0-9][a-z0-9.+-]+$", w):
                out.add(w)
        if not code.rstrip().endswith("\\"):
            on = False
    if "build-essential" in out:
        out.update({"gcc", "g++", "make", "dpkg-dev", "libc6-dev"})
    return out


def _apt_lists():
    """{component: set of packages} from docker/pkgs/*.apt, project lists left out."""
    out = {}
    for f in sorted(glob.glob(os.path.join(DOCKER_DIR, "pkgs", "*.apt"))):
        comp = os.path.basename(f)[:-4]
        if comp.startswith("project-"):
            continue
        out[comp] = set(toolaudit.docker_packages(comp) or [])
    return out


def _opt_components():
    """{"/opt/<dir>": component} for the component Dockerfiles that install under /opt."""
    out = {}
    for f in sorted(glob.glob(os.path.join(DOCKER_DIR, "*.Dockerfile"))):
        comp = os.path.basename(f)[:-len(".Dockerfile")]
        try:
            text = open(f, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for d in set(re.findall(r"/opt/([A-Za-z0-9_.+-]+)", text)):
            out.setdefault("/opt/" + d, comp)
    return out


def _pythons(rows):
    """{py: entry: interpreter} for testlists that set prereq_python; the check imports with that one."""
    out = {}
    for r in rows:
        if r.get("prereq_python"):
            for e in r["prereqs"] + [x for v in r["members"].values() for x in v]:
                if e.startswith("py:"):
                    out[e] = r["prereq_python"]
    return out


def plan(entries, packages=None, implied=None, check=False, pythons=None):
    """Install work for {entry: users}. packages = {soname: deb} from build records; implied = {tool: users} the
    host steps run undeclared, planned as bins and marked implied. check=True adds ok/detail for THIS host.
    pythons = {py: entry: interpreter} checks those imports with the testlist's prereq_python."""
    packages = packages or {}
    pythons = pythons or {}
    apt, pip, comps, shared, host, builds, notes, other = {}, {}, {}, {}, {}, {}, {}, {}
    work = [(e, set(u), False) for e, u in entries.items()]
    declared_bins = _declared_bins(entries)
    for tool, users in (implied or {}).items():
        if tool not in declared_bins:
            work.append((f"bin:{tool}", set(users), True))
    opt = _opt_components()
    for entry, users, is_implied in work:
        kind, _, name = entry.partition(":")
        name = name.strip()
        row = {"kind": kind, "name": name, "package": packages.get(name)} if kind == "lib" else {"kind": kind, "name": name}
        item = {"prereq": entry, "used_by": sorted(users)}
        if is_implied:
            item["implied"] = True
        if check:
            c = toolaudit.check_prereq(entry, pythons.get(entry, "python3"))
            item.update(ok=c["ok"], detail=c["detail"])
        if kind == "bin" and os.path.basename(name) in BIN_COMPONENT:
            comps.setdefault(BIN_COMPONENT[os.path.basename(name)], []).append(item)
        elif kind in ("bin", "pkgconfig", "header", "lib"):
            pkg = toolaudit._apt_package(row)
            if pkg:
                apt.setdefault(pkg, []).append(item)
            else:
                other.setdefault(entry, item)
        elif kind == "py":
            if name in toolaudit.APT_FOR_PY:
                apt.setdefault(toolaudit.APT_FOR_PY[name], []).append(item)
            else:
                pip.setdefault(toolaudit.PIP_FOR_PY.get(name, name), []).append(item)
        elif kind == "docker":
            comps.setdefault(name, []).append(item)
        elif kind == "path" and toolaudit._apt_package(row):
            apt.setdefault(toolaudit._apt_package(row), []).append(item)
        elif kind == "path":
            if name.startswith(SHARED_ROOTS):
                shared[entry] = item | {"exists": os.path.exists(name)}
            else:
                top = "/".join(name.split("/")[:3]) if name.startswith("/opt/") else None
                inst = next((s for p, d, s in toolaudit.PATH_INSTALLERS if name == d or name.startswith(p)), None)
                host[entry] = item | {"component": opt.get(top) if top else None, "installer": inst}
        elif kind == "build":
            builds[entry] = item
        elif kind == "note":
            notes[entry] = item
        else:
            other[entry] = item
    lists = _apt_lists()
    covered = {}
    for pkg in apt:
        for comp, pkgs in lists.items():
            if pkg in pkgs:
                covered.setdefault(pkg, []).append(comp)
    for e, it in host.items():
        if it.get("component"):
            comps.setdefault(it["component"], []).append(it)
    base = base_packages()
    return {
        "apt": [{"package": p, "in_base": p in base, "in_components": covered.get(p, []),
                 "prereqs": sorted({i["prereq"] for i in v}),
                 "implied_only": all(i.get("implied") for i in v),
                 "used_by": sorted({u for i in v for u in i["used_by"]}),
                 **({"ok": all(i.get("ok") is not False for i in v)} if check else {})}
                for p, v in sorted(apt.items())],
        "apt_extra": sorted(p for p in apt if p not in base and not set(covered.get(p, [])) & set(comps)),
        "pip": [{"dist": d, "prereqs": sorted({i["prereq"] for i in v}),
                 "used_by": sorted({u for i in v for u in i["used_by"]}),
                 **({"ok": all(i.get("ok") is not False for i in v)} if check else {})}
                for d, v in sorted(pip.items())],
        "docker_components": {c: sorted({u for i in v for u in i["used_by"]})[:20] for c, v in sorted(comps.items())},
        "shared_paths": sorted(shared.values(), key=lambda i: i["prereq"]),
        "host_paths": sorted(host.values(), key=lambda i: i["prereq"]),
        "builds": sorted(builds.values(), key=lambda i: i["prereq"]),
        "notes": sorted(notes.values(), key=lambda i: i["prereq"]),
        "unplanned": sorted(other.values(), key=lambda i: i["prereq"]),
    }


def merge(audits, check=False):
    """One deploy plan over several container audits."""
    entries, packages, implied, pythons = {}, {}, {}, {}
    for a in audits:
        pythons.update(_pythons(a["testlists"]))
        for r in a["testlists"]:
            for e in r["prereqs"] + [x for v in r["members"].values() for x in v]:
                entries.setdefault(e, set()).add(r["test"])
            for t in r["undeclared_tools"]:
                implied.setdefault(t, set()).add(r["test"])
        for b in a["_builds"]:
            packages.update(b["packages"])
            for e in b["prereqs"]:
                entries.setdefault(e, set()).add(b["ref"])
    return plan(entries, packages, implied, check, pythons)


def export(name, merged, containers, target, include_implied=True):
    """Write docker/pkgs/project-<name>.apt and .pip from a merged plan; returns the paths written.
    Packages the base image or a component the plan names already installs stay out."""
    if not re.match(r"^[A-Za-z0-9_.+-]+$", name or ""):
        raise ValueError("name: letters, digits, _ . + - only")
    head = [f"# GENERATED by POST /api/v1/prereqs/export for {', '.join(containers)}, target {target}.",
            "# Regenerate after testlists change their prereqs; hand edits are overwritten.",
            "# Components that cover the rest: " + (",".join(merged["docker_components"]) or "none")]
    implied_only = {r["package"] for r in merged["apt"] if r["implied_only"]}
    apt_pkgs = [p for p in merged["apt_extra"] if include_implied or p not in implied_only]
    pip_pkgs = [r["dist"] for r in merged["pip"]]
    out = {}
    for ext, pkgs in (("apt", apt_pkgs), ("pip", pip_pkgs)):
        p = os.path.join(DOCKER_DIR, "pkgs", f"project-{name}.{ext}")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(head + pkgs) + "\n")
        out[ext] = os.path.relpath(p, TESTSRC)
    return out


def _producer_rows(cid, tid, cfg):
    """[(kind, key, path, slot)] a tool or build testlist makes: build_output per plain run and per build slot,
    and tool_outputs tokens."""
    out = []
    if cfg.get("build_tool") or cfg.get("is_tool"):
        slots = [None] + (list(buildhelper.container_slots(cid)) if cfg.get("slot_config") else [])
        for key in buildhelper._output_keys(cfg):
            for slot in slots:
                c = cfg if slot is None else {**cfg, **(cfg.get("slot_config") or {}), "build_slot": slot}
                path = buildhelper.resolve_value(c.get(key), c)
                if path:
                    out.append(("build", key, os.path.normpath(path), slot))
    if cfg.get("tool_build"):
        for tok, val in buildhelper._tool_outputs(cfg).items():
            path = buildhelper.resolve_value(val, cfg)
            out.append(("tool", tok, os.path.normpath(path) if path else None, None))
    return out


def deploy_order(by_container, target=None):
    """The tool and build testlists a fresh host runs first, in order, for {container: [(test_id, path, meta, cfg)]}.

    A testlist needs a producer when one of its build: prereqs names the producer's lane, a path: prereq or a
    top-level CONFIG value resolves to a path the producer writes, on a plain run or in a build slot, or its steps
    use a tool token the producer registers, its own or borrowed. Producers that need producers come after them.
    Returns order, the producers needed outside the target, cycles, and the shared paths nobody makes."""
    import projecthelper
    flags = target_flags(target)
    prod, by_path, by_lane, by_tok = {}, {}, {}, {}
    for cid, tests in by_container.items():
        for tid, _, meta, cfg in tests:
            rows = _producer_rows(cid, tid, cfg or {})
            if not rows:
                continue
            hf = (cfg or {}).get("host_flag") or meta.get("host_flag")
            prod[tid] = {"test": tid, "container": cid, "in_target": runs_on(hf, flags), "host_flag": hf,
                         "kind": "tool_build" if cfg.get("tool_build") else "build_tool",
                         "produces": [{"kind": k, "key": key, "path": p, **({"slot": s} if s else {})}
                                      for k, key, p, s in rows]}
            for k, key, p, s in rows:
                if p:
                    by_path.setdefault(p, []).append(tid)
                (by_lane if k == "build" else by_tok).setdefault((cid, key), []).append(tid)
    needs, unmade = {}, {}

    def need(tid, pids, why):
        pids = [p for p in dict.fromkeys(pids) if p != tid]
        if pids:
            needs.setdefault(tid, []).append({"any_of": pids, "why": why})

    for cid, tests in by_container.items():
        refs = projecthelper.tool_refs(cid)
        toks = {t: cid for (c, t) in by_tok if c == cid} | {t: o for t, o in refs.items() if (o, t) in by_tok}
        for tid, _, meta, cfg in tests:
            cfg = cfg or {}
            hf = cfg.get("host_flag") or meta.get("host_flag")
            if not runs_on(hf, flags) and tid not in prod:
                continue
            for e in sorted({e for v in toolaudit.config_prereqs(cfg).values() for e in v}):
                kind, _, name = e.partition(":")
                if kind == "build":
                    ref = name.split("=", 1)[0]
                    if "@" in ref:
                        oc = ref.split("@", 1)[0]
                        need(tid, [p for (c, _), v in by_lane.items() if c == oc for p in v], e)
                    else:
                        oc, _, key = ref.partition("/")
                        need(tid, by_lane.get((oc, key), []), e)
                elif kind == "path":
                    p = os.path.normpath(name.strip())
                    if p in by_path:
                        need(tid, by_path[p], e)
                    elif p.startswith(SHARED_ROOTS) and not os.path.exists(p):
                        unmade.setdefault(e, []).append(tid)
            own = {k for _, k, _, _ in _producer_rows(cid, tid, cfg)}
            for k, v in cfg.items():
                if k in own or k in ("steps", "slot_config") or not isinstance(v, str) or "/" not in v:
                    continue
                p = buildhelper.resolve_value(v, cfg)
                if p and os.path.normpath(p) in by_path:
                    need(tid, by_path[os.path.normpath(p)], f"{k}={p}")
            if toks:
                own_toks = set(buildhelper._tool_outputs(cfg))
                for t in buildhelper.tools_referenced(cfg, cfg.get("steps") or [], sorted(set(toks) - own_toks)):
                    need(tid, by_tok.get((toks[t], t), []), "{" + t + "}")
    # A need is met by its first producer in the target, preferring one already chosen.
    chosen, off, edges = set(), {}, {}

    def pick(group):
        inside = [p for p in group["any_of"] if prod[p]["in_target"]]
        if not inside:
            return None
        return next((p for p in inside if p in chosen), inside[0])

    wanted = {}
    todo = [t for t in needs if t not in prod or prod[t]["in_target"]]
    seen = set()
    while todo:
        t = todo.pop()
        if t in seen:
            continue
        seen.add(t)
        for g in needs.get(t, []):
            p = pick(g)
            if p is None:
                off.setdefault(g["why"], {"producers": g["any_of"], "used_by": []})["used_by"].append(t)
                continue
            chosen.add(p)
            wanted.setdefault(p, []).append({"by": t, "why": g["why"]})
            if t in prod:
                edges.setdefault(t, set()).add(p)
            todo.append(p)
    order, done, cycles = [], set(), []
    pending = set(chosen)
    while pending:
        ready = sorted((p for p in pending if not (edges.get(p, set()) & pending)),
                       key=lambda p: (prod[p]["container"], p))
        if not ready:
            cycles = sorted(pending)
            ready = cycles[:1]
        for p in ready:
            pending.discard(p)
            done.add(p)
            w = wanted.get(p, [])
            order.append(prod[p] | {"needs": sorted(edges.get(p, set())), "wanted_by": len({x["by"] for x in w}),
                                    "why": w[:6]})
    return {"target": target or "all", "order": order, "off_target": off, "cycles": cycles,
            "unmade_shared_paths": {e: sorted(v) for e, v in sorted(unmade.items())},
            "producers": len(prod)}
