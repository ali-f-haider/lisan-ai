"""Which design the short-dub page (/app) shows: the old one or the new one (1.113.0).

The new design has 4 steps (Upload, Text, Voices, Result) instead of 9, keeps every button and setting of the old page under
"More options", a Tools menu, a ⋯ menu on each line or ⚙, and moves the notes behind small (?) buttons. It is drawn by
short_new.js / short_new.css on top of the same page (index.html + app.js), so both designs run the same code and the same
prices. The admin switch lives in DATA_DIR/short_design/settings.json (no database change); it is off (old design) until the
admin switches it on. The admin can look at either design at any time with /app?design=new or /app?design=old.
"""
import json
import threading
from pathlib import Path

from config import DATA_DIR

_FOLDER = Path(DATA_DIR) / "short_design"
_FILE = _FOLDER / "settings.json"
_lock = threading.Lock()

CSS_TAG = '<link rel="stylesheet" href="/short_new.css">'
JS_TAG = '<script src="/short_new.js" defer></script>'


def settings():
    """{"new": bool}. The old design until the admin switches the new one on."""
    try:
        d = json.loads(_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    return {"new": bool(d.get("new", False))}


def set_settings(new):
    with _lock:
        _FOLDER.mkdir(parents=True, exist_ok=True)
        st = {"new": bool(new)}
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st), encoding="utf-8")
        tmp.replace(_FILE)
        return st


def use_new(design=""):
    """What this page load shows: ?design=new / ?design=old wins, otherwise the admin switch."""
    d = str(design or "").strip().lower()
    if d == "new":
        return True
    if d == "old":
        return False
    return settings()["new"]


def apply(html, new):
    """The page with the new design's files added (or unchanged for the old design)."""
    if not new or 'href="/short_new.css"' in html:
        return html
    html = html.replace("<html>", '<html class="sd-new">', 1)
    html = html.replace("</head>", CSS_TAG + "\n</head>", 1)
    return html.replace("</body>", JS_TAG + "\n</body>", 1)
