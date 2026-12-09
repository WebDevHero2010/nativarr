"""Minimal Plex Media Server API client."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx

from . import config

log = logging.getLogger("directarr.plex")


class PlexError(Exception):
    pass


def _client(s: config.Settings | None = None) -> tuple[httpx.Client, config.Settings]:
    s = s or config.load()
    if not s.plex_url or not s.plex_token:
        raise PlexError("Plex isn't set up yet")
    c = httpx.Client(base_url=s.plex_url.rstrip("/"), timeout=30, verify=False,
                     headers={"X-Plex-Token": s.plex_token, "Accept": "application/json",
                              "X-Plex-Product": "Directarr", "X-Plex-Client-Identifier": "directarr"})
    return c, s


def _get(path: str, s: config.Settings | None = None, **params) -> dict[str, Any]:
    c, _ = _client(s)
    try:
        r = c.get(path, params=params)
    except httpx.HTTPError as e:
        raise PlexError(f"Can't reach Plex: {e}") from e
    finally:
        c.close()
    if r.status_code == 401:
        raise PlexError("Plex rejected the token")
    if r.status_code >= 400:
        raise PlexError(f"Plex returned {r.status_code}")
    return r.json().get("MediaContainer", {}) if r.content else {}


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


def _guids(item: dict) -> dict[str, str]:
    ids = {}
    for g in item.get("Guid", []) or []:
        scheme, _, value = (g.get("id") or "").partition("://")
        if scheme and value:
            ids[scheme] = value
    return ids


_cache: dict[str, Any] = {"at": 0.0, "map": {}}
_cache_lock = threading.Lock()


def metadata_by_path(max_age: int = 600) -> dict[str, dict[str, Any]]:
    """Map local file path -> what Plex matched it to. Cached for a few minutes."""
    with _cache_lock:  # many poster requests arrive at once; build the map only once
        if time.time() - _cache["at"] < max_age and _cache["map"]:
            return _cache["map"]
        return _build_metadata()


def _build_metadata() -> dict[str, dict[str, Any]]:
    s = config.load()
    result: dict[str, dict[str, Any]] = {}
    for sec in sections(s):
        if sec["type"] == "movies":
            items = _get(f"/library/sections/{sec['key']}/all", s, type=1, includeGuids=1).get("Metadata", [])
            for m in items:
                meta = {"kind": "movie", "title": m.get("title"), "year": m.get("year"), "ids": _guids(m),
                        "edition": m.get("editionTitle"), "section": sec["key"], "thumb": m.get("thumb")}
                for media in m.get("Media", []):
                    for part in media.get("Part", []):
                        if part.get("file"):
                            result[config.map_plex_path(part["file"], s)] = meta
        else:
            shows = {sh["ratingKey"]: sh for sh in
                     _get(f"/library/sections/{sec['key']}/all", s, type=2, includeGuids=1).get("Metadata", [])}
            eps = _get(f"/library/sections/{sec['key']}/all", s, type=4).get("Metadata", [])
            for e in eps:
                show = shows.get(e.get("grandparentRatingKey"), {})
                meta = {"kind": "episode", "show": e.get("grandparentTitle"), "year": show.get("year"),
                        "ids": _guids(show), "season": e.get("parentIndex"), "episode": e.get("index"),
                        "episode_title": e.get("title"), "section": sec["key"],
                        "thumb": show.get("thumb") or e.get("grandparentThumb")}
                for media in e.get("Media", []):
                    for part in media.get("Part", []):
                        if not part.get("file"):
                            continue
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
    _cache.update(at=time.time(), map=result)
    return result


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
