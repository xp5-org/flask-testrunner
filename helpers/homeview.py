"""Front page layout, global, stored in cluster/home_view.json: rows of run buttons or a checkerboard of squares."""
import json
import os

import hostflags

VIEW_FILE = os.path.join(hostflags.CLUSTER_DIR, "home_view.json")
# rows: one row per container with a button per testlist, for small setups; tiles: one small square per testlist
MODES = ("rows", "tiles")
DEFAULT = "rows"


def load():
    """The saved front page mode, DEFAULT when unset or unreadable."""
    try:
        with open(VIEW_FILE, encoding="utf-8") as f:
            mode = (json.load(f) or {}).get("mode")
    except (OSError, ValueError, AttributeError):
        return DEFAULT
    return mode if mode in MODES else DEFAULT


def save(mode):
    """Save the front page mode for every host."""
    mode = str(mode or "").strip().lower()
    if mode not in MODES:
        raise ValueError(f"mode is one of {', '.join(MODES)}")
    hostflags.shared_write_json(VIEW_FILE, {"mode": mode})
    return mode
