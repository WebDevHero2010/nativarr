"""What kind of picture a file has, so the encode can suit it.

- Modern digital animation (flat colours, clean lines) compresses far better than film, so it gets a smaller
  file with x265's animation tuning.
- Classic 2D animation (cel, shot on film: older anime and cartoons) has film grain over the drawings. The
  animation tuning would smear that grain, so it gets x265's grain tuning at the quality as set.
  Animation is found from the library's setting, Plex's genres (Animation, Anime), or the library's or
  folders' names (Anime, Cartoons, Animated...); classic or digital from the library's setting, else the
  year (Plex's, or the one in the name): before 2000, roughly when studios moved to digital ink and paint.
- Live action keeps the quality setting as it is: film grain, water and skin need the bits.
- 3D: side-by-side and over-under files are ordinary pictures with two views in them, so they convert fine
  as long as the shape and the 3D flag are kept. 3D Blu-ray rips (MVC) carry the second view in a way HEVC
  can't hold, so converting would quietly make them 2D: those are left alone.
The clip test still checks every result, whatever the type."""
from __future__ import annotations

import os
import re
from typing import Any

from . import config

ANIMATION_GENRES = {"animation", "anime", "animated", "cartoon", "cartoons"}
ANIMATION_WORDS = re.compile(r"\b(anime|animated|animation|cartoons?)\b", re.I)
THREE_D_NAME = re.compile(r"(?<![A-Za-z0-9])(3D|H?SBS|H?OU|HSBS|Half[-. ]?SBS|Half[-. ]?OU|TAB|MVC)(?![A-Za-z0-9])")
THREE_D_LABELS = {"sbs": "3D side by side", "ou": "3D over-under", "mvc": "3D Blu-ray (MVC)",
                  "rows": "3D (row interleaved)", "cols": "3D (column interleaved)",
                  "checkerboard": "3D (checkerboard)", "3d": "3D"}


def plex_meta(path: str) -> dict[str, Any] | None:
    """Plex's entry for a file, if Plex is set up and its list is already loaded (never waits for Plex)."""
    from . import plex
    try:
        if not plex.configured():
            return None
        return plex.metadata_by_path(wait=False).get(path)
    except Exception:  # Plex not loaded yet, or not reachable: go by the names instead
        return None


def _library(path: str, s: config.Settings) -> config.Library | None:
    best = None
    for lib in s.libraries:
        root = lib.path.rstrip("/\\")
        if path == root or path.startswith(root + "/") or path.startswith(root + "\\"):
            if best is None or len(root) > len(best.path):
                best = lib
    return best


def classify(path: str, info: dict[str, Any], s: config.Settings | None = None,
             meta: dict[str, Any] | None = None, override: str | None = None) -> dict[str, Any]:
    """{'kind': 'animation_classic'|'animation_digital'|'live'|'unknown', 'why': ..., 'era': ...,
    'three_d': None|'sbs'|'ou'|'mvc'|..., 'why_3d': ...}"""
    s = s or config.load()
    meta = meta if meta is not None else plex_meta(path)
    lib = _library(path, s)
    kind, why = "unknown", "nothing says what it is"
    genres = [g for g in (meta or {}).get("genres") or [] if g]
    if override in ("animation_classic", "animation_digital", "live"):
        kind, why = override, "set for this file"
    elif lib and lib.content != "auto":
        kind, why = lib.content, f"the library {os.path.basename(lib.path.rstrip('/'))} is set to "
        why += {"animation": "animation", "animation_classic": "classic animation",
                "animation_digital": "digital animation", "live": "live action"}[kind]
    elif genres:
        found = [g for g in genres if g.lower() in ANIMATION_GENRES]
        if found:
            kind, why = "animation", f"Plex genre: {found[0]}"
        else:
            kind, why = "live", "Plex genres: " + ", ".join(genres[:3])
    else:
        rel = path[len(lib.path):] if lib else path
        m = ANIMATION_WORDS.search(os.path.basename((lib.path if lib else "").rstrip("/\\"))) or ANIMATION_WORDS.search(rel)
        if m:
            kind, why = "animation", f"the name says so ({m.group(1)})"
    era = ""
    if kind == "animation":  # classic or digital: by the year
        year = (meta or {}).get("year")
        source = "Plex"
        if not year:
            ym = re.search(r"[\(\[ ._-]((?:19|20)\d\d)[\)\] ._-]", os.path.basename(os.path.dirname(path)) + " "
                           + os.path.basename(path))
            year, source = (int(ym.group(1)), "the name") if ym else (None, "")
        if year:
            classic = int(year) < s.classic_animation_before
            kind = "animation_classic" if classic else "animation_digital"
            era = f"{year} ({source})"
            why += f", from {year}: " + ("classic, before digital ink and paint" if classic else "made digitally")
        else:
            kind = "animation_digital"
            why += ", year unknown: treated as digital"

    v = (info.get("video") or [{}])[0]
    three_d, why_3d = v.get("stereo"), ""
    if three_d:
        why_3d = "the file is flagged as 3D"
    elif len([x for x in info.get("video") or [] if x.get("codec") == "h264"]) > 1 and THREE_D_NAME.search(path):
        three_d, why_3d = "mvc", "a second video view and 3D in the name"
    else:
        tags = [m.group(1) for m in THREE_D_NAME.finditer(os.path.basename(path))]
        if tags:
            norm = [t.upper().replace(".", "").replace("-", "").replace(" ", "") for t in tags]
            three_d = ("mvc" if "MVC" in norm else "ou" if any("OU" in t or t == "TAB" for t in norm)
                       else "sbs" if any("SBS" in t for t in norm) else "3d")
            why_3d = "the name says " + " ".join(tags)
    return {"kind": kind, "why": why, "era": era, "three_d": three_d, "why_3d": why_3d,
            "label": {"animation_classic": "Classic animation", "animation_digital": "Digital animation",
                      "live": "Live action"}.get(kind, "Not sure")
            + (f" · {THREE_D_LABELS.get(three_d, '3D')}" if three_d else "")}


def for_file(path: str, info: dict[str, Any], s: config.Settings | None = None) -> dict[str, Any]:
    """classify(), with the file's own override from the Library page, if it has one."""
    from . import db
    row = db.one("SELECT content FROM files WHERE path=?", (path,))
    return classify(path, info, s, override=(row or {}).get("content"))


def blocks_conversion(c: dict[str, Any]) -> str | None:
    """Why a file mustn't be converted, or None."""
    if c.get("three_d") == "mvc":
        return ("This is a 3D Blu-ray rip (MVC): its second view can't be kept in HEVC, so converting would quietly "
                "make it 2D. It's left as it is (" + (c.get("why_3d") or "3D") + ").")
    if c.get("three_d") == "3d" and "name" in (c.get("why_3d") or ""):
        return None  # a "3D" in the name alone could be anything; the picture itself is converted as is
    return None


def adjust(c: dict[str, Any], s: config.Settings) -> dict[str, Any]:
    """The encode settings for this kind of picture: {'quality', 'tune', 'note'}."""
    q, tune, note = s.quality, None, ""
    if s.content_aware and c.get("kind") == "animation_digital":
        q = s.quality + max(0, int(s.animation_quality_offset or 0))
        tune = "animation"
        note = (f"Digital animation ({c['why']}): starting at quality {q} instead of {s.quality}, with x265's "
                "animation tuning where the encoder has it")
    elif s.content_aware and c.get("kind") == "animation_classic":
        tune = "grain"
        note = (f"Classic animation ({c['why']}): quality {q} as set, with x265's grain tuning where the encoder "
                "has it, so the film grain over the drawings isn't smeared")
    elif s.content_aware and c.get("kind") == "live":
        note = f"Live action ({c['why']}): quality {q}, as set"
    if c.get("three_d") and c.get("three_d") != "mvc":
        note += ("; " if note else "") + (f"{THREE_D_LABELS.get(c['three_d'], '3D')} ({c['why_3d']}): the picture "
                                          "keeps its exact shape and its 3D flag")
    return {"quality": q, "tune": tune, "note": note}
