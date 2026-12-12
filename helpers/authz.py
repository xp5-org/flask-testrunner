"""Role based action auth: who did what, from which host, with which token.

Every request gets an actor before its route runs (flask.g.actor):
  token  Authorization: Bearer <tok>, X-Api-Token: <tok> or ?token=<tok> (wget). Unknown token -> 401.
  host   no token: the client ip, named and given a role by the first matching "hosts" entry.

Config is cluster/auth.json on the shared mount, so every runner reads the same roles and tokens:
  mode           "permissive" never denies, a would-be deny is only logged; "enforce" answers 403.
  default_role   role for a host that matches no "hosts" entry.
  roles          {name: {"allow": [pattern], "deny": [pattern], "request_review": bool}}
                 patterns are fnmatch over the action ("api_v1.runs.POST") or its category ("run.start").
  hosts          [{"match": "192.168.1.0/24" | "10.0.0.5", "name": str, "role": str}], first match wins.
  tokens         {token_id: {"user", "role", "label", "request_review", "sha256", "created", "disabled"}}
                 only the sha256 of a token is stored; the plaintext is shown once at creation.

approval_required  [pattern] at top level (everyone) and per role: a matching request needs an approved action note
                   (helpers/notes.py) sent as header X-Approval: <note id>. permissive mode only logs the lack of one.
allow_self_approve false: the requester of an action cannot approve it. approval_ttl_s: how long an approval holds.

request_review is true when the token, its role or the request header X-Request-Review: 1 says so. Such
mutating requests land in the audit log with review "pending" until POST /api/v1/audit/<id>/review.

require_token  false (default): a request without a token is the host actor above. true: token only. A request
               without a user token or the cluster token gets 401 (HTML pages redirect to /login), except from
               127.0.0.1 inside the runner, /login, /logout, /api/v1/ping and the release node heartbeat.
               Each runner reads it once at start, so a change only takes effect through
               PUT /api/v1/auth/token-mode, which reloads every live host and then the manager together.
cluster_secret Shared secret runners send as X-Cluster-Token on their own calls to each other (actor kind
               "cluster", role full). Env RUNNER_CLUSTER_TOKEN overrides it, for hosts that can't read cluster/.
Browsers log in at /login: the token is kept in the HttpOnly cookie trk_token, per host:port.

Audit log: cluster/auditlogs/<host>.sqlite (helpers/auditdb.py), one writer per file. A mutating request's row is
committed before its route runs and the request gets 503 if that fails; denied requests get a row too. Older
<host>.jsonl files are still read. Machine traffic between runners (category cluster.internal) is not logged.
"""

import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import uuid

import auditdb
import hostflags

AUTH_PATH = os.path.join(hostflags.CLUSTER_DIR, "auth.json")
AUDIT_DIR = os.path.join(hostflags.CLUSTER_DIR, "auditlogs")
REVIEW_DIR = os.path.join(AUDIT_DIR, "reviews")
TOKEN_PREFIX = "trk_"
COOKIE_NAME = "trk_token"
CLUSTER_HEADER = "X-Cluster-Token"
LOCAL_IPS = ("127.0.0.1", "::1")
# Paths a token-only runner still answers without a token.
OPEN_PATHS = re.compile(r"^/(login|logout|api/v1/ping|api/v1/release-nodes/heartbeat)$")

DEFAULT_CONFIG = {
    "mode": "permissive",
    "require_token": False,
    "default_role": "full",
    "approval_required": [],
    "allow_self_approve": False,
    "approval_ttl_s": 86400,
    "roles": {
        "full":     {"allow": ["*"]},
        "operator": {"allow": ["read", "run.*", "build.*", "test.*", "note.*", "review.*"],
                     "deny": ["auth.admin", "cluster.admin"]},
        "reviewer": {"allow": ["read", "note.*", "review.*"]},
        "llm":      {"allow": ["read", "note.*"], "request_review": True},
    },
    "hosts": [
        {"match": "127.0.0.1", "name": "local", "role": "full"},
        {"match": "172.17.0.1", "name": "docker-gw", "role": "full"},
        {"match": "192.168.1.0/24", "name": None, "role": "full"},
    ],
    "tokens": {},
}

# Ordered (method regex, path regex, category). First match wins; GET/HEAD/OPTIONS fall back to "read".
CATEGORY_RULES = [
    (r".*",   r"^/api/v1/cluster/(worker|hub)/", "cluster.internal"),
    (r".*",   r"^/api/v1/cluster/switchover/(prepare|probe|take|abort)$", "cluster.internal"),
    (r".*",   r"^/api/v1/results/ingest$", "cluster.internal"),
    (r".*",   r"^/api/v1/release-nodes/heartbeat$", "cluster.internal"),
    (r".*",   r"^/api/v1/groups/(_rpc|[^/]+/members/)", "cluster.internal"),
    (r".*",   r"^/api/v1/nodes/[^/]+/arch$", "cluster.internal"),
    (r".*",   r"^/(login|logout)$", "auth.login"),
    (r".*",   r"^/api/v1/auth/(?!whoami$|actions$)", "auth.admin"),
    (r".*",   r"^/reload$", "cluster.admin"),
    (r"^(GET|HEAD|OPTIONS)$", r".*", "read"),
    (r".*",   r"^/api/v1/audit/[^/]+/review$", "review.mark"),
    (r".*",   r"^/api/v1/notes/[^/]+/(approve|reject)$", "review.approve"),
    (r".*",   r"^/api/v1/notes/[^/]+/execute$", "review.execute"),
    (r".*",   r"^/api/v1/notes", "note.write"),
    (r".*",   r"^/api/v1/runs(/current)?/[^/]+/(control|adhoc)$", "run.control"),
    (r".*",   r"^/api/v1/runs/current/stop$", "run.control"),
    (r".*",   r"^/api/v1/tests/.+/steps/\d+/pause$", "run.control"),
    (r"^POST$", r"^/api/v1/tests/.+/rename$", "test.rename"),
    (r"^POST$", r"^/api/v1/tests/.+/move$", "test.move"),
    (r"^DELETE$", r"^/api/v1/tests/[^/]+$", "test.delete"),
    (r"^POST$", r"^/api/v1/testlist-trash/", "test.restore"),
    (r".*",   r"^/api/v1/instances/", "run.control"),
    (r".*",   r"^/api/v1/(runs|groups)$", "run.start"),
    (r".*",   r"^/api/v1/containers/.+/(batch-runs|dist-runs)$", "run.start"),
    (r".*",   r"^/api/v1/(groups/[^/]+|containers/.+/dist-runs/[^/]+)/cancel$", "run.cancel"),
    (r".*",   r"^/api/v1/cluster/queue/cancel-all$", "run.cancel"),
    (r".*",   r"^/api/v1/containers/.+/(builds|tools|tool-refs|ab|build-input)", "build.edit"),
    (r".*",   r"^/api/v1/cluster/", "cluster.admin"),
    (r".*",   r"^/api/v1/settings/storage", "cluster.admin"),
    (r".*",   r"^/api/v1/release-nodes/", "cluster.admin"),
    (r".*",   r"^/api/v1/(projects|git|compose|newproj|containers/scan)", "project.edit"),
    (r".*",   r"^/api/v1/(tests|containers|vmconfigs)", "test.edit"),
    (r".*",   r"^/api/(validate_steps|teststep_dirlist|scan_drivers)$", "test.inspect"),
    (r".*",   r"^/(testbuilder|api/test_description/)", "test.edit"),
    (r".*",   r"^/api/(make_disk_image|clone_disk_image|create_disk|capture_artifact|inject_artifact|"
              r"remove_from_disk|scan_media|update_media|forget_media|export_media)$", "media.edit"),
    (r".*",   r"^/api/archive_reports$", "report.admin"),
    (r".*",   r".*", "other.write"),
]
_RULES = [(re.compile(m), re.compile(p), c) for m, p, c in CATEGORY_RULES]

_lock = threading.Lock()
_cache = {"mtime": None, "cfg": None}
_boot = {"require_token": None}


def _me():
    try:
        import resultstore
        return resultstore.host_tag()
    except Exception:
        import socket
        return socket.gethostname()


# ---------------------------------------------------------------- config

def load_config():
    """auth.json merged over DEFAULT_CONFIG, cached by mtime. Missing or broken file -> defaults."""
    try:
        mtime = os.path.getmtime(AUTH_PATH)
    except OSError:
        mtime = None
    with _lock:
        if _cache["cfg"] is not None and _cache["mtime"] == mtime:
            return _cache["cfg"]
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if mtime is not None:
            try:
                with open(AUTH_PATH, encoding="utf-8") as f:
                    cfg.update(json.load(f))
            except (OSError, ValueError) as e:
                print(f"[authz] {AUTH_PATH} unreadable, using defaults: {e}")
        _cache.update(mtime=mtime, cfg=cfg)
        return cfg


def save_config(cfg):
    with _lock:
        hostflags.shared_makedirs(os.path.dirname(AUTH_PATH))
        tmp = f"{AUTH_PATH}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, AUTH_PATH)
        _cache.update(mtime=None, cfg=None)


def public_config():
    """Config with token hashes left out."""
    cfg = load_config()
    out = {k: v for k, v in cfg.items() if k != "tokens"}
    out["tokens"] = {tid: {k: v for k, v in t.items() if k != "sha256"}
                     for tid, t in cfg.get("tokens", {}).items()}
    out.pop("cluster_secret", None)
    out["cluster_secret_set"] = bool(cluster_secret())
    out["require_token_active"] = require_token_active()
    out["path"] = AUTH_PATH
    return out


# ---------------------------------------------------------------- token-only mode + cluster secret

def require_token_active():
    """require_token as this process read it at start. A later edit of auth.json needs a reload to apply."""
    if _boot["require_token"] is None:
        _boot["require_token"] = bool(load_config().get("require_token"))
    return _boot["require_token"]


def cluster_secret():
    return os.environ.get("RUNNER_CLUSTER_TOKEN", "").strip() or load_config().get("cluster_secret") or None


def ensure_cluster_secret():
    if cluster_secret():
        return cluster_secret()
    cfg = json.loads(json.dumps(load_config()))
    cfg["cluster_secret"] = "trc_" + secrets.token_urlsafe(32)
    save_config(cfg)
    return cfg["cluster_secret"]


def internal_headers(headers=None):
    """headers plus X-Cluster-Token, for one runner calling another. Every runner-to-runner urllib call uses it."""
    out = dict(headers or {})
    out.setdefault("X-Runner-Host", _me())   # names the caller in apitraffic counts and logs
    sec = cluster_secret()
    if sec:
        out[CLUSTER_HEADER] = sec
    aid = current_audit_id()
    if aid:
        out[auditdb.PARENT_HEADER] = aid
    return out


def current_audit_id():
    """Audit id of the request being served, so calls it spawns on other runners name it as parent."""
    try:
        from flask import g, has_request_context
        if has_request_context():
            return (g.get("authz") or {}).get("audit_id")
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- tokens

def _hash(tok):
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


def create_token(user, role, label="", request_review=False):
    """(token_id, plaintext). The plaintext is not stored anywhere."""
    cfg = load_config()
    if role not in cfg.get("roles", {}):
        raise ValueError(f"unknown role {role!r} (roles: {', '.join(cfg.get('roles', {}))})")
    plain = TOKEN_PREFIX + secrets.token_urlsafe(24)
    h = _hash(plain)
    tid = h[:10]
    cfg = json.loads(json.dumps(cfg))
    cfg.setdefault("tokens", {})[tid] = {
        "user": user, "role": role, "label": label, "request_review": bool(request_review),
        "sha256": h, "created": time.time(), "disabled": False}
    save_config(cfg)
    return tid, plain


def update_token(tid, **changes):
    cfg = json.loads(json.dumps(load_config()))
    tok = cfg.get("tokens", {}).get(tid)
    if tok is None:
        raise KeyError(tid)
    if "role" in changes and changes["role"] not in cfg.get("roles", {}):
        raise ValueError(f"unknown role {changes['role']!r}")
    tok.update({k: v for k, v in changes.items() if k in ("user", "role", "label", "request_review", "disabled")})
    save_config(cfg)
    return {k: v for k, v in tok.items() if k != "sha256"}


def delete_token(tid):
    cfg = json.loads(json.dumps(load_config()))
    if cfg.get("tokens", {}).pop(tid, None) is None:
        raise KeyError(tid)
    save_config(cfg)


def _lookup_token(plain, cfg):
    h = _hash(plain)
    for tid, t in cfg.get("tokens", {}).items():
        if secrets.compare_digest(t.get("sha256", ""), h):
            return tid, t
    return None, None


# ---------------------------------------------------------------- actor + decision

def _host_entry(ip, cfg):
    try:
        addr = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return None
    for h in cfg.get("hosts", []):
        try:
            if addr in ipaddress.ip_network(str(h.get("match")), strict=False):
                return h
        except ValueError:
            continue
    return None


def request_token(req):
    auth = req.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return (req.headers.get("X-Api-Token") or req.args.get("token") or req.cookies.get(COOKIE_NAME) or None)


def resolve_actor(req):
    """Actor dict for a request, or raises PermissionError for a token that matches nothing."""
    cfg = load_config()
    ip = req.remote_addr
    actor = {"ip": ip, "forwarded_for": req.headers.get("X-Forwarded-For"),
             "kind": "host", "user": None, "token_id": None}
    sent = req.headers.get(CLUSTER_HEADER)
    if sent:
        sec = cluster_secret()
        if not sec or not secrets.compare_digest(sent, sec):
            raise PermissionError("bad cluster token")
        actor.update(kind="cluster", role="full", host_name=f"cluster:{ip}")
    plain = None if sent else request_token(req)
    if plain:
        tid, tok = _lookup_token(plain, cfg)
        if tok is None:
            raise PermissionError("unknown token")
        if tok.get("disabled"):
            raise PermissionError(f"token {tid} is disabled")
        actor.update(kind="token", user=tok.get("user"), token_id=tid, role=tok.get("role"),
                     label=tok.get("label") or None, token_review=bool(tok.get("request_review")))
    elif not sent:
        h = _host_entry(ip, cfg)
        actor.update(role=(h or {}).get("role") or cfg.get("default_role", "full"),
                     host_name=(h or {}).get("name") or None)
    role = cfg.get("roles", {}).get(actor["role"], {})
    header_review = req.headers.get("X-Request-Review", "").strip().lower() in ("1", "true", "yes")
    actor["request_review"] = bool(actor.pop("token_review", False) or role.get("request_review") or header_review)
    actor["who"] = actor["user"] or actor.get("host_name") or ip
    return actor


def classify(method, path, endpoint):
    """(action, category). action is <endpoint>.<METHOD>, e.g. api_v1.runs.POST."""
    action = f"{endpoint or 'unrouted'}.{method}"
    for m, p, cat in _RULES:
        if m.search(method) and p.search(path):
            return action, cat
    return action, "other.write"


def _matches(patterns, action, category):
    return any(fnmatch.fnmatchcase(action, p) or fnmatch.fnmatchcase(category, p) for p in patterns or [])


def decide(actor, action, category):
    """(allowed, reason). cluster.internal is always allowed: it is runner-to-runner traffic."""
    if category in ("cluster.internal", "auth.login"):
        return True, "internal" if category == "cluster.internal" else "login"
    if actor.get("kind") == "cluster":
        return True, "cluster token"
    cfg = load_config()
    role = cfg.get("roles", {}).get(actor.get("role"))
    if role is None:
        return False, f"role {actor.get('role')!r} not defined"
    if _matches(role.get("deny"), action, category):
        return False, f"denied by role {actor['role']}"
    if _matches(role.get("allow"), action, category):
        return True, f"role {actor['role']}"
    return False, f"role {actor['role']} does not allow {category}"


def needs_approval(actor, action, category):
    """True when the top-level or the actor's role approval_required patterns match this request."""
    if category in ("cluster.internal", "read", "auth.login") or actor.get("kind") == "cluster":
        return False
    cfg = load_config()
    role = cfg.get("roles", {}).get(actor.get("role")) or {}
    return _matches(list(cfg.get("approval_required") or []) + list(role.get("approval_required") or []),
                    action, category)


def current_actor():
    """g.actor inside a request, else None. Safe to call from helpers that also run off-request."""
    try:
        from flask import g, has_request_context
        return getattr(g, "actor", None) if has_request_context() else None
    except Exception:
        return None


def actor_summary(actor=None):
    """Small actor record to store next to a run/batch: who, kind, user, token_id, ip, role, request_review."""
    a = actor or current_actor()
    if not a:
        return None
    return {k: a.get(k) for k in ("who", "kind", "user", "token_id", "ip", "forwarded_for", "role", "request_review")}


# ---------------------------------------------------------------- audit log

def _ids_from_response(resp):
    """run_id/batch_id/group id from a small JSON response, so the log ties a click to what it started."""
    try:
        if resp.direct_passthrough or not resp.is_json or (resp.content_length or 0) > 65536:
            return {}
        data = (resp.get_json(silent=True) or {}).get("data")
        if not isinstance(data, dict):
            return {}
        return {k: data[k] for k in ("run_id", "batch_id", "group_id", "build_id", "id") if data.get(k) is not None}
    except Exception:
        return {}


def _entry(actor, req, action, category, allowed, reason, status=None, approval=None):
    review = "pending" if actor.get("request_review") and req.method not in ("GET", "HEAD", "OPTIONS") else None
    return {
        "id": uuid.uuid4().hex[:12], "ts": time.time(), "logged_by": _me(),
        "parent_id": (req.headers.get(auditdb.PARENT_HEADER) or "")[:64] or None,
        "actor": actor_summary(actor), "method": req.method, "path": req.path,
        "query": re.sub(r"(^|&)token=[^&]*", r"\1token=REDACTED", req.query_string.decode("latin-1"))[:500] or None,
        "action": action, "category": category, "allowed": allowed, "reason": reason,
        "status": status, "review": review, "approval": approval,
    }


def record(actor, req, action, category, allowed, reason, status=None, resp=None, approval=None):
    """A finished row: a refused request, or a read let through in permissive mode. Never raises."""
    entry = _entry(actor, req, action, category, allowed, reason, status, approval)
    if resp is not None:
        entry.update(_ids_from_response(resp))
    auditdb.insert_done(_me(), entry)
    return entry


def begin_action(actor, req, action, category, allowed, reason, approval=None):
    """Commit the row before a mutating route runs. Raises auditdb.AuditUnavailable."""
    return auditdb.begin(_me(), _entry(actor, req, action, category, allowed, reason, approval=approval))


def _reviews():
    out = {}
    try:
        names = os.listdir(REVIEW_DIR)
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                with open(os.path.join(REVIEW_DIR, n), encoding="utf-8") as f:
                    out[n[:-5]] = json.load(f)
            except (OSError, ValueError):
                pass
    return out


def mark_reviewed(entry_id, actor, verdict="ok", note=""):
    if not re.fullmatch(r"[0-9a-f]{12}", entry_id or ""):
        raise ValueError("bad audit id")
    rec = {"verdict": verdict, "note": note, "by": actor_summary(actor), "at": time.time()}
    hostflags.shared_makedirs(REVIEW_DIR)
    with open(os.path.join(REVIEW_DIR, f"{entry_id}.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f)
    return rec


def read(since=None, who=None, ip=None, category=None, review=None, denied=None, limit=200):
    """Audit entries newest first. review: pending|done; category: fnmatch; who matches user, host name or ip.
    state "started" = the action began and its node never recorded the end."""
    try:
        names = [n for n in os.listdir(AUDIT_DIR) if n.endswith(".jsonl")]
    except OSError:
        names = []
    reviews = _reviews()
    out = []
    rows, _errors = auditdb.read_all(since=since)
    lines_from_db = [json.dumps(r, default=str) for r in rows]
    names = [None] + names
    for n in names:
        if n is None:
            lines = lines_from_db
        else:
            try:
                with open(os.path.join(AUDIT_DIR, n), encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if since and (e.get("ts") or 0) <= since:
                continue
            a = e.get("actor") or {}
            if who and who not in (a.get("who"), a.get("user"), a.get("ip"), a.get("token_id")):
                continue
            if ip and a.get("ip") != ip:
                continue
            if category and not fnmatch.fnmatchcase(e.get("category") or "", category):
                continue
            if denied is not None and bool(e.get("allowed")) == bool(denied):
                continue
            if e.get("review"):
                rv = reviews.get(e.get("id"))
                if rv:
                    e["review"] = "done"
                    e["review_record"] = rv
            if review and e.get("review") != review:
                continue
            out.append(e)
    out.sort(key=lambda e: e.get("ts") or 0, reverse=True)
    return out[:limit]


# ---------------------------------------------------------------- flask wiring

def _json_error(code, message, status):
    from flask import jsonify
    return jsonify({"error": {"code": code, "message": message}}), status


def init_app(app):
    """before_request: resolve actor, decide, deny only in enforce mode. after_request: audit mutating calls."""
    from flask import g, request

    @app.before_request
    def _authz_before():
        if request.endpoint == "static":
            return None
        try:
            actor = resolve_actor(request)
        except PermissionError as e:
            g.actor = {"ip": request.remote_addr, "kind": "bad-token", "who": request.remote_addr,
                       "role": None, "request_review": False}
            action, category = classify(request.method, request.path, request.endpoint)
            record(g.actor, request, action, category, False, str(e), status=401)
            return _json_error("unauthorized", str(e), 401)
        action, category = classify(request.method, request.path, request.endpoint)
        if (require_token_active() and actor["kind"] == "host" and request.remote_addr not in LOCAL_IPS
                and not OPEN_PATHS.match(request.path)):
            g.actor = actor
            record(actor, request, action, category, False, "token required", status=401)
            if request.method == "GET" and not request.path.startswith("/api/") \
                    and "text/html" in request.headers.get("Accept", ""):
                from flask import redirect
                from urllib.parse import quote
                return redirect("/login?next=" + quote(request.full_path.rstrip("?"), safe="/?=&"))
            return _json_error("unauthorized", "this cluster requires a token: Authorization: Bearer <token>, "
                                               "X-Api-Token, ?token= or log in at /login", 401)
        allowed, reason = decide(actor, action, category)
        g.actor, g.authz = actor, {"action": action, "category": category, "allowed": allowed, "reason": reason}
        enforce = load_config().get("mode") == "enforce"
        if not allowed and enforce:
            record(actor, request, action, category, False, reason, status=403)
            g.authz["logged"] = True
            return _json_error("forbidden", f"{actor['who']}: {reason} ({action})", 403)
        appr = request.headers.get("X-Approval")
        if appr:
            import notes
            item, why = notes.approval_for(appr, request.method, request.path, request.get_json(silent=True))
            if item:
                try:
                    notes.start_execution(appr, actor)
                except notes.NoteError as e:
                    item, why = None, str(e)
            if not item:
                record(actor, request, action, category, False, f"approval refused: {why}", status=409)
                g.authz["logged"] = True
                return _json_error("approval_invalid", why, 409)
            g.authz.update(approval=appr, reason=f"{reason}; approved by note {appr}")
        elif needs_approval(actor, action, category):
            if enforce:
                record(actor, request, action, category, False, "needs approval", status=403)
                g.authz["logged"] = True
                return _json_error("approval_required",
                                   f"{action} needs an approved action note: POST /api/v1/notes "
                                   '{"kind": "action", "title": ..., "action": {"method", "path", "body"}}, '
                                   "then resend with header X-Approval: <id> or POST /api/v1/notes/<id>/execute",
                                   403)
            g.authz["reason"] = f"{reason}; needs approval (permissive, let through)"
        if category not in ("read", "cluster.internal"):
            try:
                g.authz["audit_id"] = begin_action(actor, request, action, category, allowed, g.authz["reason"],
                                                   approval=g.authz.get("approval"))
            except auditdb.AuditUnavailable as e:
                g.authz["logged"] = True
                print(f"[authz] refused {request.method} {request.path}: audit row not committed: {e}", flush=True)
                return _json_error("audit_unavailable",
                                   f"not run: the audit log on {_me()} could not be written ({e})", 503)
        return None

    @app.after_request
    def _authz_after(resp):
        z = getattr(g, "authz", None)
        actor = getattr(g, "actor", None)
        if not z or not actor or z.get("logged") or z["category"] == "cluster.internal":
            return resp
        if z.get("approval"):
            import notes
            excerpt = None
            try:
                if resp.is_json and not resp.direct_passthrough:
                    excerpt = resp.get_data(as_text=True)[:2000]
            except Exception:
                pass
            try:
                notes.finish_execution(z["approval"], actor, resp.status_code, excerpt)
            except Exception as e:
                print(f"[authz] could not close approval {z['approval']}: {e}")
        if z.get("audit_id"):
            auditdb.finish(_me(), z["audit_id"], resp.status_code, ids=_ids_from_response(resp) or None)
        elif z["category"] != "read" or not z["allowed"]:
            record(actor, request, z["action"], z["category"], z["allowed"], z["reason"],
                   status=resp.status_code, resp=resp, approval=z.get("approval"))
        resp.headers["X-Actor"] = str(actor.get("who"))
        return resp

    require_token_active()
    print(f"[authz] require_token={require_token_active()} mode={load_config().get('mode')}", flush=True)
    app.register_blueprint(_make_blueprint())
    _add_login_routes(app)


_LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>testrunner login</title><style>body{font-family:sans-serif;max-width:420px;margin:12vh auto;padding:0 16px}
input{width:100%%;padding:8px;margin:8px 0;box-sizing:border-box}button{padding:8px 16px}.e{color:#b00}</style></head>
<body><h2>Token required</h2><p>This cluster runs in token-only mode. Paste your API token.</p>
<form method="post" action="/login"><input type="hidden" name="next" value="%(next)s">
<input type="password" name="token" placeholder="trk_..." autofocus><button>Log in</button></form>
<p class="e">%(error)s</p></body></html>"""


def _add_login_routes(app):
    from flask import make_response, redirect, request
    from html import escape

    def _safe_next(n):
        return n if n and n.startswith("/") and not n.startswith("//") else "/"

    def login():
        nxt = _safe_next(request.values.get("next"))
        if request.method == "GET":
            return _LOGIN_HTML % {"next": escape(nxt), "error": ""}
        plain = (request.form.get("token") or "").strip()
        tid, tok = _lookup_token(plain, load_config()) if plain else (None, None)
        if tok is None or tok.get("disabled"):
            return _LOGIN_HTML % {"next": escape(nxt), "error": "unknown or disabled token"}, 401
        resp = make_response(redirect(nxt))
        resp.set_cookie(COOKIE_NAME, plain, max_age=30 * 86400, httponly=True, samesite="Lax")
        return resp

    def logout():
        resp = make_response(redirect("/login"))
        resp.delete_cookie(COOKIE_NAME)
        return resp

    app.add_url_rule("/login", "authz_login", login, methods=["GET", "POST"])
    app.add_url_rule("/logout", "authz_logout", logout, methods=["GET", "POST"])


def _host_targets():
    """[(host, url)] for every live runner except this one."""
    import clusterhelper
    import hostflags as hf
    me_key = hf._host_key(clusterhelper.me())
    out, urls = [], clusterhelper.load_url_overrides()
    for host, hb in clusterhelper.live_workers().items():
        if hf._host_key(host) == me_key:
            continue
        url, _src = clusterhelper.host_url(host, hb, urls)
        out.append((host, url))
    return out


def _host_call(url, path, method="GET", timeout=4):
    import urllib.request
    req = urllib.request.Request(url.rstrip("/") + path, method=method, headers=internal_headers(),
                                 data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def token_mode_state():
    """Configured value, this runner's active value and each live host's active value (from its /api/v1/ping)."""
    from concurrent.futures import ThreadPoolExecutor
    import clusterhelper

    def probe(t):
        host, url = t
        if not url:
            return {"host": host, "url": None, "active": None, "error": "no url"}
        try:
            d = _host_call(url, "/api/v1/ping").get("data") or {}
            return {"host": host, "url": url, "active": d.get("require_token"), "error": None}
        except Exception as e:
            return {"host": host, "url": url, "active": None, "error": f"{type(e).__name__}: {e}"}

    targets = _host_targets()
    with ThreadPoolExecutor(max_workers=16) as ex:
        hosts = list(ex.map(probe, targets))
    cfg = load_config()
    wanted = bool(cfg.get("require_token"))
    hosts.insert(0, {"host": clusterhelper.me(), "url": None, "active": require_token_active(), "error": None,
                     "self": True})
    return {"require_token": wanted, "active_here": require_token_active(),
            "in_sync": all(h["active"] == wanted for h in hosts),
            "cluster_secret_set": bool(cluster_secret()), "hosts": hosts}


def apply_token_mode(want, force=False):
    """Save require_token, POST /reload to every live host, then reload this runner. (status, payload)."""
    import clusterhelper
    cfg = load_config()
    if want:
        admins = [tid for tid, t in cfg.get("tokens", {}).items() if not t.get("disabled")
                  and decide({"role": t.get("role")}, "authz_api.token_mode.PUT", "auth.admin")[0]]
        if not admins:
            return 409, {"code": "no_admin_token",
                         "message": "create an enabled token whose role allows auth.admin first "
                                    "(POST /api/v1/auth/tokens), or nobody can turn token-only off again"}
    idle, why = clusterhelper.cluster_idle()
    if not idle and not force:
        return 409, {"code": "cluster_busy",
                     "message": f"reload kills runs: {why}. Wait for idle or send force: true"}
    ensure_cluster_secret()
    cfg = json.loads(json.dumps(load_config()))
    cfg["require_token"] = bool(want)
    save_config(cfg)
    results = []
    for host, url in _host_targets():
        if not url:
            results.append({"host": host, "reloaded": False, "error": "no url"})
            continue
        try:
            _host_call(url, "/reload", method="POST")
            results.append({"host": host, "url": url, "reloaded": True, "error": None})
        except Exception as e:
            results.append({"host": host, "url": url, "reloaded": False, "error": f"{type(e).__name__}: {e}"})
    from flask import current_app
    app = current_app._get_current_object()
    me = {"host": clusterhelper.me(), "reloaded": True, "self": True}

    def _self_reload():
        time.sleep(1.0)   # let this response go out first
        try:
            with app.test_request_context("/reload", method="POST"):
                app.view_functions["reload_app"]()
        except Exception as e:
            print(f"[authz] self reload failed: {e}", flush=True)
    threading.Thread(target=_self_reload, daemon=True).start()
    return 200, {"require_token": bool(want), "hosts": [me] + results,
                 "note": "every runner re-execs now; GET /api/v1/auth/token-mode in ~10 s to check in_sync"}


def _make_blueprint():
    from flask import Blueprint, jsonify, request

    bp = Blueprint("authz_api", __name__, url_prefix="/api/v1")

    def ok(data, status=200):
        return jsonify({"data": data}), status

    def err(code, msg, status):
        return _json_error(code, msg, status)

    @bp.route("/auth/whoami")
    def whoami():
        from flask import g
        return ok({"actor": actor_summary(g.actor), "host_name": g.actor.get("host_name"),
                   "mode": load_config().get("mode")})

    @bp.route("/auth/config", methods=["GET", "PUT"])
    def config():
        if request.method == "GET":
            return ok(public_config())
        body = request.get_json(silent=True) or {}
        cfg = json.loads(json.dumps(load_config()))
        if "mode" in body and body["mode"] not in ("permissive", "enforce"):
            return err("bad_request", 'mode is "permissive" or "enforce"', 400)
        for k in ("mode", "default_role", "roles", "hosts"):
            if k in body:
                cfg[k] = body[k]
        if cfg.get("default_role") not in cfg.get("roles", {}):
            return err("bad_request", f"default_role {cfg.get('default_role')!r} is not a role", 400)
        save_config(cfg)
        return ok(public_config())

    @bp.route("/auth/token-mode", methods=["GET", "PUT"])
    def token_mode():
        """Token-only switch. PUT {"require_token": true|false, "force": false}: saves it, reloads every live host
        and then this manager together. Refused while a test runs (unless force) and, when turning on,
        if no enabled token can reach auth.admin."""
        if request.method == "GET":
            return ok(token_mode_state())
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("require_token"), bool):
            return err("bad_request", "give 'require_token': true|false", 400)
        status, payload = apply_token_mode(body["require_token"], bool(body.get("force")))
        if status != 200:
            return err(payload["code"], payload["message"], status)
        return ok(payload)

    @bp.route("/auth/tokens", methods=["GET", "POST"])
    def tokens():
        if request.method == "GET":
            return ok(public_config()["tokens"])
        body = request.get_json(silent=True) or {}
        if not body.get("user"):
            return err("bad_request", "user is required", 400)
        try:
            tid, plain = create_token(body["user"], body.get("role") or "full", body.get("label") or "",
                                      bool(body.get("request_review")))
        except ValueError as e:
            return err("bad_request", str(e), 400)
        return ok({"token_id": tid, "token": plain, "note": "shown once; only its sha256 is stored"}, 201)

    @bp.route("/auth/tokens/<tid>", methods=["PATCH", "DELETE"])
    def token(tid):
        try:
            if request.method == "DELETE":
                delete_token(tid)
                return ok({"deleted": tid})
            return ok(update_token(tid, **(request.get_json(silent=True) or {})))
        except KeyError:
            return err("not_found", f"no token {tid}", 404)
        except ValueError as e:
            return err("bad_request", str(e), 400)

    @bp.route("/auth/actions")
    def actions():
        """Every route with the action and category a role pattern matches, for writing roles."""
        from flask import current_app
        rows = []
        for rule in current_app.url_map.iter_rules():
            for m in sorted((rule.methods or set()) - {"HEAD", "OPTIONS"}):
                action, cat = classify(m, rule.rule, rule.endpoint)
                rows.append({"method": m, "rule": rule.rule, "action": action, "category": cat})
        rows.sort(key=lambda r: (r["category"], r["rule"], r["method"]))
        return ok({"actions": rows, "categories": sorted({r["category"] for r in rows})})

    @bp.route("/audit")
    def audit():
        a = request.args
        denied = {"1": True, "true": True, "0": False, "false": False}.get((a.get("denied") or "").lower())
        try:
            import apphelpers
            since = apphelpers.parse_since(a["since"]) if a.get("since") else None
            if a.get("since") and since is None:
                raise ValueError(a["since"])
            limit = min(int(a.get("limit") or 200), 5000)
        except ValueError:
            return err("bad_request", "since/limit must be numbers", 400)
        return ok({"entries": read(since=since, who=a.get("who") or None, ip=a.get("ip") or None,
                                   category=a.get("category") or None, review=a.get("review") or None,
                                   denied=denied, limit=limit)})

    @bp.route("/audit/<entry_id>/review", methods=["POST"])
    def review(entry_id):
        from flask import g
        body = request.get_json(silent=True) or {}
        try:
            return ok(mark_reviewed(entry_id, g.actor, body.get("verdict") or "ok", body.get("note") or ""))
        except ValueError as e:
            return err("bad_request", str(e), 400)

    return bp
