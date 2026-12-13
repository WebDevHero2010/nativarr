"""Small poster thumbnails for the Library page, from Plex or from artwork next to the files."""
from __future__ import annotations

import hashlib
import io
import logging
import os
import threading

from PIL import Image

from . import config, db, plex

log = logging.getLogger("nativarr.posters")

WIDTH, HEIGHT = 120, 180  # 2:3, shown at 40x60 and 80x120 (sharp on high-DPI screens)
LOCAL_NAMES = ("poster", "folder", "cover", "movie", "show")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _cache_dir():
    d = config.CONFIG_DIR / "posters"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def find_local(path: str, library: str, kind: str) -> str | None:
    """Look for poster.jpg, folder.jpg, Movie-poster.jpg and similar near the video."""
    folder = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    candidates = [os.path.join(folder, f"{stem}-poster{ext}") for ext in IMAGE_EXTS]
    folders = [folder]
    if kind == "tv":
        # Season folder -> show folder (stop at the library root).
        parent = os.path.dirname(folder)
        if os.path.abspath(parent).startswith(os.path.abspath(library) + os.sep):
            folders.append(parent)
        folders.reverse()  # prefer the show poster over a season poster
    for d in folders:
        candidates += [os.path.join(d, n + ext) for n in LOCAL_NAMES for ext in IMAGE_EXTS]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _thumbnail(data: bytes) -> bytes:
    img = Image.open(io.BytesIO(data))
    img = img.convert("RGB")
    # Crop to 2:3 from the centre, then shrink.
    w, h = img.size
    target = WIDTH / HEIGHT
    if w / h > target:
        nw = int(h * target)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    elif w / h < target:
        nh = int(w / target)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    img = img.resize((WIDTH, HEIGHT), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue()


def get(file_id: int) -> bytes | None:
    f = db.one("SELECT path, library, kind FROM files WHERE id=?", (file_id,))
    if not f:
        return None

    # 1. Plex, when connected and it knows this file.
    source = None
    if plex.configured():
        try:
            meta = plex.metadata_by_path(wait=False).get(f["path"])
            if meta and meta.get("thumb"):
                source = ("plex", meta["thumb"])
        except plex.NotReady:
            if not find_local(f["path"], f["library"], f["kind"]):
                raise  # the page tries again in a moment
        except plex.PlexError:
            pass
    # 2. Artwork saved next to the files.
    if not source:
        local = find_local(f["path"], f["library"], f["kind"])
        if local:
            try:
                source = ("local", f"{local}:{os.path.getmtime(local)}")
            except OSError:
                source = None
    if not source:
        return None

    key = hashlib.sha1(f"{source[0]}|{source[1]}".encode()).hexdigest()
    cached = _cache_dir() / f"{key}.jpg"
    with _lock_for(key):
        if cached.exists():
            return cached.read_bytes()
        try:
            if source[0] == "plex":
                raw = plex.fetch_image(source[1], WIDTH * 2, HEIGHT * 2)
            else:
                with open(source[1].rsplit(":", 1)[0], "rb") as fh:
                    raw = fh.read()
            thumb = _thumbnail(raw)
        except (plex.PlexError, OSError, ValueError, Image.DecompressionBombError) as e:
            log.debug("No poster for %s: %s", f["path"], e)
            return None
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes(thumb)
        tmp.replace(cached)
        return thumb
