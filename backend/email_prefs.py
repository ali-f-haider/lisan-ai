"""Which emails about their own projects a customer wants (1.117.1).

Ali, 9 Dec 2026: someone who corrects a few lines many times gets a "corrections are ready" email every time. One switch on
the Account page turns off the two "ready" emails (a finished long dub, finished corrections). It is ON unless the person
switched it off. The "could not be finished" email is not covered: it always arrives.

Kept in DATA_DIR/email_prefs/state.json as {uid: {"ready_off": time}}. Never raises; when the file cannot be read the email
is sent (the default)."""
import json
import os
import re
import threading
import time
from pathlib import Path

from config import DATA_DIR

_UID = re.compile(r"[0-9A-Za-z-]{8,64}")
_FOLDER = Path(DATA_DIR) / "email_prefs"
_lock = threading.Lock()


def _file():
    return _FOLDER / "state.json"


def _load():
    try:
        d = json.loads(_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d):
    try:
        _FOLDER.mkdir(parents=True, exist_ok=True)
        tmp = _FOLDER / "state.json.tmp"
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _file())
        return True
    except Exception as ex:
        print(f"[email_prefs] could not save: {ex}")
        return False


def _ok(uid):
    return isinstance(uid, str) and bool(_UID.fullmatch(uid))


def wants_ready(uid):
    """True unless this person switched the "ready" emails off."""
    try:
        return not (_ok(uid) and (_load().get(uid) or {}).get("ready_off"))
    except Exception:
        return True


def set_ready(uid, on):
    """Saves the choice. True when it was saved."""
    if not _ok(uid):
        return False
    with _lock:
        d = _load()
        if on:
            if uid not in d:
                return True
            d.pop(uid, None)
        else:
            d[uid] = {"ready_off": int(time.time())}
        return _save(d)


def forget(uid):
    """The account is deleted: nothing about it stays here."""
    if _ok(uid):
        with _lock:
            d = _load()
            if d.pop(uid, None) is not None:
                _save(d)
