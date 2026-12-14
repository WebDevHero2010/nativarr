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


def _graph(kind: str, height: int, ten_bit: bool) -> str:
    fmt = "yuv420p10le" if ten_bit else "yuv420p"
    # Compare at 1080p at most: faster on a NAS, and what the VMAF model is made for.
    scale = ",scale=-2:1080:flags=bicubic" if height > 1080 else ""
    prep = f"format={fmt}{scale},setpts=PTS-STARTPTS"
    metric = "libvmaf=n_threads=4:n_subsample=2" if kind == "vmaf" else "ssim"
    return f"[0:v]{prep}[d];[1:v]{prep}[r];[d][r]{metric}"


def _parse(kind: str, text: str) -> float | None:
    if kind == "vmaf":
        m = re.findall(r"VMAF score[:=]\s*([\d.]+)", text)
    else:
        m = re.findall(r"SSIM .*All:([\d.]+)", text)
    return float(m[-1]) if m else None


# A sample scoring below this gets re-measured with the original shifted by a few frames: some files (VC-1
# and MPEG-2 in MKV especially) have timestamps that make "the same moment" land a frame or two apart, and
# comparing every frame with its neighbour looks like heavy damage even when the encode is perfect.
SUSPECT = {"vmaf": 90.0, "ssim": 0.97}
SHIFTS = (1, -1, 2, -2, 3, -3)  # frames


def _measure(ffmpeg: str, kind: str, graph: str, original: str, converted: str, start: float, length: float,
             shift: float = 0.0) -> float | None:
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats",
           "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", converted,
           "-ss", f"{max(0.0, start + shift):.3f}", "-t", f"{length:.3f}", "-i", original,
           "-lavfi", graph, "-an", "-sn", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=900,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("Quality check failed: %s", e)
        return None
    score = _parse(kind, r.stderr)
    if score is None:
        log.warning("Quality check gave no score (%s)", (r.stderr.strip().splitlines() or ["?"])[-1])
    return score


def compare(ffmpeg: str, original: str, converted: str, info: dict) -> dict | None:
    """Score the converted file against the original. None if it couldn't be measured.
    Uses NATIVARR_QUALITY_FFMPEG (the Docker image's VMAF-capable build) when it's there."""
    extra = os.environ.get("NATIVARR_QUALITY_FFMPEG")
    if extra and os.path.exists(extra) and method(extra) == "vmaf":
        ffmpeg = extra
    kind = method(ffmpeg)
    v = (info.get("video") or [{}])[0]
    graph = _graph(kind, v.get("height") or 0, (v.get("bit_depth") or 8) > 8)
    frame = 1.0 / float(v.get("fps") or 24)
    scores, shifted, offset = [], 0, 0
    for start, length in samples(float(info.get("duration") or 0)):
        # An offset found on one sample usually holds for the whole file, so start from it.
        score = _measure(ffmpeg, kind, graph, original, converted, start, length, offset * frame)
        if score is None:
            return None
        if score < SUSPECT[kind]:
            best = offset
            for k in (0, *SHIFTS):  # look for a better-aligned match
                if k == offset:
                    continue
                other = _measure(ffmpeg, kind, graph, original, converted, start, length, k * frame)
                if other is not None and other > score:
                    score, best = other, k
                if score >= SUSPECT[kind]:
                    break  # good enough: no need to try the rest
            offset = best
        if offset:
            shifted += 1
            log.info("Quality sample at %.0fs lined up %+d frame(s) off", start, offset)
        scores.append(score)
    worst, avg = min(scores), sum(scores) / len(scores)
    fmt = (lambda x: f"{x:.1f}") if kind == "vmaf" else (lambda x: f"{x:.3f}")
    label = f"{'VMAF' if kind == 'vmaf' else 'SSIM'} {fmt(avg)}"
    return {"method": kind, "score": round(avg, 4), "worst": round(worst, 4), "label": label,
            "samples": len(scores), "each": [round(x, 4) for x in scores],
            "detail": "samples " + ", ".join(fmt(x) for x in scores) + (" (re-aligned)" if shifted else "")}


def passes(result: dict, vmaf_min: float) -> bool:
    """Judged on the worst sample, so one badly damaged scene isn't averaged away."""
    if result["method"] == "vmaf":
        return result["worst"] >= vmaf_min
    return result["worst"] >= ssim_floor(vmaf_min)
