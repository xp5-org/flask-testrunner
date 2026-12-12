"""Step engine for one CONFIG-driven run: a cursor over a step plan that is re-read from the test's draft at every step boundary, with SUSPEND between steps.

Suspend reasons (always between steps):
    breakpoint     step has pause_on
    step           single-step mode, waiting for Step
    fault          previous step failed and on_fault is suspend/step
    run_to         reached the step a run_to command named
    user           Pause requested while running
    draft_invalid  draft no longer expands; nothing is run from it
Stop and Pause cancel a running step via context["abort"]; Pause records it SKIPPED "(interrupted by Pause)", keeps the cursor on it, Step/Resume re-runs it.
Suspend deadline: suspend_timeout (minutes, 0 = never) then suspend_timeout_action (stop|abandon); the run stops if every emulator up at suspend exits.
Emulators stay driveable via /api/v1/instances while suspended.

Frozen region: plan[:max(cursor, boot_line)] (steps run + up to the last emulator-start step). Draft edits there are kept in the draft but ignored by this run and reported in `warnings`.
Top-level CONFIG vars and __testplan__.py are captured at run start. Exception: pause_on on a frozen step that has not run yet.

Snapshot timeline (QEMU only; CONFIG["snapshots"]): savevm after steps with "snap" ticked (or every step with CONFIG["snapshot_every_step"]);
run.snapshot steps join it (pyhelpers/snaptimeline.py, context["_snapshots"]); entries are stamped with the plan position.
  goto_snap: loadvm one, cursor goes to just after its step (land: "after" | "on" | "auto" = "on" for OBSERVE_ACTIONS steps else "after"); steps=False rolls back the guest only.
  seek: cursor only (guest untouched).
  Branches: entries belong to a branch; track = current branch + ancestors up to each fork. When a guest-changing step is about to run with track snapshots ahead,
  the command is refused (TimelineChoiceNeeded) until "timeline" is given:
      reform  delvm the snapshots ahead
      fork    keep them, start a new branch
      view    run nothing; seek/jump to inspect
  Run commands may also carry "sync_guest" (restore the nearest track snapshot at/before the cursor first).
  Observe-only re-runs never ask or fork. Host-side effects are not rolled back; Retry is off right after a rollback.

Persistent store / resume (snapstore.py): see that module.

Numbering: reports, screenshots (progress_state.step) and live_results use the execution ordinal 1..N (retries and skipped included);
stable identity across edits is the step "_uid" (drafthelper).
"""

import collections
import copy
import threading
import time

import dispatchhelper
import drafthelper
import snapstore
import stepplan
from appstate import progress_state


def _snaptl():
    """pyhelpers/snaptimeline.py, imported lazily (on sys.path once dispatch is loaded)."""
    import snaptimeline
    return snaptimeline

MODES = ("auto", "step")
ON_FAULT = ("abort", "suspend", "step")
TIMEOUT_ACTIONS = ("stop", "abandon")
DEFAULT_SUSPEND_TIMEOUT_MIN = 60

# Emulator/instance launchers: the boot line is the last of these in the plan.
BOOT_ACTIONS = frozenset((
    "qemu.start_emu", "basilisk.start_emu", "dosbox.start_emu", "86box.start_emu", "pcsx2.start_emu",
    "xemu.start_emu", "simh.start_emu", "simh.fb_monitor_start", "verilator.start_live",
    "verilator.fb_monitor_start", "86box.serial_bridge_start", "host.service_start",
))

UID = drafthelper.UID_KEY

# steps that only LOOK at the guest/host: re-running one doesn't fork the timeline
OBSERVE_ACTIONS = frozenset((
    "screen.find_text", "host.wait_file", "host.file_contains",
    "qemu.check_screen_size", "test_wait_for_seconds", "screen.attach_image",
    "screen.gif_start", "screen.gif_stop", "run.snapshot",
    "simh.find_text",
))


class SessionError(Exception):
    """A control command that does not apply in the session's current state."""


class TimelineChoiceNeeded(SessionError):
    """Guest-changing command with snapshots ahead on the track: re-send with timeline=reform|fork (or view)."""


RUN_COMMANDS = ("step", "resume", "run_to", "retry")
TIMELINE_MODES = ("reform", "fork", "view", "live")


def is_boot_step(step):
    return dispatchhelper.canonical(step.get("action") or "") in BOOT_ACTIONS


def _pause_flag(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _snap_flag(v):
    return _pause_flag(v)


def _live_instances(context):
    live = []
    for key, val in (context or {}).items():
        proc = getattr(val, "process", None)
        try:
            if proc is not None and proc.poll() is None:
                live.append((key, val))
        except Exception:
            pass
    return live


class RunSession:
    def __init__(self, *, run_id, module, full_path, config, raw_steps, plan,
                 dispatch, context, interactive=True, source="lkg",
                 mode=None, on_fault=None, suspend_timeout=None,
                 suspend_timeout_action=None, jitter=False):
        self.run_id = run_id
        # host-contention table appended to the report: POST /runs "jitter", or CONFIG "jitter_report"
        self.jitter = bool(jitter or config.get("jitter_report"))
        self.module = module
        self.full_path = full_path
        self.dispatch = dispatch
        self.context = context
        self.interactive = bool(interactive)

        self.config = copy.deepcopy({k: v for k, v in config.items() if k != "steps"})
        self.plan_def = copy.deepcopy(plan)
        self.continue_on_failure = bool(config.get("continue_on_failure", False))

        self.mode = mode or config.get("step_mode") or "auto"
        self.on_fault = on_fault or config.get("on_fault") or "abort"
        if suspend_timeout is None:
            suspend_timeout = config.get("suspend_timeout", DEFAULT_SUSPEND_TIMEOUT_MIN)
        self.suspend_timeout = float(suspend_timeout or 0)
        self.suspend_timeout_action = (suspend_timeout_action
                                       or config.get("suspend_timeout_action") or "stop")
        for val, allowed, what in ((self.mode, MODES, "mode"),
                                   (self.on_fault, ON_FAULT, "on_fault"),
                                   (self.suspend_timeout_action, TIMEOUT_ACTIONS,
                                    "suspend_timeout_action")):
            if val not in allowed:
                raise ValueError(f"{what} must be one of {', '.join(allowed)}; got {val!r}")
        if not self.interactive:
            self.mode, self.on_fault = "auto", "abort"

        self.source = source
        self.draft_rev = None
        existing = drafthelper.load(full_path) if full_path else None
        doc = existing if source == "draft" else None
        if doc is not None:
            raw = doc["steps"]
            self.draft_rev = doc["revision"]
        else:
            self.source = "lkg"
            raw = drafthelper.stamp(copy.deepcopy(raw_steps), seed=True)
        self.follows_draft = bool(self.interactive and (doc is not None or existing is None))
        self.lkg_steps = copy.deepcopy(raw_steps)
        self.plan, _notes = drafthelper.expand(raw, self.config, self.plan_def, strict=True)
        self.boot_line = max((i for i, s in enumerate(self.plan, 1) if is_boot_step(s)),
                             default=0)

        self.cursor = 0              # plan steps consumed
        self.results = []            # report tuples, execution order
        self.records = []            # per-executed-step metadata, same order
        self.warnings = []
        self.edit_log = []
        self.control_log = []        # every control command: what was asked, where
        self.draft_error = None
        self._ignore_rev = None
        self.retry_edited = False    # the retry candidate differs in the draft

        self.state = "running"       # running | suspended | finished
        self.reason = None
        self.detail = ""
        self.suspended_at = None
        self._timeout_base = None
        self.suspended_total = 0.0
        self.started_at = time.time()
        self.finished_at = None

        self.running_step = None     # the step executing right now, if any
        self.stop_kind = None        # None | "stop" | "abandon"
        self.stop_why = ""
        self.aborted = False         # fault with on_fault=abort
        self._grant = False          # run the next step without suspending
        self._retry_of = None
        self._fault_pending = False
        self._pause_requested = False
        self._pause_interrupt = False  # a Pause cancelled the running step
        self._interrupted = None       # (uid, ordinal) of that step, until it runs again
        self._last_clean = None        # last step's verdict, ignoring context["abort"]
        self._run_to = None

        self.snapshots_on = _snap_flag(config.get("snapshots", False))
        self.snap_every = _snap_flag(config.get("snapshot_every_step", False))
        self.snap_head = None        # timeline id the guest is at right now
        self._after_rollback = False
        self.branches = [{"id": 1, "name": "pass 1", "parent": None,
                          "forked_at": None, "created": time.time()}]
        self.branch = 1              # the branch new snapshots land on
        self.view_only = False       # "view": run commands refused until reform/fork
        self.store = None            # snapstore.SnapStore once snapshots are on
        self.resumed_from = None     # registry snap id this run resumed at
        self._resuming = False       # replaying boot steps: don't sync the registry yet
        # guest state != cursor state (steps-only seek or guest-only rollback)
        self._desync = False

        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self._commands = collections.deque()


    def frozen_len(self):
        return max(self.cursor, self.boot_line)

    def frozen_uids(self):
        return {s[UID] for s in self.plan[:self.frozen_len()]}

    def executed_uids(self):
        return {s[UID] for s in self.plan[:self.cursor]}

    def retry_uid(self):
        """The step a retry would re-run, if retry is possible right now."""
        with self.lock:
            if (self.state == "suspended" and self.records and self.cursor > self.boot_line
                    and not self._after_rollback):
                return self.plan[self.cursor - 1][UID]
            return None

    def edit_locked_uids(self):
        """frozen_uids less the retry candidate (fix the failed step, then retry)."""
        return self.frozen_uids() - {self.retry_uid()}

    def reconcile(self, force=False):
        """Pick up a new draft revision: keep the frozen region, take the rest."""
        if not self.follows_draft or not self.full_path:
            return
        doc = drafthelper.load(self.full_path)
        if doc is None:
            return
        rev = doc["revision"]
        with self.lock:
            if not force and rev == self.draft_rev:
                return
            if rev == self._ignore_rev:
                return
            try:
                new_plan, _ = drafthelper.expand(doc["steps"], self.config,
                                                 self.plan_def, strict=True)
            except Exception as e:
                self.draft_error = f"draft r{rev}: {type(e).__name__}: {e}"
                return

            fn = self.frozen_len()
            frozen = self.plan[:fn]
            frozen_uids = {s[UID] for s in frozen}
            index_of = {s[UID]: i for i, s in enumerate(new_plan)}

            ignored = []
            retry_uid = self.retry_uid()
            self.retry_edited = False
            for i, s in enumerate(frozen):
                j = index_of.get(s[UID])
                if j is None:
                    ignored.append(f"{s[UID]} removed")
                    continue
                ns = new_plan[j]
                if drafthelper.fingerprint(ns) != drafthelper.fingerprint(s):
                    if s[UID] == retry_uid:
                        self.retry_edited = True
                    else:
                        ignored.append(f"{s[UID]} changed")
                if i >= self.cursor:
                    for flag in ("pause_on", "snap"):
                        if _pause_flag(ns.get(flag, False)):
                            s[flag] = True
                        else:
                            s.pop(flag, None)

            anchor = -1
            for s in reversed(frozen):
                if s[UID] in index_of:
                    anchor = index_of[s[UID]]
                    break
            early = [s[UID] for s in new_plan[:anchor + 1] if s[UID] not in frozen_uids]
            if early:
                ignored.append("inserted before the frozen point: " + ", ".join(early))
            tail = [s for s in new_plan[anchor + 1:] if s[UID] not in frozen_uids]

            before = [s[UID] for s in self.plan[fn:]]
            self.plan = frozen + tail
            self.draft_rev = rev
            self.draft_error = None
            self.source = "draft"
            if ignored:
                self.warnings.append({"at": time.time(), "revision": rev,
                                      "ignored": ignored,
                                      "message": "frozen for this run (already ran, or at/before "
                                                 "the emulator start) -- kept in the draft, not applied"})
            if before != [s[UID] for s in tail] or ignored:
                self.edit_log.append({"at": time.time(), "revision": rev,
                                      "after_ordinal": len(self.results),
                                      "note": doc.get("note", ""),
                                      "pending_before": len(before),
                                      "pending_after": len(tail)})


    def control(self, command, **args):
        with self.lock:
            if self.state == "finished":
                raise SessionError("run has finished")
            self.control_log.append({
                "at": time.time(), "command": command, "state": self.state,
                "mode": self.mode, "before_pos": self.cursor + 1,
                "running": (self.running_step or {}).get("ordinal"),
                "args": {k: v for k, v in args.items() if isinstance(v, (str, int, float, bool))}})
            if command == "pause":
                if self.state == "running":
                    self._pause_requested = True
                    rs = self.running_step
                    if rs and not rs["manual"] and not (self.stop_kind or self.aborted):
                        self._pause_interrupt = True
                        self.context["abort"] = True
                return self.snapshot()
            if command == "set_timeout":
                minutes = args.get("minutes")
                if minutes is None:
                    raise SessionError("set_timeout needs 'minutes' (0 = never)")
                self.suspend_timeout = max(0.0, float(minutes))
                if args.get("action"):
                    if args["action"] not in TIMEOUT_ACTIONS:
                        raise SessionError(f"action must be one of {', '.join(TIMEOUT_ACTIONS)}")
                    self.suspend_timeout_action = args["action"]
                if self.state == "suspended" and args.get("from_now", True):
                    self._timeout_base = time.time()
                self.cv.notify_all()
                return self.snapshot()
            if command == "snapshots":
                if "enabled" in args:
                    self.snapshots_on = _snap_flag(args["enabled"])
                    self.config["snapshots"] = self.snapshots_on
                if "every_step" in args:
                    self.snap_every = _snap_flag(args["every_step"])
                    self.config["snapshot_every_step"] = self.snap_every
                return self.snapshot()
            if command in ("stop", "abandon"):
                if self.state == "running":
                    self.stop_kind = command
                    self.stop_why = f"{command} requested while step was running"
                    self.context["abort"] = True
                    return self.snapshot()
            elif command in ("step", "resume", "run_to", "retry", "continue_in_memory",
                             "goto_snap", "seek", "timeline"):
                if self.state != "suspended":
                    raise SessionError(f"'{command}' needs a suspended run (run is {self.state})")
                if command == "retry":
                    self._check_retry()
                if command == "run_to":
                    self._resolve_run_to(args)
                if command == "goto_snap":
                    self._resolve_snap(args)
                if command == "seek":
                    self._resolve_seek(args)
                if command == "timeline":
                    mode = args.get("mode")
                    if mode not in TIMELINE_MODES:
                        raise SessionError(f"timeline mode must be one of {', '.join(TIMELINE_MODES)}")
                    if mode == "live" and self._ahead():
                        raise TimelineChoiceNeeded("snapshots lie ahead on this timeline -- "
                                                   "choose reform or fork to run from here")
                if command in RUN_COMMANDS:
                    self._gate_run(command, args)
            else:
                raise SessionError(f"unknown command {command!r}")
            self._commands.append(dict(args, command=command))
            self.cv.notify_all()
            return self.snapshot()

    def _check_retry(self):
        if self._after_rollback:
            raise SessionError("the guest was just rolled back -- the last step's effect is "
                               "what the rollback undid; Step runs it again instead")
        if not self.records:
            raise SessionError("nothing has run yet")
        if self.cursor <= self.boot_line:
            raise SessionError("the last step is at/before the emulator start; "
                               "retrying it would re-run boot -- start a new run")

    def _resolve_run_to(self, args):
        uid = args.get("uid")
        if not uid and args.get("pos"):
            pos = int(args["pos"])
            if not self.cursor < pos <= len(self.plan):
                raise SessionError(f"run_to pos {pos} is not a pending step")
            uid = self.plan[pos - 1][UID]
        pending = {s[UID] for s in self.plan[self.cursor:]}
        if uid not in pending:
            raise SessionError(f"run_to target {uid!r} is not a pending step")
        args["uid"] = uid


    def snaps(self):
        return self.context.get("_snapshots") or []

    def _snap_cursor(self, entry):
        """Plan position just after the step that took `entry` (by uid; recorded position if the step was deleted)."""
        uid = entry.get("uid")
        for i, st in enumerate(self.plan):
            if st.get(UID) == uid:
                return i + 1
        return min(entry.get("cursor") or 0, len(self.plan))

    def _resolve_snap(self, args):
        ref = args.get("snap", args.get("id", args.get("tag")))
        entry = next((e for e in self.snaps()
                      if str(e.get("id")) == str(ref) or e.get("tag") == ref), None)
        if entry is None:
            raise SessionError(f"no snapshot {ref!r} on the timeline")
        if entry.get("cursor") is None:
            raise SessionError("that snapshot isn't placed on the timeline yet")
        args["steps"] = _snap_flag(args.get("steps", True))
        land = args.get("land") or "auto"
        if land not in ("auto", "on", "after"):
            raise SessionError("land must be auto, on or after")
        args["land"] = land
        if args["steps"] and self._snap_cursor(entry) < self.boot_line:
            raise SessionError("that snapshot is before the last emulator start -- rolling "
                               "back to it would re-run boot; start a new run instead")
        args["snap"] = entry["id"]

    def _resolve_seek(self, args):
        """seek: {"uid": U} or {"pos": P} -- that step runs next."""
        if args.get("uid"):
            idx = next((i for i, st in enumerate(self.plan) if st[UID] == args["uid"]), None)
            if idx is None:
                raise SessionError(f"seek: no step {args['uid']!r} in the plan")
        elif args.get("pos"):
            idx = int(args["pos"]) - 1
        else:
            raise SessionError("seek needs 'uid' or 'pos'")
        if not self.boot_line <= idx <= len(self.plan):
            raise SessionError("seek target is at/before the emulator start -- that would "
                               "re-run boot; start a new run instead")
        args["cursor"] = idx


    def _branch_rec(self, bid):
        return next((b for b in self.branches if b["id"] == bid), None)

    def track(self):
        """Entries on the current track: current branch plus ancestors' entries up to each fork."""
        out, limit = [], None
        b = self._branch_rec(self.branch)
        while b:
            for e in self.snaps():
                if (e.get("branch", 1) == b["id"] and e.get("cursor") is not None
                        and (limit is None or self._snap_cursor(e) <= limit)):
                    out.append(e)
            if b["forked_at"] is not None:
                limit = b["forked_at"] if limit is None else min(limit, b["forked_at"])
            b = self._branch_rec(b["parent"]) if b["parent"] else None
        return out

    def _ahead(self, pos=None):
        pos = self.cursor if pos is None else pos
        return [e for e in self.track() if self._snap_cursor(e) > pos]

    def _sync_candidate(self):
        """Track snapshot a sync_guest would restore: nearest at/before the cursor."""
        best = None
        for e in self.track():
            p = self._snap_cursor(e)
            if p <= self.cursor and (best is None or p >= self._snap_cursor(best)):
                best = e
        return best

    def guest_in_sync(self):
        return not self._desync

    def _gate_run(self, command, args):
        """control() for step/resume/run_to/retry: resolve sync_guest; refuse (TimelineChoiceNeeded) if a timeline choice is due."""
        choice = args.get("timeline")
        if choice is not None and choice not in ("reform", "fork"):
            raise SessionError("a run command's timeline must be reform or fork")
        eff = self.cursor - 1 if command == "retry" else self.cursor
        if _snap_flag(args.get("sync_guest", False)):
            cand = self._sync_candidate()
            if cand is None:
                raise SessionError("no snapshot at or before this step to restore the guest to")
            args["sync_snap"] = cand["id"]
            eff = self._snap_cursor(cand)
        if self.view_only and choice is None:
            raise TimelineChoiceNeeded("view only -- choose reform or fork to run from here")
        if choice is not None:
            return
        if self._desync and not args.get("sync_snap"):
            raise TimelineChoiceNeeded(
                "the guest isn't at this step's state (the steps were moved without it) -- "
                "restore it from a snapshot first, or run on anyway")
        ahead = self._ahead(eff)
        if not ahead:
            return
        nxt = self.plan[eff] if eff < len(self.plan) else {}
        if (command == "step" and not args.get("sync_snap")
                and dispatchhelper.canonical(nxt.get("action")) in OBSERVE_ACTIONS):
            return
        raise TimelineChoiceNeeded(
            f"{len(ahead)} snapshot(s) lie ahead of step {eff + 1} on this timeline ("
            + ", ".join(f"#{e['id']} step {self._snap_cursor(e)}" for e in ahead)
            + ") -- running from here changes the guest: choose reform (drop them), "
              "fork (keep them as a branch) or view (don't run)")

    def _apply_timeline(self, mode):
        """reform | fork | view | live -- session thread (delvm talks to QEMU)."""
        msg = ""
        if mode == "view":
            self.view_only = True
            return "view only: jump between snapshots and seek freely; nothing runs until reform or fork"
        ahead = self._ahead()
        cur = self._branch_rec(self.branch)
        if mode == "reform" and ahead:
            mine = [e for e in ahead if e.get("branch", 1) == cur["id"]]
            try:
                _snaptl().drop(self.context, mine)
            except Exception as e:
                print(f"[session] reform: dropping snapshots failed: {e}")
            if len(mine) < len(ahead):
                cur["forked_at"] = self.cursor
            msg = (f"reformed at step {self.cursor + 1}: dropped "
                   + ", ".join(f"#{e['id']}" for e in mine) if mine else
                   f"reformed at step {self.cursor + 1}")
        elif mode == "fork" and ahead:
            bid = max(b["id"] for b in self.branches) + 1
            self.branches.append({"id": bid, "name": f"pass {bid}", "parent": self.branch,
                                  "forked_at": self.cursor, "created": time.time()})
            self.branch = bid
            msg = (f"forked at step {self.cursor + 1}: new branch 'pass {bid}'; "
                   + ", ".join(f"#{e['id']}" for e in ahead) + f" kept on 'pass {cur['id']}'"
                   if cur else "")
        self.view_only = False
        self._snap_sync()
        return msg

    def _log_manual(self, action, title, msg, status="PASS"):
        ordinal = len(self.results) + 1
        now = time.time()
        name = f"{ordinal}_{action}: {title} (manual)"
        result = (name, status, {"PASS": "green", "WARN": "warn"}.get(status, "red"), msg, "", 0.0, "")
        with self.lock:
            self.results.append(result)
            progress_state.live_results.append(result)
            self.records.append({
                "ordinal": ordinal, "uid": f"manual:{ordinal}", "plan_pos": None,
                "name": name, "title": title, "action": action, "status": status,
                "duration": 0.0, "start": now, "stop": now, "retry_of": None,
                "superseded_by": None, "teardown": False, "manual": True,
                "recorded": False, "output": msg, "param": {}, "description": "",
                "pause_on": False,
            })

    def _prepare_run(self, cmd):
        """Session thread, before a run command leaves the suspend: restore the guest if asked, apply the timeline choice."""
        if cmd.get("sync_snap") is not None:
            self._goto_snap({"snap": cmd["sync_snap"], "land": "after", "steps": True})
            if not (self.records and self.records[-1]["status"] == "PASS"):
                return False
        if cmd.get("timeline") in ("reform", "fork"):
            msg = self._apply_timeline(cmd["timeline"])
            if msg:
                self._log_manual("timeline", cmd["timeline"], msg)
        self._desync = False
        return True

    def _land_cursor(self, entry, land):
        """Where goto_snap leaves the cursor (see SNAPSHOT TIMELINE)."""
        after = self._snap_cursor(entry)
        if land == "after" or after - 1 < self.boot_line:
            return after
        took = self.plan[after - 1] if 0 < after <= len(self.plan) else {}
        if land == "on" or dispatchhelper.canonical(took.get("action")) in OBSERVE_ACTIONS:
            return after - 1
        return after

    def _seek(self, cmd):
        """Runs inside a suspend: move the cursor only, guest untouched."""
        ordinal = len(self.results) + 1
        now = time.time()
        with self.lock:
            was, to = self.cursor, max(self.boot_line, min(cmd["cursor"], len(self.plan)))
            self.cursor = to
            if to != was:
                self._desync = True
            self._after_rollback = False
            self._fault_pending = False
            self._retry_of = None
            self.context["abort"] = False
            self.context["abort_sticky"] = False
            self.draft_rev = None
            nxt = self.plan[to] if to < len(self.plan) else {}
            what = f"step {to + 1} ({nxt.get('title') or nxt.get('action')}) runs next" if nxt else "end of plan"
            msg = (f"steps {'rewound' if to < was else 'skipped ahead' if to > was else 'kept'}: "
                   f"cursor {was} -> {to}, {what}; guest NOT changed")
            name = f"{ordinal}_seek: {what} (manual)"
            result = (name, "PASS", "green", msg, "", 0.0, "")
            self.results.append(result)
            progress_state.live_results.append(result)
            self.records.append({
                "ordinal": ordinal, "uid": f"manual:{ordinal}", "plan_pos": None,
                "name": name, "title": f"seek: {what}", "action": "seek",
                "status": "PASS", "duration": 0.0, "start": now, "stop": now,
                "retry_of": None, "superseded_by": None, "teardown": False,
                "manual": True, "recorded": False, "output": msg, "param": {},
                "description": "", "pause_on": False,
            })
        cmd["result"] = {"ok": True, "output": msg}
        self.reconcile()

    def _adopt_snaps(self, step, ordinal, title):
        """Stamp timeline entries a step added (run.snapshot) with their plan position; follow a run.rollback restore."""
        for e in list(self.snaps()):
            if e.get("cursor") is None:
                e.update(cursor=self.cursor, uid=step.get(UID), ordinal=ordinal,
                         title=title or step.get("action"), branch=self.branch)
                self.snap_head = e["id"]
                self._replace_same_point(e)
        restored = self.context.pop("_snap_restored_by_step", None)
        if restored is not None:
            self.snap_head = restored
        self.context.pop("_snap_taken_by_step", None)

    def _replace_same_point(self, entry):
        """Re-running a snapping step replaces its previous snapshot."""
        old = [e for e in self.snaps() if e is not entry and e.get("uid") == entry.get("uid")
               and e.get("cursor") == entry.get("cursor")
               and e.get("branch", 1) == entry.get("branch", 1)]
        if old:
            try:
                _snaptl().drop(self.context, old)
            except Exception as e:
                print(f"[session] replacing snapshot failed: {e}")

    def _fork_timeline(self, step):
        """Guest-changing step with snapshots ahead and no choice made: fork."""
        if dispatchhelper.canonical(step.get("action")) in OBSERVE_ACTIONS or not self._ahead():
            return
        msg = self._apply_timeline("fork")
        print(f"[session] {msg} (no timeline choice made -- forked by default)")

    def _auto_snap(self, step, ordinal, title):
        """Step's "snap" checkbox / snapshot_every_step -> (entry | None, message); message "" if none due."""
        if not self.snapshots_on or drafthelper.is_teardown(step):
            return None, ""
        if dispatchhelper.canonical(step.get("action")) == "run.snapshot":
            return None, ""
        ticked = _snap_flag(step.get("snap", False))
        if not (ticked or self.snap_every):
            return None, ""
        try:
            tl = _snaptl()
            if not tl.instances(self.context):
                return None, ("no running QEMU instance -- snap skipped" if ticked else "")
            entry, msg = tl.take(self.context, label=f"after {ordinal}. {title or step.get('action')}",
                                 source="checkbox" if ticked else "every")
        except Exception as e:
            return None, f"snapshot failed: {type(e).__name__}: {e}"
        if entry is None:
            return None, f"snapshot failed: {msg}"
        entry.update(cursor=self.cursor, uid=step.get(UID), ordinal=ordinal,
                     title=title or step.get("action"), branch=self.branch)
        self.snap_head = entry["id"]
        self._replace_same_point(entry)
        return entry, msg


    def _snap_begin(self):
        """Run start: resume from the store's last snapshot or archive and start fresh."""
        if not (self.snapshots_on and self.full_path):
            return
        try:
            self.store = snapstore.SnapStore(self.full_path, self.config, self.run_id)
            entry = self.store.decide(self.plan, UID, self.interactive, is_boot_step)
        except Exception as e:
            print(f"[session] snapshot store unavailable: {type(e).__name__}: {e}")
            self.store = None
            return
        if entry is None:
            if self.store.resume_note:
                self._log_manual("snapstore", "archive", self.store.resume_note)
            return
        self._resume_to(entry)

    def _resume_to(self, entry):
        pos = self.store.plan_pos(self.plan, entry, UID)
        self._log_manual("snapstore", "resume", self.store.resume_note
                         + f"; skipping to step {pos + 1}")
        self._resuming = True
        try:
            self._resume_steps(entry, pos)
        finally:
            self._resuming = False
        if self.resumed_from is not None:
            self._snap_sync()        # records this run in the registry's "runs"

    def _resume_steps(self, entry, pos):
        for i in range(pos):
            if self.stop_kind or self.aborted or self._fault_pending:
                return
            step = self.plan[self.cursor]
            if is_boot_step(step):
                self._execute(step)      # _call adds loadvm + the store's disks
                continue
            self._skip_step(step, f"resumed from snapshot #{entry['id']} {entry['tag']} -- "
                                  "not re-run (its host-side effects are whatever the last run left)")
        if self.stop_kind or self.aborted or self._fault_pending:
            return
        tl = self.context.setdefault("_snapshots", [])
        branches = {1}
        for s in self.store.reg.get("snaps") or []:
            p = self.store.plan_pos(self.plan, s, UID)
            if p is None:
                continue
            b = s.get("branch", 1)
            branches.add(b)
            tl.append({"id": s["id"], "tag": s["tag"], "label": s.get("label") or s["tag"],
                       "source": s.get("source") or "registry",
                       "instances": list(s.get("instances") or []),
                       "taken_at": s.get("taken_at"), "seconds": 0,
                       "cursor": p, "uid": self.plan[p - 1][UID], "ordinal": s.get("ordinal"),
                       "title": s.get("step_title"), "branch": b, "run_id": s.get("run_id")})
        for b in sorted(branches - {1}):
            self.branches.append({"id": b, "name": f"pass {b}", "parent": None,
                                  "forked_at": None, "created": time.time()})
        self.branch = entry.get("branch", 1)
        self.snap_head = entry["id"]
        self.resumed_from = entry["id"]

    def _skip_step(self, step, why):
        ordinal = len(self.results) + 1
        action = step.get("action", "unknown")
        title = step.get("title")
        name = f"{ordinal}_{action}" + (f": {title}" if title else "")
        now = time.time()
        with self.lock:
            self.cursor += 1
            result = (name, "SKIPPED", "gray", why, "", 0.0, step.get("description") or "")
            self.results.append(result)
            progress_state.live_results.append(result)
            self.records.append({
                "ordinal": ordinal, "uid": step[UID], "plan_pos": self.cursor,
                "name": name, "title": title, "action": action, "status": "SKIPPED",
                "duration": 0.0, "start": now, "stop": now, "retry_of": None,
                "superseded_by": None, "teardown": drafthelper.is_teardown(step),
                "manual": False, "recorded": False, "output": why, "param": {},
                "description": step.get("description") or "", "pause_on": False,
            })

    def _snap_sync(self):
        """Mirror the timeline into the .py registry + the store's snaps.json."""
        if not self.full_path or self._resuming:
            return
        if self.store is None:
            if not (self.snapshots_on and any(e.get("cursor") is not None for e in self.snaps())):
                return
            try:
                self.store = snapstore.SnapStore(self.full_path, self.config, self.run_id)
                self.store.decide(self.plan, UID, False, is_boot_step)
            except Exception as e:
                print(f"[session] snapshot store unavailable: {type(e).__name__}: {e}")
                self.store = None
                return
        try:
            disks = self.store.reg.setdefault("disks", {})
            if not disks:
                for key, inst in _snaptl().instances(self.context):
                    imgs = [p for p in inst.referenced_disk_images()
                            if snapstore._qr().is_qcow2(p)]
                    if imgs:
                        disks[key] = {f"disk{i + 1}": {"path": p, "source": p}
                                      for i, p in enumerate(imgs)}
            by_uid = {st.get(UID): (st.get("title"), st.get("action")) for st in self.plan}
            self.store.sync(self.snaps(), lambda uid: by_uid.get(uid, (None, None)))
        except Exception as e:
            print(f"[session] snapshot registry sync failed: {type(e).__name__}: {e}")

    def _goto_snap(self, cmd):
        """In a suspend: loadvm, cursor to just after the step that took the snapshot; stays suspended."""
        entry = next((e for e in self.snaps() if e.get("id") == cmd.get("snap")), None)
        ordinal = len(self.results) + 1
        started = time.time()
        if entry is None:
            ok, msg = False, f"snapshot #{cmd.get('snap')} is no longer on the timeline"
        else:
            try:
                ok, msg = _snaptl().restore(self.context, entry)
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"
        label = entry["label"] if entry else f"#{cmd.get('snap')}"
        if not cmd.get("steps", True):
            label += " [guest only]"
        name = f"{ordinal}_snapshot_rollback: to #{cmd.get('snap')} {label} (manual)"
        status, color = ("PASS", "green") if ok else ("FAIL", "red")
        stopped = time.time()
        with self.lock:
            if ok:
                was = self.cursor
                if entry not in self.track():
                    self.branch = entry.get("branch", 1)
                self.snap_head = entry["id"]
                self._fault_pending = False
                self._retry_of = None
                self.context["abort"] = False
                self.context["abort_sticky"] = False
                if cmd.get("steps", True):
                    self._desync = False
                    self.cursor = self._land_cursor(entry, cmd.get("land") or "auto")
                    self._after_rollback = self.cursor == self._snap_cursor(entry)
                    self.draft_rev = None
                    nxt = self.plan[self.cursor] if self.cursor < len(self.plan) else {}
                    msg += (f"\nsteps rolled back with it: cursor {was} -> {self.cursor}, "
                            f"next: {nxt.get('title') or nxt.get('action') or 'end'}")
                else:
                    self._after_rollback = False
                    self._desync = self._snap_cursor(entry) != was
                    msg += f"\nguest only -- steps NOT moved (cursor stays {was})"
            result = (name, status, color, msg, "", stopped - started, "")
            self.results.append(result)
            progress_state.live_results.append(result)
            self.records.append({
                "ordinal": ordinal, "uid": f"manual:{ordinal}", "plan_pos": None,
                "name": name, "title": f"rollback to #{cmd.get('snap')} {label}",
                "action": "snapshot_rollback", "status": status,
                "duration": stopped - started, "start": started, "stop": stopped,
                "retry_of": None, "superseded_by": None, "teardown": False,
                "manual": True, "recorded": False, "output": msg[-4000:], "param": {},
                "description": "", "pause_on": False, "snap_restored": cmd.get("snap"),
            })
        cmd["result"] = {"ok": ok, "output": msg}
        self.reconcile()


    def run(self):
        """Execute the plan. Returns the results list (report tuples)."""
        progress_state.live_results = []
        try:
            self._snap_begin()
            self._compose_slot_stack()
            self._ensure_prereqs()
            while True:
                if self.stop_kind or self.aborted:
                    break
                self.reconcile()
                if self.cursor >= len(self.plan):
                    break
                step = self.plan[self.cursor]

                if self._grant:
                    self._grant = False
                else:
                    reason = self._suspend_reason(step)
                    if reason:
                        self._handle(self._suspend(reason, step))
                        continue

                self._execute(step)

            self._wind_down()
            self._jitter_report()
        finally:
            self._stop_release_launches()
            with self.lock:
                self.state = "finished"
                self.finished_at = time.time()
                self.cv.notify_all()
            # The run stays active through run_testfile's wrap-up; runhelper._execute sets "Done" when it ends.
            progress_state.step = "Finishing"
            progress_state.step_name = ""
        return self.results

    def _compose_slot_stack(self):
        """For a "Build <slot>" of a slot that PARENT["slot_stacks"] stacks on a base slot, compose the build tree
        before the first step, through buildhelper.compose_slot_stack. Logged as a manual record; a layer that does not
        apply fails the record, names the conflicting files and aborts the run."""
        stack = self.config.get("_slot_stack")
        if not stack or self.results:
            return
        import buildhelper
        progress_state.step = f"Composing slot {stack['slot']} on {stack['base_slot']}"
        ok, out = buildhelper.compose_slot_stack(stack)
        self._log_manual("slot_stack", f"compose slot {stack['slot']} on {stack['base_slot']}",
                         out[-4000:], status="PASS" if ok else "FAIL")
        if not ok:
            self.aborted = True

    def _stop_release_launches(self):
        """Stop the release node instances this run launched with its run_id, so none is left running when the run
        ends by pass, fail, timeout or Stop. Logged as a manual record when there were any."""
        try:
            import releasenode_hub
            lines = releasenode_hub.stop_run_launches(self.run_id)
        except Exception as e:
            lines = [f"release node cleanup failed: {type(e).__name__}: {e}"]
        if lines:
            bad = any("failed" in ln for ln in lines)
            self._log_manual("release_nodes", "stop release node instances", "\n".join(lines),
                             status="WARN" if bad else "PASS")

    def _jitter_report(self):
        """When asked for, append this node's jitter table over the run's window as a manual record: WARN when the node's calc ran late, never a failure."""
        if not self.jitter:
            return
        try:
            import jitterprobe
            status, text = jitterprobe.run_text(self.started_at, time.time())
        except Exception as e:
            status, text = "WARN", f"jitter table unavailable: {type(e).__name__}: {e}"
        self._log_manual("jitter", "host jitter", text, status=status)

    def _ensure_prereqs(self):
        """Install what this host lacks of CONFIG["prereqs"], and of what the build the run uses needs
        (CONFIG["_build_prereqs"], buildhelper.run_prereqs), before the first step (toolaudit.ensure_prereqs).
        Logged as a manual record; a prereq still missing afterwards does not stop the run."""
        if not (self.config.get("prereqs") or self.config.get("_build_prereqs")) or self.results:
            return
        try:
            import toolaudit
            progress_state.step = "Installing prereqs"
            rows, lines = toolaudit.ensure_prereqs(self.config)
        except Exception as e:
            self._log_manual("prereqs", "host prereqs", f"prereq check failed: {e}", status="FAIL")
            return
        still = [r for r in rows if r["ok"] is False]
        if not lines and not still:
            return
        frm = (self.config.get("_build_prereqs") or {}).get("from") or []
        msg = "\n".join(lines + [f"still missing: {r['prereq']} ({r['detail']})" for r in still]
                         + [f"build prereqs from {f}" for f in frm])
        self._log_manual("prereqs", "installed host prereqs" if not still else "host prereqs missing",
                         msg, status="PASS" if not still else "FAIL")

    def _suspend_reason(self, step):
        if not self.interactive:
            return None
        if self.draft_error:
            return "draft_invalid"
        if self._fault_pending:
            return "fault"
        if self._pause_requested:
            return "user"
        if self._run_to and step[UID] == self._run_to:
            self._run_to = None
            return "run_to"
        if _pause_flag(step.get("pause_on", False)):
            return "breakpoint"
        if self.mode == "step":
            return "step"
        return None

    def _suspend(self, reason, step):
        with self.lock:
            self.state = "suspended"
            self.reason = reason
            self.detail = (self.draft_error if reason == "draft_invalid"
                           else self._fault_detail() if reason == "fault" else "")
            self.suspended_at = time.time()
            self._timeout_base = self.suspended_at
            self._pause_requested = False
            self._pause_interrupt = False
            watched = [k for k, _ in _live_instances(self.context)]
        held = []
        for rec in (self.context.get("_gif_recorders") or []):
            try:
                if getattr(rec, "running", False) and hasattr(rec, "hold") and not rec.held:
                    rec.hold()
                    held.append(rec)
            except Exception:
                pass
        pos = self.cursor + 1
        progress_state.step_name = (f"SUSPENDED ({reason}) before step {pos}: "
                                    f"{step.get('title') or step.get('action')}")
        print(f"[session] {progress_state.step_name}")

        while True:
            with self.lock:
                cmd = self._wait_command(reason, watched)
            if cmd.get("command") in RUN_COMMANDS and (cmd.get("sync_snap") is not None
                                                        or cmd.get("timeline")):
                if self._prepare_run(cmd):
                    break
                continue
            if cmd.get("command") not in ("adhoc", "goto_snap", "seek", "timeline"):
                break
            for rec in held:
                try: rec.release()
                except Exception: pass
            try:
                if cmd["command"] == "goto_snap":
                    self._goto_snap(cmd)
                elif cmd["command"] == "seek":
                    self._seek(cmd)
                elif cmd["command"] == "timeline":
                    msg = self._apply_timeline(cmd["mode"]) if cmd["mode"] != "live" else ""
                    if cmd["mode"] == "live":
                        self.view_only = False
                    if msg:
                        self._log_manual("timeline", cmd["mode"], msg)
                else:
                    self._run_adhoc(cmd)
            finally:
                for rec in held:
                    try: rec.hold()
                    except Exception: pass
                with self.lock:
                    self._timeout_base = time.time()
                    nxt = self.plan[self.cursor] if self.cursor < len(self.plan) else {}
                    progress_state.step_name = (f"SUSPENDED ({reason}) before step "
                                                f"{self.cursor + 1}: "
                                                f"{nxt.get('title') or nxt.get('action') or 'end'}")
                if cmd.get("done"):
                    cmd["done"].set()
        with self.lock:
            self.suspended_total += time.time() - self.suspended_at
            for rec in held:
                try:
                    rec.release()
                except Exception:
                    pass
            self.state = "running"
            self.reason = None
            self.detail = ""
            self.suspended_at = None
        return cmd

    def _wait_command(self, reason, watched):
        """Wait (lock held) for the next command, timeout, or every watched instance closing -> command dict."""
        last_draft_check = 0.0
        while True:
            if self._commands:
                return self._commands.popleft()
            now = time.time()
            if self.suspend_timeout > 0 and now - self._timeout_base > self.suspend_timeout * 60:
                return {"command": self.suspend_timeout_action,
                        "why": f"suspended longer than {self.suspend_timeout:g} min"}
            if watched and not _live_instances(self.context):
                return {"command": "stop",
                        "why": f"every instance closed while suspended ({', '.join(watched)})"}
            if now - last_draft_check > 1.0:
                last_draft_check = now
                self.reconcile()
                if reason == "draft_invalid" and not self.draft_error:
                    return {"command": "_draft_fixed"}
                if self.draft_error and reason != "draft_invalid":
                    self.detail = self.draft_error
            self.cv.wait(0.5)

    def _run_adhoc(self, cmd):
        step = cmd["step"]
        self.context["abort"] = False
        try:
            if cmd.get("record"):
                with self.lock:
                    uid = step[UID]
                    if not (self.cursor < len(self.plan) and self.plan[self.cursor][UID] == uid):
                        self.plan.insert(self.cursor, step)
                    target = self.plan[self.cursor]
                self._execute(target, adhoc=True)
            else:
                self._execute(step, manual=True)
            r = self.results[-1]
            cmd["result"] = {"record": dict(self.records[-1]), "output": r[3], "stdout": r[4]}
        except Exception as e:
            cmd["result"] = {"error": f"{type(e).__name__}: {e}"}

    def adhoc(self, step, record=False, timeout=900):
        """Run one step now while suspended and wait for its result.
        record=False: one-off ("(manual)" in the report, not in the plan). record=True: step (same _uid) already inserted into the draft after the last executed step; counts as executed.
        Emulator-start steps are refused (boot is frozen).
        """
        action = step.get("action")
        func = self.dispatch.get(action)
        if func is None or not getattr(func, "_is_teststep", False):
            raise SessionError(f"unknown step action {action!r}")
        if is_boot_step(step):
            raise SessionError("emulator-start steps can't run inside a live run")
        if record and not step.get(UID):
            raise SessionError("record=True needs the step's draft _uid")
        cmd = {"command": "adhoc", "step": copy.deepcopy(step), "record": bool(record),
               "done": threading.Event(), "result": None}
        if not record:
            cmd["step"].setdefault(UID, "manual")
        with self.lock:
            if self.state != "suspended":
                raise SessionError(f"manual steps need a suspended run (run is {self.state})")
            self._commands.append(cmd)
            self.cv.notify_all()
        if not cmd["done"].wait(timeout):
            raise SessionError(f"manual step still running after {timeout}s")
        return cmd["result"]

    def _fault_detail(self):
        if not self.records:
            return ""
        r = self.results[-1]
        return f"step {len(self.results)} {r[0]} -> {r[1]}: {(r[3] or '')[-2000:]}"

    def _handle(self, cmd):
        c = cmd.get("command")
        with self.lock:
            if c in ("stop", "abandon"):
                self.stop_kind = c
                self.stop_why = cmd.get("why") or f"{c} requested while suspended"
                return
            if c == "_draft_fixed":
                return
            if c == "continue_in_memory":
                doc = drafthelper.load(self.full_path) if self.full_path else None
                self._ignore_rev = doc["revision"] if doc else None
                self.warnings.append({"at": time.time(), "revision": self._ignore_rev,
                                      "ignored": [self.draft_error or "draft"],
                                      "message": "continuing with the in-memory plan; "
                                                 "this draft revision is skipped"})
                self.draft_error = None
                return
            self._fault_pending = False
            self.context["abort"] = False
            self.context["abort_sticky"] = False
            if c == "step":
                self.mode = "step"
                self._grant = True
            elif c == "resume":
                self.mode = "auto"
                self._grant = True
            elif c == "run_to":
                self.mode = "auto"
                self._run_to = cmd.get("uid")
                self._grant = True
            elif c == "retry":
                self._retry_of = next((r["ordinal"] for r in reversed(self.records)
                                       if not r.get("manual")), None)
                self.cursor -= 1
                self.draft_rev = None
                self._grant = True

    def _execute(self, step, manual=False, adhoc=False):
        """Run one step and record it. manual: one-off, not in the plan (cursor stays). adhoc: in the plan (recorded into the draft). Neither parks the run as a fault or aborts it."""
        ordinal = len(self.results) + 1
        action = step.get("action", "unknown")
        title = step.get("title")
        name = f"{ordinal}_{action}" + (f": {title}" if title else "")
        retry_of = None
        if not (manual or adhoc):
            retry_of = self._retry_of
            self._retry_of = None
            if retry_of is None and self._interrupted and self._interrupted[0] == step.get(UID):
                retry_of = self._interrupted[1]
            self._interrupted = None
        if retry_of:
            name += f" (retry of {retry_of})"
        if manual or adhoc:
            name += " (manual)"
        info = step.get("description") or ""
        remaining = len(self.plan) - self.cursor - 1
        progress_state.step = f"{ordinal}/{ordinal + remaining}"
        progress_state.step_name = name

        if not manual:
            self._fork_timeline(step)
            self._after_rollback = False
        started = time.time()
        with self.lock:
            self.running_step = {"ordinal": ordinal, "uid": step.get(UID), "action": action,
                                 "title": title or action, "started_at": started,
                                 "manual": bool(manual or adhoc)}
        try:
            status, color, log_output, stdout_output = self._call(step, name)
        finally:
            with self.lock:
                self.running_step = None
                interrupted = self._pause_interrupt and not self.stop_kind
                self._pause_interrupt = False
        if interrupted:
            self.context["abort"] = False
            if self._last_clean in ("PASS", "WARN"):
                status = self._last_clean
                color = "green" if status == "PASS" else "warn"
                interrupted = False
            else:
                status, color = "SKIPPED", "gray"
                name += " (interrupted by Pause)"
                log_output = ((log_output or "") + f"\n[session] interrupted by Pause after "
                              f"{time.time() - started:.1f}s -- this step runs again on Step/Resume")
        snap_entry = None
        if not manual:
            self.cursor += 1
            try:
                self._adopt_snaps(step, ordinal, title)
                if status in ("PASS", "WARN") and not self.stop_kind:
                    snap_entry, snap_msg = self._auto_snap(step, ordinal, title)
                    if snap_msg:
                        log_output = (log_output or "") + "\n[snapshot] " + snap_msg
                    if snap_msg and snap_entry is None and _snap_flag(step.get("snap", False)):
                        status, color = "WARN", "warn"
                        log_output += "\nTESTRUNNER_WARN: snap checkbox set but no snapshot was taken"
            finally:
                self.cursor -= 1
            self._snap_sync()
        stopped = time.time()

        result = (name, status, color, log_output, stdout_output, stopped - started, info)
        with self.lock:
            if not manual and not interrupted:
                self.cursor += 1
            self.results.append(result)
            progress_state.live_results.append(result)
            self.records.append({
                "ordinal": ordinal,
                "uid": step.get(UID) if not manual else f"manual:{ordinal}",
                "plan_pos": self.cursor if not manual else None,
                "name": name, "title": title, "action": action, "status": status,
                "duration": stopped - started, "start": started, "stop": stopped,
                "retry_of": retry_of, "superseded_by": None,
                "teardown": drafthelper.is_teardown(step),
                "manual": bool(manual),        # one-off, not in the plan
                "recorded": bool(adhoc),       # run by hand AND saved into the draft
                "output": (log_output or "")[-4000:],
                "param": copy.deepcopy(step.get("param") or {}),
                "description": step.get("description") or "",
                "pause_on": _pause_flag(step.get("pause_on", False)),
                "snap": _snap_flag(step.get("snap", False)),
                "snap_id": snap_entry["id"] if snap_entry else None,
                "group": step.get("group"), "subgroup": step.get("subgroup"),
                "phase": step.get("phase"),
            })
            if retry_of:
                self.records[retry_of - 1]["superseded_by"] = ordinal

            if interrupted:
                self._interrupted = (step.get(UID), ordinal)
                return
            if manual or adhoc:
                self.context["abort"] = False
                return
            if self.stop_kind:
                return
            failed = status in ("FAIL", "ERROR")
            if failed and self.interactive and (self.on_fault in ("suspend", "step")
                                                or self.mode == "step"):
                self._fault_pending = True
                if self.on_fault == "step":
                    self.mode = "step"
                return
            if self.context.get("abort"):
                if self.continue_on_failure and not self.context.get("abort_sticky"):
                    self.context["abort"] = False
                else:
                    self.aborted = True

    def _call(self, step, name):
        self._last_clean = None
        func = self.dispatch.get(step.get("action"))
        if func is None:
            return "FAIL", "red", f"Function {step.get('action')} not found in dispatch", ""
        kwargs = copy.deepcopy(step.get("param") or {})
        kwargs["context"] = self.context
        kwargs["config"] = {**self.config, "steps": self.plan}
        store_notes = []
        if self.store is not None and dispatchhelper.canonical(step.get("action")) == "qemu.start_emu":
            try:
                store_notes = self.store.prepare_boot(step, kwargs, self._resolver(kwargs["config"]))
            except Exception as e:
                store_notes = [f"snapshot store: disk relocation failed, using the step's own "
                               f"disks: {type(e).__name__}: {e}"]
        status, color, log_output, stdout_output = self._call_inner(func, kwargs, name)
        if store_notes:
            log_output = "\n".join(["[snapstore] " + n for n in store_notes]) + "\n" + (log_output or "")
        return status, color, log_output, stdout_output

    def _resolver(self, config):
        """{token} resolution exactly as the step function will do it."""
        bv = self.dispatch.get("build_vars")
        rp = self.dispatch.get("resolve_path")
        bv = getattr(bv, "__wrapped__", bv)
        rp = getattr(rp, "__wrapped__", rp)
        vars_map = bv(config) if bv else dict(config)
        return lambda v: rp(v, vars_map) if rp else v

    def _call_inner(self, func, kwargs, name):
        import test_runner
        print(f"Running {name}")
        try:
            try:
                result = func(**kwargs)
            except Exception as e:
                result = (False, f"Testrunner.py: PYTHON CRASH in {getattr(func, '__name__', func)}:\n"
                                 f"kwargs={kwargs}\n{type(e).__name__}: {e}")
            stdout_output = ""
            if isinstance(result, tuple):
                success, log_output = result[0], result[1]
                stdout_output = result[2] if len(result) == 3 else ""
            else:
                success, log_output = result, ""
            self._last_clean = ("FAIL" if not success
                                else "WARN" if test_runner._has_warn_marker(log_output)
                                else "PASS")
            if self.context.get("abort") is True or not success:
                return "FAIL", "red", log_output, stdout_output
            return self._last_clean, ("green" if self._last_clean == "PASS" else "warn"), \
                log_output, stdout_output
        except Exception as e:
            self._last_clean = "ERROR"
            return "ERROR", "gray", str(e), ""

    def _wind_down(self):
        """Everything not run: SKIPPED, except teardown steps (run for stop and abandon). stop files the report, abandon discards it (test_runner.run_testfile)."""
        if self.cursor >= len(self.plan):
            return
        run_teardown = True
        why = (self.stop_why or ("Aborted due to previous failure" if self.aborted else "Skipped"))
        for step in list(self.plan[self.cursor:]):
            if (run_teardown and drafthelper.is_teardown(step)) \
                    or dispatchhelper.canonical(step.get("action")) == "screen.gif_stop":
                self.context["abort"] = False
                self._execute(step)
                self.context["abort"] = True
                continue
            ordinal = len(self.results) + 1
            action = step.get("action", "unknown")
            title = step.get("title")
            name = f"{ordinal}_{action}" + (f": {title}" if title else "")
            result = (name, "SKIPPED", "gray", why, "", 0.0, step.get("description") or "")
            now = time.time()
            with self.lock:
                self.cursor += 1
                self.results.append(result)
                progress_state.live_results.append(result)
                self.records.append({
                    "ordinal": ordinal, "uid": step[UID], "plan_pos": self.cursor,
                    "name": name, "title": title, "action": action, "status": "SKIPPED",
                    "duration": 0.0, "start": now, "stop": now, "retry_of": None,
                    "superseded_by": None, "teardown": drafthelper.is_teardown(step),
                })


    def effective_failed(self):
        """A FAIL/ERROR that a later successful retry did not supersede."""
        return any(r["status"] in ("FAIL", "ERROR") and not r["superseded_by"]
                   and not r.get("manual") for r in self.records)

    def get_start(self, name):
        return next((r["start"] for r in self.records if r["name"] == name), None)

    def get_stop(self, name):
        return next((r["stop"] for r in self.records if r["name"] == name), None)

    def allowed_commands(self):
        if self.state == "finished":
            return []
        if self.state == "running":
            return ["pause", "stop", "abandon", "set_timeout", "snapshots"]
        cmds = ["step", "resume", "run_to", "stop", "abandon", "set_timeout", "snapshots", "seek",
                "timeline"]
        if self.records and self.cursor > self.boot_line and not self._after_rollback:
            cmds.append("retry")
        if any(e.get("cursor") is not None for e in self.snaps()):
            cmds.append("goto_snap")
        if self.reason == "draft_invalid":
            cmds.append("continue_in_memory")
        return cmds

    def _step_view(self, pos, step):
        origin = step.get(stepplan.ORIGIN_KEY) or {}
        return {
            "pos": pos, "uid": step[UID],
            "title": step.get("title") or step.get("description") or step.get("action"),
            "action": step.get("action"),
            "instance": (step.get("param") or {}).get("name"),
            "group": step.get("group"), "subgroup": step.get("subgroup"),
            "phase": step.get("phase"),
            "param": step.get("param") or {},
            "description": step.get("description") or "",
            "pause_on": _pause_flag(step.get("pause_on", False)),
            "snap": _snap_flag(step.get("snap", False)),
            "observe": dispatchhelper.canonical(step.get("action")) in OBSERVE_ACTIONS,
            "teardown": drafthelper.is_teardown(step),
            "boot": is_boot_step(step),
            "frozen": pos <= self.frozen_len(),
            "origin": {k: origin.get(k) for k in ("kind", "entry", "source", "cell", "step_id")
                       if origin.get(k) is not None},
        }

    def _snap_view(self):
        track = self.track()
        on = {id(e) for e in track}
        ahead = self._ahead()
        cand = self._sync_candidate()
        return {
            "enabled": self.snapshots_on, "every_step": self.snap_every,
            "head": self.snap_head, "branch": self.branch, "view_only": self.view_only,
            "branches": [dict(b, count=sum(1 for e in self.snaps() if e.get("branch", 1) == b["id"]))
                         for b in self.branches],
            "timeline": [dict({k: e.get(k) for k in
                               ("id", "tag", "label", "source", "instances", "taken_at",
                                "seconds", "ordinal", "uid", "title")},
                              branch=e.get("branch", 1), on_track=id(e) in on,
                              pos=self._snap_cursor(e) if e.get("cursor") is not None else None,
                              ahead=(id(e) in on and e.get("cursor") is not None
                                     and self._snap_cursor(e) > self.cursor))
                         for e in self.snaps()],
            "store": ({"dir": self.store.dir, "resumed_from": self.resumed_from,
                       "note": self.store.resume_note} if self.store else None),
            "choice": {"ahead": [e["id"] for e in ahead],
                       "guest_in_sync": self.guest_in_sync(),
                       "sync_snap": cand["id"] if cand else None,
                       "sync_pos": self._snap_cursor(cand) if cand else None},
        }

    def snapshot(self):
        with self.lock:
            now = time.time()
            left = None
            if self.state == "suspended" and self.suspend_timeout > 0:
                left = max(0.0, self.suspend_timeout * 60 - (now - self._timeout_base))
            return {
                "run_id": self.run_id, "module": self.module,
                "state": self.state, "reason": self.reason, "detail": self.detail,
                "interactive": self.interactive, "mode": self.mode, "on_fault": self.on_fault,
                "source": self.source, "draft_revision": self.draft_rev,
                "follows_draft": self.follows_draft,
                "draft_error": self.draft_error,
                "suspend_timeout_min": self.suspend_timeout,
                "suspend_timeout_action": self.suspend_timeout_action,
                "suspended_at": self.suspended_at, "suspend_seconds_left": left,
                "suspended_total": self.suspended_total
                                   + ((now - self.suspended_at) if self.suspended_at else 0),
                "started_at": self.started_at, "finished_at": self.finished_at,
                "cursor": self.cursor, "boot_line": self.boot_line,
                "retry_uid": self.retry_uid(), "retry_edited": self.retry_edited,
                "running_step": (dict(self.running_step, elapsed=now - self.running_step["started_at"])
                                 if self.running_step else None),
                "frozen_len": self.frozen_len(),
                "stop_kind": self.stop_kind, "stop_why": self.stop_why,
                "aborted": self.aborted,
                "next": (self._step_view(self.cursor + 1, self.plan[self.cursor])
                         if self.cursor < len(self.plan) else None),
                "executed": [dict(r) for r in self.records],
                "pending": [self._step_view(p, s)
                            for p, s in enumerate(self.plan[self.cursor:], self.cursor + 1)],
                "warnings": list(self.warnings), "edit_log": list(self.edit_log),
                "control_log": list(self.control_log),
                "allowed_commands": self.allowed_commands(),
                "manual_steps_ok": self.state == "suspended",
                "instances": [k for k, _ in _live_instances(self.context)],
                "observe_actions": sorted(OBSERVE_ACTIONS),
                "snapshots": self._snap_view(),
            }


class SessionRegistry:
    """Live and recent sessions by run_id (in memory, like RunRegistry)."""
    KEEP = 20

    def __init__(self):
        self._by_id = collections.OrderedDict()
        self._lock = threading.RLock()

    def add(self, session):
        with self._lock:
            self._by_id[session.run_id] = session
            while len(self._by_id) > self.KEEP:
                self._by_id.popitem(last=False)

    def get(self, run_id):
        with self._lock:
            return self._by_id.get(run_id)

    def current(self):
        with self._lock:
            live = [s for s in self._by_id.values() if s.state != "finished"]
            return live[-1] if live else None

    def for_module(self, module):
        with self._lock:
            live = [s for s in self._by_id.values()
                    if s.state != "finished" and s.module == module]
            return live[-1] if live else None


sessions = SessionRegistry()
