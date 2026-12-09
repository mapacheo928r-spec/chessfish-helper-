"""lightweight jsonl event log for tuning mango chess.

one json object per line, appended to `debug-log-YYYYMMDD.jsonl` next to
this file. events carry a session id so a debugging session is easy to
pick out, and a timestamp with milliseconds. this module never raises and
never blocks the caller on disk errors.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

_LOG_DIR = os.path.dirname(os.path.abspath(__file__))
_PREFIX = "debug-log-"
_LOCK = threading.Lock()
_session = None
_enabled = True


def _session_id() -> str:
    global _session
    if _session is None:
        _session = os.urandom(4).hex()
    return _session


def _path() -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    return os.path.join(_LOG_DIR, f"{_PREFIX}{stamp}.jsonl")


def set_enabled(on: bool) -> None:
    global _enabled
    _enabled = bool(on)


def enabled() -> bool:
    return _enabled


def log_path() -> str:
    return _path()


def event(name: str, **fields) -> None:
    """append one event record. `fields` are free-form json-safe values."""
    if not _enabled:
        return
    rec = {
        "t": datetime.now().isoformat(timespec="milliseconds"),
        "s": _session_id(),
        "ev": name,
    }
    rec.update(fields)
    try:
        with _LOCK:
            with open(_path(), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def prune(days: int = 14) -> None:
    """remove debug logs older than `days` days."""
    try:
        cutoff = time.time() - days * 86400
        for fn in os.listdir(_LOG_DIR):
            if not (fn.startswith(_PREFIX) and fn.endswith(".jsonl")):
                continue
            p = os.path.join(_LOG_DIR, fn)
            try:
                if os.stat(p).st_mtime < cutoff:
                    os.remove(p)
            except Exception:
                pass
    except Exception:
        pass
