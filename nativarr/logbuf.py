"""Recent log lines kept in memory, for the Settings page (no digging through Container Manager)."""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import Any

KEEP = 2000
_lines: deque[dict[str, Any]] = deque(maxlen=KEEP)
_lock = threading.Lock()
LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}


class Buffer(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            if record.exc_info:
                text += "\n" + logging.Formatter().formatException(record.exc_info)
            with _lock:
                _lines.append({"at": record.created, "level": record.levelname.lower(),
                               "source": record.name.replace("nativarr.", "").replace("nativarr", "app"),
                               "text": text[:4000]})
        except Exception:
            pass


def install() -> None:
    root = logging.getLogger("nativarr")
    if root.level == logging.NOTSET:  # don't depend on how (or whether) the root logger was set up
        root.setLevel(os.environ.get("NATIVARR_LOG_LEVEL", "INFO").upper())
    if not any(isinstance(h, Buffer) for h in root.handlers):
        h = Buffer(level=logging.INFO)
        root.addHandler(h)


def recent(level: str = "info", q: str = "", limit: int = 500) -> list[dict[str, Any]]:
    floor = LEVELS.get(level, 20)
    with _lock:
        items = [x for x in _lines if LEVELS.get(x["level"], 20) >= floor and (not q or q.lower() in x["text"].lower())]
    return items[-limit:][::-1]


def as_text() -> str:
    with _lock:
        items = list(_lines)
    return "\n".join(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(x['at']))} {x['level'].upper():7} "
                     f"{x['source']}: {x['text']}" for x in items) + "\n"
