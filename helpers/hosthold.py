"""Host holds: a host the manager hands no new work to.

cluster/host_hold.json maps a host to {"mode", "since", "by", ...}:
  maintenance  the host takes no new work until the hold is cleared; what it runs finishes. For powering it down.
  restart      the same, and once nothing runs there the manager POSTs the host's /reload; the hold then turns into
               "reloading" and is cleared when the host heartbeats from the new process. "after": "maintenance"
               puts it back in maintenance instead of clearing it.
  reloading    /reload was sent at "reload_at"; still no new work.
Queued runs that are not pinned move to other hosts; runs pinned to a held host wait. Only the manager reads this
file, so a held host needs no new code. A hold is kept apart from host_settings.json, whose idle-wait requests
would write it back.
"""
import os
import time

import hostflags

HOLD_FILE = os.path.join(hostflags.CLUSTER_DIR, "host_hold.json")
MODES = ("maintenance", "restart")
STATES = MODES + ("reloading",)
CACHE_S = 1.0
RELOAD_TIMEOUT = 300   # seconds a reloading host may take to heartbeat from its new process

_cache = [0.0, None]


def load(fresh=False):
    """{host: hold} in effect."""
    if not fresh and _cache[1] is not None and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[1]
    import json
    try:
        with open(HOLD_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError):
        raw = _cache[1] or {}
    raw = {str(h): v for h, v in (raw if isinstance(raw, dict) else {}).items()
           if isinstance(v, dict) and v.get("mode") in STATES}
    _cache[:] = [time.monotonic(), raw]
    return raw


def get(host, holds=None):
    """`host`'s hold or None."""
    holds = load() if holds is None else holds
    k = hostflags._key_in(host or "", holds)
    return holds[k] if k else None


def held(host, holds=None):
    return get(host, holds) is not None


def _save(holds):
    hostflags.shared_write_json(HOLD_FILE, holds)
    _cache[:] = [time.monotonic(), holds]


def update(host, **fields):
    """Merge fields into `host`'s hold, if it has one. Returns the hold or None."""
    holds = dict(load(fresh=True))
    k = hostflags._key_in(host, holds)
    if not k:
        return None
    holds[k] = {**holds[k], **fields}
    _save(holds)
    return holds[k]


def set_hold(host, mode, by=None):
    """Put `host` in `mode` (MODES), or clear its hold with mode None. Restart on a host in maintenance comes back
    to maintenance after the reload. Returns the new hold or None."""
    host = str(host or "").strip()
    if not host:
        raise ValueError("hostname is required")
    if mode is not None and mode not in MODES:
        raise ValueError(f"hold must be one of {', '.join(MODES)} or null")
    holds = dict(load(fresh=True))
    k = hostflags._key_in(host, holds)
    old = holds.pop(k, None) if k else None
    if mode is not None:
        new = {"mode": mode, "since": time.time(), "by": by or hostflags.hostname()}
        if mode == "restart" and old and old.get("mode") == "maintenance":
            new["after"] = "maintenance"
        if old and old.get("mode") == mode:
            new = old   # same request again keeps its start time
        holds[k or host] = new
    _save(holds)
    return holds.get(k or host)
