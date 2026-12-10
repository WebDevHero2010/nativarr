"""Make short test clips so a playback problem can be tried out on the TV without touching the original."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

from . import config, db, plex
from .converter import FFMPEG

FOLDER = "Nativarr Test Clips"
SIMPLE_AUDIO = ("ac3", "eac3", "aac", "opus", "flac", "mp3")


def clip_dir(library: str) -> str:
    return os.path.join(library, FOLDER)


def make(file_id: int, minutes: int = 10) -> dict:
    """Copy the first minutes of the video (no re-encode) with rebuilt HEVC headers, no access unit
    delimiters, one simple audio track and no subtitles."""
    f = db.one("SELECT path, library, probe FROM files WHERE id=?", (file_id,))
    if not f or not os.path.exists(f["path"]):
        return {"ok": False, "error": "File not found"}
    info = json.loads(f["probe"]) if f["probe"] else {}
    audio = info.get("audio") or []
    a_index = next((i for i, a in enumerate(audio) if a.get("codec") in SIMPLE_AUDIO), 0)
    video = (info.get("video") or [{}])[0]

    title = re.sub(r"\s*\(\d{4}\)\s*$", "", os.path.splitext(os.path.basename(f["path"]))[0])
    year = re.search(r"\((\d{4})\)", f["path"])
    name = f"{title} Nativarr Test ({year.group(1) if year else '2000'})"
    out_dir = os.path.join(clip_dir(f["library"]), name)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, name + ".mkv")

    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", f["path"], "-map", "0:v:0"]
    if audio:
        cmd += ["-map", f"0:a:{a_index}"]
    cmd += ["-c", "copy", "-t", str(minutes * 60)]
    if video.get("codec") == "hevc":
        cmd += ["-bsf:v", "hevc_metadata=aud=remove"]  # also rewrites the stored stream headers
    cmd += [out]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timed out making the clip"}
    if r.returncode != 0:
        shutil.rmtree(out_dir, ignore_errors=True)
        return {"ok": False, "error": (r.stderr or "ffmpeg failed").strip()[-300:]}

    _refresh(f["library"])
    changes = ["video copied as is (not re-encoded)"]
    if video.get("codec") == "hevc":
        changes.append("stream headers rebuilt and access unit delimiters removed")
    if audio:
        a = audio[a_index]
        changes.append(f"only the {(a.get('codec') or '?').upper()} {a.get('channels') or ''}ch audio track kept".replace(" ch", "ch"))
    changes.append("no subtitles")
    return {"ok": True, "title": name, "path": out, "changes": changes}


def delete_all(library: str) -> int:
    d = clip_dir(library)
    if not os.path.isdir(d):
        return 0
    count = sum(len(files) for _, _, files in os.walk(d))
    shutil.rmtree(d, ignore_errors=True)
    _refresh(library)
    return count


def _refresh(library: str) -> None:
    s = config.load()
    lib = next((lb for lb in s.libraries if lb.path == library), None)
    if lib and lib.plex_section and plex.configured(s):
        plex.refresh(lib.plex_section)
