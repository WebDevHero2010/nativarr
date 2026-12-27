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


def scoring_ffmpeg(ffmpeg: str) -> str:
    """The ffmpeg to score with: NATIVARR_QUALITY_FFMPEG (the Docker image's VMAF-capable build) when it's there."""
    extra = os.environ.get("NATIVARR_QUALITY_FFMPEG")
    if extra and os.path.exists(extra) and method(extra) == "vmaf":
        return extra
    return ffmpeg


def ssim_floor(vmaf_min: float) -> float:
    """The SSIM that roughly matches a VMAF threshold."""
    best = min(SSIM_FOR_VMAF, key=lambda k: abs(k - vmaf_min))
    return SSIM_FOR_VMAF[best]


def samples(duration: float) -> list[tuple[float, float]]:
    if duration <= SAMPLE_SECONDS * len(SAMPLE_AT) * 2:
        return [(0.0, max(duration, 1.0))]
    return [(round(duration * f, 2), SAMPLE_SECONDS) for f in SAMPLE_AT]


DEINTERLACE = "bwdif=mode=send_frame:deint=all"  # for the original, when the encode was deinterlaced


def _graph(kind: str, height: int, ten_bit: bool, skip: int = 0, ref_filter: str = "", frame_log: str = "") -> str:
    """The comparison filter. skip: frames to drop from the start of the original's window, so both line up."""
    fmt = "yuv420p10le" if ten_bit else "yuv420p"
    # Compare at 1080p at most: faster on a NAS, and what the VMAF model is made for.
    scale = ",scale=-2:1080:flags=bicubic" if height > 1080 else ""
    prep = f"format={fmt}{scale},setpts=PTS-STARTPTS"
    trim = f"trim=start_frame={skip}," if skip else ""
    # shortest=1: the original's window is longer than the sample; stop when the sample ends instead of
    # comparing its last frame with the rest of the window.
    metric = "libvmaf=n_threads=4:n_subsample=2:shortest=1" if kind == "vmaf" else "ssim=shortest=1"
    if frame_log:  # per-frame scores, for the details report (no ':' or '\\' in the path: see _frame_log_path)
        metric += f":log_fmt=json:log_path={frame_log}" if kind == "vmaf" else f":stats_file={frame_log}"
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


def _frame_log_path(n: int) -> str:
    """A temp file for per-frame scores, or '' where its path can't go into a filter graph safely."""
    if os.name == "nt":
        return ""
    import tempfile
    path = os.path.join(tempfile.gettempdir(), f"nativarr-q-{os.getpid()}-{n}.log")
    return path if re.fullmatch(r"[\w./-]+", path) else ""


def frame_scores(kind: str, path: str) -> list[tuple[int, float]]:
    """(frame number, score) pairs from a per-frame log. Empty if there's none."""
    out: list[tuple[int, float]] = []
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return out
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if kind == "vmaf":
        import json
        try:
            for f in json.loads(text).get("frames", []):
                out.append((int(f["frameNum"]), float(f["metrics"]["vmaf"])))
        except (ValueError, KeyError, TypeError):
            return []
    else:
        for m in re.finditer(r"n:(\d+).*?All:([\d.]+)", text):
            out.append((int(m.group(1)) - 1, float(m.group(2))))
    return out


def frame_summary(kind: str, frames: list[tuple[int, float]], floor: float) -> dict:
    """How the scores spread over a sample: lowest frame, 10th percentile, share of frames under floor,
    and whether the low frames bunch up (one scene) or run through the whole sample (misaligned)."""
    if not frames:
        return {}
    vals = sorted(v for _, v in frames)
    low_at, low = min(frames, key=lambda f: f[1])
    under = [n for n, v in frames if v < floor]
    half = len(frames) // 2
    first = sum(1 for n, v in frames[:half] if v < floor)
    return {"frames": len(frames), "min": low, "min_at": low_at, "p10": vals[len(vals) // 10],
            "median": vals[len(vals) // 2], "under": len(under), "under_first_half": first,
            "under_second_half": len(under) - first}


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


REFINE = 2                   # frames either side of the thumbnail match that are re-checked at full detail
REFINE_SECONDS = 2.0


def refine(ffmpeg: str, original: str, converted: str, start: float, length: float, ref_start: float,
           ref_length: float, found: int, ref_filter: str = "", scores: dict | None = None) -> int:
    """The tiny thumbnails can't tell neighbouring frames apart in slow camera moves, and being one frame
    off makes any moving scene look badly damaged. So the frames around the match are compared at a
    useful size, and the closest one wins."""
    length = min(length, REFINE_SECONDS)
    ref = f"{ref_filter}," if ref_filter else ""
    best, best_score = found, -1.0
    for k in range(max(0, found - REFINE), found + REFINE + 1):
        graph = (f"[0:v]scale=480:-2:flags=area,format=yuv420p,setpts=PTS-STARTPTS[d];"
                 f"[1:v]trim=start_frame={k},{ref}scale=480:-2:flags=area,format=yuv420p,setpts=PTS-STARTPTS[r];"
                 f"[d][r]ssim=shortest=1")
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats",
               "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", converted,
               "-ss", f"{ref_start:.3f}", "-t", f"{ref_length:.3f}", "-i", original,
               "-lavfi", graph, "-an", "-sn", "-f", "null", "-"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=600,
                               creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        score = _parse("ssim", r.stderr)
        if scores is not None and score is not None:
            scores[k] = score
        if score is not None and score > best_score:
            best, best_score = k, score
    return best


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
            ref_filter: str = "", floor: float = 85, sample_pictures: str | None = None) -> dict | None:
    """Score the converted file against the original. None if it couldn't be measured.
    Uses NATIVARR_QUALITY_FFMPEG (the Docker image's VMAF-capable build) when it's there."""
    ffmpeg = scoring_ffmpeg(ffmpeg)
    kind = method(ffmpeg)
    v = (info.get("video") or [{}])[0]
    height, ten_bit = v.get("height") or 0, (v.get("bit_depth") or 8) > 8
    fps = float(v.get("fps") or 24)
    scores, offsets, drifts, where, diag = [], [], [], [], []
    frame_floor = floor if kind == "vmaf" else ssim_floor(floor)
    for i, (start, length) in enumerate(samples(float(info.get("duration") or 0))):
        d: dict = {"at": start}
        ref_start = max(0.0, start - WINDOW)
        ref_length = length + (start - ref_start) + WINDOW
        skip = round((start - ref_start) * fps)  # where the sample should be if timestamps were right
        dist_t, ref_t = _thumbs(ffmpeg, converted, start, length), _thumbs(ffmpeg, original, ref_start, ref_length)
        if dist_t and ref_t:
            found, cost = best_offset(dist_t, ref_t)
            near: dict = {}
            d.update(expected=skip, thumb_match=found, thumb_cost=round(cost, 2), frames=(len(dist_t), len(ref_t)))
            skip = refine(ffmpeg, original, converted, start, length, ref_start, ref_length, found, ref_filter, near)
            d.update(nearby={k: round(v, 4) for k, v in sorted(near.items())}, chosen=skip)
            drifts.append(drift(dist_t, ref_t, skip))
            d["drift"] = drifts[-1]
        else:
            d["thumbs"] = "couldn't be made"
        offsets.append(skip - round((start - ref_start) * fps))
        where.append((start, ref_start, skip, len(dist_t) or int(length * fps)))
        flog = _frame_log_path(i)
        score = _measure(ffmpeg, kind, _graph(kind, height, ten_bit, skip, ref_filter, flog), original, converted,
                         start, length, ref_start, ref_length)
        if score is None:
            return None
        per = frame_scores(kind, flog) if flog else []
        d.update(score=round(score, 4), spread=frame_summary(kind, per, frame_floor))
        d["_low_at"] = d["spread"].get("min_at")
        scores.append(score)
        diag.append(d)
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
        low_at = diag[i].get("_low_at")  # the sample's worst frame, so the picture shows what the score saw
        frame = low_at if isinstance(low_at, int) and 0 <= low_at < n else n // 2
        diag[i]["picture_frame"] = frame
        picture_ok = snapshot(ffmpeg, original, converted, start, ref_start, skip, frame, fps, picture)
    pictures: dict[int, str] = {}
    if sample_pictures and min(scores) < (floor if kind == "vmaf" else ssim_floor(floor)):
        # Failing: a picture of every sample for the Review page (sample_pictures has a {n} for the number).
        for i, (start, ref_start, skip, n) in enumerate(where):
            low_at = diag[i].get("_low_at")
            frame = low_at if isinstance(low_at, int) and 0 <= low_at < n else n // 2
            diag[i]["picture_frame"] = frame
            out = sample_pictures.format(n=i)
            if snapshot(ffmpeg, original, converted, start, ref_start, skip, frame, fps, out):
                pictures[i] = out
    for d in diag:
        d.pop("_low_at", None)
    return {"method": kind, "score": round(avg, 4), "worst": round(worst, 4),
            "label": f"{'VMAF' if kind == 'vmaf' else 'SSIM'} {fmt(avg)}", "samples": len(scores),
            "each": [round(x, 4) for x in scores], "offsets": offsets, "drifts": drifts,
            "picture": picture if picture_ok else None, "diagnostics": diag, "fps": fps, "pictures": pictures,
            "report": report(kind, info, diag, ref_filter, frame_floor),
            "detail": "samples " + ", ".join(fmt(x) for x in scores) + note}


def report(kind: str, info: dict, diag: list[dict], ref_filter: str, floor: float) -> str:
    """The quality check's working, as plain text a person can copy and send for review."""
    v = (info.get("video") or [{}])[0]
    fmt = (lambda x: f"{x:.1f}") if kind == "vmaf" else (lambda x: f"{x:.3f}")
    lines = [f"Quality details ({kind.upper()}, frames under {fmt(floor)} count as low): original "
             f"{v.get('codec', '?')} {v.get('width', '?')}x{v.get('height', '?')} {v.get('fps', '?')} fps"
             + (", flagged interlaced" if v.get("interlaced") else ", flagged progressive")
             + (", original deinterlaced for the comparison" if ref_filter else "")]
    for n, d in enumerate(diag, 1):
        mins, secs = divmod(int(d["at"]), 60)
        line = f"Sample {n} at {mins // 60}:{mins % 60:02d}:{secs:02d}: score {fmt(d['score'])}"
        if "thumb_match" in d:
            near = ", ".join(f"{k - d['thumb_match']:+d}: {x:.4f}" for k, x in d["nearby"].items())
            line += (f"; picture match frame {d['thumb_match']} (timestamps said {d['expected']}, difference "
                     f"{d['thumb_cost']}), nearby frames SSIM [{near}], used {d['chosen']}, drift {d['drift']:+d}, "
                     f"{d['frames'][0]} frames vs {d['frames'][1]} in the window")
        else:
            line += "; thumbnails couldn't be made, so timestamps were trusted"
        sp = d.get("spread") or {}
        if sp:
            line += (f"; per frame: lowest {fmt(sp['min'])} at frame {sp['min_at']}, 10th percentile {fmt(sp['p10'])}, "
                     f"median {fmt(sp['median'])}, {sp['under']} of {sp['frames']} low "
                     f"({sp['under_first_half']} in the first half, {sp['under_second_half']} in the second)")
        if "picture_frame" in d:
            line += f"; picture shows frame {d['picture_frame']}"
        lines.append(line)
    return "\n".join(lines)


def passes(result: dict, vmaf_min: float) -> bool:
    """Judged on the worst sample, so one badly damaged scene isn't averaged away."""
    if result["method"] == "vmaf":
        return result["worst"] >= vmaf_min
    return result["worst"] >= ssim_floor(vmaf_min)
