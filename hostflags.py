"""
hostflags.py
------------
Per-host role flags for a cluster of testrunner instances.

Some KVM/docker hosts get set aside so perf-sensitive tests have the machine
to themselves (no other run competing for CPU/cache). Rather than a central
scheduler, each instance is told its own role at container/VM start via the
HOST_FLAGS env var (comma-separated, e.g. "perf_prio") and enforces it
locally when a run is launched -- see runhelper.py's launch guard.
"""

import os

PERF_PRIO = "perf_prio"
PERF_TAG = "perf"

ENV_VAR = "HOST_FLAGS"


def get_host_flags():
    """This host's role flags, from the HOST_FLAGS env var."""
    raw = os.environ.get(ENV_VAR, "")
    return [f.strip() for f in raw.split(",") if f.strip()]


def is_perf_prio():
    return PERF_PRIO in get_host_flags()


def check_test_allowed(tags):
    """None if `tags` (a test's own tags) may run here, else a refusal reason.

    A perf_prio host only runs tests tagged "perf" -- that's the whole point
    of setting the flag, so a non-perf test landing here would just be
    competing for the machine it was supposed to be kept clear of.
    """
    if not is_perf_prio():
        return None
    if PERF_TAG in (tags or []):
        return None
    return (f"this host is flagged {PERF_PRIO!r} and only runs tests tagged "
            f"{PERF_TAG!r}")
