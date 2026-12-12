"""cascade.apply / cascade.cells (python3 -m unittest test_cascade). No app import."""
import os as _os, sys as _sys
_HELPERS = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "helpers")
if _HELPERS not in _sys.path:
    _sys.path.insert(0, _HELPERS)

import unittest

import cascade

PARENT = {"name": "c", "archtype": "i386", "platform": "p", "cascades": {"mx": {
    "keys": {"box_cfg": "the cfg", "groups": "spec groups"},
    "default": "base",
    "cells": {
        "base": {},
        "sound": {"set": {"box_cfg": {"Sound": {"sndcard": "sb16"}}, "groups": "snapshot"},
                  "description": "with a SB16"},
        "hdd": {"set": {"box_cfg": {"Floppy": {"fdd_01_fn": None}, "Hard disks": {"hdd_01_fn": "c.img"}}},
                "skip": ["workload"]},
        "typo_key": {"set": {"box_cfgg": {}}},
        "undeclared": {"set": {"function": "x"}},
        "bad_skip": {"skip": ["nope"]},
    }}}}


def config():
    return {"cascade": "mx", "function": "row", "groups": "media",
            "box_cfg": {"Machine": {"machine": "486pi"}, "Floppy": {"fdd_01_fn": "a.img", "fdd_01_type": "35_2hd"}},
            "steps": [{"id": "start", "action": "a"}, {"id": "workload", "action": "b"}, {"action": "c"}]}


class CascadeTests(unittest.TestCase):
    def test_merge_set_and_cell_key(self):
        cfg = config()
        out, cell = cascade.apply(cfg, PARENT, "sound")
        self.assertEqual(cell, "sound")
        self.assertEqual(out["box_cfg"]["Sound"], {"sndcard": "sb16"})
        self.assertEqual(out["box_cfg"]["Machine"], {"machine": "486pi"})
        self.assertEqual(out["groups"], "snapshot")
        self.assertEqual(out["cascade_cell"], "sound")
        self.assertEqual(cfg, config(), "the testlist's CONFIG must not be mutated")

    def test_none_deletes_and_skip_drops_steps(self):
        out, _ = cascade.apply(config(), PARENT, "hdd")
        self.assertNotIn("fdd_01_fn", out["box_cfg"]["Floppy"])
        self.assertEqual(out["box_cfg"]["Floppy"]["fdd_01_type"], "35_2hd")
        self.assertEqual(out["box_cfg"]["Hard disks"], {"hdd_01_fn": "c.img"})
        self.assertEqual([s["action"] for s in out["steps"]], ["a", "c"])

    def test_default_cell(self):
        out, cell = cascade.apply(config(), PARENT, None)
        self.assertEqual(cell, "base")
        self.assertEqual(out["cascade_cell"], "base")

    def test_refusals(self):
        for cell in ("typo_key", "undeclared", "bad_skip", "missing_cell"):
            with self.subTest(cell=cell), self.assertRaises(cascade.CascadeError):
                cascade.apply(config(), PARENT, cell)
        cfg = dict(config(), cascade_cell="x")
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(cfg, PARENT, "base")
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(dict(config(), cascade="other"), PARENT, "base")
        plain = {"function": "f", "steps": []}
        with self.assertRaises(cascade.CascadeError):
            cascade.apply(plain, PARENT, "base")

    def test_no_cascade_is_a_noop(self):
        plain = {"function": "f", "steps": [{"action": "a"}]}
        out, cell = cascade.apply(plain, PARENT, None)
        self.assertIs(out, plain)
        self.assertIsNone(cell)
        self.assertEqual(cascade.cells(plain, PARENT), [])

    def test_cells_listing(self):
        ids = [c for c, _ in cascade.cells(config(), PARENT)]
        self.assertEqual(ids[:3], ["base", "sound", "hdd"])
        self.assertIn(("sound", "with a SB16"), cascade.cells(config(), PARENT))


if __name__ == "__main__":
    unittest.main()
