"""Minimal Plex Media Server API client."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable

import httpx

from . import config

log = logging.getLogger("nativarr.plex")


class PlexError(Exception):
    pass


def _client(s: config.Settings | None = None) -> tuple[httpx.Client, config.Settings]:
    s = s or config.load()
    if not s.plex_url or not s.plex_token:
        raise PlexError("Plex isn't set up yet")
    c = httpx.Client(base_url=s.plex_url.rstrip("/"), timeout=30, verify=False,
                     headers={"X-Plex-Token": s.plex_token, "Accept": "application/json",
                              "X-Plex-Product": "Nativarr", "X-Plex-Client-Identifier": "nativarr"})
    return c, s


def _get(route: str, s: config.Settings | None = None, timeout: float = 30, **params) -> dict[str, Any]:
    c, _ = _client(s)
    try:
        r = c.get(route, params=params, timeout=timeout)
    except httpx.HTTPError as e:
        raise PlexError(f"Can't reach Plex: {e}") from e
    finally:
        c.close()
    if r.status_code == 401:
        raise PlexError("Plex rejected the token")
    if r.status_code >= 400:
        raise PlexError(f"Plex returned {r.status_code}")
    return r.json().get("MediaContainer", {}) if r.content else {}


PAGE_SIZE = 1000


def _get_all(path: str, s: config.Settings, **params) -> list[dict[str, Any]]:
    """Read a large list in pages, so big libraries don't time out."""
    items: list[dict[str, Any]] = []
    start = 0
    while True:
        mc = _get(path, s, timeout=120, **params, **{"X-Plex-Container-Start": start,
                                                      "X-Plex-Container-Size": PAGE_SIZE})
        page = mc.get("Metadata", []) or []
        items.extend(page)
        total = mc.get("totalSize")
        start += len(page)
        if not page or len(page) < PAGE_SIZE or (total is not None and start >= int(total)):
            return items


def configured(s: config.Settings | None = None) -> bool:
    s = s or config.load()
    return bool(s.plex_url and s.plex_token)


def test(s: config.Settings | None = None) -> dict[str, Any]:
    mc = _get("/identity", s)
    return {"version": mc.get("version"), "machine": mc.get("machineIdentifier")}


def sections(s: config.Settings | None = None) -> list[dict[str, Any]]:
    out = []
    for d in _get("/library/sections", s).get("Directory", []):
        if d.get("type") not in ("movie", "show"):
            continue
        out.append({"key": d["key"], "title": d.get("title"), "type": "movies" if d["type"] == "movie" else "tv",
                    "locations": [loc["path"] for loc in d.get("Location", [])]})
    return out


ACTIVITY_NAMES = {
    "library.update.section": "Library scan",
    "library.update.item.metadata": "Metadata refresh",
    "library.refresh.items": "Metadata refresh",
    "media.generate.intros": "Intro detection",
    "media.generate.credits": "Credits detection",
    "media.generate.voice.activity": "Voice activity detection",
    "media.generate.bif": "Preview thumbnails",
    "media.generate.chapter.thumbs": "Chapter images",
    "media.generate.loudness": "Loudness analysis",
    "media.generate.music.analysis": "Sonic analysis",
    "media.analyze": "Media analysis",
    "library.optimize": "Database optimization",
    "library.clean.bundles": "Cleaning bundles",
    "butler.backgroundprocessing": "Scheduled maintenance",
    "provider.subscriptions.process": "Downloading",
}


def activity_name(kind: str, title: str = "") -> str:
    """A plain name for a Plex activity; Plex's own title for kinds Nativarr doesn't know."""
    return ACTIVITY_NAMES.get(kind) or title or kind.replace(".", " ").capitalize()


def activities(s: config.Settings | None = None) -> list[dict[str, Any]]:
    """Plex's background tasks right now (what its Activity menu shows), with progress."""
    out = []
    for a in _get("/activities", s, timeout=10).get("Activity", []):
        kind = a.get("type") or ""
        out.append({"id": a.get("uuid"), "type": kind, "name": activity_name(kind, a.get("title") or ""),
                    "title": a.get("title") or "", "subtitle": a.get("subtitle") or "",
                    "progress": max(0, min(100, int(a.get("progress") or 0))),
                    "section": (a.get("Context") or {}).get("librarySectionID")})
    return out


def active_streams(s: config.Settings | None = None) -> int:
    try:
        return int(_get("/status/sessions", s).get("size", 0))
    except PlexError:
        return 0


def refresh(section_key: str, path: str | None = None) -> None:
    try:
        params = {"path": path} if path else {}
        _get(f"/library/sections/{section_key}/refresh", **params)
    except PlexError as e:
        log.warning("Plex refresh failed: %s", e)


def analyze_item(rating_key: str) -> None:
    """Ask Plex to re-read a file's streams (codec, level, color). Plex decides direct play from these stored
    details, and a folder refresh doesn't always update them after a file is changed in place."""
    c, _ = _client()
    try:
        r = c.put(f"/library/metadata/{rating_key}/analyze")
    except httpx.HTTPError as e:
        raise PlexError(f"Can't reach Plex: {e}") from e
    finally:
        c.close()
    if r.status_code == 401:
        raise PlexError("Plex rejected the token")
    if r.status_code >= 400:
        raise PlexError(f"Plex returned {r.status_code}")


def item_for(path: str) -> dict[str, Any] | None:
    """What Plex knows about a local file (section, ratingKey...), or None if Plex doesn't list it."""
    meta = metadata_by_path().get(path)
    if not meta:  # maybe added to Plex recently; rebuild the list, but not more than once a minute
        meta = metadata_by_path(max_age=60).get(path)
    return meta


def section_for(path: str) -> str | None:
    """The Plex library that holds a local file or folder: from the file itself, or else from any file Plex
    lists in the same Nativarr library folder (so it works without "Import from Plex")."""
    meta = item_for(path) if os.path.splitext(path)[1] else None
    if meta and meta.get("section"):
        return str(meta["section"])
    s = config.load()
    lib = next((lb.path.rstrip("/") for lb in s.libraries if path.startswith(lb.path.rstrip("/") + "/")), None)
    if lib:
        linked = next((lb.plex_section for lb in s.libraries if lb.path.rstrip("/") == lib and lb.plex_section), None)
        if linked:
            return str(linked)
        for p, m in metadata_by_path().items():
            if p.startswith(lib + "/") and m.get("section"):
                return str(m["section"])
    return None


def refresh_folders(changes: list[tuple[str, str]]) -> int:
    """After files moved (renames, undo): have Plex rescan the old and new folders only. Returns how many
    folders Plex was asked to scan."""
    asked: set[tuple[str, str]] = set()
    for old, new in changes:
        section = section_for(old) or section_for(new)
        if not section:
            log.warning("Plex doesn't list %s, so it wasn't told about the rename", old)
            continue
        for folder in {os.path.dirname(old), os.path.dirname(new)}:
            target = (section, os.path.dirname(map_to_plex(os.path.join(folder, "x"))))
            if target not in asked:
                asked.add(target)
                refresh(*target)
    return len(asked)


def reanalyze_path(path: str) -> bool:
    """Re-analyze the Plex item for a local file. Returns False if Plex doesn't list the file."""
    key = (item_for(path) or {}).get("rating_key")
    if not key:
        return False
    analyze_item(str(key))
    return True


# Plex finishes a folder refresh in the background; analyzing twice covers a refresh that was still running.
ANALYZE_DELAYS = (30, 120)


def after_change(old_path: str, new_path: str, section: str | None = None,
                 report: Callable[[str], None] | None = None) -> None:
    """Tell Plex a file was replaced, in the background: refresh its folder, then have Plex re-read the item
    (Plex decides direct play from the stream details it stored, and a refresh alone doesn't always update
    them). Works whether or not the library was linked to a Plex library in Settings."""
    def say(text: str) -> None:
        log.info("%s: %s", new_path, text)
        if report:
            try:
                report(text)
            except Exception:  # never let reporting break the Plex steps
                log.exception("Couldn't record the Plex result")

    def run():
        try:
            meta = item_for(old_path) or (item_for(new_path) if new_path != old_path else None)
            sec = section or (meta or {}).get("section")
            if not sec:
                return say("Plex doesn't list this file (check the path mapping in Settings), so it wasn't told")
            _get(f"/library/sections/{sec}/refresh", path=os.path.dirname(map_to_plex(new_path)))
            key = (meta or {}).get("rating_key")
            if new_path != old_path or not key:
                return say("Plex was asked to rescan the folder")
            for i, delay in enumerate(ANALYZE_DELAYS):
                time.sleep(delay)
                analyze_item(str(key))
                if i == 0:
                    say("Plex was asked to re-read it")
        except PlexError as e:
            say(f"Couldn't tell Plex: {e}")
        except Exception as e:  # report anything else too, instead of failing silently in a thread
            log.exception("Telling Plex about %s failed", new_path)
            say(f"Couldn't tell Plex: {e}")
    threading.Thread(target=run, daemon=True, name="plex-after-change").start()


def map_to_plex(local_path: str) -> str:
    """The reverse of config.map_plex_path: a local path as Plex sees it."""
    s = config.load()
    for m in sorted(s.path_mappings, key=lambda m: len(m.local), reverse=True):
        local = m.local.rstrip("/")
        if local and (local_path == local or local_path.startswith(local + "/")):
            return m.plex.rstrip("/") + local_path[len(local):]
    return local_path


def _guids(item: dict) -> dict[str, str]:
    ids = {}
    for g in item.get("Guid", []) or []:
        scheme, _, value = (g.get("id") or "").partition("://")
        if scheme and value:
            ids[scheme] = value
    return ids


_cache: dict[str, Any] = {"at": 0.0, "map": {}, "stats": {}, "failed_at": 0.0}
_cache_lock = threading.Lock()


def metadata_by_path(max_age: int = 600, wait: bool = True) -> dict[str, dict[str, Any]]:
    """Map local file path -> what Plex matched it to. Cached for a few minutes.

    wait=False (posters): never wait for Plex. A stale map is returned right away and refreshed in the
    background; before the first map exists, an empty one is returned and NotReady is raised."""
    fresh = time.time() - _cache["at"] < max_age and _cache["map"]
    if fresh:
        return _cache["map"]
    if not wait:
        refresh_metadata_soon()
        if not _cache["map"]:
            raise NotReady("Still loading the list of files from Plex")
        return _cache["map"]
    with _cache_lock:  # build the map only once, even with many callers
        if time.time() - _cache["at"] < max_age and _cache["map"]:
            return _cache["map"]
        if time.time() - _cache["failed_at"] < 120:
            return _cache["map"]  # Plex failed a moment ago; don't hammer it
        return _build_metadata()


class NotReady(Exception):
    """The Plex file list is still loading; try again shortly."""


_refreshing = threading.Lock()


def refresh_metadata_soon() -> None:
    """Rebuild the Plex file list in the background (once at a time)."""
    if time.time() - _cache["failed_at"] < 120 or not _refreshing.acquire(blocking=False):
        return

    def run():
        try:
            with _cache_lock:
                _build_metadata()
        except Exception as e:
            log.warning("Refreshing the Plex file list failed: %s", e)
        finally:
            _refreshing.release()
    threading.Thread(target=run, daemon=True, name="plex-list").start()


def _build_metadata() -> dict[str, dict[str, Any]]:
    s = config.load()
    result: dict[str, dict[str, Any]] = {}
    started, errors, plex_paths = time.time(), [], []
    try:
        secs = sections(s)
    except PlexError as e:
        _cache.update(failed_at=time.time(), stats={"error": str(e)})
        raise
    for sec in secs:
        try:
            if sec["type"] == "movies":
                items = _get_all(f"/library/sections/{sec['key']}/all", s, type=1, includeGuids=1)
                for m in items:
                    meta = {"kind": "movie", "title": m.get("title"), "year": m.get("year"), "ids": _guids(m),
                            "genres": [g.get("tag") for g in m.get("Genre") or []],
                            "edition": m.get("editionTitle"), "section": sec["key"], "thumb": m.get("thumb"),
                            "rating_key": m.get("ratingKey")}
                    for media in m.get("Media", []):
                        for part in media.get("Part", []):
                            if part.get("file"):
                                plex_paths.append(part["file"])
                                result[config.map_plex_path(part["file"], s)] = meta
            else:
                shows = {sh["ratingKey"]: sh for sh in
                         _get_all(f"/library/sections/{sec['key']}/all", s, type=2, includeGuids=1)}
                eps = _get_all(f"/library/sections/{sec['key']}/all", s, type=4)
                for e in eps:
                    show = shows.get(e.get("grandparentRatingKey"), {})
                    meta = {"kind": "episode", "show": e.get("grandparentTitle"), "year": show.get("year"),
                            "genres": [g.get("tag") for g in show.get("Genre") or []],
                            "ids": _guids(show), "season": e.get("parentIndex"), "episode": e.get("index"),
                            "episode_title": e.get("title"), "section": sec["key"],
                            "thumb": show.get("thumb") or e.get("grandparentThumb"),
                            "rating_key": e.get("ratingKey")}
                    for media in e.get("Media", []):
                        for part in media.get("Part", []):
                            if not part.get("file"):
                                continue
                            plex_paths.append(part["file"])
                            local = config.map_plex_path(part["file"], s)
                            prev = result.get(local)
                            if prev and prev.get("season") == meta["season"]:
                                # One file holding two episodes (s01e01-e02).
                                lo = min(prev["episode"], meta["episode"])
                                hi = max(prev.get("episode_end") or prev["episode"], meta["episode"])
                                result[local] = {**prev, "episode": lo, "episode_end": hi,
                                                 "episode_title": prev["episode_title"] if prev["episode"] == lo
                                                 else meta["episode_title"]}
                            else:
                                result[local] = meta
        except PlexError as e:
            errors.append(f"{sec['title']}: {e}")
            log.warning("Couldn't read Plex library %s: %s", sec["title"], e)
    stats = {"sections": len(secs), "files": len(result), "errors": errors,
             "seconds": round(time.time() - started, 1), "plex_paths": plex_paths[:2000]}
    if errors and not result:
        _cache.update(failed_at=time.time(), stats=stats)
    else:
        _cache.update(at=time.time(), map=result, stats=stats, failed_at=0.0)
    return result


def match_report(local_paths: list[str], refresh: bool = False) -> dict[str, Any]:
    """How many of our files Plex knows, and a suggested path mapping when they don't line up."""
    s = config.load()
    if refresh:
        clear_cache()
    meta = metadata_by_path()
    stats = _cache.get("stats", {})
    local_set = set(local_paths)
    matched = sum(1 for p in local_set if p in meta)
    report = {"plex_files": stats.get("files", 0), "our_files": len(local_set), "matched": matched,
              "errors": stats.get("errors", []), "seconds": stats.get("seconds"), "suggestion": None,
              "example": None}
    if local_set and matched < len(local_set) * 0.5:
        report["suggestion"] = suggest_mapping(stats.get("plex_paths", []), local_paths, s)
        if stats.get("plex_paths"):
            report["example"] = {"plex": stats["plex_paths"][0], "ours": local_paths[0] if local_paths else None}
    return report


def suggest_mapping(plex_paths: list[str], local_paths: list[str], s: config.Settings) -> dict | None:
    """Find the folder prefix that turns Plex's paths into ours, by lining up files with the same name."""
    by_name: dict[str, str] = {}
    for p in local_paths:
        by_name.setdefault(p.rsplit("/", 1)[-1], p)
    votes: dict[tuple[str, str], int] = {}
    for pp in plex_paths[:500]:
        lp = by_name.get(pp.rsplit("/", 1)[-1])
        if not lp:
            continue
        a, b = pp.split("/"), lp.split("/")
        n = 0
        while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
            n += 1
        plex_prefix, local_prefix = "/".join(a[:len(a) - n]) or "/", "/".join(b[:len(b) - n]) or "/"
        if plex_prefix != local_prefix:
            votes[(plex_prefix, local_prefix)] = votes.get((plex_prefix, local_prefix), 0) + 1
    if not votes:
        return None
    (plex_prefix, local_prefix), count = max(votes.items(), key=lambda kv: kv[1])
    return {"plex": plex_prefix, "local": local_prefix, "files": count}


_image_slots = threading.Semaphore(4)  # don't hit Plex with dozens of image downloads at once


def fetch_image(path: str, width: int = 0, height: int = 0) -> bytes:
    """Download an image (such as a poster) from Plex. With a size, Plex scales it first (much smaller)."""
    if width and height and path.startswith("/"):
        try:
            return _fetch("/photo/:/transcode", width=width, height=height, minSize=1, upscale=0, url=path)
        except PlexError:
            pass  # older servers or odd images: fall back to the original
    return _fetch(path)


def _fetch(path: str, **params) -> bytes:
    c, _ = _client()
    try:
        with _image_slots:
            r = c.get(path, params=params or None)
    except httpx.HTTPError as e:
        raise PlexError(f"Can't reach Plex: {e}") from e
    finally:
        c.close()
    if r.status_code >= 400:
        raise PlexError(f"Plex returned {r.status_code}")
    return r.content


def clear_cache() -> None:
    _cache.update(at=0.0, map={})
