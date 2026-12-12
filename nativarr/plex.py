"""Minimal Plex Media Server API client."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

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


def _get(path: str, s: config.Settings | None = None, timeout: float = 30, **params) -> dict[str, Any]:
    c, _ = _client(s)
    try:
        r = c.get(path, params=params, timeout=timeout)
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


def reanalyze_path(path: str) -> bool:
    """Re-analyze the Plex item for a local file. Returns False if Plex doesn't know the file."""
    meta = metadata_by_path().get(path) or metadata_by_path(max_age=0).get(path)
    key = (meta or {}).get("rating_key")
    if not key:
        return False
    analyze_item(str(key))
    return True


def reanalyze_later(path: str, delay: float = 30) -> None:
    """After Nativarr replaces a file: give Plex's folder refresh a head start, then re-analyze the item."""
    def run():
        time.sleep(delay)
        try:
            if reanalyze_path(path):
                log.info("Asked Plex to re-analyze %s", path)
        except PlexError as e:
            log.warning("Plex re-analyze failed for %s: %s", path, e)
    threading.Thread(target=run, daemon=True, name="plex-analyze").start()


def _guids(item: dict) -> dict[str, str]:
    ids = {}
    for g in item.get("Guid", []) or []:
        scheme, _, value = (g.get("id") or "").partition("://")
        if scheme and value:
            ids[scheme] = value
    return ids


_cache: dict[str, Any] = {"at": 0.0, "map": {}, "stats": {}, "failed_at": 0.0}
_cache_lock = threading.Lock()


def metadata_by_path(max_age: int = 600) -> dict[str, dict[str, Any]]:
    """Map local file path -> what Plex matched it to. Cached for a few minutes."""
    with _cache_lock:  # many poster requests arrive at once; build the map only once
        if time.time() - _cache["at"] < max_age and _cache["map"]:
            return _cache["map"]
        if time.time() - _cache["failed_at"] < 120:
            return _cache["map"]  # Plex failed a moment ago; don't hammer it from every poster request
        return _build_metadata()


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


def fetch_image(path: str) -> bytes:
    """Download an image (such as a poster) from Plex."""
    c, _ = _client()
    try:
        r = c.get(path)
    except httpx.HTTPError as e:
        raise PlexError(f"Can't reach Plex: {e}") from e
    finally:
        c.close()
    if r.status_code >= 400:
        raise PlexError(f"Plex returned {r.status_code}")
    return r.content


def clear_cache() -> None:
    _cache.update(at=0.0, map={})
