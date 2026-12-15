"""Notes, review requests and action approvals, global or tied to one container id.

One JSON file per item: cluster/notes/<id>.json on the shared mount, so every runner sees the same queue.

kind     status flow                                         use
note     open -> archived                                     a finding or remark, nobody has to act
review   open -> ack -> resolved | wontfix                    "please look at this testlist / report / file"
action   pending -> approved | rejected | cancelled           a destructive or risky step that needs a second person
         approved -> executed | failed  (api action)
         approved -> done               (manual action: a person did it and says so)

scope    "global" or a container id with its arch suffix (86box-remote-monitor--i386). A test ref with no scope
         given takes the scope of the test's container.
refs     [{"type": test|report|run|file|container|host|batch|url, "value": str}]
action   {"method", "path", "body", "query"} for a request this API can replay, or {"manual": "reboot xp5kvm14"}.

An approved api action runs once: POST /notes/<id>/execute replays it as the caller, or the caller resends the
same method + path with header X-Approval: <id>. authz checks that header (approval_for) and marks the item
executed after the response (finish_execution). An approval expires after approval_ttl_s from auth.json.
The requester cannot approve their own action unless auth.json has allow_self_approve: true.
"""

import json
import os
import re
import threading
import time
import uuid

import hostflags

NOTES_DIR = os.path.join(hostflags.CLUSTER_DIR, "notes")
KINDS = ("note", "review", "action")
STATUSES = {
    "note":   ("open", "archived"),
    "review": ("open", "ack", "resolved", "wontfix"),
    "action": ("pending", "approved", "rejected", "cancelled", "executing", "executed", "failed", "done"),
}
OPEN = {"note": ("open",), "review": ("open", "ack"), "action": ("pending", "approved")}
REF_TYPES = ("test", "report", "run", "file", "container", "host", "batch", "url")
DEFAULT_TTL_S = 24 * 3600
_ID_RE = re.compile(r"^[0-9a-f]{12}$")

_lock = threading.Lock()


class NoteError(ValueError):
    """Bad input or a transition the item's state does not allow; .status is the HTTP status."""
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _path(nid):
    if not _ID_RE.match(nid or ""):
        raise NoteError("bad note id", 404)
    return os.path.join(NOTES_DIR, f"{nid}.json")


def _write(item):
    hostflags.shared_makedirs(NOTES_DIR)
    p = _path(item["id"])
    tmp = f"{p}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(item, f, indent=1, sort_keys=True, default=str)
    try:
        os.chmod(tmp, 0o666)
    except OSError:
        pass
    os.replace(tmp, p)


def get(nid):
    try:
        with open(_path(nid), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise NoteError(f"no note {nid}", 404)


def _who(actor):
    return (actor or {}).get("who")


def _summary(actor):
    import authz
    return authz.actor_summary(actor)


def _update(nid, fn):
    """Read-modify-write one item under the process lock. fn(item) changes it in place or raises NoteError."""
    with _lock:
        item = get(nid)
        fn(item)
        item["updated_at"] = time.time()
        _write(item)
        return item


def _event(item, actor, event, **extra):
    item.setdefault("history", []).append({"at": time.time(), "by": _who(actor), "event": event, **extra})


def _clean_refs(refs):
    out = []
    for r in refs or []:
        if isinstance(r, str) and ":" in r:
            t, v = r.split(":", 1)
            r = {"type": t.strip(), "value": v.strip()}
        if not isinstance(r, dict) or not r.get("value"):
            raise NoteError('refs are {"type", "value"} objects or "type:value" strings')
        if r.get("type") not in REF_TYPES:
            raise NoteError(f"ref type {r.get('type')!r} is not one of {', '.join(REF_TYPES)}")
        out.append({"type": r["type"], "value": str(r["value"])})
    return out


def _clean_action(a):
    if not isinstance(a, dict):
        raise NoteError('an action note needs "action": {"method", "path", "body"} or {"manual": "what to do"}')
    if a.get("manual"):
        return {"manual": str(a["manual"])}
    method = str(a.get("method") or "").upper()
    path = str(a.get("path") or "")
    if method not in ("POST", "PUT", "PATCH", "DELETE"):
        raise NoteError("action.method is POST, PUT, PATCH or DELETE")
    if not path.startswith("/") or path.startswith("/api/v1/notes"):
        raise NoteError("action.path is a path on this server like /api/v1/..., not a notes route")
    return {"method": method, "path": path, "body": a.get("body"), "query": a.get("query") or None}


def create(actor, body, resolve_scope=None):
    """New item from a POST body. resolve_scope(scope, refs) -> container id or "global", raises NoteError."""
    kind = body.get("kind") or "note"
    if kind not in KINDS:
        raise NoteError(f"kind is one of {', '.join(KINDS)}")
    title = str(body.get("title") or "").strip()
    if not title:
        raise NoteError("title is required")
    refs = _clean_refs(body.get("refs"))
    scope = body.get("scope")
    scope = resolve_scope(scope, refs) if resolve_scope else (scope or "global")
    now = time.time()
    item = {
        "id": uuid.uuid4().hex[:12], "kind": kind, "scope": scope, "title": title[:300],
        "body": str(body.get("body") or ""), "refs": refs,
        "tags": [str(t) for t in body.get("tags") or []], "assignee": body.get("assignee") or None,
        "status": STATUSES[kind][0], "created_by": _summary(actor), "created_at": now, "updated_at": now,
        "comments": [], "history": [],
    }
    if kind == "action":
        item["action"] = _clean_action(body.get("action"))
    _event(item, actor, "created")
    with _lock:
        _write(item)
    return item


def update(nid, actor, body):
    """PATCH: title, body, tags, assignee, scope, and status within the kind's flow (not the approval states)."""
    def fn(item):
        for k in ("title", "body", "assignee"):
            if k in body:
                item[k] = body[k]
        if "tags" in body:
            item["tags"] = [str(t) for t in body["tags"] or []]
        if "refs" in body:
            item["refs"] = _clean_refs(body["refs"])
        if "status" in body:
            st = body["status"]
            allowed = STATUSES[item["kind"]]
            if item["kind"] == "action":
                allowed = ("cancelled",) if item["status"] in ("pending", "approved") else ()
                if st == "done" and item["status"] == "approved" and item["action"].get("manual"):
                    allowed = ("done",)
            if st not in allowed:
                raise NoteError(f"{item['kind']} in state {item['status']} cannot be set to {st!r}"
                                + (" (approve/reject/execute have their own routes)" if item["kind"] == "action" else ""), 409)
            _event(item, actor, f"status {item['status']} -> {st}")
            item["status"] = st
        else:
            _event(item, actor, "edited", fields=sorted(body))
    return _update(nid, fn)


def comment(nid, actor, text):
    if not str(text or "").strip():
        raise NoteError("comment body is empty")

    def fn(item):
        item.setdefault("comments", []).append({"id": uuid.uuid4().hex[:8], "by": _summary(actor),
                                                "at": time.time(), "body": str(text)})
    return _update(nid, fn)


def decide(nid, actor, verdict, note=""):
    """approve | reject an action. The requester may not decide their own unless allow_self_approve."""
    import authz
    cfg = authz.load_config()

    def fn(item):
        if item["kind"] != "action":
            raise NoteError("only action notes are approved or rejected", 409)
        if item["status"] != "pending":
            raise NoteError(f"action is {item['status']}, not pending", 409)
        if _who(actor) == (item.get("created_by") or {}).get("who") and not cfg.get("allow_self_approve"):
            raise NoteError(f"{_who(actor)} requested this action and cannot also approve it "
                            "(auth.json allow_self_approve)", 403)
        item["status"] = "approved" if verdict == "approve" else "rejected"
        item["decision"] = {"verdict": item["status"], "by": _summary(actor), "at": time.time(), "note": note,
                            "expires_at": time.time() + float(cfg.get("approval_ttl_s") or DEFAULT_TTL_S)
                            if verdict == "approve" else None}
        _event(item, actor, item["status"], note=note or None)
    return _update(nid, fn)


def same_body(a, b):
    """Stored action body vs a request body; None and {} count as no body."""
    norm = lambda v: json.dumps(v if v not in (None, {}, "") else None, sort_keys=True)
    return norm(a) == norm(b)


def approval_for(nid, method, path, body=None):
    """(item, None) when nid is an approved, unexpired, unexecuted api action for exactly this method + path + body,
    else (None, reason)."""
    try:
        item = get(nid)
    except NoteError as e:
        return None, str(e)
    a = item.get("action") or {}
    if item["kind"] != "action" or a.get("manual"):
        return None, f"note {nid} is not an api action"
    if item["status"] != "approved":
        return None, f"action {nid} is {item['status']}"
    if (item.get("decision") or {}).get("expires_at") and time.time() > item["decision"]["expires_at"]:
        return None, f"approval {nid} expired"
    if a.get("method") != method or a.get("path") != path:
        return None, f"approval {nid} is for {a.get('method')} {a.get('path')}, not {method} {path}"
    if not same_body(a.get("body"), body):
        return None, f"approval {nid} was given for a different request body"
    return item, None


def start_execution(nid, actor):
    """Claim an approved action for one execution; a second concurrent claim is refused."""
    def fn(item):
        if item["status"] != "approved":
            raise NoteError(f"action is {item['status']}, not approved", 409)
        item["status"] = "executing"
        _event(item, actor, "executing")
    return _update(nid, fn)


def finish_execution(nid, actor, status_code, excerpt=None):
    def fn(item):
        item["status"] = "executed" if 200 <= int(status_code) < 400 else "failed"
        item["execution"] = {"by": _summary(actor), "at": time.time(), "status_code": status_code,
                             "response": excerpt}
        _event(item, actor, item["status"], status_code=status_code)
    return _update(nid, fn)


def list_items(scope=None, include_global=False, kind=None, status=None, open_only=False, who=None,
               assignee=None, ref=None, q=None, limit=200, closed_only=False):
    """Newest first. scope: container id or "global"; include_global adds global items to a container scope.
    closed_only: items past their kind's open states (archived, resolved, wontfix, executed, rejected ...).
    who: created by (user, host name or ip); ref: substring of any ref value; q: substring of title/body."""
    try:
        names = [n for n in os.listdir(NOTES_DIR) if n.endswith(".json")]
    except OSError:
        names = []
    statuses = set(status.split(",")) if status else None
    out = []
    for n in names:
        try:
            with open(os.path.join(NOTES_DIR, n), encoding="utf-8") as f:
                it = json.load(f)
        except (OSError, ValueError):
            continue
        if scope and not (it.get("scope") == scope or (include_global and it.get("scope") == "global")):
            continue
        if kind and it.get("kind") not in kind.split(","):
            continue
        if statuses and it.get("status") not in statuses:
            continue
        if open_only and it.get("status") not in OPEN.get(it.get("kind"), ()):
            continue
        if closed_only and it.get("status") in OPEN.get(it.get("kind"), ()):
            continue
        cb = it.get("created_by") or {}
        if who and who not in (cb.get("who"), cb.get("user"), cb.get("ip")):
            continue
        if assignee and it.get("assignee") != assignee:
            continue
        if ref and not any(ref in r.get("value", "") for r in it.get("refs") or []):
            continue
        if q and q.lower() not in f"{it.get('title')} {it.get('body')}".lower():
            continue
        out.append(it)
    out.sort(key=lambda i: i.get("updated_at") or 0, reverse=True)
    return out[:limit]


CSV_COLUMNS = ("id", "scope", "kind", "status", "title", "created_by", "created_at", "closed_by", "closed_at",
               "assignee", "tags", "refs", "comments", "body")


def _closed_event(it):
    """Newest history event that moved the item into its current, non-open status."""
    if it.get("status") in OPEN.get(it.get("kind"), ()):
        return {}
    for ev in reversed(it.get("history") or []):
        e = ev.get("event") or ""
        if e.endswith(f"-> {it.get('status')}") or e == it.get("status"):
            return ev
    return {}


def to_csv(items):
    """Items as CSV text, one row per item; times in local ISO format, refs and comments joined by newlines."""
    import csv
    import io
    iso = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for it in items:
        ce = _closed_event(it)
        w.writerow([
            it.get("id"), it.get("scope"), it.get("kind"), it.get("status"), it.get("title"),
            (it.get("created_by") or {}).get("who"), iso(it.get("created_at")),
            ce.get("by") or "", iso(ce.get("at")), it.get("assignee") or "",
            ",".join(it.get("tags") or []),
            "\n".join(f"{r.get('type')}:{r.get('value')}" for r in it.get("refs") or []),
            "\n".join(f"{(c.get('by') or {}).get('who')} {iso(c.get('at'))}: {c.get('body')}"
                      for c in it.get("comments") or []),
            it.get("body") or "",
        ])
    return buf.getvalue()


# ---------------------------------------------------------------- flask

def make_blueprint(resolve_scope):
    """resolve_scope(scope, refs) -> container id or "global"; raises NoteError for an unknown container."""
    from flask import Blueprint, Response, current_app, g, jsonify, request

    bp = Blueprint("notes_api", __name__, url_prefix="/api/v1")

    def ok(data, status=200):
        return jsonify({"data": data}), status

    @bp.errorhandler(NoteError)
    def _note_error(e):
        code = {404: "not_found", 403: "forbidden", 409: "conflict"}.get(e.status, "bad_request")
        return jsonify({"error": {"code": code, "message": str(e)}}), e.status

    @bp.route("/notes", methods=["GET", "POST"])
    def notes():
        if request.method == "POST":
            return ok(create(g.actor, request.get_json(silent=True) or {}, resolve_scope), 201)
        a = request.args
        flag = lambda k: (a.get(k) or "").lower() in ("1", "true", "yes")
        try:
            limit = min(int(a.get("limit") or 200), 2000)
        except ValueError:
            raise NoteError("limit is an integer")
        items = list_items(scope=a.get("scope") or None, include_global=flag("global"), kind=a.get("kind") or None,
                           status=a.get("status") or None, open_only=flag("open"), who=a.get("who") or None,
                           assignee=a.get("assignee") or None, ref=a.get("ref") or None, q=a.get("q") or None,
                           limit=limit, closed_only=flag("closed"))
        if (a.get("format") or "").lower() == "csv":
            name = "notes_" + re.sub(r"[^A-Za-z0-9_.-]+", "_", a.get("scope") or "all") \
                   + ("_closed" if flag("closed") else "") + time.strftime("_%Y%m%d") + ".csv"
            return Response(to_csv(items), mimetype="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        return ok({"notes": items, "count": len(items)})

    @bp.route("/notes/queue")
    def queue():
        """Open reviews and pending/approved actions, the caller's assigned items first; ?scope= &global=1."""
        a = request.args
        me = g.actor.get("who")
        items = list_items(scope=a.get("scope") or None, include_global=(a.get("global") or "") in ("1", "true"),
                           kind="review,action", open_only=True, limit=2000)
        items.sort(key=lambda i: (i.get("assignee") != me and i.get("assignee") != g.actor.get("user"),
                                  i.get("status") != "pending", -(i.get("created_at") or 0)))
        return ok({"queue": items, "count": len(items), "me": me})

    @bp.route("/notes/<nid>", methods=["GET", "PATCH"])
    def note(nid):
        if request.method == "GET":
            return ok(get(nid))
        return ok(update(nid, g.actor, request.get_json(silent=True) or {}))

    @bp.route("/notes/<nid>/comments", methods=["POST"])
    def note_comment(nid):
        return ok(comment(nid, g.actor, (request.get_json(silent=True) or {}).get("body")), 201)

    @bp.route("/notes/<nid>/approve", methods=["POST"])
    def note_approve(nid):
        return ok(decide(nid, g.actor, "approve", (request.get_json(silent=True) or {}).get("note") or ""))

    @bp.route("/notes/<nid>/reject", methods=["POST"])
    def note_reject(nid):
        return ok(decide(nid, g.actor, "reject", (request.get_json(silent=True) or {}).get("note") or ""))

    @bp.route("/notes/<nid>/execute", methods=["POST"])
    def note_execute(nid):
        """Replay an approved api action as the caller (same token / ip) with X-Approval set; one run only."""
        a0 = get(nid).get("action") or {}
        item, why = approval_for(nid, a0.get("method"), a0.get("path"), a0.get("body"))
        if not item:
            raise NoteError(why, 409)
        a = item["action"]
        headers = {"X-Approval": nid, "X-Approval-Replay": "1"}
        if request.headers.get("Authorization"):
            headers["Authorization"] = request.headers["Authorization"]
        tok = request.headers.get("X-Api-Token") or request.args.get("token") or request.cookies.get("trk_token")
        if tok and not request.headers.get("Authorization"):
            headers["X-Api-Token"] = tok
        if request.headers.get("X-Cluster-Token"):
            headers["X-Cluster-Token"] = request.headers["X-Cluster-Token"]
        if (g.get("authz") or {}).get("audit_id"):
            headers["X-Audit-Parent"] = g.authz["audit_id"]
        path = a["path"] + (f"?{a['query']}" if a.get("query") else "")
        # the replay shares this app context and so flask.g: keep this request's own actor/authz record
        saved = {k: g.get(k) for k in ("actor", "authz")}
        try:
            with current_app.test_client() as c:
                resp = c.open(path, method=a["method"], headers=headers,
                              json=a.get("body") if a.get("body") is not None else None,
                              environ_base={"REMOTE_ADDR": request.remote_addr})
        finally:
            for k, v in saved.items():
                setattr(g, k, v)
        try:
            payload = resp.get_json(silent=True)
        except Exception:
            payload = None
        return ok({"note": get(nid), "status_code": resp.status_code,
                   "response": payload if payload is not None else resp.get_data(as_text=True)[:2000]})

    return bp
