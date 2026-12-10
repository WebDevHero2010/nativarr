"""Work out the Plex-standard name for a file, from Plex's own match or from the filename."""
from __future__ import annotations

import os
import re
from typing import Any

from . import config

_BAD = re.compile(r'[<>"/\\|?*\x00-\x1f]')


def clean(text: Any) -> str:
    s = str(text or "").strip()
    s = s.replace(": ", " - ").replace(":", "-")
    s = _BAD.sub("", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .")


def _tidy(title: str) -> str:
    # Release names are often all lower case ("arrival.2016.mkv").
    return title.title() if title.islower() else title


def from_filename(path: str, kind: str) -> dict[str, Any] | None:
    """Fallback when Plex isn't connected or hasn't matched the file."""
    from guessit import guessit  # imported lazily: it's slow to load

    # Use the folder name too: "Movie (2010)/movie.mkv" is common.
    rel = os.path.join(os.path.basename(os.path.dirname(path)), os.path.basename(path))
    g = guessit(rel, {"type": "episode" if kind == "tv" else "movie"})
    if kind == "tv":
        ep = g.get("episode")
        if not g.get("title") or g.get("season") is None or ep is None:
            return None
        eps = ep if isinstance(ep, list) else [ep]
        return {"kind": "episode", "show": _tidy(g["title"]), "year": g.get("year"), "season": g["season"],
                "episode": min(eps), "episode_end": max(eps) if len(eps) > 1 else None,
                "episode_title": g.get("episode_title"), "ids": {}}
    if not g.get("title") or not g.get("year"):
        return None
    edition = g.get("edition")
    if isinstance(edition, list):
        edition = " ".join(edition)
    return {"kind": "movie", "title": _tidy(g["title"]), "year": g["year"], "edition": edition, "ids": {}}


def _ids(meta: dict[str, Any], kind: str, s: config.Settings) -> str:
    if not s.include_ids_in_folders:
        return ""
    ids = meta.get("ids") or {}
    order = ("tmdb", "imdb", "tvdb") if kind == "movie" else ("tvdb", "tmdb", "imdb")
    for key in order:
        if ids.get(key):
            return f" {{{key}-{ids[key]}}}"
    return ""


def target_path(meta: dict[str, Any], library_root: str, ext: str, s: config.Settings | None = None) -> str | None:
    s = s or config.load()
    ext = ext.lower()
    if meta.get("kind") == "movie":
        if not meta.get("title") or not meta.get("year"):
            return None
        fields = {"title": clean(meta["title"]), "year": meta["year"], "ids": _ids(meta, "movie", s),
                  "edition": f" {{edition-{clean(meta['edition'])}}}" if meta.get("edition") else ""}
        folder = clean(s.movie_folder_template.format(**fields))
        name = clean(s.movie_file_template.format(**fields))
        return os.path.join(library_root, folder, name + ext)
    if meta.get("kind") == "episode":
        if not meta.get("show") or meta.get("season") is None or meta.get("episode") is None:
            return None
        season, episode = int(meta["season"]), int(meta["episode"])
        ep_title = clean(meta.get("episode_title") or "")
        # Plex adds placeholder titles like "Episode 5"; leave those out.
        if re.fullmatch(r"(episode|ep\.?)\s*\d+", ep_title, re.I):
            ep_title = ""
        fields = {"show": clean(meta["show"]), "year": meta.get("year") or "", "season": season,
                  "episode": episode, "ids": _ids(meta, "show", s),
                  "episode_title": f" - {ep_title}" if ep_title else ""}
        folder_tpl = s.tv_folder_template if meta.get("year") else s.tv_folder_template.replace(" ({year})", "")
        file_tpl = s.tv_file_template if meta.get("year") else s.tv_file_template.replace(" ({year})", "")
        folder = clean(folder_tpl.format(**fields))
        name = file_tpl.format(**fields)
        if meta.get("episode_end") and int(meta["episode_end"]) > episode:
            tag = f"e{episode:02}"
            name = name.replace(tag, f"{tag}-e{int(meta['episode_end']):02}", 1)
        season_dir = "Specials" if season == 0 else f"Season {season:02}"
        return os.path.join(library_root, folder, season_dir, clean(name) + ext)
    return None
