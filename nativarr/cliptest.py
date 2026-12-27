"""Clip test: try the encode settings on a few short clips before converting a whole file.

The approach of ab-av1 (https://github.com/alexheretic/ab-av1) and per-title encoding: cut short clips from
the original, encode each clip with the settings the full file would get, and score each encoded clip
against its own source clip. Both sides come from the same few seconds of the same file, so there are no
frames to line up and no timestamps to trust, which made comparing whole files unreliable on VC-1 and
interlaced masters. With HandBrake, the reference is the clip run through HandBrake too (same decoder,
same deinterlacing, same frame timing) but saved losslessly, so the score measures only what the encoder
lost.

If a clip scores too low, it's encoded again at a higher quality, a step at a time, and the full file uses
the lowest quality at which every clip passed. A file that fails is known within minutes, not after a
full encode."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import quality
from .probe import NO_WINDOW

CLIP_SECONDS = 8.0
CLIP_AT = (0.2, 0.5, 0.8)
STEP = 2            # quality steps between tries (lower number = better picture, bigger file)
TRIES = 4           # the setting plus up to three better ones
LOWEST_Q = 14       # never go below this: the file would barely shrink

# encode(clip, out, quality) -> (worked, error text, (frames deinterlaced, total frames))
Encode = Callable[[str, str, int], tuple[bool, str, tuple[int, int]]]
# reference(clip, out) -> worked. None: compare with the clip itself.
Reference = Callable[[str, str], bool]


class ClipTestError(Exception):
    pass


def points(duration: float) -> list[tuple[float, float]]:
    """(start, length) of each clip."""
    if duration <= CLIP_SECONDS * len(CLIP_AT) * 2:
        return [(0.0, max(min(duration, CLIP_SECONDS * 2), 1.0))]
    return [(round(duration * f, 2), CLIP_SECONDS) for f in CLIP_AT]


def cut(ffmpeg: str, src: str, start: float, length: float, out: str) -> str:
    """Copy a few seconds of the original's video, untouched. Returns an error, or '' if it worked."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src,
           "-t", f"{length:.3f}", "-map", "0:v:0", "-c", "copy", "-an", "-sn", "-dn",
           "-avoid_negative_ts", "make_zero", out]
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           timeout=900, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 1000:
        return (r.stderr.strip().splitlines() or ["the clip came out empty"])[-1]
    return ""


def handbrake_reference_command(hb: str, clip: str, out: str, ten_bit: bool) -> list[str]:
    """The clip through HandBrake with the same filters as the real encode, saved losslessly (x264 RF 0)."""
    return [hb, "-i", clip, "-t", "1", "-o", out, "--format", "av_mkv",
            "-e", "x264_10bit" if ten_bit else "x264", "-q", "0", "--encoder-preset", "ultrafast",
            "--audio", "none", "--subtitle", "none", "--no-markers",
            "--crop-mode", "none", "--auto-anamorphic", "--comb-detect", "--decomb", "--vfr"]


def score(ffmpeg: str, encoded: str, reference: str, info: dict, workdir: str, name: str,
          floor: float) -> dict[str, Any]:
    """VMAF (or SSIM) of an encoded clip against its reference, with per-frame detail."""
    ffmpeg = quality.scoring_ffmpeg(ffmpeg)
    kind = quality.method(ffmpeg)
    v = (info.get("video") or [{}])[0]
    height, ten_bit = v.get("height") or 0, (v.get("bit_depth") or 8) > 8
    log_name = f"{name}.{'json' if kind == 'vmaf' else 'txt'}"  # relative: the command runs in workdir
    graph = quality._graph(kind, height, ten_bit, 0, "", log_name)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-i", encoded, "-i", reference,
           "-lavfi", graph, "-an", "-sn", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           timeout=1800, cwd=workdir, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ClipTestError(f"scoring failed: {e}") from e
    value = quality._parse(kind, r.stderr)
    if value is None:
        raise ClipTestError("scoring gave no result: " + ((r.stderr.strip().splitlines() or ["?"])[-1])[:300])
    frames = quality.frame_scores(kind, os.path.join(workdir, log_name))
    floor_here = floor if kind == "vmaf" else quality.ssim_floor(floor)
    return {"method": kind, "score": value, "spread": quality.frame_summary(kind, frames, floor_here),
            "passed": value >= floor_here}


def count_frames(ffmpeg: str, path: str) -> int:
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0", "-f", "null", "-",
           "-progress", "pipe:1", "-nostats"]
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                             timeout=600, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0
    found = [line.split("=", 1)[1] for line in out.splitlines() if line.startswith("frame=")]
    return int(found[-1]) if found and found[-1].strip().isdigit() else 0


def run(ffmpeg: str, src: str, info: dict, workdir: str, start_q: int, floor: float, encode: Encode,
        reference: Reference | None = None, search: bool = True,
        note: Callable[[str], None] = lambda text: None,
        check: Callable[[], None] = lambda: None) -> dict[str, Any]:
    """Test the settings on short clips. Returns passed, quality (the setting to use), tries, summary, report.
    Raises ClipTestError if the clips couldn't be made or scored (the caller then works as before).
    check() is called between steps and may raise to stop (cancelled, worker quitting)."""
    os.makedirs(workdir, exist_ok=True)
    clips: list[dict[str, Any]] = []
    for i, (start, length) in enumerate(points(float(info.get("duration") or 0))):
        check()
        path = os.path.join(workdir, f"clip{i}.mkv")
        err = cut(ffmpeg, src, start, length, path)
        if err:
            raise ClipTestError(f"couldn't cut a clip at {_clock(start)}: {err}")
        ref = path
        if reference:
            ref = os.path.join(workdir, f"clip{i}.reference.mkv")
            if not reference(path, ref):
                raise ClipTestError(f"couldn't make the reference for the clip at {_clock(start)}")
        clips.append({"at": start, "path": path, "ref": ref, "tries": [], "passed_at": None})
    v = (info.get("video") or [{}])[0]
    note(f"Testing the settings on {len(clips)} short clips (at "
         + ", ".join(_clock(c["at"]) for c in clips) + ") before the full encode")

    q, tried, method = int(start_q), [], "vmaf"
    while True:
        check()
        tried.append(q)
        for n, c in enumerate(clips):
            if c["passed_at"] is not None:
                continue  # a better quality only helps; no need to test a clip that already passed
            check()
            out = os.path.join(workdir, f"clip{n}.q{q}.mkv")
            ok, err, deint = encode(c["path"], out, q)
            if not ok or not os.path.exists(out):
                raise ClipTestError(f"the clip at {_clock(c['at'])} couldn't be encoded: {err}"[:500])
            check()
            s = score(ffmpeg, out, c["ref"], info, workdir, f"clip{n}-q{q}", floor)
            method = s["method"]
            s.update(q=q, deinterlaced=deint, frames=(count_frames(ffmpeg, out), count_frames(ffmpeg, c["ref"])))
            c["tries"].append(s)
            if s["passed"]:
                c["passed_at"] = q
            _remove(out)
        failing = [c for c in clips if c["passed_at"] is None]
        if not failing:
            passed = True
            break
        if not search or len(tried) >= TRIES or q - STEP < LOWEST_Q:
            passed = False
            break
        worst = min(failing, key=lambda c: c["tries"][-1]["score"])
        note(f"At quality {q}, {len(failing)} clip(s) fell short ({_fmt(method, worst['tries'][-1]['score'])} "
             f"at {_clock(worst['at'])}), so trying quality {q - STEP}")
        q -= STEP

    final = [c["tries"][-1]["score"] for c in clips]
    fmt = lambda x: _fmt(method, x)  # noqa: E731
    label = "VMAF" if method == "vmaf" else "SSIM"
    minimum = f"{floor:g}" if method == "vmaf" else f"{quality.ssim_floor(floor):.3f}"
    if passed:
        summary = (f"Clips passed at quality {q}: {label} " + ", ".join(fmt(x) for x in final)
                   + f" (minimum {minimum})" + (f"; tried {', '.join(map(str, tried))}" if len(tried) > 1 else ""))
    else:
        summary = (f"The clips didn't reach the minimum ({minimum}) even at quality {q}: {label} "
                   + ", ".join(fmt(x) for x in final) + (f"; tried {', '.join(map(str, tried))}" if len(tried) > 1 else ""))
    result = {"passed": passed, "quality": q, "tried": tried, "method": method,
              "worst": min(final), "scores": final, "summary": summary,
              "report": _report(method, v, clips, floor, reference is not None)}
    shutil.rmtree(workdir, ignore_errors=True)
    return result


def _report(method: str, v: dict, clips: list[dict], floor: float, handbrake_ref: bool) -> str:
    fmt = lambda x: _fmt(method, x)  # noqa: E731
    floor_here = floor if method == "vmaf" else quality.ssim_floor(floor)
    lines = [f"Clip test details ({method.upper()}, frames under {fmt(floor_here)} count as low): original "
             f"{v.get('codec', '?')} {v.get('width', '?')}x{v.get('height', '?')} {v.get('fps', '?')} fps, "
             + ("flagged interlaced" if v.get("interlaced") else "flagged progressive")
             + ("; reference: the clip through HandBrake's filters, saved losslessly" if handbrake_ref
                else "; reference: the clip itself")]
    for n, c in enumerate(clips, 1):
        for t in c["tries"]:
            sp = t.get("spread") or {}
            d, total = t.get("deinterlaced") or (0, 0)
            line = f"Clip {n} at {_clock(c['at'])}, quality {t['q']}: {fmt(t['score'])}"
            line += f"; frames {t['frames'][0]} encoded vs {t['frames'][1]} reference"
            if total:
                line += f"; HandBrake deinterlaced {d} of {total}"
            if sp:
                line += (f"; per frame: lowest {fmt(sp['min'])} at frame {sp['min_at']}, 10th percentile "
                         f"{fmt(sp['p10'])}, median {fmt(sp['median'])}, {sp['under']} of {sp['frames']} low")
            lines.append(line)
    return "\n".join(lines)


def _fmt(method: str, x: float) -> str:
    return f"{x:.1f}" if method == "vmaf" else f"{x:.3f}"


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m // 60}:{m % 60:02d}:{s:02d}"


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def workdir_for(base: Path | str, job_id: int) -> str:
    return os.path.join(str(base), f"job-{job_id}-clips")
