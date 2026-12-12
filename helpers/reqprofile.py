"""Opt-in profile of one request: add ?_profile=1 to any URL, from this host or a cluster caller.
The request runs under cProfile; the top functions by cumulative time go to PROFILE_DIR/<time>_<endpoint>.txt and
the reply carries X-Profile: <that path>. Other callers' ?_profile is ignored.
"""

import cProfile
import io
import os
import pstats
import time

PROFILE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "profiles")
TOP = 60
LOCAL = ("127.0.0.1", "::1")


def install(app):
    from flask import g, request

    @app.before_request
    def _profile_before():
        if request.args.get("_profile") != "1":
            return None
        if request.remote_addr not in LOCAL:
            import hmac
            import authz
            sec, got = authz.cluster_secret(), request.headers.get(authz.CLUSTER_HEADER) or ""
            if not sec or not hmac.compare_digest(sec, got):
                return None
        prof = cProfile.Profile()
        try:
            prof.enable()
        except ValueError:
            return None   # another request is being profiled; Python allows one profiler at a time
        g._profile, g._profile_t0 = prof, time.perf_counter()
        return None

    @app.after_request
    def _profile_after(resp):
        prof = getattr(g, "_profile", None)
        if prof is None:
            return resp
        prof.disable()
        ms = (time.perf_counter() - g._profile_t0) * 1000
        out = io.StringIO()
        st = pstats.Stats(prof, stream=out)
        st.sort_stats("cumulative").print_stats(TOP)
        st.sort_stats("tottime").print_stats(30)
        os.makedirs(PROFILE_DIR, exist_ok=True)
        name = f"{time.strftime('%Y%m%d_%H%M%S')}_{(request.endpoint or 'none').replace('.', '_')}.txt"
        path = os.path.join(PROFILE_DIR, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{request.method} {request.full_path}  {ms:.0f} ms\n\n{out.getvalue()}")
        resp.headers["X-Profile"] = path
        return resp
