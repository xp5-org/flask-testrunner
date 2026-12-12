"""Where the shared /testsrc tree lives; absolute OS-native paths.
Order: $TESTSRC_ROOT, /testsrc, ../testsrc beside this app.
"""
import os

_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve():
    env = os.environ.get("TESTSRC_ROOT")
    if env:
        return os.path.abspath(env)
    if os.path.isdir("/testsrc"):
        return os.path.abspath("/testsrc")
    sib = os.path.join(os.path.dirname(_APP_DIR), "testsrc")
    return os.path.abspath(sib if os.path.isdir(sib) else "/testsrc")


TESTSRC_BASE = _resolve()
SOURCEDIR = os.path.join(TESTSRC_BASE, "sourcedir")
PYHELPERS = os.path.join(TESTSRC_BASE, "pyhelpers")
FLASKTEMPLATES = os.path.join(TESTSRC_BASE, "flasktemplates")


def is_under(path, root):
    """True if path is strictly inside root (platform/drive/case safe)."""
    try:
        ap, rt = os.path.abspath(str(path)), os.path.abspath(root)
        return ap != rt and os.path.normcase(os.path.commonpath([ap, rt])) == os.path.normcase(rt)
    except ValueError:
        return False


def under_sourcedir(path):
    return is_under(path, SOURCEDIR)
