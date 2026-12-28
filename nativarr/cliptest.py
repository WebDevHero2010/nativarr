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

import glob
import os
import shutil
import subprocess
import time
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


QUICK_CUT = 90        # seconds a seek-and-cut may take before the file is assumed to have no seek index
ONE_PASS_LIMIT = 4 * 3600


class _TimedOut(Exception):
    pass


def _run(cmd: list[str], limit: float, check: Callable[[], None]) -> tuple[int, str]:
    """Run ffmpeg, calling check() every second (it may raise to stop). Raises _TimedOut past the limit.
    Its messages are read as they come: a pipe nobody reads fills up (on Windows after a few kilobytes,
    e.g. an old DVD's stream of decoder warnings) and then ffmpeg waits forever. Only the last lines are kept."""
    import collections
    import threading
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, errors="replace", creationflags=NO_WINDOW)
    tail: collections.deque[str] = collections.deque(maxlen=400)

    def drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)
    reader = threading.Thread(target=drain, daemon=True, name="ffmpeg-stderr")
    reader.start()
    t0 = time.time()
    try:
        while proc.poll() is None:
            check()
            if time.time() - t0 > limit:
                raise _TimedOut()
            time.sleep(0.2 if time.time() - t0 < 2 else 1)
    except BaseException:
        proc.kill()
        proc.wait()
        reader.join(timeout=5)
        raise
    reader.join(timeout=10)
    return proc.returncode, "".join(tail)


def cut(ffmpeg: str, src: str, start: float, length: float, out: str, limit: float = QUICK_CUT,
        check: Callable[[], None] = lambda: None) -> str:
    """Copy a few seconds of the original's video, untouched, by seeking. Returns an error, or '' if it
    worked. Raises _TimedOut when the seek takes too long (a file without a seek index)."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src,
           "-t", f"{length:.3f}", "-map", "0:v:0", "-c", "copy", "-an", "-sn", "-dn",
           "-avoid_negative_ts", "make_zero", out]
    try:
        code, err = _run(cmd, limit, check)
    except OSError as e:
        return str(e)
    if code != 0 or not os.path.exists(out) or os.path.getsize(out) < 1000:
        return (err.strip().splitlines() or ["the clip came out empty"])[-1]
    return ""


def cut_in_one_pass(ffmpeg: str, src: str, wanted: list[tuple[float, float]], outs: list[str],
                    check: Callable[[], None] = lambda: None) -> str:
    """Cut several clips while reading the file once from the start: for files without a seek index, where
    every seek means reading from the beginning anyway. Returns an error, or '' if it worked."""
    folder = os.path.dirname(outs[0])
    times = []
    for start, length in wanted:
        times += [start, start + length]
    pattern = os.path.join(folder, "pass%03d.mkv")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", src, "-map", "0:v:0", "-c", "copy",
           "-an", "-sn", "-dn", "-t", f"{times[-1] + 1:.3f}",  # stop reading after the last clip
           "-f", "segment", "-segment_format", "matroska", "-reset_timestamps", "1",
           "-segment_times", ",".join(f"{t:.3f}" for t in times), pattern]
    try:
        code, err = _run(cmd, ONE_PASS_LIMIT, check)
    except OSError as e:
        return str(e)
    except _TimedOut:
        return "reading through the file took too long"
    parts = sorted(glob.glob(os.path.join(folder, "pass*.mkv")))
    try:
        if code != 0:
            return (err.strip().splitlines() or ["ffmpeg failed"])[-1]
        for n, out in enumerate(outs):  # pieces alternate: before a clip, the clip, between clips, ...
            piece = os.path.join(folder, f"pass{2 * n + 1:03d}.mkv")
            if not os.path.exists(piece) or os.path.getsize(piece) < 1000:
                return "a clip came out empty"
            os.replace(piece, out)
        return ""
    finally:
        for p in parts:
            if os.path.exists(p):
                os.remove(p)


def cut_all(ffmpeg: str, src: str, wanted: list[tuple[float, float]], folder: str,
            note: Callable[[str], None] = lambda text: None, check: Callable[[], None] = lambda: None) -> list[str]:
    """Cut every clip, quickly by seeking when the file has a seek index, otherwise in one pass through it.
    Returns the clip paths. Raises ClipTestError."""
    os.makedirs(folder, exist_ok=True)
    outs = [os.path.join(folder, f"clip{i}.mkv") for i in range(len(wanted))]
    note(f"Cutting {len(wanted)} clips from the original (at " + ", ".join(_clock(a) for a, _ in wanted) + ")")
    for i, (start, length) in enumerate(wanted):
        try:
            err = cut(ffmpeg, src, start, length, outs[i], check=check)
        except _TimedOut:
            note("This file has no seek index, so the rest of the clips are cut in one pass through it "
                 f"(reading up to {_clock(wanted[-1][0] + wanted[-1][1])} of the file)")
            err = cut_in_one_pass(ffmpeg, src, wanted[i:], outs[i:], check)
            if err:
                raise ClipTestError(f"couldn't cut the clips: {err}")
            break
        if err:
            raise ClipTestError(f"couldn't cut a clip at {_clock(start)}: {err}")
    return outs


def handbrake_reference_command(hb: str, clip: str, out: str, ten_bit: bool, decomb: bool = True) -> list[str]:
    """The clip through HandBrake with the same filters as the real encode, saved losslessly (x264 RF 0)."""
    return [hb, "-i", clip, "-t", "1", "-o", out, "--format", "av_mkv",
            "-e", "x264_10bit" if ten_bit else "x264", "-q", "0", "--encoder-preset", "ultrafast",
            "--audio", "none", "--subtitle", "none", "--no-markers",
            "--crop-mode", "none", "--auto-anamorphic", *(["--comb-detect", "--decomb"] if decomb else []), "--vfr"]


ALIGN = 2  # frames either way the encoded clip may be off from its reference


def _pair(enc_skip: int, ref_skip: int, prep: str) -> tuple[str, str]:
    """Filters for both inputs: drop frames from the start of one side, then pair frames by position."""
    e = f"trim=start_frame={enc_skip}," if enc_skip else ""
    r = f"trim=start_frame={ref_skip}," if ref_skip else ""
    return f"{e}{prep},setpts=N/(30*TB)", f"{r}{prep},setpts=N/(30*TB)"


def align(ffmpeg: str, encoded: str, reference: str, workdir: str) -> tuple[int, dict[int, float]]:
    """How many frames the encoded clip is off from its reference (+: the encode starts later). A hardware
    decoder can treat a clip's first frames differently from the software one (It's Spring Training, Charlie
    Brown! on the NAS: one frame off, so every new drawing was compared with the one before)."""
    scores: dict[int, float] = {}
    for k in range(-ALIGN, ALIGN + 1):
        e, r = _pair(max(0, -k), max(0, k), "scale=480:-2:flags=area,format=yuv420p")
        graph = f"[0:v]{e}[d];[1:v]{r}[r];[d][r]ssim=shortest=1"
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-i", encoded, "-i", reference,
                                  "-lavfi", graph, "-an", "-sn", "-f", "null", "-"], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, errors="replace", timeout=600, cwd=workdir,
                                 creationflags=NO_WINDOW).stderr
        except (OSError, subprocess.TimeoutExpired):
            continue
        v = quality._parse("ssim", out)
        if v is not None:
            scores[k] = v
    if not scores:
        return 0, {}
    best = max(scores, key=lambda k: (scores[k], -abs(k)))
    if scores.get(0, -1) >= scores[best] - 0.002:  # no real difference: keep them as they are
        best = 0
    return best, scores


def score(ffmpeg: str, encoded: str, reference: str, info: dict, workdir: str, name: str,
          floor: float) -> dict[str, Any]:
    """VMAF (or SSIM) of an encoded clip against its reference, with per-frame detail. Frames are lined up
    first (up to 2 either way), then paired by position."""
    scorer = quality.scoring_ffmpeg(ffmpeg)
    kind = quality.method(scorer)
    v = (info.get("video") or [{}])[0]
    height, ten_bit = v.get("height") or 0, (v.get("bit_depth") or 8) > 8
    frames = (count_frames(ffmpeg, encoded), count_frames(ffmpeg, reference))
    offset, nearby = align(ffmpeg, encoded, reference, workdir)
    fmt = "yuv420p10le" if ten_bit else "yuv420p"
    scale = ",scale=-2:1080:flags=bicubic" if height > 1080 else ""
    e, r = _pair(max(0, -offset), max(0, offset), f"format={fmt}{scale}")
    log_name = f"{name}.{'json' if kind == 'vmaf' else 'txt'}"  # relative: the command runs in workdir
    metric = "libvmaf=n_threads=4:n_subsample=2:shortest=1" if kind == "vmaf" else "ssim=shortest=1"
    metric += f":log_fmt=json:log_path={log_name}" if kind == "vmaf" else f":stats_file={log_name}"
    graph = f"[0:v]{e}[d];[1:v]{r}[r];[d][r]{metric}"
    cmd = [scorer, "-hide_banner", "-nostdin", "-nostats", "-i", encoded, "-i", reference,
           "-lavfi", graph, "-an", "-sn", "-f", "null", "-"]
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                             timeout=1800, cwd=workdir, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise ClipTestError(f"scoring failed: {ex}") from ex
    value = quality._parse(kind, res.stderr)
    if value is None:
        raise ClipTestError("scoring gave no result: " + ((res.stderr.strip().splitlines() or ["?"])[-1])[:300])
    per_frame = quality.frame_scores(kind, os.path.join(workdir, log_name))
    floor_here = floor if kind == "vmaf" else quality.ssim_floor(floor)
    return {"method": kind, "score": value, "spread": quality.frame_summary(kind, per_frame, floor_here),
            "passed": value >= floor_here, "frames": frames, "offset": offset,
            "nearby": {k: round(x, 4) for k, x in sorted(nearby.items())}}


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
        check: Callable[[], None] = lambda: None, clips: list[str] | None = None,
        pictures: str | None = None, describe: Callable[[int], str] | None = None) -> dict[str, Any]:
    """Test the settings on short clips. Returns passed, quality (the setting to use), tries, summary, report.
    Raises ClipTestError if the clips couldn't be made or scored (the caller then works as before).
    check() is called between steps and may raise to stop (cancelled, worker quitting).
    clips: already cut (by the NAS, for a worker), in the order of points().
    pictures: a path with {n}: each clip's worst frame (encoded next to reference) is saved there if the
    test fails, for the Review page."""
    os.makedirs(workdir, exist_ok=True)
    wanted = points(float(info.get("duration") or 0))
    paths = clips or cut_all(ffmpeg, src, wanted, workdir, note, check)
    if len(paths) != len(wanted):
        raise ClipTestError(f"expected {len(wanted)} clips, got {len(paths)}")
    if reference:
        note(f"Making lossless references of the clips with HandBrake's filters")
    clips_: list[dict[str, Any]] = []
    for i, ((start, _length), path) in enumerate(zip(wanted, paths)):
        check()
        ref = path
        if reference:
            ref = os.path.join(workdir, f"clip{i}.reference.mkv")
            if not reference(path, ref):
                raise ClipTestError(f"couldn't make the reference for the clip at {_clock(start)}")
        clips_.append({"at": start, "path": path, "ref": ref, "tries": [], "passed_at": None})
    clips = clips_  # type: ignore[assignment]
    note(f"Testing the settings on {len(clips)} short clips (at "
         + ", ".join(_clock(c["at"]) for c in clips) + ") before the full encode")

    say = describe or (lambda x: f"quality {x}")  # how a setting reads ("quality 22", "125% of the size target")
    q, tried, method = int(start_q), [], "vmaf"
    v = (info.get("video") or [{}])[0]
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
            s.update(q=q, deinterlaced=deint)
            c["tries"].append(s)
            if s["passed"]:
                c["passed_at"] = q
            elif pictures:  # overwritten by later tries, so it ends up showing the best quality tried
                sp = s.get("spread") or {}
                fps = float(v.get("fps") or 24)
                frame = sp.get("min_at") if isinstance(sp.get("min_at"), int) else 0
                c["worst_at"] = c["at"] + frame / fps
                os.makedirs(os.path.dirname(pictures.format(n=n)) or ".", exist_ok=True)
                if quality.snapshot(ffmpeg, c["ref"], out, 0.0, 0.0, 0, frame, fps, pictures.format(n=n)):
                    c["picture"] = pictures.format(n=n)
            _remove(out)
        failing = [c for c in clips if c["passed_at"] is None]
        if not failing:
            passed = True
            break
        if not search or len(tried) >= TRIES or q - STEP < LOWEST_Q:
            passed = False
            break
        worst = min(failing, key=lambda c: c["tries"][-1]["score"])
        note(f"At {say(q)}, {len(failing)} clip(s) fell short ({_fmt(method, worst['tries'][-1]['score'])} "
             f"at {_clock(worst['at'])}), so trying {say(q - STEP)}")
        q -= STEP

    final = [c["tries"][-1]["score"] for c in clips]
    fmt = lambda x: _fmt(method, x)  # noqa: E731
    label = "VMAF" if method == "vmaf" else "SSIM"
    minimum = f"{floor:g}" if method == "vmaf" else f"{quality.ssim_floor(floor):.3f}"
    if passed:
        summary = (f"Clips passed at {say(q)}: {label} " + ", ".join(fmt(x) for x in final)
                   + f" (minimum {minimum})" + (f"; tried {', '.join(map(str, tried))}" if len(tried) > 1 else ""))
    else:
        summary = (f"The clips didn't reach the minimum ({minimum}) even at {say(q)}: {label} "
                   + ", ".join(fmt(x) for x in final) + (f"; tried {', '.join(map(str, tried))}" if len(tried) > 1 else ""))
    result = {"passed": passed, "quality": q, "tried": tried, "method": method,
              "worst": min(final), "scores": final, "summary": summary,
              "clips": [{"at": c["at"], "score": c["tries"][-1]["score"], "worst_at": c.get("worst_at", c["at"]),
                         "tries": [[t["q"], round(t["score"], 4)] for t in c["tries"]]} for c in clips],
              "pictures": {i: c["picture"] for i, c in enumerate(clips) if c.get("picture") and not passed},
              "report": _report(method, v, clips, floor, reference is not None, say)}
    shutil.rmtree(workdir, ignore_errors=True)
    return result


def _report(method: str, v: dict, clips: list[dict], floor: float, handbrake_ref: bool,
            say: Callable[[int], str] = lambda x: f"quality {x}") -> str:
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
            line = f"Clip {n} at {_clock(c['at'])}, {say(t['q'])}: {fmt(t['score'])}"
            if t.get("frames"):
                line += f"; frames {t['frames'][0]} encoded vs {t['frames'][1]} reference"
            if t.get("nearby"):
                line += (f", lined up by {t.get('offset', 0):+d} (SSIM " + ", ".join(
                    f"{k:+d}: {x:.3f}" for k, x in t["nearby"].items()) + ")")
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
