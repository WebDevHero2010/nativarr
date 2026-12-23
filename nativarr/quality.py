"""Quality check: compare a few samples of a re-encoded file with its original before it replaces it.

Uses VMAF (Netflix's perceptual score, 0-100) when this ffmpeg has libvmaf, otherwise SSIM (0-1).
Rough guide for VMAF: 93+ looks the same to most people, 85-93 minor differences, below 80 clearly worse."""
from __future__ import annotations

import logging
import os
import re
import subprocess

from .probe import NO_WINDOW

log = logging.getLogger("nativarr.quality")

SAMPLE_SECONDS = 6
SAMPLE_AT = (0.2, 0.5, 0.8)        # where in the video the samples come from
SSIM_FOR_VMAF = {75: 0.93, 80: 0.94, 85: 0.95, 88: 0.96, 90: 0.965, 93: 0.975}  # rough match when VMAF is missing
_method: dict[str, str] = {}


def method(ffmpeg: str) -> str:
    """'vmaf' if this ffmpeg has libvmaf, else 'ssim'."""
    if ffmpeg not in _method:
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30,
                                 creationflags=NO_WINDOW).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        _method[ffmpeg] = "vmaf" if re.search(r"\slibvmaf\s", out) else "ssim"
    return _method[ffmpeg]


def ssim_floor(vmaf_min: float) -> float:
    """The SSIM that roughly matches a VMAF threshold."""
    best = min(SSIM_FOR_VMAF, key=lambda k: abs(k - vmaf_min))
    return SSIM_FOR_VMAF[best]


def samples(duration: float) -> list[tuple[float, float]]:
    if duration <= SAMPLE_SECONDS * len(SAMPLE_AT) * 2:
        return [(0.0, max(duration, 1.0))]
    return [(round(duration * f, 2), SAMPLE_SECONDS) for f in SAMPLE_AT]


DEINTERLACE = "bwdif=mode=send_frame:deint=all"  # for the original, when the encode was deinterlaced


def _graph(kind: str, height: int, ten_bit: bool, skip: int = 0, ref_filter: str = "") -> str:
    """The comparison filter. skip: frames to drop from the start of the original's window, so both line up."""
    fmt = "yuv420p10le" if ten_bit else "yuv420p"
    # Compare at 1080p at most: faster on a NAS, and what the VMAF model is made for.
    scale = ",scale=-2:1080:flags=bicubic" if height > 1080 else ""
    prep = f"format={fmt}{scale},setpts=PTS-STARTPTS"
    trim = f"trim=start_frame={skip}," if skip else ""
    # shortest=1: the original's window is longer than the sample; stop when the sample ends instead of
    # comparing its last frame with the rest of the window.
    metric = "libvmaf=n_threads=4:n_subsample=2:shortest=1" if kind == "vmaf" else "ssim=shortest=1"
    ref = f"{ref_filter}," if ref_filter else ""
    return f"[0:v]{prep}[d];[1:v]{trim}{ref}{prep}[r];[d][r]{metric}"


def _parse(kind: str, text: str) -> float | None:
    if kind == "vmaf":
        m = re.findall(r"VMAF score[:=]\s*([\d.]+)", text)
    else:
        m = re.findall(r"SSIM .*All:([\d.]+)", text)
    return float(m[-1]) if m else None


# Finding the same moment in both files. Timestamps can't be trusted for that: VC-1 and MPEG-2 in MKV often
# make a jump to "the same time" land frames or even seconds apart in the original, and comparing different
# moments looks like heavy damage when the encode is fine. So for each sample Nativarr decodes a window of
# the original around the sample, makes tiny greyscale thumbnails of both, and finds where they match.
WINDOW = 5.0                 # seconds of the original searched either side of each sample
THUMB = (16, 9)              # thumbnail size used for matching
MATCH_FRAMES = 48            # converted frames used to find the match


def _thumbs(ffmpeg: str, path: str, start: float, length: float) -> list[bytes]:
    w, h = THUMB
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
           "-i", path, "-map", "0:v:0", "-vf", f"scale={w}:{h}:flags=area,format=gray", "-fps_mode", "passthrough",
           "-f", "rawvideo", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=900, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    size = w * h
    return [out[i:i + size] for i in range(0, len(out) - size + 1, size)]


def best_offset(dist: list[bytes], ref: list[bytes]) -> tuple[int, float]:
    """The frame in ref where dist's frames match best, and how far apart they still are (0 = identical)."""
    probe = dist[:MATCH_FRAMES]
    if not probe or len(ref) < len(probe):
        return 0, float("inf")
    best, best_cost = 0, float("inf")
    for k in range(len(ref) - len(probe) + 1):
        cost = 0
        for a, b in zip(probe, ref[k:k + len(probe)]):
            cost += sum(abs(x - y) for x, y in zip(a, b))
            if cost >= best_cost:
                break
        if cost < best_cost:
            best, best_cost = k, cost
    return best, best_cost / (len(probe) * len(probe[0]))


def _measure(ffmpeg: str, kind: str, graph: str, original: str, converted: str, start: float, length: float,
             ref_start: float, ref_length: float) -> float | None:
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats",
           "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", converted,
           "-ss", f"{ref_start:.3f}", "-t", f"{ref_length:.3f}", "-i", original,
           "-lavfi", graph, "-an", "-sn", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=1800,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("Quality check failed: %s", e)
        return None
    score = _parse(kind, r.stderr)
    if score is None:
        log.warning("Quality check gave no score (%s)", (r.stderr.strip().splitlines() or ["?"])[-1])
    return score


def drift(dist: list[bytes], ref: list[bytes], skip: int) -> int:
    """How many frames the end of the sample has slipped against the original, compared with its start.
    Non-zero means the frames don't correspond one to one (pulldown, interlacing or dropped frames)."""
    n = len(dist)
    if n < MATCH_FRAMES * 2:
        return 0
    end_k, _ = best_offset(dist[-MATCH_FRAMES:], ref)
    return end_k - (skip + n - MATCH_FRAMES)


def snapshot(ffmpeg: str, original: str, converted: str, start: float, ref_start: float, skip: int,
             frame: int, fps: float, out: str) -> bool:
    """Save one frame of the converted sample next to the same frame of the original, as a JPEG."""
    at_dist = start + frame / fps
    at_ref = ref_start + (skip + frame) / fps
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y",
           "-ss", f"{at_dist:.3f}", "-i", converted, "-ss", f"{at_ref:.3f}", "-i", original,
           "-filter_complex", "[0:v]scale=800:-2,setsar=1[a];[1:v]scale=800:-2,setsar=1[b];[a][b]hstack=inputs=2",
           "-frames:v", "1", "-q:v", "4", out]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=300, creationflags=NO_WINDOW).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def compare(ffmpeg: str, original: str, converted: str, info: dict, picture: str | None = None,
            ref_filter: str = "") -> dict | None:
    """Score the converted file against the original. None if it couldn't be measured.
    Uses NATIVARR_QUALITY_FFMPEG (the Docker image's VMAF-capable build) when it's there."""
    extra = os.environ.get("NATIVARR_QUALITY_FFMPEG")
    if extra and os.path.exists(extra) and method(extra) == "vmaf":
        ffmpeg = extra
    kind = method(ffmpeg)
    v = (info.get("video") or [{}])[0]
    height, ten_bit = v.get("height") or 0, (v.get("bit_depth") or 8) > 8
    fps = float(v.get("fps") or 24)
    scores, offsets, drifts, where = [], [], [], []
    for start, length in samples(float(info.get("duration") or 0)):
        ref_start = max(0.0, start - WINDOW)
        ref_length = length + (start - ref_start) + WINDOW
        skip = round((start - ref_start) * fps)  # where the sample should be if timestamps were right
        dist_t, ref_t = _thumbs(ffmpeg, converted, start, length), _thumbs(ffmpeg, original, ref_start, ref_length)
        if dist_t and ref_t:
            found, _ = best_offset(dist_t, ref_t)
            skip = found
            drifts.append(drift(dist_t, ref_t, skip))
        offsets.append(skip - round((start - ref_start) * fps))
        where.append((start, ref_start, skip, len(dist_t) or int(length * fps)))
        score = _measure(ffmpeg, kind, _graph(kind, height, ten_bit, skip, ref_filter), original, converted,
                         start, length, ref_start, ref_length)
        if score is None:
            return None
        scores.append(score)
    worst, avg = min(scores), sum(scores) / len(scores)
    fmt = (lambda x: f"{x:.1f}") if kind == "vmaf" else (lambda x: f"{x:.3f}")
    moved = [o for o in offsets if o]
    note = (" (lined up by " + ", ".join(f"{o:+d}" for o in offsets) + " frames)") if moved else ""
    if moved:
        log.info("Quality samples lined up by %s frames", offsets)
    slipped = [d for d in drifts if abs(d) >= 2]
    if slipped:
        note += (f"; frames drift apart within {len(slipped)} sample(s) (by {', '.join(f'{d:+d}' for d in slipped)}"
                 " frames), so the original probably has pulldown, interlacing or dropped frames there")
    picture_ok = False
    if picture:  # the worst sample, converted next to original, so a person can judge
        i = scores.index(worst)
        start, ref_start, skip, n = where[i]
        picture_ok = snapshot(ffmpeg, original, converted, start, ref_start, skip, n // 2, fps, picture)
    return {"method": kind, "score": round(avg, 4), "worst": round(worst, 4),
            "label": f"{'VMAF' if kind == 'vmaf' else 'SSIM'} {fmt(avg)}", "samples": len(scores),
            "each": [round(x, 4) for x in scores], "offsets": offsets, "drifts": drifts,
            "picture": picture if picture_ok else None,
            "detail": "samples " + ", ".join(fmt(x) for x in scores) + note}


def passes(result: dict, vmaf_min: float) -> bool:
    """Judged on the worst sample, so one badly damaged scene isn't averaged away."""
    if result["method"] == "vmaf":
        return result["worst"] >= vmaf_min
    return result["worst"] >= ssim_floor(vmaf_min)
