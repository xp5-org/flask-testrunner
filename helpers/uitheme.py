"""Global UI theme: font, light/dark mode, color profile and header colors, stored in cluster/ui_theme.json."""
import json
import os
import re

import hostflags

THEME_FILE = os.path.join(hostflags.CLUSTER_DIR, "ui_theme.json")

# light = the original style.css / navbar look
LIGHT = {
    "bg": "#f4f4f4", "text": "#333333", "surface": "#ffffff", "surface2": "#f8f9fa",
    "border": "#dddddd", "border_soft": "#eeeeee", "th_text": "#666666",
    "link": "#007bff", "button": "#007bff", "button_hover": "#0056b3", "button_text": "#ffffff",
    "header": "#007bff", "header_border": "#cccccc", "nav_button": "#28a745", "nav_button_text": "#ffffff",
    "code_bg": "#1e1e1e", "code_text": "#d4d4d4", "input_bg": "#ffffff",
    "ok_bg": "#d4edda", "ok_text": "#155724", "bad_bg": "#f8d7da", "bad_text": "#721c24",
    "warn_bg": "#ffe0b2", "warn_text": "#7a4a00", "gray_bg": "#e2e3e5", "gray_text": "#383d41",
    # status and accent colors for text and borders on the page background, plus dim text
    "danger": "#b02a1a", "success": "#1a7f37", "warning": "#b9670a", "info": "#1a5fd4", "accent": "#7b3fa0",
    "muted": "#888888", "info_bg": "#e7f3ff", "accent_bg": "#f3edff",
}

DARK = {
    "bg": "#000000", "surface": "#0d0d0d", "surface2": "#161616",
    "border": "#333333", "border_soft": "#262626",
    "button": "#1f4f8a", "button_hover": "#2a65ad", "button_text": "#ffffff",
    "header": "#1a1a1a", "header_border": "#333333", "nav_button": "#2e6b38", "nav_button_text": "#ffffff",
    "code_bg": "#0a0a0a", "input_bg": "#111111",
    "ok_bg": "#12351c", "ok_text": "#7ee08f", "bad_bg": "#3d1418", "bad_text": "#ff8a94",
    "warn_bg": "#3d2a0a", "warn_text": "#ffc266", "gray_bg": "#262626", "gray_text": "#bbbbbb",
    "danger": "#ff6b5e", "success": "#5fd47a", "warning": "#ffb347", "info": "#6cb6ff", "accent": "#c89bf0",
    "info_bg": "#0f2238", "accent_bg": "#24163a",
}

# dark mode text color profiles: text, dim text for table headers, link
PROFILES = {
    "white":  {"label": "White",  "text": "#e8e8e8", "th_text": "#9a9a9a", "link": "#6cb6ff"},
    "orange": {"label": "Orange", "text": "#ff9e2c", "th_text": "#b36f1f", "link": "#ffc266"},
    "amber":  {"label": "Amber",  "text": "#ffb000", "th_text": "#b37b00", "link": "#ffd666"},
    "green":  {"label": "Green",  "text": "#33ff66", "th_text": "#22a344", "link": "#99ffb3"},
    "cyan":   {"label": "Cyan",   "text": "#4de1ff", "th_text": "#3196ab", "link": "#a6f0ff"},
}

FONTS = {
    "sans-serif": "sans-serif",
    "system-ui": "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif",
    "serif": "Georgia, 'Times New Roman', serif",
    "monospace": "ui-monospace, 'DejaVu Sans Mono', Consolas, monospace",
}

DEFAULTS = {
    "mode": "light",          # light | dark
    "profile": "white",       # PROFILES key or "custom", dark mode text color
    "text_custom": "",        # #rrggbb, profile "custom"
    "font": "sans-serif",     # FONTS key or "custom"
    "font_custom": "",        # CSS font-family, font "custom"
    "font_size": "",          # px, "" = browser default
    "header_bg": "",          # #rrggbb, "" = mode default
    "nav_button_bg": "",      # #rrggbb, "" = mode default
    "nav_button_text": "",    # #rrggbb, "" = mode default
}

# dark mode only: elements that light mode leaves to browser defaults
DARK_RULES = """a { color: var(--link); }
#nav a { color: var(--nav-button-text); }
input, select, textarea { background: var(--input-bg); color: var(--text); border: 1px solid var(--border); }
pre, code { color: var(--code-text); }"""

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_FONT_OK = re.compile(r"^[\w\s,'\"-]{1,200}$")


def load():
    """Saved theme merged over DEFAULTS; a missing or broken file gives DEFAULTS."""
    theme = dict(DEFAULTS)
    try:
        with open(THEME_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            theme.update({k: v for k, v in saved.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return theme


def validate(data):
    """Clean theme dict from request data, or raise ValueError naming the bad field."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    theme = load()
    for key, val in data.items():
        if key not in DEFAULTS:
            raise ValueError(f"unknown field {key!r}")
        val = "" if val is None else str(val).strip()
        if key == "mode" and val not in ("light", "dark"):
            raise ValueError("mode must be light or dark")
        if key == "profile" and val not in PROFILES and val != "custom":
            raise ValueError(f"profile must be one of {sorted(PROFILES) + ['custom']}")
        if key == "font" and val not in FONTS and val != "custom":
            raise ValueError(f"font must be one of {sorted(FONTS) + ['custom']}")
        if key in ("text_custom", "header_bg", "nav_button_bg", "nav_button_text") and val and not _HEX.match(val):
            raise ValueError(f"{key} must be #rrggbb or empty")
        if key == "font_custom" and val and not _FONT_OK.match(val):
            raise ValueError("font_custom may hold letters, digits, spaces, commas, quotes and dashes")
        if key == "font_size" and val:
            if not val.isdigit() or not 8 <= int(val) <= 32:
                raise ValueError("font_size must be 8..32 px or empty")
        theme[key] = val
    return theme


def save(data):
    theme = validate(data)
    hostflags.shared_write_json(THEME_FILE, theme)
    return theme


def colors(theme):
    """Resolved color table for a theme."""
    if theme.get("mode") == "dark":
        c = dict(LIGHT, **DARK)
        prof = PROFILES.get(theme.get("profile"))
        if prof:
            c.update(text=prof["text"], th_text=prof["th_text"], link=prof["link"])
        else:
            text = theme.get("text_custom") or PROFILES["white"]["text"]
            c.update(text=text, th_text=text, link=text)
        c["code_text"] = c["text"]
        c["muted"] = c["th_text"]
    else:
        c = dict(LIGHT)
    if theme.get("header_bg"):
        c["header"] = theme["header_bg"]
    if theme.get("nav_button_bg"):
        c["nav_button"] = theme["nav_button_bg"]
    if theme.get("nav_button_text"):
        c["nav_button_text"] = theme["nav_button_text"]
    return c


def css_vars(theme=None):
    """:root custom properties for base.html; every page's CSS reads these."""
    theme = theme or load()
    c = colors(theme)
    font = FONTS.get(theme.get("font")) or theme.get("font_custom") or FONTS["sans-serif"]
    lines = [f"--{k.replace('_', '-')}: {v};" for k, v in c.items()]
    lines.append(f"--font: {font};")
    if theme.get("font_size"):
        lines.append(f"--font-size: {theme['font_size']}px;")
    lines.append(f"color-scheme: {'dark' if theme.get('mode') == 'dark' else 'light'};")
    css = ":root {\n  " + "\n  ".join(lines) + "\n}"
    if theme.get("mode") == "dark":
        css += "\n" + DARK_RULES
    return css


def options():
    """Choices for the settings form."""
    return {
        "modes": ["light", "dark"],
        "profiles": {k: {"label": v["label"], "text": v["text"]} for k, v in PROFILES.items()},
        "fonts": FONTS,
        "defaults": DEFAULTS,
        "light": LIGHT,
        "dark": DARK,
    }
