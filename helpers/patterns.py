"""Self-audit of the registered testlists, for the New project page and the /patterns API.

Everything is counted from the testlists. The hand-kept facts are in /testsrc/patterns/newproj.json: the code
roles the wizard asks about, the needs a guest can have with the paths that show a need in use, and stated rules.

    facts()     one row per testlist: kind, backends, step count and its paths
    census()    every path in use: tests, containers, passing, top values, examples
    shapes()    one row per container: kinds, backends, PARENT switches, parts and a size word
    options()   the backends in use for an arch, each with evidence per need and example testlists
    targets()   the boot units on an arch a launch can be cut from: VM configs and testlists that start an emulator
    uses()      the testlists behind one count of options()
    examples()  the testlists to start a new project from, best first

A path is a CONFIG key path such as box_cfg.Sound.sndcard, step.<action>.<param>, use.<template> or tag.<tag>.
A kind is the container page section a testlist is listed in: apphelpers.test_page_sections.
"""

import fnmatch
import json
import os

import apphelpers
import dispatchhelper
import vmconfig
import vminputs

TABLE = "/testsrc/patterns/newproj.json"
MAX_DEPTH = 3            # dict levels followed below a CONFIG key or a step param
LIST_ITEMS = 12          # list items counted as values
VALUE_CHARS = 60
OFF = ("", "none", "0", "false", "no", "off", "null")    # values that switch a need off
SKIP_KEYS = ("steps", "structure", "description", "function", "parent", "tags", "projdir", "projbasedir", "box_cfg")
ROW_KEYS = ("id", "container_id", "container", "arch", "platform", "status", "function")
BACKEND_OF = {action: backend for action, (backend, _keys) in vminputs.STEPS.items()}
VM_BOOT_BACKEND = "86box"                                  # a vm_boot use starts the cell's 86Box VM config
MECHANISMS = ("vm_matrix", "cascade", "group", "run_group")   # CONFIG keys that count as a part of a container
PARENT_BASE = ("name", "archtype", "platform", "description")
SECTION_MIN = 2          # a platform heading is a home page section once this many containers share it
UNIT_KINDS = ("vm config", "testlist")   # /vms row kinds a launch can be cut from
UNITS_SHOWN = 12

_table_cache = [None, None]      # [mtime, table]
_cfg_cache = {}                  # 86box.cfg path -> (mtime, parsed)


def table():
    """The hand-kept table, reread when the file changes."""
    mtime = os.path.getmtime(TABLE)
    if _table_cache[0] != mtime:
        with open(TABLE, encoding="utf-8") as f:
            _table_cache[:] = [mtime, json.load(f)]
    return _table_cache[1]


def _template_cfg(path):
    """The 86box.cfg of a vm_template folder as {section: {key: value}}, or {} when it is not on disk."""
    cfg = path if path.endswith(".cfg") else os.path.join(path, "86box.cfg")
    if "{" in cfg or not os.path.isfile(cfg):
        return {}
    mtime = os.path.getmtime(cfg)
    hit = _cfg_cache.get(cfg)
    if not hit or hit[0] != mtime:
        hit = _cfg_cache[cfg] = (mtime, vmconfig.parse_86box_cfg(cfg))
    return hit[1]


def _is_step_key(k):
    """True for a top-level "<action>.<param>" CONFIG key."""
    if k.startswith("test_"):
        return True
    names = dispatchhelper.get_step_dispatch(_pyhelpers_dir()) or {}
    return k.rsplit(".", 1)[0] in names


def _pyhelpers_dir():
    """The pyhelpers folder the step dispatch loads from."""
    import testsrcpaths
    return testsrcpaths.PYHELPERS


def paths_of(cfg, steps=None):
    """{path: [values]} of one CONFIG: its keys, its steps' params with {tokens} expanded, templates and tags.
    steps: the step list with templates expanded, when the caller has it."""
    out = {}

    def leaf(path, v):
        s = str(vmconfig.resolve(v, cfg) if isinstance(v, str) else v).strip()
        if s:
            out.setdefault(path, []).append(s[:VALUE_CHARS])

    def walk(path, v, depth):
        if isinstance(v, dict):
            if v and depth >= MAX_DEPTH:
                out.setdefault(path, [])
            for k, x in (v.items() if depth < MAX_DEPTH else ()):
                walk(f"{path}.{k}", x, depth + 1)
        elif isinstance(v, (list, tuple)):
            if v:
                out.setdefault(path, [])
            for x in v[:LIST_ITEMS]:
                if not isinstance(x, (dict, list, tuple)):
                    leaf(path, x)
        elif v is not None:
            leaf(path, v)

    for k, v in cfg.items():
        if k not in SKIP_KEYS:
            walk("step." + k if "." in k and _is_step_key(k) else k, v, 1)
    machine = {}
    raw = [s for s in cfg.get("steps") or [] if isinstance(s, dict)]
    for s in raw:
        if s.get("use"):
            out.setdefault(f"use.{s['use']}", [])
    for s in raw if steps is None else steps:
        action, param = dispatchhelper.canonical(s.get("action") or ""), s.get("param") or {}
        if not action or action.startswith("__"):
            continue
        out.setdefault(f"step.{action}", [])
        for k, v in param.items():
            walk(f"step.{action}.{k}", v, 2)
        if BACKEND_OF.get(action) == "86box" and isinstance(param.get("vm_template"), str):
            for sec, kv in _template_cfg(vmconfig.resolve(param["vm_template"], cfg)).items():
                machine.setdefault(sec, {}).update(kv)
    for sec, kv in (cfg.get("box_cfg") or {}).items():
        if isinstance(kv, dict):
            machine.setdefault(sec, {}).update(kv)
    walk("box_cfg", machine, 1)
    for t in cfg.get("tags") or []:
        out.setdefault(f"tag.{str(t).lower()}", [])
    return out


def facts(rows, parents):
    """One fact row per testlist. rows: [{ROW_KEYS..., tags, info, config, steps, dir}]; parents: {dir: PARENT}."""
    out = []
    for r in rows:
        cfg = r.get("config") or {}
        steps = [s for s in (r.get("steps") or cfg.get("steps") or []) if isinstance(s, dict)]
        paths = paths_of(cfg, steps)
        backends = {b for a, b in BACKEND_OF.items() if f"step.{a}" in paths}
        if "use.vm_boot" in paths:
            backends.add(VM_BOOT_BACKEND)
        out.append({**{k: r.get(k) for k in ROW_KEYS}, "tags": list(r.get("tags") or []), "dir": r.get("dir"),
                    "kind": apphelpers.test_page_sections(r.get("info") or {}, parents.get(r.get("dir")) or {})[0],
                    "backends": sorted(backends), "steps": len(steps), "paths": paths,
                    "generated": bool(r.get("generated")), "literal": r.get("literal", True)})
    return out


def _passing(f):
    return str(f.get("status") or "").upper() == "PASS"


def census(fs, prefix="", min_containers=1, limit=80):
    """[{path, tests, containers, passing, values, examples}] for paths starting with prefix, most used first."""
    acc = {}
    for f in fs:
        for path, values in f["paths"].items():
            if not path.startswith(prefix):
                continue
            a = acc.setdefault(path, {"tests": 0, "passing": 0, "containers": set(), "values": {}, "examples": []})
            a["tests"] += 1
            a["passing"] += _passing(f)
            a["containers"].add(f["container_id"])
            for v in set(values):
                a["values"][v] = a["values"].get(v, 0) + 1
            if len(a["examples"]) < 3 and f["container_id"] not in {e.split(".")[0] for e in a["examples"]}:
                a["examples"].append(f["id"])
    rows = [{"path": p, "tests": a["tests"], "containers": len(a["containers"]), "passing": a["passing"],
             "values": sorted(a["values"].items(), key=lambda kv: (-kv[1], kv[0]))[:5], "examples": a["examples"]}
            for p, a in acc.items() if len(a["containers"]) >= min_containers]
    rows.sort(key=lambda r: (-r["containers"], -r["tests"], r["path"]))
    return rows[:limit]


def _size(parts, backends):
    """simple: plain tests on one emulator. complex: four parts or more. mixed: the rest, such as host software
    with no emulator, several emulators, or two to three parts."""
    if parts == ["tests-plain"] and len(backends) == 1:
        return "simple"
    return "complex" if len(parts) >= 4 else "mixed"


def shapes(fs, parents):
    """One row per container: what its testlists are and which PARENT switches it sets."""
    by = {}
    for f in fs:
        c = by.setdefault(f["container_id"], {"container_id": f["container_id"], "name": f["container"],
                                              "arch": f["arch"], "platform": f["platform"], "tests": 0, "passing": 0,
                                              "kinds": {}, "backends": {}, "_mech": set(), "_dir": f["dir"]})
        c["tests"] += 1
        c["passing"] += _passing(f)
        c["kinds"][f["kind"]] = c["kinds"].get(f["kind"], 0) + 1
        for b in f["backends"]:
            c["backends"][b] = c["backends"].get(b, 0) + 1
        c["_mech"] |= {m for m in MECHANISMS if m in f["paths"] or any(p.startswith(m + ".") for p in f["paths"])}
    out = []
    for c in by.values():
        parent = parents.get(c.pop("_dir")) or {}
        c["switches"] = sorted(k for k, v in parent.items() if k not in PARENT_BASE and v)
        c["parts"] = sorted(c["kinds"]) + sorted(c.pop("_mech"))
        c["size"] = _size(c["parts"], c["backends"])
        out.append(c)
    out.sort(key=lambda c: (-len(c["parts"]), -c["tests"], c["container_id"]))
    return out


def signatures(shape_rows, limit=10):
    """Containers grouped by size and parts: the known project patterns, most common first."""
    groups = {}
    for c in shape_rows:
        g = groups.setdefault((c["size"],) + tuple(c["parts"]),
                              {"parts": c["parts"], "size": c["size"], "containers": 0, "examples": []})
        g["containers"] += 1
        if len(g["examples"]) < 3:
            g["examples"].append(c["container_id"])
    return sorted(groups.values(), key=lambda g: (-g["containers"], g["parts"]))[:limit]


def _seen(f, spec):
    """True when a fact row shows the path spec in use. spec: a path, or path=value; an OFF value does not count.
    A * in the path matches any text, so step.*.compile* is any action named compile-something."""
    path, _, want = spec.partition("=")
    if "*" in path:
        return any(_seen(f, p + spec[len(path):]) for p in f["paths"] if fnmatch.fnmatchcase(p, path))
    if path not in f["paths"]:
        return False
    values = [v.lower() for v in f["paths"][path]]
    if want:
        return want.lower() in values
    return not values or any(v not in OFF for v in values)


def uses_need(f, need):
    return any(_seen(f, spec) for spec in (table()["needs"].get(need) or {}).get("seen") or [])


def _rank(f):
    """Best starting points first: passing, hand-written, literal CONFIG, few steps."""
    return (not _passing(f), f["generated"], not f["literal"], f["steps"], f["id"])


def _brief(f, needs=()):
    return {"test": f["id"], "container_id": f["container_id"], "function": f["function"], "status": f["status"] or "",
            "kind": f["kind"], "backends": f["backends"], "steps": f["steps"],
            "needs": [n for n in needs if uses_need(f, n)]}


def _same_arch(f, arch):
    return str(f["arch"] or "").lower() == arch.lower()


def _far(f, platform):
    """Sort key: fewer words shared with the asked platform sorts later."""
    return -len(set(str(f["platform"] or "").lower().split()) & set((platform or "").lower().split()))


def _rules(arch, platform, needs):
    """The stated rules that apply to this question."""
    out = []
    for r in table().get("rules") or []:
        if r.get("arch") and arch and r["arch"].lower() != arch.lower():
            continue
        words = [w.lower() for w in r.get("platforms") or []]
        if words and platform and not any(w in platform.lower() for w in words):
            continue
        if r.get("need") and r["need"] not in needs:
            continue
        out.append(r)
    return out


def options(fs, arch, platform="", needs=(), per_backend=3):
    """The emulators in use for an arch, each with the count of testlists per asked need, the stated rules that
    name it, and example testlists. Per need, by is "rule" when a rule names the backend, "count" when testlists
    use it, else "none". fits: no need is "none" and no rule leaves the backend out. The platform text picks the
    rules that apply and puts examples of a like platform first; the counts cover the whole arch."""
    needs = [n for n in needs if n in table()["needs"]]
    scope = [f for f in fs if _same_arch(f, arch)]
    rules = _rules(arch, platform, needs)
    by = {}
    for f in scope:
        for b in f["backends"]:
            by.setdefault(b, []).append(f)
    out, notes = [], []
    for b, rows in by.items():
        ev, why = {}, []
        for n in needs:
            hit = [f for f in rows if uses_need(f, n)]
            named = any(r.get("need") == n and b in r.get("backends", ()) for r in rules)
            ev[n] = {"by": "rule" if named else "count" if hit else "none", "tests": len(hit),
                     "passing": sum(map(_passing, hit)), "examples": [f["id"] for f in sorted(hit, key=_rank)[:2]]}
            if ev[n]["by"] == "none":
                why.append(f"no testlist uses {n}")
        for r in rules:
            if b in r.get("backends", [b]):
                continue
            why.append("rule: " + r["say"])
            counted = ev.get(r.get("need")) or {}
            if counted.get("passing"):
                notes.append(f"The rule '{r['say']}' leaves out {b}, yet {counted['passing']} passing {b} "
                             f"testlists use {r['need']}: {', '.join(counted['examples'])}.")
        best = sorted(rows, key=lambda f: (-sum(uses_need(f, n) for n in needs), _far(f, platform)) + _rank(f))
        out.append({"backend": b, "fits": not why, "why": why, "tests": len(rows), "passing": sum(map(_passing, rows)),
                    "containers": len({f["container_id"] for f in rows}), "needs": ev,
                    "examples": [_brief(f, needs) for f in best[:per_backend]]})
    out.sort(key=lambda o: (not o["fits"], -o["tests"]))
    return {"asked": {"arch": arch, "platform": platform, "need": needs}, "tests_in_scope": len(scope),
            "host_only_tests": sum(not f["backends"] for f in scope),
            "backends": out, "rules": rules, "rule_vs_count": notes}


def targets(fs, vm_rows, arch, needs=(), backends=(), limit=UNITS_SHOWN):
    """Boot units on an arch: the /vms rows of VM configs and of testlists with a start step. Most asked needs
    first, then passing, VM configs, healthy inputs and fewest steps. backends: keep only these."""
    by, out, seen = {f["id"]: f for f in fs}, [], set()
    for r in vm_rows:
        f = by.get(r.get("test"))
        if (not f or r.get("kind") not in UNIT_KINDS or r["test"] in seen
                or str(r.get("system") or "").lower() != arch.lower() or (backends and r["backend"] not in backends)):
            continue
        seen.add(r["test"])
        out.append({"test": r["test"], "kind": r["kind"], "backend": r["backend"], "machine": r.get("machine") or "",
                    "function": f["function"], "container_id": f["container_id"], "status": f["status"] or "",
                    "health": (r.get("health") or {}).get("state", ""), "steps": f["steps"],
                    "needs": [n for n in needs if uses_need(f, n)]})
    out.sort(key=lambda u: (-len(u["needs"]), u["status"] != "PASS", u["kind"] != "vm config",
                            u["health"] != "ok", u["steps"], u["test"]))
    return out[:limit]


def uses(fs, arch, backend, need="", limit=40):
    """The testlists of an arch that start backend, or that start none when backend is host, and use need."""
    rows = [f for f in fs if _same_arch(f, arch) and (backend in f["backends"] or (backend == "host" and not f["backends"]))
            and (not need or uses_need(f, need))]
    return [_brief(f, [need] if need else ()) for f in sorted(rows, key=_rank)[:limit]]


def examples(fs, arch="", kind="", backend="", needs=(), seen=(), platform="", limit=8, container=""):
    """Testlists to start from, best first: same arch, from container, the asked kind and backend, most asked
    needs in use. seen: path specs an example must show one of, such as a role's. container: the one the launch is
    copied from; its testlists share its file layout, so copying both does not collide."""
    rows = [f for f in fs if (not kind or f["kind"] == kind) and (not backend or backend in (f["backends"] or ["host"]))
            and (not seen or any(_seen(f, spec) for spec in seen))]
    rows.sort(key=lambda f: (bool(arch) and not _same_arch(f, arch), bool(container) and f["container_id"] != container,
                             -sum(uses_need(f, n) for n in needs), _far(f, platform)) + _rank(f))
    return [_brief(f, needs) for f in rows[:limit]]


def role(role_id):
    return next((r for r in table()["roles"] if r["id"] == role_id), None)


def role_examples(fs, role_id, arch="", backend="", needs=(), platform="", limit=5, container=""):
    """Example testlists of a code role's kind on the arch, on the asked backend when it has any, container's first."""
    r = role(role_id)
    if not r or not r.get("kind"):
        return []
    fs = [f for f in fs if not arch or _same_arch(f, arch)]
    for b in (backend, ""):
        got = examples(fs, arch=arch, kind=r["kind"], backend=b, needs=needs, seen=r.get("seen") or (),
                       platform=platform, limit=limit, container=container)
        if got:
            return got
    return []


def roles(fs):
    """The code roles of the table, each with how many testlists and containers are of its kind."""
    out = []
    for r in table()["roles"]:
        seen = r.get("seen") or ()
        rows = [f for f in fs if f["kind"] == r["kind"] and (not seen or any(_seen(f, x) for x in seen))] if r.get("kind") else []
        out.append({**r, "tests": len(rows), "containers": len({f["container_id"] for f in rows})})
    return out


def overview(fs, parents):
    """The small first reply: what exists by arch, the code roles, the needs and the known project patterns.
    An arch's sections are the platform headings at least SECTION_MIN containers share, most shared first."""
    archs, filed = {}, {}
    for f in fs:
        arch = str(f["arch"] or "").lower()
        a = archs.setdefault(arch, {"tests": 0, "sections": [], "backends": {}})
        a["tests"] += 1
        filed.setdefault(arch, {}).setdefault(f["platform"], set()).add(f["container_id"])
        for b in f["backends"] or ["host"]:
            a["backends"][b] = a["backends"].get(b, 0) + 1
    for arch, a in archs.items():
        a["sections"] = [p for p, cs in sorted(filed[arch].items(), key=lambda kv: -len(kv[1]))
                         if p and len(cs) >= SECTION_MIN]
    sh = shapes(fs, parents)
    labels = table().get("parts") or {}
    pats = signatures(sh)
    for g in pats:
        g["says"] = [labels.get(p, p) for p in g["parts"]]
    sizes = {}
    for c in sh:
        sizes.setdefault(c["size"], []).append(c["container_id"])
    return {"testlists": len(fs), "containers": len(sh),
            "archs": dict(sorted(archs.items(), key=lambda kv: -kv[1]["tests"])),
            "roles": roles(fs),
            "needs": {k: v.get("label", k) for k, v in table()["needs"].items()},
            "sizes": {k: len(v) for k, v in sizes.items()},
            "patterns": pats}
