"""Rename, move and delete a testlist: high risk, so every change needs an approved action note.

A testlist is identified three ways, and each op keeps them consistent:
  file     <container dir>/__testlist__<name>.py, plus its sidecars in the same dir:
           __drafts__/__testlist__<name>.json, <name>_snapscurrent/, <name>_snapsarchive/
  module   <dir relpath, dotted>.__testlist__<name>: the key report.sqlite history uses
           (test_result, run_build, build_object, tool_object test_id columns)
  slug     <dir, _ to ->.<name, _ to ->: the API test id, used by PARENT demo_playlists

rename   new name in the same container; optional new "function"
move     to another container: CONFIG "parent" becomes the target's PARENT name; optional new name and "function";
         retarget_projdir rewrites CONFIG "projdir" to the target dir, else paths keep pointing at the old container
delete   moves the file and sidecars to <container>/__trash__/<stamp>__<name>/ with a manifest; restore puts them back.
         History rows stay and are reported as orphaned.

migrate_history (default true for rename/move) rewrites test_id in the history tables from the old module to the new one.
build_object.container is never changed: build numbers are per container.

plan() is the dry run: it changes nothing and lists blockers (the op is refused) and warnings (it would go ahead).
apply() re-plans and refuses on any blocker, so an approval granted before the state changed cannot do damage.
"""

import json
import os
import re
import shutil
import sqlite3
import time

TRASH_DIR = "__trash__"
DRAFT_DIR = "__drafts__"
SNAP_SUFFIXES = ("_snapscurrent", "_snapsarchive")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,120}$")
HISTORY_TABLES = ("test_result", "run_build", "build_object", "tool_object")
PREFIX = "__testlist__"


class OpError(ValueError):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def stem_name(path):
    base = os.path.splitext(os.path.basename(path))[0]
    return base[len(PREFIX):] if base.startswith(PREFIX) else base


def module_for(path, root):
    return os.path.splitext(os.path.relpath(path, root))[0].replace(os.sep, ".")


def slug_for(path, root):
    rel_dir = os.path.relpath(os.path.dirname(path), root).replace(os.sep, ".")
    return f"{rel_dir.replace('_', '-')}.{stem_name(path).replace('_', '-')}"


def sidecars(path, new_path=None):
    """[(src, dst)] for the sidecars of a testlist that exist; dst is the same sidecar of new_path."""
    d, name = os.path.dirname(path), stem_name(path)
    out = []
    src = os.path.join(d, DRAFT_DIR, PREFIX + name + ".json")
    if os.path.exists(src):
        dst = os.path.join(os.path.dirname(new_path), DRAFT_DIR, PREFIX + stem_name(new_path) + ".json") if new_path else None
        out.append((src, dst))
    for suf in SNAP_SUFFIXES:
        src = os.path.join(d, name + suf)
        if os.path.exists(src):
            out.append((src, os.path.join(os.path.dirname(new_path), stem_name(new_path) + suf) if new_path else None))
    return out


def history_counts(db_path, module):
    out = {}
    try:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            for t in HISTORY_TABLES:
                try:
                    out[t] = c.execute(f"SELECT COUNT(*) FROM {t} WHERE test_id = ?", (module,)).fetchone()[0]
                except sqlite3.OperationalError:
                    pass
        finally:
            c.close()
    except sqlite3.Error as e:
        out["error"] = str(e)
    return out


def migrate_history(db_path, old, new):
    c = sqlite3.connect(db_path, timeout=30)
    try:
        moved = {}
        with c:
            for t in HISTORY_TABLES:
                try:
                    moved[t] = c.execute(f"UPDATE {t} SET test_id = ? WHERE test_id = ?", (new, old)).rowcount
                except sqlite3.OperationalError:
                    pass
        return moved
    finally:
        c.close()


def text_refs(directories, needles, skip):
    """[{file, needle}] for top-level .py/.json/.sh/.md files in the dirs that mention a needle; not recursive."""
    out = []
    for d in directories:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            if p in skip or not n.endswith((".py", ".json", ".sh", ".md")) or not os.path.isfile(p):
                continue
            try:
                if os.path.getsize(p) > 4_000_000:
                    continue
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            for needle in needles:
                if needle and re.search(r"(?<![A-Za-z0-9_])" + re.escape(needle) + r"(?![A-Za-z0-9_])", text):
                    out.append({"file": p, "needle": needle})
    return out


class Ctx:
    """What the ops need from the runner, injected by app.py so this module stays importable on its own."""
    FIELDS = {
        "root": "SOURCEDIR",
        "db_path": "report.sqlite",
        "meta": "test id or module -> registry entry with __full_path__, or None",
        "all_meta": "() -> every registry entry",
        "container_dir": "container id -> dir, or None",
        "scope_for": "dir -> container id",
        "siblings": "dir -> {module: [function labels]}",
        "busy": "(module, slug) -> reason string or None",
        "reload": "() -> None, rebuild the registry",
        "parent_of": "dir -> PARENT dict",
        "write_config": "(file, updates) -> None",
        "write_parent": "(dir, updates) -> None",
        "vm_consumers": "(dir, vm_id) -> [consumer module]",
    }

    def __init__(self, **kw):
        missing = set(self.FIELDS) - set(kw)
        if missing:
            raise TypeError(f"Ctx needs {', '.join(sorted(missing))}")
        self.__dict__.update(kw)


def _function_of(meta):
    types = (meta or {}).get("types") or {}
    return next(iter(types), None) if isinstance(types, dict) else None


def plan(ctx, op, test_id, args):
    """Dry run of op on test_id. Returns the plan dict; never writes."""
    if op not in ("rename", "move", "delete"):
        raise OpError("op is rename, move or delete")
    meta = ctx.meta(test_id)
    if not meta or not meta.get("__full_path__") or not os.path.isfile(meta["__full_path__"]):
        raise OpError(f"unknown test {test_id}", 404)
    src = os.path.abspath(meta["__full_path__"])
    src_dir = os.path.dirname(src)
    module, slug = module_for(src, ctx.root), slug_for(src, ctx.root)
    blockers, warnings = [], []
    p = {"op": op, "test": test_id, "source": {"path": src, "module": module, "slug": slug,
                                                "function": _function_of(meta), "container_dir": src_dir}}

    reason = ctx.busy(module, slug)
    if reason:
        blockers.append(f"testlist is in use: {reason}")

    new_name = args.get("new_name")
    if new_name is not None and not NAME_RE.match(str(new_name)):
        raise OpError("new_name is letters, digits and _, starting with a letter, without the __testlist__ prefix")

    if op == "delete":
        stamp = time.strftime("%Y%m%d_%H%M%S")
        tdir = os.path.join(src_dir, TRASH_DIR, f"{stamp}__{stem_name(src)}")
        p["trash_dir"] = tdir
        p["file_moves"] = [(src, os.path.join(tdir, os.path.basename(src)))] + \
            [(s, os.path.join(tdir, "sidecars", os.path.relpath(s, src_dir))) for s, _ in sidecars(src)]
        dst = None
    else:
        if op == "move":
            target = args.get("container")
            if not target:
                raise OpError("move needs container: the target container id, e.g. 86box-remote-monitor--i386")
            dst_dir = ctx.container_dir(target)
            if not dst_dir:
                raise OpError(f"unknown container {target!r} (ids carry an arch suffix)", 404)
            dst_dir = os.path.abspath(dst_dir)
            if dst_dir == src_dir:
                raise OpError("target container is the testlist's own container; use rename")
            p["target_container"] = target
        else:
            if not new_name:
                raise OpError("rename needs new_name")
            dst_dir = src_dir
        name = new_name or stem_name(src)
        dst = os.path.join(dst_dir, PREFIX + name + ".py")
        if os.path.exists(dst):
            blockers.append(f"{dst} already exists")
        p["target"] = {"path": dst, "module": module_for(dst, ctx.root), "slug": slug_for(dst, ctx.root),
                       "container_dir": dst_dir}
        p["file_moves"] = [(src, dst)] + sidecars(src, dst)
        for s, d in p["file_moves"][1:]:
            if os.path.exists(d):
                blockers.append(f"sidecar target {d} already exists")

        updates = {}
        func = args.get("function") or p["source"]["function"]
        if args.get("function"):
            updates["function"] = args["function"]
        taken = {f: m for m, fs in ctx.siblings(dst_dir).items() if m != module for f in fs}
        if func in taken:
            blockers.append(f"function {func!r} is already used by {taken[func]} in the target container; "
                            "give a new function")
        if op == "move":
            parent = ctx.parent_of(dst_dir) or {}
            if not parent.get("name"):
                blockers.append(f"{dst_dir} has no PARENT name")
            updates["parent"] = parent.get("name")
            if args.get("retarget_projdir"):
                updates["projdir"] = os.path.relpath(dst_dir, ctx.root)
            else:
                warnings.append("CONFIG projdir stays " + repr(os.path.relpath(src_dir, ctx.root)) +
                                ": {projdir} paths keep using the old container's files; pass retarget_projdir to change it")
            if meta.get("is_tool") or meta.get("build_tool"):
                warnings.append("tool / build_tool testlist: its registered builds stay with the old container")
        p["config_updates"] = updates
        if meta.get("vm_config") and op == "move":
            users = ctx.vm_consumers(src_dir, meta.get("vm_id"))
            if users:
                blockers.append(f"VM config {meta.get('vm_id')} is used by consumers in its container: {', '.join(users)}")

    if op == "delete" and meta.get("vm_config"):
        users = ctx.vm_consumers(src_dir, meta.get("vm_id"))
        if users:
            blockers.append(f"VM config {meta.get('vm_id')} is used by consumers: {', '.join(users)}")

    # demo playlists in the source container's PARENT refer to the slug
    playlists = (ctx.parent_of(src_dir) or {}).get("demo_playlists") or []
    hits = [pl.get("name") for pl in playlists if slug in (pl.get("tests") or [])]
    if hits:
        if op == "rename":
            new_pl = [{**pl, "tests": [p["target"]["slug"] if t == slug else t for t in pl.get("tests") or []]}
                      for pl in playlists]
            p["parent_updates"] = {"demo_playlists": new_pl}
            warnings.append(f"demo playlists {', '.join(hits)} are updated to the new id")
        else:
            new_pl = [{**pl, "tests": [t for t in pl.get("tests") or [] if t != slug]} for pl in playlists]
            p["parent_updates"] = {"demo_playlists": [pl for pl in new_pl if pl["tests"]] or None}
            warnings.append(f"removed from demo playlists {', '.join(hits)} in the source container")

    dirs = [src_dir] + ([p["target"]["container_dir"]] if dst and p["target"]["container_dir"] != src_dir else [])
    refs = text_refs(dirs, [stem_name(src) and PREFIX + stem_name(src), module, slug], skip={src})
    refs = [r for r in refs if not (r["file"].endswith("__testparent__.py") and "parent_updates" in p)]
    if refs:
        p["text_refs"] = refs
        warnings.append(f"{len(refs)} other file(s) in the container mention this testlist by name and are not "
                        "changed; check text_refs (generators such as gen_demo_testlists.py may recreate it)")

    counts = history_counts(ctx.db_path, module)
    p["history"] = counts
    if op == "delete":
        if any(v for k, v in counts.items() if k != "error"):
            warnings.append("report history stays in report.sqlite under the old module name")
    else:
        p["migrate_history"] = bool(args.get("migrate_history", True))
        if not p["migrate_history"] and any(v for k, v in counts.items() if k != "error"):
            warnings.append("migrate_history false: past reports stay under the old module name")

    p["blockers"], p["warnings"] = blockers, warnings
    p["file_moves"] = [{"from": s, "to": d} for s, d in p["file_moves"]]
    return p


def _move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)


def apply(ctx, op, test_id, args, actor=None):
    """Re-plan, refuse on blockers, then move files, rewrite CONFIG/PARENT, migrate history, reload the registry.
    On a failure part-way, file moves done so far are rolled back."""
    p = plan(ctx, op, test_id, args)
    if p["blockers"]:
        raise OpError("refused: " + "; ".join(p["blockers"]), 409)
    done = []
    try:
        for m in p["file_moves"]:
            _move(m["from"], m["to"])
            done.append(m)
        if op != "delete" and p.get("config_updates"):
            ctx.write_config(p["target"]["path"], p["config_updates"])
    except Exception as e:
        for m in reversed(done):
            try:
                _move(m["to"], m["from"])
            except Exception as e2:
                print(f"[testlistops] rollback of {m['to']} failed: {e2}")
        raise OpError(f"{op} failed and was rolled back: {type(e).__name__}: {e}", 500)
    result = {"plan": p, "done": [m["to"] for m in done]}
    if op == "delete":
        manifest = {"source": p["source"], "file_moves": p["file_moves"], "deleted_at": time.time(),
                    "deleted_by": actor, "history": p["history"]}
        with open(os.path.join(p["trash_dir"], "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=1)
    if p.get("parent_updates"):
        try:
            ctx.write_parent(p["source"]["container_dir"], p["parent_updates"])
        except Exception as e:
            result["parent_update_error"] = str(e)
    if op != "delete" and p.get("migrate_history"):
        try:
            result["history_migrated"] = migrate_history(ctx.db_path, p["source"]["module"], p["target"]["module"])
        except sqlite3.Error as e:
            result["history_error"] = str(e)
    try:
        ctx.reload()
    except Exception as e:
        result["reload_error"] = str(e)
    return result


def list_trash(ctx, container_dir=None):
    """Deleted testlists with a manifest, newest first."""
    dirs = [container_dir] if container_dir else sorted({os.path.dirname(os.path.abspath(m["__full_path__"]))
                                                         for m in ctx.all_meta() if m.get("__full_path__")})
    out = []
    for d in dirs:
        t = os.path.join(d, TRASH_DIR)
        try:
            names = os.listdir(t)
        except OSError:
            continue
        for n in names:
            mf = os.path.join(t, n, "manifest.json")
            try:
                with open(mf, encoding="utf-8") as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            out.append({"id": n, "container_dir": d, "deleted_at": m.get("deleted_at"),
                        "deleted_by": (m.get("deleted_by") or {}).get("who"),
                        "module": m["source"]["module"], "slug": m["source"]["slug"],
                        "function": m["source"].get("function")})
    out.sort(key=lambda e: e.get("deleted_at") or 0, reverse=True)
    return out


def restore(ctx, container_dir, trash_id):
    if not re.fullmatch(r"\d{8}_\d{6}__[A-Za-z0-9_]+", trash_id or ""):
        raise OpError("bad trash id", 404)
    tdir = os.path.join(container_dir, TRASH_DIR, trash_id)
    try:
        with open(os.path.join(tdir, "manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        raise OpError(f"no trash entry {trash_id}", 404)
    clash = [mv["from"] for mv in m["file_moves"] if os.path.exists(mv["from"])]
    if clash:
        raise OpError(f"cannot restore over existing files: {', '.join(clash)}", 409)
    for mv in m["file_moves"]:
        _move(mv["to"], mv["from"])
    shutil.rmtree(tdir, ignore_errors=True)
    ctx.reload()
    return {"restored": m["source"]["module"], "slug": m["source"]["slug"]}


# ---------------------------------------------------------------- flask

def make_blueprint(ctx_factory):
    """Routes: POST /tests/<id>/rename, POST /tests/<id>/move, DELETE /tests/<id> (?dry_run=1 for a plan only),
    GET /testlist-trash, POST /testlist-trash/<container>/<trash id>/restore."""
    from flask import Blueprint, g, jsonify, request
    import notes

    bp = Blueprint("testlistops_api", __name__, url_prefix="/api/v1")

    def ok(data, status=200):
        return jsonify({"data": data}), status

    @bp.errorhandler(OpError)
    def _op_error(e):
        code = {404: "not_found", 409: "conflict", 500: "internal_error"}.get(e.status, "bad_request")
        return jsonify({"error": {"code": code, "message": str(e)}}), e.status

    def _summary(p):
        lines = [f"{p['op']} {p['source']['slug']}  ({p['source']['path']})"]
        if p.get("target"):
            lines.append(f"-> {p['target']['slug']}  ({p['target']['path']})")
        if p.get("config_updates"):
            lines.append(f"CONFIG changes: {json.dumps(p['config_updates'])}")
        if p.get("trash_dir"):
            lines.append(f"files go to {p['trash_dir']}; POST /api/v1/testlist-trash/... restores them")
        lines += [f"moves {m['from']} -> {m['to']}" for m in p["file_moves"]]
        lines.append(f"history rows: {json.dumps(p['history'])}")
        lines += [f"WARNING: {w}" for w in p["warnings"]]
        lines += [f"BLOCKER: {b}" for b in p["blockers"]]
        return "\n".join(lines)

    def _run(op, test_id, args):
        ctx = ctx_factory()
        if (request.args.get("dry_run") or "").lower() in ("1", "true", "yes"):
            return ok({"dry_run": True, "plan": plan(ctx, op, test_id, args)})
        z = getattr(g, "authz", None) or {}
        if not z.get("approval"):
            p = plan(ctx, op, test_id, args)
            body = request.get_json(silent=True)
            # one pending note per identical request
            for it in notes.list_items(kind="action", status="pending,approved", limit=2000):
                a = it.get("action") or {}
                if a.get("method") == request.method and a.get("path") == request.path and \
                        notes.same_body(a.get("body"), body):
                    return ok({"approval_required": True, "note": it, "plan": p}, 202)
            item = notes.create(g.actor, {
                "kind": "action", "title": f"{op} testlist {p['source']['slug']}"
                + (f" -> {p['target']['slug']}" if p.get("target") else ""),
                "body": _summary(p), "refs": [{"type": "test", "value": p["source"]["slug"]}],
                "scope": None, "action": {"method": request.method, "path": request.path, "body": body}},
                resolve_scope=lambda s, refs: ctx.scope_for(p["source"]["container_dir"]))
            return ok({"approval_required": True, "note": item, "plan": p,
                       "next": f"a second person approves: POST /api/v1/notes/{item['id']}/approve, "
                               f"then POST /api/v1/notes/{item['id']}/execute"}, 202)
        return ok(apply(ctx, op, test_id, args, actor=notes._summary(g.actor)))

    @bp.route("/tests/<path:test_id>/rename", methods=["POST"])
    def rename(test_id):
        return _run("rename", test_id, request.get_json(silent=True) or {})

    @bp.route("/tests/<path:test_id>/move", methods=["POST"])
    def move(test_id):
        return _run("move", test_id, request.get_json(silent=True) or {})

    @bp.route("/tests/<path:test_id>", methods=["DELETE"])
    def delete(test_id):
        return _run("delete", test_id, {})

    @bp.route("/testlist-trash")
    def trash():
        ctx = ctx_factory()
        cid = request.args.get("container")
        d = ctx.container_dir(cid) if cid else None
        if cid and not d:
            raise OpError(f"unknown container {cid!r}", 404)
        return ok({"trash": list_trash(ctx, d)})

    @bp.route("/testlist-trash/<container>/<trash_id>/restore", methods=["POST"])
    def trash_restore(container, trash_id):
        ctx = ctx_factory()
        d = ctx.container_dir(container)
        if not d:
            raise OpError(f"unknown container {container!r}", 404)
        return ok(restore(ctx, d, trash_id))

    return bp
