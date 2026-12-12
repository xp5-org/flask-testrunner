"""Every registered VM_TEMPLATE makes a VM config its emulator helper accepts; run: python3 -m unittest test_vmtemplates.

The backends come from vmtemplates.registered() and the field values are generated from the dispatch signatures,
so a new helper template is covered without editing this file.
"""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import contextlib
import inspect
import io
import re
import unittest

import step_validator
import vmconfig
import vmtemplates

CONTAINER = "/testsrc/sourcedir/vmtpl_check"
VM_ID = "tplcheck"
WHOLE_TOKEN = re.compile(r"^\{([A-Za-z_]\w*)\}$")
BOOL_WORDS = {"true", "false", "1", "0", "yes", "no", "on", "off"}


def load_dispatch():
    """Step name -> dispatch function, the same load the runner's step validator uses."""
    if vmtemplates.HELPER_DIR not in _sys.path:
        _sys.path.insert(0, vmtemplates.HELPER_DIR)
    with contextlib.redirect_stdout(io.StringIO()):
        return step_validator._load(vmtemplates.HELPER_DIR)


def _param_default(dispatch, tpl, key):
    """Default of the step param whose whole value is {key}, or inspect.Parameter.empty."""
    for step in tpl["steps"]:
        func = dispatch.get(step.get("action"))
        if func is None:
            continue
        params = inspect.signature(func).parameters
        for name, val in (step.get("param") or {}).items():
            m = isinstance(val, str) and WHOLE_TOKEN.match(val)
            if m and m.group(1) == key and name in params:
                return params[name].default
    return inspect.Parameter.empty


def generate_values(dispatch, tpl):
    """One value per form field: its default, else a value shaped like the param it feeds."""
    values = {}
    for field in tpl.get("fields", []):
        key = field["key"]
        if str(field.get("default", "")).strip():
            values[key] = field["default"]
            continue
        default = _param_default(dispatch, tpl, key)
        if isinstance(default, bool):
            values[key] = "True"
        elif isinstance(default, int):
            values[key] = str(default or 1)
        elif isinstance(default, str) and default:
            values[key] = default
        else:
            values[key] = "{vm_dir}/" + key.rsplit(".", 1)[-1]
    return values


def type_problems(dispatch, cfg):
    """Params whose resolved value cannot be the type of the function's default."""
    bad = []
    for step in cfg["steps"]:
        func = dispatch.get(step.get("action"))
        if func is None:
            continue
        params = inspect.signature(func).parameters
        for name, raw in (step.get("param") or {}).items():
            p = params.get(name)
            if p is None or raw is None:
                continue
            val = vmconfig.resolve(raw, cfg) if isinstance(raw, str) else raw
            if isinstance(p.default, bool):
                ok = isinstance(val, bool) or str(val).strip().lower() in BOOL_WORDS
            elif isinstance(p.default, int):
                ok = isinstance(val, int) or re.fullmatch(r"-?\d+", str(val).strip() or "x") is not None
            else:
                ok = True
            if not ok:
                bad.append(f"{step.get('id')}.{name}={val!r} but {step['action']}() defaults to {p.default!r}")
    return bad


class TemplatesAccepted(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dispatch = load_dispatch()
        cls.tpls = vmtemplates.registered()

    def test_templates_registered(self):
        self.assertTrue(self.tpls, f"no VM_TEMPLATE found in {vmtemplates.HELPER_DIR}")

    def test_each_template_config_is_accepted(self):
        for backend, tpl in sorted(self.tpls.items()):
            with self.subTest(backend=backend, module=tpl["module"]):
                values = generate_values(self.dispatch, tpl)
                cfg = vmtemplates.build_config(tpl, CONTAINER, "VmTplCheck", VM_ID, values=values)

                self.assertTrue(tpl["start_action"] in self.dispatch,
                                f"{tpl['start_action']} is not a dispatch step")
                starts = [s for s in cfg["steps"] if s.get("action") == tpl["start_action"]]
                self.assertTrue(starts, "no step calls the template's start_action")
                name = (starts[0].get("param") or {}).get("name")
                if name:
                    self.assertEqual(name, tpl["instance"], "start step name differs from instance")

                self.assertEqual(vmconfig.validate(cfg), [])

                with contextlib.redirect_stdout(io.StringIO()):
                    results = step_validator.validate_config_steps(cfg, vmtemplates.HELPER_DIR)
                self.assertFalse(step_validator.has_blocking_issues(results),
                                 "\n" + step_validator.format_results_text(results))

                self.assertEqual(type_problems(self.dispatch, cfg), [])

                for action, names in tpl.get("overridable", {}).items():
                    func = self.dispatch.get(action)
                    self.assertIsNotNone(func, f"overridable names unknown step {action}")
                    unknown = set(names) - set(inspect.signature(func).parameters)
                    self.assertFalse(unknown, f"overridable {action} lists non-params {sorted(unknown)}")

                compile(vmconfig.stub_source(cfg, VM_ID), "stub", "exec")


if __name__ == "__main__":
    unittest.main()
