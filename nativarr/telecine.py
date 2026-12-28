"""Telecined film: 24 fps film converted to 29.97 fps interlaced TV video by repeating fields in a 3:2 pattern.
NTSC DVDs of movies and cartoons, and many US TV masters, are made this way.

Deinterlacing such a file keeps the repeated frames, so movement judders and drawings blur where two film
frames got woven together. Detelecining undoes the pattern instead: the original 23.976 film frames come
back, clean, and there are a fifth fewer frames to store.

ffmpeg's field detector (idet) tells the two apart: in 3:2 pulldown about 2 frames in 5 repeat a field from
the frame before, and real interlaced video (sports, live TV) repeats none. Only 29.97 fps interlaced sources
are checked; everything else (23.976 Blu-rays, 25 fps PAL, modern progressive video) is left as it is."""
from __future__ import annotations

import re
import subprocess
from typing import Any, Callable

from .probe import NO_WINDOW

SAMPLE_SECONDS = 12.0
TELECINE_MIN = 0.15   # share of frames with a repeated field that means 3:2 pulldown (pure pulldown: ~0.4)
# The NAS's own ffmpeg path: match fields back into film frames, deinterlace any that are still combed (real
# video in a mixed file), then drop the duplicate frame in every five.
FFMPEG_DETELECINE = "fieldmatch=combmatch=full,bwdif=mode=send_frame:deint=interlaced,decimate"
FFMPEG_DEINTERLACE = "bwdif=mode=send_frame:deint=interlaced"


def candidate(info: dict[str, Any]) -> bool:
    """29.97 fps and interlaced (flagged, or MPEG-2, which DVDs use)."""
    v = (info.get("video") or [{}])[0]
    fps = float(v.get("fps") or 0)
    return abs(fps - 29.97) < 0.05 and bool(v.get("interlaced") or v.get("codec") == "mpeg2video")


def _idet(ffmpeg: str, path: str, start: float | None, length: float, limit: float,
          check: Callable[[], None]) -> dict[str, int] | None:
    from .cliptest import _run, _TimedOut
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path, "-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-vf", "idet", "-f", "null", "-"]
    try:
        _code, err = _run(cmd, limit, check)
    except (OSError, _TimedOut):
        return None
    # ffmpeg can print an empty summary first (from setting up the filter): the last one is the real count.
    reps = list(re.finditer(r"Repeated Fields: Neither:\s*(\d+)\s*Top:\s*(\d+)\s*Bottom:\s*(\d+)", err))
    multis = list(re.finditer(r"Multi frame detection: TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)"
                              r"\s*Undetermined:\s*(\d+)", err))
    if not reps:
        return None
    rep, multi = reps[-1], multis[-1] if multis else None
    out = {"neither": int(rep.group(1)), "top": int(rep.group(2)), "bottom": int(rep.group(3))}
    if multi:
        out.update(tff=int(multi.group(1)), bff=int(multi.group(2)), progressive=int(multi.group(3)),
                   undetermined=int(multi.group(4)))
    return out


def decide(stats: list[dict[str, int]]) -> dict[str, Any]:
    total = sum(s["neither"] + s["top"] + s["bottom"] for s in stats)
    repeated = sum(s["top"] + s["bottom"] for s in stats)
    combed = sum(s.get("tff", 0) + s.get("bff", 0) for s in stats)
    judged = sum(s.get("tff", 0) + s.get("bff", 0) + s.get("progressive", 0) for s in stats)
    share = repeated / total if total else 0.0
    return {"telecined": total > 0 and share >= TELECINE_MIN, "repeated": round(share, 3),
            "interlaced": round(combed / judged, 3) if judged else 0.0, "frames": total}


def check_files(ffmpeg: str, files: list[str], check: Callable[[], None] = lambda: None) -> dict[str, Any] | None:
    """Look at already-cut clips."""
    stats = [s for s in (_idet(ffmpeg, f, None, SAMPLE_SECONDS, 300, check) for f in files) if s]
    return decide(stats) if stats else None


def check_source(ffmpeg: str, src: str, info: dict[str, Any],
                 check: Callable[[], None] = lambda: None) -> dict[str, Any] | None:
    """Look at a few seconds from 20%, 50% and 80% of the file. If seeking is slow (no seek index), the
    first minute instead."""
    duration = float(info.get("duration") or 0)
    stats = []
    for f in (0.2, 0.5, 0.8):
        s = _idet(ffmpeg, src, duration * f, SAMPLE_SECONDS, 90, check) if duration > 60 else None
        if s is None:
            break
        stats.append(s)
    if len(stats) < 3:
        s = _idet(ffmpeg, src, None, min(60.0, duration or 60.0), 600, check)
        stats = [s] if s else stats
    return decide(stats) if stats else None


def note(result: dict[str, Any] | None, info: dict[str, Any]) -> str:
    if result is None:
        return "29.97 fps interlaced, but the fields couldn't be checked for telecined film: deinterlacing only"
    pct = f"{result['repeated'] * 100:.0f}%"
    if result["telecined"]:
        return (f"Telecined film: {pct} of the sampled frames repeat a field (the 3:2 pattern), so the original "
                "23.976 film frames are restored (detelecine), with any real interlaced parts deinterlaced")
    if not (info.get("video") or [{}])[0].get("interlaced"):
        return (f"29.97 fps MPEG-2 flagged progressive, with no 3:2 pattern in the fields ({pct} repeated): kept at "
                "its frame rate, nothing to restore or deinterlace")
    return (f"29.97 fps interlaced video, not telecined film ({pct} repeated fields): deinterlacing only, at the "
            "original frame rate")


def plan(info: dict[str, Any], result: dict[str, Any] | None, have_handbrake: bool) -> tuple[str | None, bool]:
    """(ffmpeg picture filter or None, whether HandBrake may do this encode).
    Telecined film goes through ffmpeg's field matching, which restores every film frame; HandBrake's
    detelecine dropped and wove some in testing. Other interlaced video: HandBrake's decomb if there's
    HandBrake, else ffmpeg's deinterlacer."""
    if result and result.get("telecined"):
        return FFMPEG_DETELECINE, False
    v = (info.get("video") or [{}])[0]
    if v.get("interlaced") and not have_handbrake:
        return FFMPEG_DEINTERLACE, False
    return None, have_handbrake


def reference_command(ffmpeg: str, clip: str, out: str, vf: str) -> list[str]:
    """A clip through the same picture filter as the encode, saved losslessly, to score the encode against."""
    return [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", clip, "-map", "0:v:0", "-vf", vf,
            "-c:v", "ffv1", "-an", "-sn", out]


INTERLACED_MIN = 0.05  # share of sampled frames idet calls interlaced before deinterlacing is worth it
# (Moby Dick's VC-1 showed combing in 21% of frames; clean progressive video stays well under 1%)


def needs_deinterlace(result: dict[str, Any] | None, info: dict[str, Any]) -> bool:
    """Whether HandBrake's comb detection and deinterlacing should run. Unknown (couldn't check) or flagged
    interlaced: yes, to be safe. Otherwise only if the fields show interlacing: comb detection can misread
    the fine lines of clean digital animation and soften them."""
    v = (info.get("video") or [{}])[0]
    if result is None or v.get("interlaced"):
        return True
    return result.get("interlaced", 0) >= INTERLACED_MIN


def progressive_note(result: dict[str, Any] | None, decomb: bool) -> str:
    if result is None:
        return "The fields couldn't be checked, so HandBrake looks for combing in every frame, to be safe"
    pct = f"{result.get('interlaced', 0) * 100:.1f}%"
    if decomb:
        return f"Interlacing found in {pct} of the sampled frames: HandBrake deinterlaces the frames that show combing"
    return (f"No interlacing in the sampled frames ({pct}): HandBrake's deinterlacing is off for this file, so fine "
            "lines aren't softened")
