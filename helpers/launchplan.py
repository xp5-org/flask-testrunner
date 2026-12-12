"""Mock launch testlists: the few steps that start an emulator and wait for it to come up.

roles()         per backend, which actions set it up, start it, wait for it and stop it: read from the VM_TEMPLATE
                each emulator helper declares, vmtemplates.py
cut(cfg, plan)  the launch steps of a testlist that already starts that emulator
from_template() a new VM config from a backend's template, for a target nothing boots yet

A cut keeps the setup steps in the start step's namespace, such as dosbox.write_conf, the start step, the first
boot wait after it with a success phrase, and the template's teardown. Host steps build or run other things and
are left out. A step that uses vm_boot is a whole boot unit and is kept as it is.
"""

import copy

import dispatchhelper
import stepplan
import vmconfig
import vminputs
import vmtemplates

UNLINK_KEYS = ("cascade", "group", "run_group")   # CONFIG keys that tie a testlist to others; a launch drops them
LAUNCH_FILE = "__testlist__launch.py"
LAUNCH_VM_ID = "launch"


def _a(step):
    return dispatchhelper.canonical((step or {}).get("action") or "")


def roles():
    """{backend: {start, setup, wait, teardown}} from the registered templates; a start step with no template
    gets no setup and no wait."""
    out = {}
    for b, t in vmtemplates.registered().items():
        steps = [s for s in t["steps"] if isinstance(s, dict)]
        start = dispatchhelper.canonical(t["start_action"])
        i = next((n for n, s in enumerate(steps) if _a(s) == start), 0)
        tail = [s for s in steps[i + 1:] if not s.get("teardown")]
        out[b] = {"start": start,
                  "setup": {_a(s) for s in steps[:i] if not _a(s).startswith("host.")},
                  "wait": {_a(s) for s in tail},
                  "teardown": [copy.deepcopy(s) for s in steps if s.get("teardown") and _a(s) == "run.terminate_all"]}
    for action, (b, _keys) in vminputs.STEPS.items():
        out.setdefault(b, {"start": action, "setup": set(), "wait": set(), "teardown": []})
    return out


def _backend_of():
    out = {a: b for a, (b, _keys) in vminputs.STEPS.items()}
    out.update({r["start"]: b for b, r in roles().items()})
    return out


def _required(step):
    p = step.get("param") or {}
    return bool(str(p.get("successphrase") or "").strip()) and str(p.get("require_success", True)).lower() != "false"


def _starts(entry, cfg, plan, backend_of):
    """The backend a raw step entry starts, its use template expanded; None when it starts none."""
    if isinstance(entry, dict) and entry.get("use"):
        if entry["use"] == vmconfig.TEMPLATE_ID:
            return "vm_boot"
        try:
            steps = stepplan.expand_steps({**cfg, "steps": [entry]}, plan, strict=False)[0]
        except Exception:
            return None
        return next((backend_of[_a(s)] for s in steps if _a(s) in backend_of), None)
    return backend_of.get(_a(entry))


def cut(cfg, plan=None):
    """{backend, steps, wait, from_steps} for the launch of a testlist, or None when no step starts an emulator.
    plan: the container's __testplan__ PLAN, for use templates."""
    raw = [s for s in (cfg or {}).get("steps") or [] if isinstance(s, dict)]
    rs, backend_of = roles(), _backend_of()
    for i, entry in enumerate(raw):
        b = _starts(entry, cfg, plan, backend_of)
        if not b:
            continue
        if b == "vm_boot":
            backend = (cfg.get("vm_backend") or "86box")
            body = [copy.deepcopy(entry)]
            wait = None
        else:
            backend = b
            r = rs.get(b) or {}
            ns = r.get("start", "").split(".")[0] + "."
            setup = [copy.deepcopy(s) for s in raw[:i] if not s.get("use")
                     and (_a(s).startswith(ns) or _a(s) in r.get("setup", ()))]
            wait = next((copy.deepcopy(s) for s in raw[i + 1:] if not s.get("use")
                         and _a(s) in r.get("wait", ()) and _required(s)), None)
            body = setup + [copy.deepcopy(entry)] + ([wait] if wait else [])
        teardown = (rs.get(backend) or {}).get("teardown") or [
            {"action": "run.terminate_all", "param": {}, "subaction": "", "teardown": True}]
        return {"backend": backend, "steps": body + copy.deepcopy(teardown), "from_steps": len(raw),
                "wait": ((wait or {}).get("param") or {}).get("successphrase")}
    return None


def launch_config(cfg, ref_test, machine="", plan=None):
    """The CONFIG of a launch testlist cut from cfg, or None when cfg starts no emulator."""
    c = cut(cfg, plan)
    if not c:
        return None
    out = copy.deepcopy(cfg)
    what = " ".join(x for x in (c["backend"], machine) if x)
    out["function"] = f"launch: {what}"
    out["description"] = (f"Mock launch: starts {c['backend']} the way {ref_test} does"
                          + (f" and waits for {c['wait']!r}" if c["wait"] else "")
                          + ", then stops it. Cut from that testlist by the New project page; "
                            + f"add the project's own steps after the {'wait' if c['wait'] else 'start step'}.")
    out["tags"] = sorted(set(out.get("tags") or []) | {"launch"})
    out["steps"] = c["steps"]
    for k in UNLINK_KEYS:
        if k in out:
            out[k] = None
    return out, c


def from_template(backend, container_dir, parent_name, values=None):
    """CONFIG, file text and seed dirs of a new VM config named launch from a backend's template."""
    tpl = vmtemplates.get(backend)
    cfg = vmtemplates.build_config(tpl, container_dir, parent_name, LAUNCH_VM_ID,
                                   function=f"launch: new {tpl['label']} VM config", values=values or {})
    seed = vmconfig.resolve(cfg["vm_seed"], cfg)
    return cfg, vmconfig.stub_source(cfg, LAUNCH_VM_ID), [f"{seed}/{d}" for d in tpl.get("seed_dirs") or []]
