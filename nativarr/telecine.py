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
# For video whose flags say progressive but whose fields are interlaced (Spring Training's DVD: 54% combed).
# bwdif only touches frames flagged interlaced, so idet first re-marks each frame by what it sees, with its
# field order: combed frames are deinterlaced, clean ones pass through untouched (like HandBrake's decomb).
# The stricter threshold keeps fine moving detail in clean video from being mistaken for combing.
STRICT = "intl_thres=1.5"
FFMPEG_DEINTERLACE_DETECT = f"idet={STRICT},bwdif=mode=send_frame:deint=interlaced"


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
    cmd += ["-i", path, "-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-vf", f"idet={STRICT},idet", "-f", "null", "-"]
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
    # The first idet (strict) prints first; the last summary is the usual one.
    stricts = list(re.finditer(r"Parsed_idet_0[^\n]*Multi frame detection: TFF:\s*(\d+)\s*BFF:\s*(\d+)"
                               r"\s*Progressive:\s*(\d+)", err))
    strict = stricts[-1] if stricts else None
    rep, multi = reps[-1], multis[-1] if multis else None
    out = {"neither": int(rep.group(1)), "top": int(rep.group(2)), "bottom": int(rep.group(3))}
    if multi:
        out.update(tff=int(multi.group(1)), bff=int(multi.group(2)), progressive=int(multi.group(3)),
                   undetermined=int(multi.group(4)))
    if strict and multis and multi.start() > strict.start():
        out.update(strict_combed=int(strict.group(1)) + int(strict.group(2)),
                   strict_judged=sum(int(strict.group(i)) for i in (1, 2, 3)))
    return out


def decide(stats: list[dict[str, int]]) -> dict[str, Any]:
    total = sum(s["neither"] + s["top"] + s["bottom"] for s in stats)
    repeated = sum(s["top"] + s["bottom"] for s in stats)
    combed = sum(s.get("tff", 0) + s.get("bff", 0) for s in stats)
    judged = sum(s.get("tff", 0) + s.get("bff", 0) + s.get("progressive", 0) for s in stats)
    share = repeated / total if total else 0.0
    s_combed = sum(s.get("strict_combed", 0) for s in stats)
    s_judged = sum(s.get("strict_judged", 0) for s in stats)
    return {"telecined": total > 0 and share >= TELECINE_MIN, "repeated": round(share, 3),
            "interlaced": round(combed / judged, 3) if judged else 0.0, "frames": total,
            "interlaced_strict": round(s_combed / s_judged, 3) if s_judged else None}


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
    return _note(result, info) + measured(result)


def _note(result: dict[str, Any] | None, info: dict[str, Any]) -> str:
    if result is None:
        return "29.97 fps interlaced, but the fields couldn't be checked for telecined film: deinterlacing only"
    pct = f"{result['repeated'] * 100:.0f}%"
    if result["telecined"]:
        return (f"Telecined film: {pct} of the sampled frames repeat a field (the 3:2 pattern), so the original "
                "23.976 film frames are restored (detelecine), with any real interlaced parts deinterlaced")
    if not (info.get("video") or [{}])[0].get("interlaced"):
        if mislabeled(result, info):
            return (f"29.97 fps MPEG-2 flagged progressive, but {_shown(result) * 100:.0f}% of the sampled "
                    f"frames are interlaced (no 3:2 pattern, {pct} repeated): deinterlacing the frames that show "
                    "combing, at the original frame rate")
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
    if mislabeled(result, info) and not have_handbrake:
        return FFMPEG_DEINTERLACE_DETECT, False
    return None, have_handbrake


def mislabeled(result: dict[str, Any] | None, info: dict[str, Any]) -> bool:
    """Flagged progressive, but the fields show interlacing: the flags can't be trusted, so deinterlacing
    has to look at the picture itself."""
    v = (info.get("video") or [{}])[0]
    if not result or v.get("interlaced") or result.get("telecined"):
        return False
    # Overriding the flags takes the strict measurement: fine moving detail (scrolling text, sharp CG) can
    # look combed at idet's usual threshold.
    strict = result.get("interlaced_strict")
    return (strict if strict is not None else result.get("interlaced", 0)) >= INTERLACED_MIN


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


def measured(result: dict[str, Any] | None) -> str:
    """0.9.8: the field check's numbers, for the timeline: how much looked interlaced at idet's usual threshold
    and at the strict one (which decides whether a file flagged progressive is deinterlaced), and repeats."""
    if not result:
        return ""
    strict = result.get("interlaced_strict")
    parts = [f"interlaced {result.get('interlaced', 0) * 100:.0f}% usual"
             + (f" / {strict * 100:.0f}% strict" if strict is not None else ""),
             f"repeated fields {result.get('repeated', 0) * 100:.0f}%", f"{result.get('frames', 0)} frames sampled"]
    return " [field check: " + ", ".join(parts) + "]"


DISAGREE_SHARE = 0.25  # 0.9.9: What a Nightmare stayed under the first 50% (HandBrake 32%, the field check 0%)


def disagreement(result: dict[str, Any] | None, info: dict[str, Any], deint: tuple[int, int]) -> str | None:
    """HandBrake found combing in most frames, but the strict check saw too little to deinterlace a file flagged
    progressive: one of them is wrong, and on the NAS (no HandBrake) the file wouldn't be deinterlaced."""
    combed, total = deint
    v = (info.get("video") or [{}])[0]
    if not result or not total or combed / total < DISAGREE_SHARE or v.get("interlaced") or result.get("telecined"):
        return None
    if mislabeled(result, info):
        return None
    return (f"The checks disagree: HandBrake found combing in {combed / total * 100:.0f}% of the frames, but the field "
            f"check's strict measurement saw interlacing in only {_shown(result) * 100:.0f}%. Here it doesn't matter "
            "(HandBrake deinterlaced them), but the NAS wouldn't deinterlace a file like this. Please share these "
            f"details.{measured(result)}")


def _shown(result: dict[str, Any]) -> float:
    strict = result.get("interlaced_strict")
    return strict if strict is not None else result.get("interlaced", 0)


def nas_progressive_note(result: dict[str, Any] | None, vf: str | None) -> str:
    return _nas_progressive_note(result, vf) + measured(result)


def _nas_progressive_note(result: dict[str, Any] | None, vf: str | None) -> str:
    """The NAS's version of progressive_note: ffmpeg deinterlaces only when the fields show interlacing."""
    if result is None:
        return "The fields couldn't be checked: kept as it is, since the file says it's progressive"
    pct = f"{_shown(result) * 100:.1f}%"
    if vf:
        return (f"Flagged progressive, but interlacing found in {pct} of the sampled frames: deinterlacing the "
                "frames that show combing")
    return f"No interlacing in the sampled frames ({pct}): nothing to deinterlace"


def progressive_note(result: dict[str, Any] | None, decomb: bool) -> str:
    return _progressive_note(result, decomb) + measured(result)


def _progressive_note(result: dict[str, Any] | None, decomb: bool) -> str:
    if result is None:
        return "The fields couldn't be checked, so HandBrake looks for combing in every frame, to be safe"
    pct = f"{result.get('interlaced', 0) * 100:.1f}%"
    if decomb:
        return f"Interlacing found in {pct} of the sampled frames: HandBrake deinterlaces the frames that show combing"
    return (f"No interlacing in the sampled frames ({pct}): HandBrake's deinterlacing is off for this file, so fine "
            "lines aren't softened")
