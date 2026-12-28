"""MKVToolNix (mkvmerge), the reference tool for Matroska files, for what ffmpeg can't do.

ffmpeg must recognise a track's format to copy it. Newer formats it doesn't know yet, such as WebVTT subtitles
muxed the modern way (S_TEXT/WEBVTT, common in streaming releases: Lazarus), make ffmpeg refuse to write the
file at all ("Subtitle codec 0 is not supported"). mkvmerge copies any track as it is. Nativarr uses it only
for files that need it, and to name tracks ffprobe calls "unknown"."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from .probe import NO_WINDOW

MKVMERGE = os.environ.get("NATIVARR_MKVMERGE") or shutil.which("mkvmerge") or ""
# Matroska codec IDs ffmpeg may not know, and the names Nativarr (and the device profiles) use for them.
CODEC_NAMES = {"S_TEXT/WEBVTT": "webvtt", "D_WEBVTT/SUBTITLES": "webvtt", "S_HDMV/TEXTST": "hdmv_text_subtitle",
               "S_KATE": "kate", "S_TEXT/USF": "usf", "S_VOBSUB": "dvd_subtitle", "S_DVBSUB": "dvb_subtitle"}
# ffmpeg's names for the MKV 3D flag, and mkvmerge's numbers for them.
STEREO_NUMBERS = {"mono": 0, "left_right": 1, "bottom_top": 2, "top_bottom": 3, "checkerboard_rl": 4,
                  "checkerboard_lr": 5, "row_interleaved_rl": 6, "row_interleaved_lr": 7, "col_interleaved_rl": 8,
                  "col_interleaved_lr": 9, "anaglyph_cyan_red": 10, "right_left": 11, "anaglyph_green_magenta": 12,
                  "block_lr": 13, "block_rl": 14}
UNKNOWN = (None, "", "unknown", "none")


def available() -> bool:
    return bool(MKVMERGE) and os.path.exists(MKVMERGE)


def is_mkv(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in (".mkv", ".mka", ".mk3d", ".webm")


def identify(path: str) -> list[dict[str, Any]]:
    """mkvmerge's list of the file's tracks: [{'id', 'type', 'codec_id', 'codec'}]. Empty if it can't tell."""
    if not available():
        return []
    try:
        r = subprocess.run([MKVMERGE, "-J", path], capture_output=True, text=True, errors="replace", timeout=120,
                           creationflags=NO_WINDOW)
        data = json.loads(r.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    out = []
    for t in data.get("tracks") or []:
        props = t.get("properties") or {}
        out.append({"id": t.get("id"), "type": t.get("type"), "codec_id": props.get("codec_id") or "",
                    "codec": t.get("codec") or ""})
    return out


def name_unknown_tracks(path: str, info: dict[str, Any]) -> dict[str, Any]:
    """Fill in the formats ffprobe couldn't name, from mkvmerge. Marks them unknown_to_ffmpeg, and the file
    needs_mkvmerge, so its tracks are put back with mkvmerge rather than ffmpeg."""
    kinds = {"audio": "audio", "subtitles": "subtitles"}
    if not is_mkv(path) or not any(s.get("codec") in UNKNOWN for k in kinds.values() for s in info.get(k) or []):
        return info
    tracks = identify(path)
    for kind, mtype in (("audio", "audio"), ("subtitles", "subtitles")):
        mine = [t for t in tracks if t["type"] == mtype]
        for s, t in zip(info.get(kind) or [], mine):
            if s.get("codec") in UNKNOWN:
                s["codec"] = CODEC_NAMES.get(t["codec_id"], (t["codec"] or t["codec_id"] or "unknown").lower())
                s["codec_id"] = t["codec_id"]
                s["unknown_to_ffmpeg"] = True
                info["needs_mkvmerge"] = True
        if not tracks:  # mkvmerge isn't here: still mark the file, so the right error can be given
            for s in info.get(kind) or []:
                if s.get("codec") in UNKNOWN:
                    s["unknown_to_ffmpeg"] = True
                    info["needs_mkvmerge"] = True
    return info


def needs_mkvmerge(info: dict[str, Any]) -> bool:
    return bool(info.get("needs_mkvmerge"))


def remux_command(video: str, src: str, dst: str, stereo_mode: str | None = None,
                  language: str | None = None) -> list[str]:
    """The new video (first track of `video`) with everything else from the original: audio, subtitles, fonts,
    chapters and tags, all copied as they are, in their order, with their names, languages and flags."""
    cmd = [MKVMERGE, "-q", "-o", dst]
    if stereo_mode in STEREO_NUMBERS:
        cmd += ["--stereo-mode", f"0:{STEREO_NUMBERS[stereo_mode]}"]
    if language and language != "und":
        cmd += ["--language", f"0:{language}"]
    cmd += ["--no-audio", "--no-subtitles", "--no-attachments", "--no-chapters", "--no-global-tags",
            "--no-track-tags", video, "--no-video", src]
    return cmd


def remux(video: str, src: str, dst: str, stereo_mode: str | None = None, language: str | None = None) -> str:
    """Run remux_command. Returns an error, or '' if it worked (mkvmerge's warnings, exit 1, are fine)."""
    try:
        r = subprocess.run(remux_command(video, src, dst, stereo_mode, language), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=6 * 3600, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if r.returncode >= 2 or not os.path.exists(dst):
        return ((r.stdout or "") + (r.stderr or "")).strip()[-400:] or f"mkvmerge failed ({r.returncode})"
    return ""


def missing_message() -> str:
    return ("This file has tracks in a format ffmpeg doesn't know (for example WebVTT subtitles), and MKVToolNix "
            "(mkvmerge), which can copy them, isn't installed. Update the Nativarr container: the image includes it "
            "from 0.9.5 on.")
