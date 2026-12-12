"""Add a project from a git URL: stage a no-checkout clone (so size and file count are real numbers), then move it into sourcedir.

inspect(url, depth, name) -> staged clone + stats; clone(token, name) -> checks out into sourcedir/<name>; discard(token).
Staging lives beside sourcedir (TESTSRC_BASE/.git_staging) so the container scan never sees a half-cloned dir.
"""
import os
import re
import shutil
import subprocess
import time
import uuid

import testsrcpaths

STAGING = os.path.join(testsrcpaths.TESTSRC_BASE, ".git_staging")
CLONE_TIMEOUT = 900
STALE_SECS = 24 * 3600

_URL_RE = re.compile(r"^(https?://|git://|ssh://)[^\s]+$|^[\w.-]+@[\w.-]+:[^\s]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


class GitError(Exception):
    pass


def _env():
    env = dict(os.environ)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https:http:git:ssh",
               GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new")
    return env


def _git(args, cwd=None, timeout=60):
    try:
        r = subprocess.run(["git"] + args, cwd=cwd, env=_env(), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout}s")
    except FileNotFoundError:
        raise GitError("git is not installed on this host")
    if r.returncode:
        raise GitError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip()
                       else f"git {args[0]} failed ({r.returncode})")
    return r.stdout


def valid_url(url):
    return bool(url) and not url.startswith("-") and bool(_URL_RE.match(url))


def default_name(url):
    base = re.split(r"[/:]", url.rstrip("/"))[-1]
    return re.sub(r"\.git$", "", base)


def _dir_bytes(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _sweep():
    if not os.path.isdir(STAGING):
        return
    now = time.time()
    for d in os.listdir(STAGING):
        p = os.path.join(STAGING, d)
        if now - os.path.getmtime(p) > STALE_SECS:
            shutil.rmtree(p, ignore_errors=True)


def _stage_dir(token):
    if not _TOKEN_RE.match(token or ""):
        raise GitError("bad token")
    return os.path.join(STAGING, token)


def dest_for(name):
    if not _NAME_RE.match(name or ""):
        raise GitError("directory name must be letters, digits, '.', '_' or '-' and start with a letter or digit")
    return os.path.join(testsrcpaths.SOURCEDIR, name)


def inspect(url, depth=1, name=None):
    """Clone without checkout into staging. -> dict with token, url, name, dest, dest_exists, download_bytes, file_count, tree_bytes, branch, commit, depth, has_testparent."""
    url = (url or "").strip()
    if not valid_url(url):
        raise GitError("not a git URL (use https://, ssh://, git:// or user@host:path)")
    name = (name or default_name(url)).strip()
    dest = dest_for(name)
    _sweep()
    os.makedirs(STAGING, exist_ok=True)
    token = uuid.uuid4().hex
    stage = _stage_dir(token)
    cmd = ["clone", "--no-checkout"] + (["--depth", str(int(depth))] if depth else []) + ["--", url, stage]
    t0 = time.time()
    try:
        _git(cmd, timeout=CLONE_TIMEOUT)
        listing = _git(["ls-tree", "-r", "-l", "-z", "HEAD"], cwd=stage, timeout=120)
        entries = [e for e in listing.split("\0") if e]
        sizes = [e.split("\t", 1)[0].split()[3] for e in entries if "\t" in e]
        tree_bytes = sum(int(s) for s in sizes if s.isdigit())
        names = [e.split("\t", 1)[1] for e in entries if "\t" in e]
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=stage).strip()
        commit = _git(["rev-parse", "--short", "HEAD"], cwd=stage).strip()
        download = _dir_bytes(os.path.join(stage, ".git"))
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return {"token": token, "url": url, "name": name, "dest": dest, "dest_exists": os.path.exists(dest),
            "download_bytes": download, "file_count": len(entries), "tree_bytes": tree_bytes,
            "branch": branch, "commit": commit, "depth": int(depth or 0),
            "has_testparent": any(os.path.basename(n) == "__testparent__.py" for n in names),
            "took_ms": round(1000 * (time.time() - t0))}


def clone(token, name):
    """Move the staged clone to sourcedir/<name> and check it out. -> {"dest", "name"}"""
    return {**clone_into(token, dest_for(name)), "name": name}


def staged(token):
    """True while the staged clone of a /git/inspect is there to check out."""
    try:
        return os.path.isdir(_stage_dir(token))
    except GitError:
        return False


def clone_into(token, dest):
    """Move the staged clone to dest, a path that does not exist yet, and check it out. -> {"dest"}"""
    stage = _stage_dir(token)
    if not os.path.isdir(stage):
        raise GitError("staged clone expired or unknown; inspect the URL again")
    if os.path.exists(dest):
        raise GitError(f"{dest} already exists")
    shutil.move(stage, dest)
    try:
        _git(["checkout", "-f", "HEAD"], cwd=dest, timeout=CLONE_TIMEOUT)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return {"dest": dest}


def discard(token):
    shutil.rmtree(_stage_dir(token), ignore_errors=True)
