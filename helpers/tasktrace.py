"""Task traces: every API call and page load made for one user task, recorded in order for review.

A trace is one task, such as "make new testlist" or "make new parent container with x and y". Its calls are the
ground truth a parity unit test replays through the API and a Selenium test reproduces with clicks; comparing a
UI trace against the API trace shows any step the browser cannot reach.

Storage: /testsrc/api_trace/<trace_id>/, trace_id = <YYYY-MM-DD>_<slug>. trace.json holds the meta; each host that
served a call appends to calls.<host>.jsonl, so hosts never share a writer. A call joins a trace by header
X-Trace-Id, cookie xp5_trace or query trace=. The cookie is how a browser or Selenium session joins: open
/api/v1/traces/<id>/attach once in that browser.

Each call row: seq per host, ts, ms, method, path, route = the Flask rule, endpoint, query, body, status, bytes,
ids from the reply and a short reply excerpt. Repeated identical GETs, such as a widget polling, fold into one
row with a count. Secrets in bodies and queries are redacted.
"""

import json
import os
import re
import threading
import time

TRACE_ROOT = os.environ.get("TASKTRACE_ROOT", "/testsrc/api_trace")
HEADER = "X-Trace-Id"
COOKIE = "xp5_trace"
ID_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[a-z0-9][a-z0-9_-]{0,80}$")
SECRET_KEYS = re.compile(r"token|password|passwd|secret|authorization|api_key", re.I)
BODY_MAX = 8192
EXCERPT_MAX = 600
SKIP_PATHS = re.compile(r"^/(static/|favicon\.ico)|^/api/v1/traces(/|$)")
READ_METHODS = ("GET", "HEAD", "OPTIONS")
# POST routes that only compute a reply from the posted body and change nothing.
READ_POSTS = {"/api/v1/tests/<path:test_id>/scan-drivers", "/api/scan_drivers"}

_lock = threading.Lock()
_last = {}   # (trace_id, host) -> last row, for folding repeated GETs
_seq = {}


class TraceError(Exception):
    pass


def _host():
    try:
        import authz
        return authz._me()
    except Exception:
        import socket
        return socket.gethostname()


def _dir(trace_id):
    if not trace_id or not ID_RE.match(trace_id):
        raise TraceError(f"bad trace id: {trace_id!r}")
    return os.path.join(TRACE_ROOT, trace_id)


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:60] or "task"


# ---------------------------------------------------------------- meta

def create(title, prompt=None, kind="api", of=None, slug=None):
    """New trace dir. kind: api = the task done through the API; ui = the same task done in a browser, with
    of = the api trace it should match."""
    if kind not in ("api", "ui"):
        raise TraceError("kind must be api or ui")
    if of:
        _dir(of)
        if not os.path.isfile(os.path.join(_dir(of), "trace.json")):
            raise TraceError(f"no trace {of}")
    base = time.strftime("%Y-%m-%d") + "_" + slugify(slug or title) + ("_ui" if kind == "ui" else "")
    tid, n = base, 2
    while os.path.exists(os.path.join(TRACE_ROOT, tid)):
        tid, n = f"{base}-{n}", n + 1
    os.makedirs(_dir(tid))
    meta = {"id": tid, "title": title, "prompt": prompt, "kind": kind, "of": of, "state": "open",
            "created": time.time(), "created_by": _host(), "closed": None, "result": None, "notes": None}
    _write_meta(tid, meta)
    return meta


def _write_meta(tid, meta):
    p = os.path.join(_dir(tid), "trace.json")
    tmp = p + f".{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(meta, f, indent=1)
    os.replace(tmp, p)


def meta(tid):
    try:
        with open(os.path.join(_dir(tid), "trace.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        raise TraceError(f"no trace {tid}")


def update(tid, **fields):
    m = meta(tid)
    for k in ("title", "prompt", "result", "notes", "state"):
        if k in fields and fields[k] is not None:
            m[k] = fields[k]
    if fields.get("state") == "closed" and not m.get("closed"):
        m["closed"] = time.time()
    if fields.get("state") == "open":
        m["closed"] = None
    _write_meta(tid, m)
    return m


def list_traces(limit=100):
    out = []
    try:
        names = sorted(os.listdir(TRACE_ROOT), reverse=True)
    except FileNotFoundError:
        return out
    for name in names:
        if not ID_RE.match(name):
            continue
        try:
            m = meta(name)
        except (TraceError, ValueError):
            continue
        m["calls"] = sum(1 for _ in _iter_rows(name))
        out.append(m)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- rows

def _redact(obj):
    if isinstance(obj, dict):
        return {k: ("REDACTED" if SECRET_KEYS.search(str(k)) else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _redact_query(q):
    return re.sub(r"(^|&)([^=&]*(?:token|password|secret)[^=&]*)=[^&]*", r"\1\2=REDACTED", q, flags=re.I)


def _body(req):
    if req.method in ("GET", "HEAD", "OPTIONS"):
        return None
    js = req.get_json(silent=True)
    if js is not None:
        js = _redact(js)
        text = json.dumps(js)
        return js if len(text) <= BODY_MAX else {"_truncated": text[:BODY_MAX]}
    if req.form:
        return {"_form": _redact(req.form.to_dict())}
    if req.files:
        return {"_files": [f.filename for f in req.files.values()]}
    n = req.content_length or 0
    return {"_bytes": n} if n else None


def _reply(resp):
    ids, excerpt = None, None
    try:
        if resp.direct_passthrough or (resp.content_length or 0) > 1 << 20:
            return ids, excerpt
        if resp.is_json:
            js = resp.get_json(silent=True)
            data = js.get("data") if isinstance(js, dict) else None
            if isinstance(data, dict):
                ids = {k: data[k] for k in ("run_id", "batch_id", "group_id", "build_id", "id", "test_id",
                                            "container_id", "path", "file") if isinstance(data.get(k), (str, int))}
            err = js.get("error") if isinstance(js, dict) else None
            excerpt = json.dumps(err if err else _redact(js))[:EXCERPT_MAX]
    except Exception:
        pass
    return ids or None, excerpt


def trace_id_of(req):
    tid = req.headers.get(HEADER) or req.cookies.get(COOKIE) or req.args.get("trace")
    return tid if tid and ID_RE.match(tid) else None


def record(req, resp, t0):
    """Append one call to its trace. Never raises: a broken trace must not break the request."""
    try:
        tid = trace_id_of(req)
        if not tid or SKIP_PATHS.search(req.path):
            return
        d = _dir(tid)
        if not os.path.isdir(d):
            return
        host = _host()
        rule = req.url_rule.rule if req.url_rule is not None else None
        ids, excerpt = _reply(resp)
        row = {"ts": round(t0, 3), "ms": round((time.time() - t0) * 1000, 1), "host": host,
               "method": req.method, "path": req.path, "route": rule, "endpoint": req.endpoint,
               "query": _redact_query(req.query_string.decode("latin-1"))[:1000] or None,
               "body": _body(req), "status": resp.status_code, "bytes": resp.content_length,
               "ids": ids, "reply": excerpt, "page": req.headers.get("Referer"),
               "client": "browser" if COOKIE in req.cookies and not req.headers.get(HEADER) else "api",
               "count": 1}
        path = os.path.join(d, f"calls.{host}.jsonl")
        with _lock:
            key = (tid, host)
            last = _last.get(key)
            if (last and req.method == "GET" and last["method"] == "GET" and last["path"] == row["path"]
                    and last["query"] == row["query"] and last["status"] == row["status"]):
                last["count"] += 1
                last["last_ts"] = row["ts"]
                _rewrite_last(path, last)
                return
            _seq[key] = _seq.get(key, 0) + 1
            row["seq"] = _seq[key]
            with open(path, "a") as f:
                f.write(json.dumps(row) + "\n")
            _last[key] = row
    except Exception as e:
        print(f"[tasktrace] not recorded {req.method} {req.path}: {e}", flush=True)


def _rewrite_last(path, row):
    """Replace the file's last line with the folded row."""
    with open(path, "rb+") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        pos = end - 1
        while pos > 0:
            f.seek(pos - 1)
            if f.read(1) == b"\n":
                break
            pos -= 1
        f.seek(max(pos, 0))
        f.truncate()
        f.write((json.dumps(row) + "\n").encode())


def _iter_rows(tid):
    d = _dir(tid)
    for name in sorted(os.listdir(d)):
        if name.startswith("calls.") and name.endswith(".jsonl"):
            with open(os.path.join(d, name)) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            yield json.loads(line)
                        except ValueError:
                            continue


def is_write(row):
    return row["method"] not in READ_METHODS and row.get("route") not in READ_POSTS


def calls(tid, writes_only=False):
    rows = sorted(_iter_rows(tid), key=lambda r: (r.get("ts") or 0, r.get("host") or "", r.get("seq") or 0))
    if writes_only:
        rows = [r for r in rows if is_write(r)]
    for i, r in enumerate(rows, 1):
        r["n"] = i
    return rows


# ---------------------------------------------------------------- parity

def step_key(row):
    return f"{row['method']} {row.get('route') or row['path']}"


def compare(api_tid, ui_tid):
    """Which writes of the api trace the ui trace made too, in order. A write matches by method and route;
    reads only inform, since a page reads more than a script needs."""
    a, b = calls(api_tid), calls(ui_tid)
    aw = [r for r in a if is_write(r)]
    bw = [r for r in b if is_write(r)]
    used, steps, last_j = set(), [], -1
    for r in aw:
        k = step_key(r)
        j = next((j for j, x in enumerate(bw) if j not in used and step_key(x) == k), None)
        if j is not None:
            used.add(j)
        steps.append({"n": r["n"], "step": k, "status": r["status"], "ui_n": bw[j]["n"] if j is not None else None,
                      "ui_status": bw[j]["status"] if j is not None else None,
                      "match": "missing" if j is None else ("out_of_order" if j < last_j else "ok")})
        if j is not None:
            last_j = max(last_j, j)
    extra = [{"ui_n": x["n"], "step": step_key(x), "status": x["status"]} for j, x in enumerate(bw) if j not in used]
    ar = {step_key(r) for r in a if not is_write(r)}
    br = {step_key(r) for r in b if not is_write(r)}
    return {"api": api_tid, "ui": ui_tid, "steps": steps, "extra_ui_writes": extra,
            "reads_only_api": sorted(ar - br), "reads_only_ui": sorted(br - ar),
            "parity": all(s["match"] == "ok" for s in steps)}


def markdown(tid):
    m, rows = meta(tid), calls(tid)
    out = [f"# {m['title']}", "", f"- id: `{tid}`, kind {m['kind']}, state {m['state']}"]
    if m.get("prompt"):
        out.append(f"- prompt: {m['prompt']}")
    if m.get("of"):
        out.append(f"- matches api trace `{m['of']}`")
    if m.get("result"):
        out.append(f"- result: {m['result']}")
    nw = sum(1 for r in rows if is_write(r))
    out += [f"- calls: {len(rows)}, writes {nw}, bytes {sum(r.get('bytes') or 0 for r in rows)}", "",
            "| n | method | route | status | ms | ids | count |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        ids = ", ".join(f"{k}={v}" for k, v in (r.get("ids") or {}).items())
        out.append(f"| {r['n']} | {r['method']} | `{r.get('route') or r['path']}` | {r['status']} | {r['ms']} | "
                   f"{ids} | {r.get('count', 1)} |")
    out += ["", "## Write bodies", ""]
    for r in rows:
        if is_write(r):
            out += [f"{r['n']}. `{r['method']} {r['path']}` -> {r['status']}", "",
                    "```json", json.dumps(r.get("body"), indent=1)[:4000], "```", ""]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- flask wiring

def init_app(app):
    from flask import Blueprint, g, jsonify, request, make_response, redirect

    @app.before_request
    def _tasktrace_t0():
        g._trace_t0 = time.time()

    @app.after_request
    def _tasktrace_after(resp):
        record(request, resp, getattr(g, "_trace_t0", time.time()))
        return resp

    bp = Blueprint("tasktrace", __name__, url_prefix="/api/v1/traces")

    def ok(data, status=200):
        return jsonify({"data": data}), status

    def err(e, status=400):
        return jsonify({"error": {"code": "trace", "message": str(e)}}), status

    @bp.route("", methods=["GET"])
    def _list():
        return ok(list_traces(int(request.args.get("limit", 100))))

    @bp.route("", methods=["POST"])
    def _create():
        b = request.get_json(silent=True) or {}
        try:
            m = create(b.get("title") or "untitled task", b.get("prompt"), b.get("kind", "api"), b.get("of"),
                       b.get("slug"))
        except TraceError as e:
            return err(e)
        m["header"] = {HEADER: m["id"]}
        m["attach_url"] = f"/api/v1/traces/{m['id']}/attach"
        return ok(m, 201)

    @bp.route("/<tid>", methods=["GET"])
    def _get(tid):
        try:
            if request.args.get("format") == "md":
                r = make_response(markdown(tid))
                r.headers["Content-Type"] = "text/markdown; charset=utf-8"
                return r
            return ok({"meta": meta(tid), "calls": calls(tid, request.args.get("writes") == "1")})
        except TraceError as e:
            return err(e, 404)

    @bp.route("/<tid>", methods=["PATCH"])
    def _patch(tid):
        try:
            return ok(update(tid, **(request.get_json(silent=True) or {})))
        except TraceError as e:
            return err(e, 404)

    @bp.route("/<tid>/close", methods=["POST"])
    def _close(tid):
        b = request.get_json(silent=True) or {}
        try:
            m = update(tid, state="closed", result=b.get("result"), notes=b.get("notes"))
            with open(os.path.join(_dir(tid), "trace.md"), "w") as f:
                f.write(markdown(tid))
            return ok(m)
        except TraceError as e:
            return err(e, 404)

    @bp.route("/<tid>/attach", methods=["GET", "POST"])
    def _attach(tid):
        """Set the trace cookie in this browser, then go to ?next= or the home page."""
        try:
            meta(tid)
        except TraceError as e:
            return err(e, 404)
        nxt = request.args.get("next") or "/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        r = redirect(nxt) if request.method == "GET" else ok({"attached": tid})[0]
        r.set_cookie(COOKIE, tid, samesite="Lax", max_age=12 * 3600)
        return r

    @bp.route("/detach", methods=["GET", "POST"])
    def _detach():
        r = redirect(request.args.get("next") or "/") if request.method == "GET" else ok({"attached": None})[0]
        r.delete_cookie(COOKIE)
        return r

    @bp.route("/compare", methods=["GET"])
    def _compare():
        try:
            return ok(compare(request.args["api"], request.args["ui"]))
        except KeyError:
            return err("api= and ui= trace ids are required")
        except TraceError as e:
            return err(e, 404)

    app.register_blueprint(bp)
