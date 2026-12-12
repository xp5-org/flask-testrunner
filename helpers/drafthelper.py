"""Per-testlist live-edit drafts: working copy of a testlist's steps.
The __testlist__*.py is the last-known-good (LKG); readers use it. A draft becomes LKG only via promote().
Stored at <project>/__drafts__/<testlist>.json (steps only).
Every raw entry carries "_uid"; expanded steps derive theirs from the entry uid + provenance (template step id, matrix cell).
LKG entry without _uid = "e<pos>" (as seed() stamps). Both reserved keys are stripped on promote.
"""

import copy
import hashlib
import json
import os
import secrets
import threading
import time

import dispatchhelper
import stepplan

DRAFT_DIR = "__drafts__"
UID_KEY = "_uid"
HISTORY_LIMIT = 50

TEARDOWN_ACTIONS = ("run.terminate_all",)

_lock = threading.RLock()


class DraftError(Exception):
    """A draft operation that cannot be applied as asked (maps to 400)."""


class DraftConflict(DraftError):
    """expected_revision did not match the stored draft (maps to 409)."""


class DraftLkgChanged(DraftConflict):
    """promote would overwrite edits made to the .py after the draft forked from it."""


class DraftRefsDropped(DraftConflict):
    """promote would write template/matrix references out of the .py as plain steps."""


class DraftLocked(DraftError):
    """An edit aimed at a step a live run has frozen (maps to 409)."""


def draft_path(full_path):
    d = os.path.join(os.path.dirname(os.path.abspath(full_path)), DRAFT_DIR)
    base = os.path.splitext(os.path.basename(full_path))[0]
    return os.path.join(d, base + ".json")


def strip(steps):
    """Steps as they would be written to the .py file: no reserved keys."""
    out = []
    for entry in steps or []:
        e = copy.deepcopy(entry)
        e.pop(UID_KEY, None)
        e.pop(stepplan.ORIGIN_KEY, None)
        out.append(e)
    return out


def steps_hash(steps):
    blob = json.dumps(strip(steps), sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def new_uid():
    return "n" + secrets.token_hex(4)


def stamp(steps, seed=False):
    """Give every entry a unique _uid in place. seed=True: e<pos> for entries without one; else fresh."""
    seen = set()
    for pos, entry in enumerate(steps or [], 1):
        uid = entry.get(UID_KEY)
        if not uid or uid in seen:
            uid = f"e{pos}" if (seed and not uid) else new_uid()
            while uid in seen:
                uid = new_uid()
            entry[UID_KEY] = uid
        seen.add(uid)
    return steps


def is_teardown(step):
    return bool(step.get("teardown")) or dispatchhelper.canonical(step.get("action")) in TEARDOWN_ACTIONS


def _expanded_uid(entry_uid, origin):
    kind = origin.get("kind")
    sub = origin.get("step_id") or origin.get("index")
    if kind == "template":
        return f"{entry_uid}:{sub}"
    if kind in ("matrix", "vm"):
        return f"{entry_uid}:{origin.get('cell')}:{sub}"
    return entry_uid


def expand(raw_steps, config, plan, strict=True):
    """Expand raw steps against the GIVEN plan and config, stamping "_uid" -> (steps, notes). A live run keeps its starting plan."""
    steps, notes = stepplan.expand_steps(
        {**(config or {}), "steps": raw_steps}, plan, strict=strict)
    for step in steps:
        origin = step.get(stepplan.ORIGIN_KEY) or {}
        pos = origin.get("entry")
        entry = raw_steps[pos - 1] if pos and 1 <= pos <= len(raw_steps) else {}
        entry_uid = entry.get(UID_KEY) or f"e{pos}"
        step[UID_KEY] = _expanded_uid(entry_uid, origin)
    return steps, notes


def fingerprint(step):
    """What a step DOES (excludes title/description/pause_on/snap)."""
    blob = json.dumps({"action": step.get("action"),
                       "subaction": step.get("subaction"),
                       "param": step.get("param") or {}},
                      sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def load(full_path):
    p = draft_path(full_path)
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _write(full_path, doc):
    p = draft_path(full_path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def save(full_path, steps, *, module="", base_steps=None,
         expected_revision=None, note=""):
    """Write a new draft revision (created if needed). base_steps: LKG steps the draft forks from (records base_hash on creation).
    expected_revision must match the stored one.
    """
    with _lock:
        doc = load(full_path)
        if expected_revision is not None:
            have = doc["revision"] if doc else 0
            if int(expected_revision) != have:
                raise DraftConflict(
                    f"draft is at revision {have}, edit was made against "
                    f"revision {expected_revision} -- reload and reapply")
        steps = stamp(copy.deepcopy(steps))
        now = time.time()
        if doc is None:
            doc = {"module": module, "testlist": os.path.abspath(full_path),
                   "revision": 0, "created_at": now, "active": False,
                   "base_hash": steps_hash(base_steps or []), "history": []}
        else:
            doc.setdefault("history", []).append({
                "revision": doc["revision"], "at": doc.get("updated_at"),
                "note": doc.get("note", ""), "steps": doc["steps"]})
            doc["history"] = doc["history"][-HISTORY_LIMIT:]
        doc["revision"] += 1
        doc["updated_at"] = now
        doc["note"] = note
        doc["steps"] = steps
        if module:
            doc["module"] = module
        _write(full_path, doc)
        return doc


def seed(full_path, lkg_steps, module=""):
    """The draft, creating it from the LKG steps (with e<pos> uids) if absent."""
    with _lock:
        doc = load(full_path)
        if doc is not None:
            return doc
        seeded = stamp(copy.deepcopy(lkg_steps), seed=True)
        return save(full_path, seeded, module=module, base_steps=lkg_steps,
                    note="created from last-known-good")


def is_active(full_path):
    doc = load(full_path) if full_path else None
    return bool(doc and doc.get("active"))


def set_active(full_path, active):
    """Choose the live version: draft (True) or .py (False); not a revision."""
    with _lock:
        doc = load(full_path)
        if doc is None:
            raise DraftError("no draft to activate")
        doc["active"] = bool(active)
        _write(full_path, doc)
        return doc


def revert(full_path, revision, expected_revision=None):
    with _lock:
        doc = load(full_path)
        if doc is None:
            raise DraftError("no draft to revert")
        old = next((h for h in doc.get("history", [])
                    if h["revision"] == int(revision)), None)
        if old is None:
            raise DraftError(f"revision {revision} is not in this draft's history")
        return save(full_path, old["steps"], expected_revision=expected_revision,
                    note=f"reverted to r{revision}")


def discard(full_path):
    with _lock:
        try:
            os.remove(draft_path(full_path))
            return True
        except FileNotFoundError:
            return False


def _ref_names(steps):
    """Template/matrix references in a raw steps list, as "use x" / "matrix y"."""
    out = []
    for e in steps or []:
        if e.get("use"):
            out.append(f"use {e['use']}")
        elif e.get("matrix"):
            out.append(f"matrix {e['matrix']}")
    return out


def promote(full_path, expected_revision=None, lkg_steps=None, force=False,
            allow_flatten=False):
    """Write the draft's steps into the .py (new LKG), drop the draft.
    lkg_steps: what the .py holds now. Refuses with DraftLkgChanged if the file changed since base_hash (unless force);
    refuses with DraftRefsDropped if it drops a template reference the .py holds (unless allow_flatten).
    """
    from newprojecthelper import update_config_in_file
    with _lock:
        doc = load(full_path)
        if doc is None:
            raise DraftError("no draft to promote")
        if expected_revision is not None and int(expected_revision) != doc["revision"]:
            raise DraftConflict(
                f"draft is at revision {doc['revision']}, promote asked for "
                f"{expected_revision}")
        if (lkg_steps is not None and not force
                and steps_hash(lkg_steps) != doc.get("base_hash")
                and steps_hash(lkg_steps) != steps_hash(doc["steps"])):
            raise DraftLkgChanged(
                "the .py changed after this draft was forked from it; promoting would overwrite "
                "those changes. Discard the draft and re-apply your edits, or promote with force")
        if lkg_steps is not None and not allow_flatten:
            dropped = list(_ref_names(lkg_steps))
            for name in _ref_names(doc["steps"]):
                if name in dropped:
                    dropped.remove(name)
            if dropped:
                raise DraftRefsDropped(
                    "the draft has " + ", ".join(dropped) + " written out as plain steps "
                    "(a live edit inside the template flattens it in the draft). Promoting "
                    "makes this testlist stop following the template. Edit the template "
                    "itself and discard the draft instead, or promote with allow_flatten")
        update_config_in_file(full_path, {"steps": strip(doc["steps"])})
        discard(full_path)
        return doc


def summary(doc, lkg_steps=None):
    """A draft's header for API responses, without its full history."""
    if doc is None:
        return None
    out = {k: doc.get(k) for k in ("module", "revision", "created_at",
                                   "updated_at", "note", "base_hash")}
    out["active"] = bool(doc.get("active"))
    out["revisions"] = [h["revision"] for h in doc.get("history", [])]
    if lkg_steps is not None:
        out["lkg_changed"] = steps_hash(lkg_steps) != doc.get("base_hash")
        out["matches_lkg"] = steps_hash(lkg_steps) == steps_hash(doc["steps"])
    return out


def _locate(raw, config, plan, uid):
    expanded, _ = expand(raw, config, plan, strict=True)
    for i, step in enumerate(expanded):
        if step[UID_KEY] == uid:
            origin = step.get(stepplan.ORIGIN_KEY) or {}
            return expanded, i, step, origin, origin.get("entry")
    raise DraftError(f"no step with uid {uid!r} in the draft")


def _flatten(raw, config, plan, pos):
    """Replace reference entry `pos` (1-based) with plain steps, keeping their expanded uids."""
    entry = raw[pos - 1]
    produced, _ = expand([entry], config, plan, strict=True)
    base = entry.get(UID_KEY) or f"e{pos}"
    flat = []
    for step in produced:
        origin = step.pop(stepplan.ORIGIN_KEY, {}) or {}
        step[UID_KEY] = _expanded_uid(base, origin)
        flat.append(step)
    return raw[:pos - 1] + flat + raw[pos:]


def _prune_empty(entry):
    """Leave no empty {} / [] behind once the last flag comes off."""
    for block in ("override", "cell_override"):
        blk = entry.get(block)
        if not isinstance(blk, dict):
            continue
        for key, val in list(blk.items()):
            if isinstance(val, dict):
                for k2 in list(val):
                    if val[k2] == {}:
                        val.pop(k2)
            if val == {}:
                blk.pop(key)
        if blk == {}:
            entry.pop(block)


def _new_steps(steps, known_actions):
    if not isinstance(steps, list) or not steps:
        raise DraftError("insert needs a non-empty 'steps' list")
    out = []
    for s in steps:
        if not isinstance(s, dict) or not s.get("action"):
            raise DraftError("every inserted step needs an 'action'")
        if known_actions is not None and s["action"] not in known_actions:
            raise DraftError(f"unknown action {s['action']!r}")
        s = copy.deepcopy(s)
        s.pop(stepplan.ORIGIN_KEY, None)
        if not str(s.get(UID_KEY) or "").startswith("n"):
            s[UID_KEY] = new_uid()
        s.setdefault("param", {})
        s.setdefault("subaction", "")
        out.append(s)
    return out


def apply_ops(raw, ops, config, plan, *, locked=(), pause_locked=None, known_actions=None):
    """Apply expanded-level edit ops to a raw steps list -> (raw, notes).
    locked: expanded uids frozen by a live run (op raises DraftLocked); pause_locked (default locked): set on which set_pause is refused.
    ops:
      {"op": "set_pause", "uid": U, "pause_on": bool}
      {"op": "set_snap",  "uid": U, "snap": bool}          same rules as set_pause
      {"op": "delete",    "uid": U}
      {"op": "truncate",  "uid": U, "keep_teardown": true}   U and everything after
      {"op": "insert",    "after": U | "before": U | "at": "end", "steps": [...]}
      {"op": "replace",   "uid": U, "step": {...}}
    Reference entries (template/matrix use) are flattened only when needed; delete and pause never flatten.
    """
    raw = stamp(copy.deepcopy(raw))
    locked = set(locked or ())
    pause_locked = locked if pause_locked is None else set(pause_locked)
    notes = []

    def check(uid, what, frozen=None):
        if uid in (locked if frozen is None else frozen):
            raise DraftLocked(f"{what}: step {uid} is frozen for the live run "
                              f"(already ran, or at/before the emulator start)")

    for op in ops or []:
        kind = op.get("op")
        if kind in ("set_pause", "set_snap"):
            flag = "pause_on" if kind == "set_pause" else "snap"
            uid = op.get("uid")
            check(uid, kind, pause_locked)
            _, _, _, origin, pos = _locate(raw, config, plan, uid)
            entry = raw[pos - 1]
            target = stepplan.step_target(entry, origin, pause=(flag == "pause_on"))
            if op.get(flag, True):
                target[flag] = True
            else:
                target.pop(flag, None)
                _prune_empty(entry)

        elif kind == "delete":
            uid = op.get("uid")
            check(uid, "delete")
            _, _, _, origin, pos = _locate(raw, config, plan, uid)
            if origin.get("kind") in (None, "step"):
                raw.pop(pos - 1)
            else:
                stepplan.skip_step(raw[pos - 1], origin)

        elif kind == "truncate":
            uid = op.get("uid")
            check(uid, "truncate")
            keep_td = op.get("keep_teardown", True)
            expanded, i, _, _, _ = _locate(raw, config, plan, uid)
            doomed = [s for s in expanded[i:] if not (keep_td and is_teardown(s))]
            doomed_uids = {s[UID_KEY] for s in doomed}
            by_entry = {}
            for s in expanded:
                pos = (s.get(stepplan.ORIGIN_KEY) or {}).get("entry")
                by_entry.setdefault(pos, []).append(s)
            drop = set()
            for pos, members in by_entry.items():
                hit = [s for s in members if s[UID_KEY] in doomed_uids]
                if not hit:
                    continue
                if len(hit) == len(members):
                    drop.add(pos)
                else:
                    for s in hit:
                        stepplan.skip_step(raw[pos - 1], s[stepplan.ORIGIN_KEY])
            raw = [e for p, e in enumerate(raw, 1) if p not in drop]
            notes.append(f"truncated {len(doomed)} step(s) from {uid}"
                         + (" (teardown steps kept)" if keep_td else ""))

        elif kind == "insert":
            new = _new_steps(op.get("steps"), known_actions)
            if op.get("at") == "end":
                raw.extend(new)
            else:
                anchor = op.get("after") or op.get("before")
                if not anchor:
                    raise DraftError("insert needs 'after', 'before' or 'at': 'end'")
                after = bool(op.get("after"))
                if not after:
                    check(anchor, "insert before")
                expanded, i, _, origin, pos = _locate(raw, config, plan, anchor)
                if origin.get("kind") not in (None, "step"):
                    members = [s[UID_KEY] for s in expanded
                               if (s.get(stepplan.ORIGIN_KEY) or {}).get("entry") == pos]
                    edge = members[-1] if after else members[0]
                    if anchor != edge:
                        raw = _flatten(raw, config, plan, pos)
                        notes.append(f"flattened entry {pos} to insert inside it")
                    pos = next((p for p, e in enumerate(raw, 1)
                                if e.get(UID_KEY) == anchor), pos)
                at = pos if after else pos - 1
                raw[at:at] = new
            notes.append("inserted " + ", ".join(s[UID_KEY] for s in new))

        elif kind == "replace":
            uid = op.get("uid")
            check(uid, "replace")
            new = _new_steps([op.get("step")], known_actions)[0]
            _, _, _, origin, pos = _locate(raw, config, plan, uid)
            if origin.get("kind") not in (None, "step"):
                raw = _flatten(raw, config, plan, pos)
                notes.append(f"flattened entry {pos} to replace a step inside it")
                pos = next(p for p, e in enumerate(raw, 1) if e.get(UID_KEY) == uid)
            new[UID_KEY] = uid
            raw[pos - 1] = new

        else:
            raise DraftError(f"unknown op {kind!r}")

    try:
        expand(raw, config, plan, strict=True)
    except stepplan.PlanError as e:
        raise DraftError(f"edit would leave the draft unexpandable: {e}")
    return raw, notes
