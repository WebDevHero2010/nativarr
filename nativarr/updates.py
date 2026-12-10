"""Check GitHub for a newer version, a few times a day. Reads one small public file; sends nothing about you."""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import httpx

from . import __version__, config

log = logging.getLogger("nativarr.updates")

REPO = os.environ.get("NATIVARR_UPDATE_REPO", "WebDevHero2010/nativarr")
CHECK_EVERY = 6 * 3600
state: dict[str, Any] = {"current": __version__, "latest": None, "available": False, "checked_at": None,
                         "error": None, "url": f"https://github.com/{REPO}"}


def _parse(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", v)[:3])


def newer(latest: str, current: str = __version__) -> bool:
    try:
        return _parse(latest) > _parse(current)
    except ValueError:
        return False


def check() -> dict[str, Any]:
    url = f"https://raw.githubusercontent.com/{REPO}/main/nativarr/__init__.py"
    try:
        r = httpx.get(url, timeout=10, follow_redirects=True)
        r.raise_for_status()
        m = re.search(r'__version__\s*=\s*"([^"]+)"', r.text)
        if not m:
            raise ValueError("version not found")
        state.update(latest=m.group(1), available=newer(m.group(1)), checked_at=time.time(), error=None)
    except (httpx.HTTPError, ValueError) as e:
        state.update(checked_at=time.time(), error=str(e))
        log.debug("Update check failed: %s", e)
    return state


def loop() -> None:
    time.sleep(60)  # let the app start first
    while True:
        if config.load().check_for_updates:
            check()
        else:
            state.update(available=False)
        time.sleep(CHECK_EVERY)
