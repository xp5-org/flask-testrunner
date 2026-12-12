"""API traffic counter: every request this runner serves, counted per caller, method and route in one-minute buckets.

Caller = X-Runner-Host header, which authz.internal_headers sets on every runner-to-runner call; else the authz actor; else the IP.
Hub routes also count bytes per top-level JSON key of the request body and the reply's data, to show what a sync carries.
GET /api/v1/cluster/traffic summarises; the access log is one compact line per request when log mode is on:

    21:04:05.123 xp5kvm13        POST /api/v1/cluster/hub/sync          200  in 3.9k out 2.1k   4ms

Log modes: "off"; "on" logs every request; "quiet" logs everything except the routes in QUIET, the per-TICK hub calls.
Set with PUT /api/v1/cluster/traffic {"log": mode} or RUNNER_API_LOG=on|quiet|off; lines go to stdout and LOG_FILE.
"""

import collections
import json
import os
import threading
import time

KEEP_MIN = 60                     # minutes of buckets kept
LOG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api_traffic.log")
LOG_MAX = 20 * 1024 * 1024        # rotated to .1 past this
LOG_MODES = ("off", "on", "quiet")
QUIET = ("/api/v1/cluster/hub/sync", "/api/v1/ping")
KEYED_PREFIX = "/api/v1/cluster/hub/"

_lock = threading.Lock()
_buckets = collections.OrderedDict()   # minute -> {(caller, method, rule): row}
_keys = collections.OrderedDict()      # minute -> {(rule, "in"|"out", key): bytes}
_started = time.time()
_log_mode = os.environ.get("RUNNER_API_LOG", "off").strip().lower()
if _log_mode not in LOG_MODES:
    _log_mode = "off"


def _row():
    return {"n": 0, "in": 0, "out": 0, "ms": 0.0, "max_ms": 0.0, "err": 0}


def _key_sizes(obj):
    if not isinstance(obj, dict):
        return {}
    out = {}
    for k, v in obj.items():
        try:
            out[str(k)] = len(json.dumps(v, default=str, separators=(", ", ": ")))
        except (TypeError, ValueError):
            pass
    return out


def _caller(request, g):
    h = request.headers.get("X-Runner-Host")
    if h:
        return h[:64]
    actor = getattr(g, "actor", None) or {}
    who = actor.get("who")
    if who and who != request.remote_addr:
        return f"{who}"[:64]
    return f"ip:{request.remote_addr}"


def _fmt_bytes(n):
    return f"{n}" if n < 1000 else f"{n / 1000:.1f}k" if n < 1_000_000 else f"{n / 1_000_000:.1f}M"


def _write_log(line):
    print(line, flush=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def record(caller, method, rule, path, status, n_in, n_out, ms, keys_in=None, keys_out=None):
    minute = int(time.time() // 60)
    with _lock:
        b = _buckets.get(minute)
        if b is None:
            b = _buckets[minute] = {}
            while len(_buckets) > KEEP_MIN:
                _buckets.popitem(last=False)
        r = b.setdefault((caller, method, rule), _row())
        r["n"] += 1
        r["in"] += n_in
        r["out"] += n_out
        r["ms"] += ms
        r["max_ms"] = max(r["max_ms"], ms)
        if status >= 400:
            r["err"] += 1
        if keys_in or keys_out:
            kb = _keys.get(minute)
            if kb is None:
                kb = _keys[minute] = collections.Counter()
                while len(_keys) > KEEP_MIN:
                    _keys.popitem(last=False)
            for side, sizes in (("in", keys_in), ("out", keys_out)):
                for k, v in (sizes or {}).items():
                    kb[(rule, side, k)] += v
    if _log_mode == "on" or (_log_mode == "quiet" and path not in QUIET):
        t = time.time()
        _write_log(f"{time.strftime('%H:%M:%S', time.localtime(t))}.{int(t * 1000) % 1000:03d} {caller:<16.16} "
                   f"{method:<6} {path:<40} {status:>3}  in {_fmt_bytes(n_in):>6} out {_fmt_bytes(n_out):>6} {ms:5.0f}ms")


def install(app):
    """before/after_request hooks on the Flask app."""
    from flask import g, request

    @app.before_request
    def _traffic_before():
        g._traffic_t0 = time.perf_counter()

    @app.after_request
    def _traffic_after(resp):
        try:
            t0 = getattr(g, "_traffic_t0", None)
            if t0 is None or request.endpoint == "static":
                return resp
            ms = (time.perf_counter() - t0) * 1000
            rule = request.url_rule.rule if request.url_rule is not None else "(no route)"
            n_in = request.content_length or 0
            n_out = 0 if resp.direct_passthrough else (resp.calculate_content_length() or 0)
            keys_in = keys_out = None
            if request.path.startswith(KEYED_PREFIX):
                keys_in = _key_sizes(request.get_json(silent=True))
                if resp.is_json and not resp.direct_passthrough:
                    body = resp.get_json(silent=True) or {}
                    keys_out = _key_sizes(body.get("data"))
            record(_caller(request, g), request.method, rule, request.path, resp.status_code, n_in, n_out, ms,
                   keys_in, keys_out)
        except Exception as e:
            print(f"apitraffic: {type(e).__name__}: {e}", flush=True)
        return resp


def set_log(mode):
    global _log_mode
    if mode not in LOG_MODES:
        raise ValueError(f"log is one of {', '.join(LOG_MODES)}")
    _log_mode = mode


def reset():
    with _lock:
        _buckets.clear()
        _keys.clear()


def summary(minutes=5, by="pair", top=50):
    """Totals over the last `minutes` whole and current minutes. by: pair = caller+route, route, caller."""
    if by not in ("pair", "route", "caller"):
        raise ValueError("by is one of pair, route, caller")
    now = time.time()
    first = int(now // 60) - max(1, int(minutes)) + 1
    span = max(1.0, min(now - first * 60, now - _started))
    agg = collections.defaultdict(_row)
    keys = collections.Counter()
    callers = set()
    with _lock:
        for minute, b in _buckets.items():
            if minute < first:
                continue
            for (caller, method, rule), r in b.items():
                callers.add(caller)
                k = (caller, method, rule) if by == "pair" else (method, rule) if by == "route" else (caller,)
                a = agg[k]
                for f in ("n", "in", "out", "ms", "err"):
                    a[f] += r[f]
                a["max_ms"] = max(a["max_ms"], r["max_ms"])
        for minute, kb in _keys.items():
            if minute >= first:
                keys.update(kb)
    rows = []
    for k, a in agg.items():
        row = {"caller": k[0]} if by == "caller" else {"method": k[0], "route": k[1]} if by == "route" else \
            {"caller": k[0], "method": k[1], "route": k[2]}
        row.update(count=a["n"], per_s=round(a["n"] / span, 2), bytes_in=a["in"], bytes_out=a["out"],
                   kb_per_s=round((a["in"] + a["out"]) / span / 1000, 1),
                   avg_ms=round(a["ms"] / a["n"], 1) if a["n"] else 0, max_ms=round(a["max_ms"], 1), errors=a["err"])
        rows.append(row)
    rows.sort(key=lambda r: (-(r["bytes_in"] + r["bytes_out"]), -r["count"]))
    tot_n = sum(a["n"] for a in agg.values())
    tot_b = sum(a["in"] + a["out"] for a in agg.values())
    per_key = collections.defaultdict(dict)
    for (rule, side, key), v in keys.items():
        per_key[f"{rule} {side}"][key] = v
    payload_keys = {}
    for name, d in per_key.items():
        whole = sum(d.values()) or 1
        payload_keys[name] = [{"key": k, "bytes": v, "share": round(v / whole, 3)}
                              for k, v in sorted(d.items(), key=lambda kv: -kv[1])]
    return {"window_s": round(span, 1), "by": by, "callers": len(callers), "log": _log_mode,
            "totals": {"count": tot_n, "per_s": round(tot_n / span, 2), "bytes": tot_b,
                       "kb_per_s": round(tot_b / span / 1000, 1)},
            "rows": rows[:max(1, int(top))], "payload_keys": payload_keys}
