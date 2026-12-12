"""Host-arch gating: which infrastructure this host provides, and whether a testlist's "host_flag" can pass here.
Testlist: "host_flag": "LINUX_PHY" (one NAME of letters, digits, _; built-in or custom, e.g. SOL_OMNIOS).
Container opts in with "host_arch_gating": True in __testparent__.py; a run on a host lacking the flag is refused up front (no run row, no report).

Flags:
    WIN_PHY        Windows host
    APPLE_SILICON  macOS on arm64
    LINUX_PHY      Linux with its own kernel (can insmod vuart.ko); a KVM guest counts, a docker container does not
    FREEBSD        FreeBSD host
    OPENSOLARIS    OpenSolaris/illumos/OpenIndiana host
    LINUX_VIRT     any Linux (docker too), FreeBSD or OpenSolaris; implied by LINUX_PHY, FREEBSD, OPENSOLARIS

Custom flag for deploy testlists, set in the host map:
    DOCKER_DEPLOY  a Docker engine plus compose that deploy testlists may bring stacks up on, such as Fluxer;
                   xp5kvm18 runs it rootless, CLI at /usr/local/bin/docker with the "rootless" context current

Provided flags, first match wins:
  1. TESTRUNNER_HOST_FLAGS (comma-separated) in the env
  2. host map HOST_MAP_FILE on the shared mount: {"hostname": "LINUX_PHY", ...}, re-read on change
     (value may be "OPENSOLARIS+SOL_OMNIOS": arch type plus custom flags)
  3. detect()
An arch type expands to the flags it implies (ARCH_TYPES).
"""

import json
import os
import platform
import re
import socket
import sys
import time

HOST_FLAGS = ("WIN_PHY", "APPLE_SILICON", "LINUX_PHY", "LINUX_VIRT",
              "FREEBSD", "OPENSOLARIS")

# Accepted spellings -> canonical flag.
_ALIASES = {"APPLE_SILLICON": "APPLE_SILICON"}

# Arch type (what the Hosts dropdown picks) -> the flags that host provides.
ARCH_TYPES = {
    "WIN_PHY":       ["WIN_PHY"],
    "APPLE_SILICON": ["APPLE_SILICON"],
    "LINUX_PHY":     ["LINUX_PHY", "LINUX_VIRT"],
    "LINUX_VIRT":    ["LINUX_VIRT"],
    "FREEBSD":       ["FREEBSD", "LINUX_VIRT"],
    "OPENSOLARIS":   ["OPENSOLARIS", "LINUX_VIRT"],
    "NONE":          [],
}

# configurable in storage_paths.json, key cluster; read once, so a change needs every runner restarted
import storagepaths as _storagepaths
CLUSTER_DIR = _storagepaths.path("cluster")
HOST_MAP_FILE = os.path.join(CLUSTER_DIR, "host_arch.json")
PRIORITY_FILE = os.path.join(CLUSTER_DIR, "host_priority.json")
SETTINGS_FILE = os.path.join(CLUSTER_DIR, "host_settings.json")
MANAGER_POLICY_FILE = os.path.join(CLUSTER_DIR, "manager_policy.json")
SETTINGS_REQUEST_FILE = os.path.join(CLUSTER_DIR, "host_settings_request.json")
# Last change to each host setting: {host: {field: {"value", "state": requested|set|cancelled, "at", "detail"}}}
SETTINGS_LOG_FILE = os.path.join(CLUSTER_DIR, "host_settings_log.json")
PUSH_FIELDS = ("role", "ntp", "slots", "native_only")

def shared_makedirs(path):
    """makedirs, then chmod every level at or under CLUSTER_DIR open to all uids (only the creating host can)."""
    os.makedirs(path, exist_ok=True)
    root = os.path.abspath(CLUSTER_DIR)
    p = os.path.abspath(path)
    while p.startswith(root):
        try:
            os.chmod(p, 0o777)
        except OSError:
            pass
        if p == root:
            break
        p = os.path.dirname(p)


_pushed = {"at": None, "settings": None, "host_map": None}
PUSH_FRESH = 9   # = 3 cluster ticks, how long clusterhub.Client counts a manager sync as fresh


def set_pushed(shared):
    """Settings and host map the manager sent in a hub sync reply; load_settings / load_host_map use them instead of the shared files while fresh."""
    if isinstance(shared, dict) and isinstance(shared.get("settings"), dict) and isinstance(shared.get("host_map"), dict):
        _pushed.update(settings=shared["settings"], host_map=shared["host_map"], at=time.monotonic())


def _pushed_copy(key):
    at = _pushed["at"]
    return _pushed[key] if at is not None and time.monotonic() - at <= PUSH_FRESH else None


def shared_write_json(path, payload, indent=1):
    """tmp+replace JSON write for files other hosts read/replace/delete: dirs 777, file 666."""
    if path in (SETTINGS_FILE, HOST_MAP_FILE):
        _pushed["at"] = None   # our own write: read the file until the manager sends the new state
    shared_makedirs(os.path.dirname(path))
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=indent, sort_keys=True, default=str)
    try:
        os.chmod(tmp, 0o666)
    except OSError:
        pass
    err = None
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except OSError as e:
            err = e
            try:
                os.remove(path)
            except OSError:
                pass
            time.sleep(0.15 * (attempt + 1))
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=indent, sort_keys=True, default=str)
    except OSError:
        raise err
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


PARENT_KEY = "host_arch_gating"
CONFIG_KEY = "host_flag"


def normalize(flag):
    """Canonical flag name, "" for none/blank. Raises ValueError on an unknown one."""
    flag = str(flag or "").strip().upper()
    flag = _ALIASES.get(flag, flag)
    if flag and not re.fullmatch(r"[A-Z0-9_]+", flag):
        raise ValueError(f"invalid host_flag {flag!r} (letters, digits and _ only)")
    return flag


def expand(spec):
    """Host-map value -> flags: an arch type or several joined by "+" (non-arch tokens are custom flags).
    "OPENSOLARIS+SOL_OMNIOS" -> OPENSOLARIS, LINUX_VIRT, SOL_OMNIOS. ValueError on a malformed token.
    """
    flags = []
    for tok in str(spec or "").split("+"):
        tok = str(tok or "").strip().upper()
        tok = _ALIASES.get(tok, tok)
        if not tok:
            continue
        for f in ARCH_TYPES.get(tok) or [normalize(tok)]:
            if f not in flags:
                flags.append(f)
    return flags


def normalize_arch(arch):
    """Canonical arch type (an ARCH_TYPES key). Raises ValueError on an unknown one."""
    arch = str(arch or "").strip().upper()
    arch = _ALIASES.get(arch, arch)
    if arch not in ARCH_TYPES:
        raise ValueError(f"unknown arch type {arch!r} (one of: {', '.join(ARCH_TYPES)})")
    return arch


def _valid_spec(spec):
    try:
        return bool(expand(spec))
    except ValueError:
        return False


def arch_of(flags):
    """Arch type whose flag set is exactly `flags`, else None (["LINUX_VIRT"] = a LINUX_VIRT host)."""
    have = set(flags or [])
    for arch, provides in ARCH_TYPES.items():
        if set(provides) == have:
            return arch
    return None


def _in_container():
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    try:
        with open("/proc/1/cgroup", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    return any(k in text for k in ("docker", "containerd", "kubepods", "libpod", "lxc"))


def _env_flags():
    override = os.environ.get("TESTRUNNER_HOST_FLAGS")
    if override is None:
        return None
    flags = set()
    for f in override.split(","):
        try:
            flag = normalize(f)
        except ValueError:
            continue
        if flag:
            flags.add(flag)
    return sorted(flags)


def detect():
    """The flags this host's OS/container sniffing says it provides."""
    if sys.platform.startswith("win"):
        return ["WIN_PHY"]
    if sys.platform == "darwin":
        return ["APPLE_SILICON"] if platform.machine().lower() in ("arm64", "aarch64") else []
    if sys.platform.startswith("freebsd"):
        return list(ARCH_TYPES["FREEBSD"])
    if sys.platform.startswith(("sunos", "solaris")):
        return list(ARCH_TYPES["OPENSOLARIS"])
    if sys.platform.startswith("linux"):
        return ["LINUX_VIRT"] if _in_container() else ["LINUX_PHY", "LINUX_VIRT"]
    return []


def hostname():
    """Same name nodestatus files a host under, so the map keys line up."""
    return socket.gethostname()


_detected = None
_last_good_map = {}


def load_host_map(fresh=False):
    """{hostname: arch type}: the manager's pushed copy while linked, else the shared file; fresh=True always reads the file. {} if absent."""
    global _last_good_map
    if not fresh:
        pushed = _pushed_copy("host_map")
        if pushed is not None:
            return {str(h): str(a).upper() for h, a in pushed.items()
                    if str(a).upper() in ARCH_TYPES or _valid_spec(a)}
    try:
        with open(HOST_MAP_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return dict(_last_good_map)
    hmap = {str(h): str(a).upper() for h, a in (raw or {}).items()
            if str(a).upper() in ARCH_TYPES or _valid_spec(a)}
    _last_good_map = hmap
    return dict(hmap)


def set_host_arch(host, arch):
    """Map `host` to an arch type, or unmap (None/"") back to detection; tmp+replace."""
    host = str(host or "").strip()
    if not host:
        raise ValueError("hostname is required")
    arch = str(arch or "").strip().upper()
    arch = _ALIASES.get(arch, arch)
    if arch and arch not in ARCH_TYPES:
        expand(arch)  # in: "ARCH+CUSTOM_FLAG"; ValueError if malformed
    hmap = load_host_map(fresh=True)
    if arch:
        hmap[host] = arch
    else:
        hmap.pop(host, None)
    shared_write_json(HOST_MAP_FILE, hmap)
    return hmap


def host_info(host=None):
    """{"flags", "source", "arch"} for this host, or with `host` what the shared map says (source "manual" or None)."""
    if host is not None and host != hostname():
        arch = load_host_map().get(host)
        return {"flags": expand(arch) if arch else None,
                "source": "manual" if arch else None, "arch": arch}
    env = _env_flags()
    if env is not None:
        return {"flags": env, "source": "env", "arch": None}
    arch = load_host_map().get(hostname())
    if arch:
        return {"flags": expand(arch), "source": "manual", "arch": arch}
    global _detected
    if _detected is None:
        _detected = detect()
    return {"flags": list(_detected), "source": "detected", "arch": None}


def host_flags():
    return host_info()["flags"]


def arch_type(host=None):
    """This host's arch type (WIN_PHY, LINUX_PHY, LINUX_VIRT, ...) as the Hosts table shows it; "" if none."""
    info = host_info(host)
    if info.get("arch"):
        return info["arch"]
    flags = set(info.get("flags") or [])
    for arch in ("WIN_PHY", "APPLE_SILICON", "FREEBSD", "OPENSOLARIS", "LINUX_PHY", "LINUX_VIRT"):
        if arch in flags:
            return arch
    return ""


def _parent_for(full_path):
    import apphelpers
    try:
        return apphelpers.load_parent(os.path.dirname(os.path.abspath(full_path))) or {}
    except apphelpers.ParentError:
        return {}


def required_flag(modname):
    """The testlist's own host_flag, normalized ("" if none or unreadable)."""
    import apiv1
    full_path = apiv1._full_path(modname)
    if not full_path:
        return ""
    try:
        cfg = apiv1._extract_config(full_path, shared=True)  # read-only
    except ValueError:
        return ""
    try:
        return normalize(cfg.get(CONFIG_KEY))
    except ValueError:
        return ""


def gate(modname):
    """None if `modname` may run here, else the reason. Refuses on a manager-only host (ROLE without WORKER); otherwise only if the container has host_arch_gating on and the test's flag is missing."""
    if not is_worker():
        return (f"this host ({hostname()}) is a manager-only host (ROLE "
                f"{role_of()}); tests run on WORKER hosts. Not run.")
    import apiv1
    full_path = apiv1._full_path(modname)
    if not full_path or not _parent_for(full_path).get(PARENT_KEY):
        return None
    need = required_flag(modname)
    have = host_flags()
    if not need or need in have:
        return None
    return (f"{modname} requires a {need} host; this host "
            f"({hostname()}) provides {', '.join(have) or 'no flags'}. "
            f"Not run (host_arch_gating is on for its container).")


# priority hosts (names or globs, e.g. "my86boxtest-*"), persisted in PRIORITY_FILE

def _host_key(host):
    """Normalise a host name like resultstore.host_tag so nodestatus and cluster worker names match."""
    import re
    return re.sub(r"[^A-Za-z0-9.-]+", "-", str(host or "")).strip("-.").lower()


def load_priority():
    """The priority group's entries (hostnames or globs), [] if none."""
    try:
        with open(PRIORITY_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    return [str(h) for h in (raw or {}).get("hosts") or [] if str(h).strip()]


def set_priority(entry, on):
    """Add or remove one hostname/glob. Returns the new list."""
    entry = str(entry or "").strip()
    if not entry:
        raise ValueError("hostname is required")
    hosts = [h for h in load_priority() if _host_key(h) != _host_key(entry)]
    if on:
        hosts.append(entry)
    shared_write_json(PRIORITY_FILE, {"hosts": sorted(hosts, key=str.lower)})
    return hosts


# avoid-manager switch, persisted in MANAGER_POLICY_FILE (Instances page "Keep tests off the manager")

def avoid_manager_on():
    """True (default) = honour avoid_manager (CONFIG key, tools, host "avoid-manager"); False = the manager is an ordinary worker."""
    try:
        with open(MANAGER_POLICY_FILE, encoding="utf-8") as f:
            return bool((json.load(f) or {}).get("avoid_manager", True))
    except (OSError, ValueError, AttributeError):
        return True


def set_avoid_manager(on):
    shared_write_json(MANAGER_POLICY_FILE, {"avoid_manager": bool(on)})
    return bool(on)


def is_priority(host, entries=None):
    import fnmatch
    key = _host_key(host)
    for e in load_priority() if entries is None else entries:
        if _host_key(e) == key or fnmatch.fnmatch(key, e.strip().lower()):
            return True
    return False


# role: WORKER | MANAGER | MANAGER+WORKER; preferred_manager; ntp[host]
# UI -> SETTINGS_REQUEST_FILE -> clusterhelper.apply_pending_settings -> SETTINGS_FILE
# slots[host]: runs the host takes at once, default 1; written straight to SETTINGS_FILE by set_slots, no idle wait
# native_only[host]: the planner sends the host only runs native to it (native_fit), plus runs pinned to it by name;
#   written straight to SETTINGS_FILE by set_native_only, no idle wait

ROLE_TYPES = {
    "MANAGER+WORKER": ["MANAGER", "WORKER"],
    "WORKER":         ["WORKER"],
    "MANAGER":        ["MANAGER"],
    # Release node (helpers/releasenode.py): deploys/starts/stops release bundles only. Neither worker nor manager, so the
    # scheduler never hands it an item. Not a full node.
    "RELEASE":        ["RELEASE"],
}


def detect_role():
    """Default role: Windows hosts are WORKER only; TESTRUNNER_MANAGER=0/1 overrides."""
    env = os.environ.get("TESTRUNNER_MANAGER")
    if env is not None:
        manager = env.strip().lower() not in ("0", "false", "no", "")
    else:
        manager = not platform.system().lower().startswith("win")
    return "MANAGER+WORKER" if manager else "WORKER"


def normalize_role(role):
    """Canonical ROLE_TYPES key, or "" for none (back to detection)."""
    role = str(role or "").strip().upper().replace(" ", "")
    role = {"BOTH": "MANAGER+WORKER", "WORKER+MANAGER": "MANAGER+WORKER"}.get(role, role)
    if role and role not in ROLE_TYPES:
        raise ValueError(f"unknown role {role!r} (one of: {', '.join(ROLE_TYPES)})")
    return role


def _clean_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    roles = {}
    for h, r in (raw.get("roles") or {}).items():
        try:
            r = normalize_role(r)
        except ValueError:
            continue
        if r:
            roles[str(h)] = r
    slots = {}
    for h, n in (raw.get("slots") or {}).items():
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if 1 < n <= MAX_SLOTS:
            slots[str(h)] = n
    return {"roles": roles,
            "ntp": {str(h): True for h, on in (raw.get("ntp") or {}).items() if on},
            "preferred_manager": str(raw.get("preferred_manager") or "").strip() or None,
            "slots": slots,
            "native_only": {str(h): True for h, on in (raw.get("native_only") or {}).items() if on},
            "process_check": (raw.get("process_check") if raw.get("process_check") in PROCESS_CHECK_MODES
                              else PROCESS_CHECK_DEFAULT)}


# Testrun process cleanup check, global (helpers/proccheck.py): off | diff (store the diff) | warn (diff + WARN record
# in the run) | task (diff + WARN + a review note on the test's container). Written straight to SETTINGS_FILE.
PROCESS_CHECK_MODES = ("off", "diff", "warn", "task")
PROCESS_CHECK_DEFAULT = "diff"


MAX_SLOTS = 32

# Flags every Linux-like host provides; a testlist asking only for these is not native to any one host.
GENERIC_FLAGS = {"LINUX_VIRT"}


def native_only_on(host=None, settings=None):
    """True when `host`, default this one, takes only runs native to it."""
    return _key_in(host or hostname(), (settings or load_settings()).get("native_only") or {}) is not None


def native_fit(host_flags, flag=None, build_platform=None, archs=None, platform=None):
    """A run is native to a host when it asks for something only hosts of that kind give: its testlist's host_flag
    is one of the host's flags other than GENERIC_FLAGS, its A/B build is for the host's platform when that is not
    linux, or its preset limits it to the host's arch type when that is not a Linux one."""
    have = set(host_flags or [])
    if flag and flag in have and flag not in GENERIC_FLAGS:
        return True
    if build_platform and build_platform not in ("any", "linux") and build_platform == platform:
        return True
    arch = arch_of(have)
    return bool(archs) and arch in archs and arch not in ("LINUX_PHY", "LINUX_VIRT", None)


def set_native_only(host, on):
    """Turn `host`'s native-only role on or off. Takes effect on the next plan, no idle wait; items already queued
    there stay. A pending role request gets the same value so applying it keeps it."""
    host = str(host or "").strip()
    if not host:
        raise ValueError("hostname is required")
    on = bool(on)
    for path, load in ((SETTINGS_FILE, load_settings), (SETTINGS_REQUEST_FILE, None)):
        if load is None:
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
        else:
            raw = load(fresh=True)
        nat = dict(raw.get("native_only") or {})
        nat.pop(_key_in(host, nat), None)
        if on:
            nat[host] = True
        raw["native_only"] = nat
        if load is None:
            shared_write_json(path, raw)
        else:
            save_settings(raw)
    return on


def host_slots(host=None, settings=None):
    """Runs `host`, default this one, takes at once: its slots entry, else 1."""
    slots = (settings or load_settings())["slots"]
    k = _key_in(host or hostname(), slots)
    return slots[k] if k else 1


def set_slots(host, n):
    """Set `host`'s run slots, 1..MAX_SLOTS; 1 removes the entry. Takes effect on the next cluster tick, no idle wait:
    fewer slots only stop new runs from starting. A pending role request gets the same value so applying it keeps it."""
    host = str(host or "").strip()
    if not host:
        raise ValueError("hostname is required")
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise ValueError(f"slots must be an integer 1..{MAX_SLOTS}")
    if not 1 <= n <= MAX_SLOTS:
        raise ValueError(f"slots must be 1..{MAX_SLOTS}")
    for path, load in ((SETTINGS_FILE, load_settings), (SETTINGS_REQUEST_FILE, None)):
        if load is None:
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
        else:
            raw = load(fresh=True)
        slots = dict(raw.get("slots") or {})
        slots.pop(_key_in(host, slots), None)
        if n > 1:
            slots[host] = n
        raw["slots"] = slots
        if load is None:
            shared_write_json(path, raw)
        else:
            save_settings(raw)
    return n


def set_process_check(mode):
    """Set the global testrun process cleanup check mode; takes effect on the next run that starts on each host.
    A pending settings request gets the same value so applying it keeps it."""
    mode = str(mode or "").strip().lower()
    if mode not in PROCESS_CHECK_MODES:
        raise ValueError(f"process_check is one of {', '.join(PROCESS_CHECK_MODES)}")
    for path, load in ((SETTINGS_FILE, load_settings), (SETTINGS_REQUEST_FILE, None)):
        if load is None:
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
        else:
            raw = load(fresh=True)
        raw["process_check"] = mode
        if load is None:
            shared_write_json(path, raw)
        else:
            save_settings(raw)
    return mode


_last_good_settings = None


def load_settings(fresh=False):
    """Settings in effect: {"roles": {host: role}, "ntp": {host: True}, "preferred_manager": host | None, "slots": {host: n},
    "native_only": {host: True}, "process_check": PROCESS_CHECK_MODES item}.
    The manager's pushed copy while linked, else the shared file; fresh=True always reads the file, for read-modify-write."""
    global _last_good_settings
    if not fresh:
        pushed = _pushed_copy("settings")
        if pushed is not None:
            return _clean_settings(pushed)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return _clean_settings({})
    except (OSError, ValueError):
        return _clean_settings(_last_good_settings or {})
    _last_good_settings = raw
    return _clean_settings(raw)


def load_settings_request():
    """Pending settings request awaiting an idle cluster (plus "rev", "requested_at", "requested_by"), or None."""
    try:
        with open(SETTINGS_REQUEST_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {**_clean_settings(raw), **{k: raw.get(k) for k in ("rev", "requested_at", "requested_by")}}


def wanted_settings():
    """What the settings will be once any pending request applies."""
    return _clean_settings(load_settings_request() or load_settings())


def _key_in(host, mapping):
    """mapping's key for `host`, matched the way worker names are filed."""
    key = _host_key(host)
    for k in mapping:
        if _host_key(k) == key:
            return k
    return None


def request_settings(change, by=None):
    """Fold one change into the pending request: {"host", "role"} | {"host", "ntp"} | {"preferred_manager"}.
    A request equal to what's in effect is dropped. Returns the request or None.
    """
    import time
    import uuid
    want = wanted_settings()
    host = str(change.get("host") or "").strip()
    if "role" in change:
        if not host:
            raise ValueError("hostname is required")
        role = normalize_role(change["role"])
        want["roles"].pop(_key_in(host, want["roles"]), None)
        if role:
            want["roles"][host] = role
    if "ntp" in change:
        if not host:
            raise ValueError("hostname is required")
        want["ntp"].pop(_key_in(host, want["ntp"]), None)
        if change["ntp"]:
            want["ntp"][host] = True
    if "preferred_manager" in change:
        want["preferred_manager"] = str(change["preferred_manager"] or "").strip() or None
    active = load_settings(fresh=True)
    for h, field, before, after in _settings_diff(wanted_settings(), want):
        if after == push_value(h, field, active):
            log_push(h, field, after, "cancelled", f"set back to {push_label(after)} before {push_label(before)} applied")
        else:
            log_push(h, field, after, "requested")
    if want == active:
        try:
            os.remove(SETTINGS_REQUEST_FILE)
        except OSError:
            pass
        return None
    req = {**want, "rev": uuid.uuid4().hex[:8], "requested_at": time.time(),
           "requested_by": by or hostname()}
    shared_write_json(SETTINGS_REQUEST_FILE, req)
    return req


def save_settings(settings):
    new = _clean_settings(settings)
    old = load_settings(fresh=True)
    shared_write_json(SETTINGS_FILE, new)
    for host, field, _, value in _settings_diff(old, new):
        log_push(host, field, value, "set")


def push_value(host, field, settings):
    """`host`'s mapped value of one PUSH_FIELDS setting: role "" means auto."""
    m = settings[{"role": "roles"}.get(field, field)]
    v = m.get(_key_in(host, m))
    return {"role": v or "", "slots": v or 1}.get(field, bool(v))


def push_label(v):
    """A PUSH_FIELDS value as the Instances page words it."""
    if isinstance(v, bool):
        return "on" if v else "off"
    return str(v) if v != "" else "auto"


def _settings_diff(old, new):
    """(host, field, old value, new value) for each host setting that differs."""
    out = []
    for field in PUSH_FIELDS:
        key = {"role": "roles"}.get(field, field)
        hosts = {_host_key(h): h for h in list(old[key]) + list(new[key])}
        for h in hosts.values():
            a, b = push_value(h, field, old), push_value(h, field, new)
            if a != b:
                out.append((h, field, a, b))
    return out


def load_push_log():
    try:
        with open(SETTINGS_LOG_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def push_entry(host, field, log=None):
    log = load_push_log() if log is None else log
    return (log.get(_key_in(host, log)) or {}).get(field)


def log_push(host, field, value, state, detail=""):
    """Record the newest change to one host setting; the Instances page shows it as applied/pending/cancelled/error."""
    log = load_push_log()
    k = _key_in(host, log) or host
    log.setdefault(k, {})[field] = {"value": value, "state": state, "at": time.time(), "detail": detail}
    shared_write_json(SETTINGS_LOG_FILE, log)


def role_of(host=None, settings=None):
    """Host's role: mapped one, else (this host) detect_role(), else None."""
    roles = (settings or load_settings())["roles"]
    k = _key_in(host or hostname(), roles)
    if k:
        return roles[k]
    return detect_role() if host is None or _host_key(host) == _host_key(hostname()) else None


def host_roles():
    return list(ROLE_TYPES[role_of()])


def is_worker():
    return "WORKER" in host_roles()


def is_manager_capable():
    return "MANAGER" in host_roles()


def ntp_on(host=None, settings=None):
    return _key_in(host or hostname(), (settings or load_settings())["ntp"]) is not None


def is_preferred_manager(host, settings=None):
    pm = (settings or load_settings())["preferred_manager"]
    return bool(pm) and _host_key(pm) == _host_key(host)
