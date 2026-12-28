"""Background queue that re-encodes video to HEVC, verifies the result, then swaps it in."""
from __future__ import annotations

import glob
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from typing import Any

from . import config, content, db, mkv, plex, probe, review, scanner, telecine
from .probe import NO_WINDOW

log = logging.getLogger("nativarr.convert")

FFMPEG = os.environ.get("NATIVARR_FFMPEG", "ffmpeg")
MP4_EXTS = {".mp4", ".m4v", ".mov"}
KEEP_EXTS = MP4_EXTS | {".mkv"}
PROGRESS_EVERY = 2.0  # seconds between progress updates in the database
# Fastest first when "Automatic" is chosen.
ENCODER_ORDER = ["hevc_nvenc", "hevc_amf", "hevc_vaapi", "hevc_qsv", "libx265"]
ENCODER_NAMES = {"hevc_nvenc": "NVIDIA NVENC", "hevc_amf": "AMD AMF", "hevc_vaapi": "VAAPI",
                 "hevc_qsv": "Intel Quick Sync (QSV)", "libx265": "Software (x265)"}
WINDOWS = os.name == "nt"  # the worker app; Windows has no VAAPI, and QSV/AMF set themselves up
VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA"}

state: dict[str, Any] = {"status": "idle", "detail": "", "job_id": None, "paused": False, "encoder": None,
                         "encoders_available": [], "hardware": [], "vaapi_device": None}
_wake = threading.Event()
_cancel: set[int] = set()


# ---------------------------------------------------------------- encoders

def _try(cmd: list[str]) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=30, creationflags=NO_WINDOW).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def render_devices() -> list[dict[str, str]]:
    """GPUs visible in the container, e.g. [{"path": "/dev/dri/renderD128", "vendor": "Intel"}]."""
    out = []
    for path in sorted(glob.glob("/dev/dri/renderD*")):
        vendor = "Unknown"
        try:
            with open(f"/sys/class/drm/{os.path.basename(path)}/device/vendor") as fh:
                vendor = VENDORS.get(fh.read().strip(), "Unknown")
        except OSError:
            pass
        out.append({"path": path, "vendor": vendor})
    return out


def detect_encoders(s: config.Settings | None = None) -> list[str]:
    """Try a tiny test encode with each encoder and keep the ones that work on this machine."""
    s = s or config.load()
    test_src = ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-frames:v", "5"]
    base = [FFMPEG, "-hide_banner", "-v", "error"]
    found: list[str] = []
    hardware: list[str] = []

    if _try([*base, *test_src, "-c:v", "hevc_nvenc", "-f", "null", "-"]):
        found.append("hevc_nvenc")
        hardware.append("NVIDIA GPU (NVENC)")

    if WINDOWS and _try([*base, *test_src, "-c:v", "hevc_amf", "-f", "null", "-"]):
        found.append("hevc_amf")
        hardware.append("AMD GPU (AMF)")
    if WINDOWS and _try([*base, *test_src, "-vf", "format=nv12", "-c:v", "hevc_qsv", "-f", "null", "-"]):
        found.append("hevc_qsv")
        hardware.append("Intel GPU (Quick Sync)")

    devices = render_devices()
    preferred = [d for d in devices if d["path"] == s.vaapi_device] + [d for d in devices if d["path"] != s.vaapi_device]
    state["vaapi_device"] = None
    for d in preferred:
        if d["vendor"] == "NVIDIA":
            continue  # NVIDIA cards use NVENC, not VAAPI
        if _try([*base, "-vaapi_device", d["path"], *test_src, "-vf", "format=nv12,hwupload",
                 "-c:v", "hevc_vaapi", "-f", "null", "-"]):
            found.append("hevc_vaapi")
            state["vaapi_device"] = d["path"]
            hardware.append(f"{d['vendor']} GPU (VAAPI, {d['path']})")
            break

    for d in devices:
        if d["vendor"] != "Intel":
            continue
        if _try([*base, "-init_hw_device", f"vaapi=va:{d['path']}", "-init_hw_device", "qsv=hw@va",
                 "-filter_hw_device", "hw", *test_src, "-vf", "format=nv12,hwupload=extra_hw_frames=64",
                 "-c:v", "hevc_qsv", "-f", "null", "-"]):
            found.append("hevc_qsv")
            state["qsv_device"] = d["path"]
            break

    if _try([*base, *test_src, "-c:v", "libx265", "-f", "null", "-"]):
        found.append("libx265")
    state["encoders_available"] = sorted(found, key=ENCODER_ORDER.index)
    state["hardware"] = hardware
    log.info("Encoders that work here: %s", ", ".join(state["encoders_available"]) or "none")
    return state["encoders_available"]


def choose_encoder(s: config.Settings) -> str:
    available = state["encoders_available"] or detect_encoders(s)
    if s.encoder != "auto" and s.encoder in available:
        return s.encoder
    return available[0] if available else "libx265"


def output_ext(src: str) -> str:
    ext = os.path.splitext(src)[1].lower()
    return ext if ext in KEEP_EXTS else ".mkv"


MIN_TARGET_BPP = 0.03  # never aim below this many bits per pixel per frame (keeps lean sources watchable)


# A playback fix re-encodes to HEVC for the device, not to save space: about the original's size, adjusted for how
# efficient the source codec is compared with HEVC. Never above the original: the 15% a fix may grow is left
# for the encoder, since hardware encoders overshoot a bitrate target (Beyblade: +12%).
FIX_BITRATE_FACTOR = {"av1": 1.0, "vp9": 1.0, "hevc": 1.0, "h264": 0.85}
FIX_BITRATE_CAP = 1.0


def source_video_bps(info: dict) -> float:
    v = (info.get("video") or [{}])[0]
    duration = info.get("duration") or 0
    audio = sum(a.get("bitrate") or 0 for a in info.get("audio") or [])
    total = info.get("bitrate") or (info.get("size", 0) * 8 / duration if duration else 0)
    return v.get("bitrate") or (total - audio if total > audio else total * 0.85)


def fix_bitrate(info: dict, path: str | None = None) -> int | None:
    """Bits/s for a playback fix: near the source's video bitrate, never so low the picture falls apart.
    path: measure the video's bitrate from the file when it doesn't record it (estimating from the whole file
    would count the audio as video: Beyblade)."""
    v = (info.get("video") or [{}])[0]
    src = v.get("bitrate") or (probe.measure_video_bitrate(path, info) if path else None) or source_video_bps(info)
    if not src or src < 100_000:
        return None
    target = src * FIX_BITRATE_FACTOR.get(v.get("codec") or "", 0.8)
    pixels = (v.get("width") or 0) * (v.get("height") or 0) * (v.get("fps") or 24)
    if pixels:
        target = max(target, pixels * MIN_TARGET_BPP)
    return int(min(target, src * FIX_BITRATE_CAP))


def size_budget(info: dict, fix: bool = False) -> dict | None:
    """Bitrates (bits/s) that keep the converted video smaller than the original.

    target: what the estimate promised (source video bitrate minus the expected HEVC savings)
    maxrate: a hard ceiling below the source bitrate, so the result can't come out bigger."""
    from .analyze import HEVC_SAVINGS
    v = (info.get("video") or [{}])[0]
    duration = info.get("duration") or 0
    audio = sum(a.get("bitrate") or 0 for a in info.get("audio") or [])
    total = info.get("bitrate") or (info.get("size", 0) * 8 / duration if duration else 0)
    src = v.get("bitrate") or (total - audio if total > audio else total * 0.85)
    if not src or src < 100_000:
        return None
    # A playback fix (e.g. HEVC or AV1 that's already efficient) only needs to stay about the same size.
    target = (fix_bitrate(info) or src * 0.9) if fix else src * (1 - HEVC_SAVINGS.get(v.get("codec"), 0.4))
    pixels = (v.get("width") or 0) * (v.get("height") or 0) * (v.get("fps") or 24)
    if pixels and not fix:  # a fix's target already has its floor, capped at the growth it's allowed
        target = max(target, pixels * MIN_TARGET_BPP)
    maxrate = max(src * 0.8, target * 1.2)
    return {"target": int(target), "maxrate": int(maxrate), "bufsize": int(maxrate * 2)}


def build_commands(src: str, dst: str, encoder: str, s: config.Settings, info: dict,
                   fix: bool = False, tune: str | None = None, vf: str | None = None,
                   video_only: bool = False, budget_scale: float = 1.0) -> list[list[str]]:
    """Return one or more ffmpeg commands to try in order (hardware decode first, then fallbacks).
    fix=True: a playback fix, so the result must be plain 4:2:0 video and needn't be much smaller."""
    attempts = _build_commands(src, dst, encoder, s, info, fix, tune, video_only, budget_scale)
    if fix:
        # Frames decoded straight onto the GPU keep the source's color format (4:4:4, 12-bit), which is the
        # problem being fixed, so convert in software first.
        plain = [a for a in attempts if "-hwaccel_output_format" not in a and "d3d11va" not in a]
        attempts = plain or attempts
    if vf:
        # A picture filter (detelecine, deinterlace) works on frames in memory, so decoding goes through the
        # CPU, and the filter runs before any upload to the GPU.
        filtered = []
        for a in attempts:
            if "-hwaccel_output_format" in a:
                continue
            a = list(a)
            if "-vf" in a:
                i = a.index("-vf")
                a[i + 1] = f"{vf},{a[i + 1]}"
            else:
                i = a.index("-i") + 2
                a[i:i] = ["-vf", vf]
            filtered.append(a)
        attempts = filtered or attempts
    return attempts


def _build_commands(src: str, dst: str, encoder: str, s: config.Settings, info: dict,
                    fix: bool, tune: str | None = None, video_only: bool = False,
                    budget_scale: float = 1.0) -> list[list[str]]:
    is_mp4 = os.path.splitext(dst)[1].lower() in MP4_EXTS
    v = (info.get("video") or [{}])[0]
    ten_bit = (v.get("bit_depth") or 8) > 8
    maps = ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"]
    if not is_mp4:
        maps += ["-map", "0:t?"]  # fonts for styled subtitles
    if video_only:  # the other tracks are put back afterwards (with MKVToolNix, for tracks ffmpeg can't copy)
        maps = ["-map", "0:v:0"]
    # "-c copy" must come before the video encoder option, or it overrides it.
    copy = [*maps, "-c", "copy"]
    tail = ["-map_metadata", "0", "-map_chapters", "0"]
    if is_mp4:
        tail += ["-tag:v", "hvc1", "-movflags", "+faststart"]
    else:
        tail += ["-max_muxing_queue_size", "4096"]
    tail += ["-progress", "pipe:1", "-nostats", dst]
    head = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error"]
    q = str(s.quality)
    budget = size_budget(info, fix)
    if budget and budget_scale != 1.0:  # the clip test asked for more (or less) than the usual size target
        budget = {k: int(v * budget_scale) for k, v in budget.items()}
    cap = (["-maxrate", str(budget["maxrate"]), "-bufsize", str(budget["bufsize"])] if budget else [])

    if encoder == "hevc_nvenc":
        profile = ["-profile:v", "main10"] if ten_bit else []
        rate = ["-b:v", str(budget["target"]), *cap] if budget else ["-b:v", "0"]
        enc = ["-c:v", "hevc_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", q, *rate, *profile]
        legacy = ["-c:v", "hevc_nvenc", "-preset", "slow", "-rc", "vbr", "-cq", q, *rate, *profile]
        pix = ["-pix_fmt", "p010le" if ten_bit else "yuv420p"]
        return [
            head + ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", src, *copy, *enc, *tail],
            head + ["-i", src, *copy, *enc, *pix, *tail],      # software decode (e.g. codecs the GPU can't decode)
            head + ["-i", src, *copy, *legacy, *pix, *tail],   # older drivers without the p1-p7 presets
        ]
    if encoder == "hevc_vaapi":
        dev = state.get("vaapi_device") or s.vaapi_device
        fmt = "p010" if ten_bit else "nv12"
        # Aim for a size (VBR) rather than a fixed quantizer: with a fixed quantizer, older chips such as
        # the DS918+ can produce files bigger than an already efficient original. Fixed quality is kept as
        # a fallback for chips without VBR support.
        modes = []
        if budget:
            modes.append(["-c:v", "hevc_vaapi", "-rc_mode", "VBR", "-b:v", str(budget["target"]), *cap])
        modes.append(["-c:v", "hevc_vaapi", "-rc_mode", "CQP", "-qp", q])
        attempts = []
        for enc in modes:
            attempts.append(head + ["-hwaccel", "vaapi", "-hwaccel_device", dev, "-hwaccel_output_format", "vaapi",
                                    "-i", src, *copy, *enc, *tail])
            attempts.append(head + ["-vaapi_device", dev, "-i", src, "-vf", f"format={fmt},hwupload",
                                    *copy, *enc, *tail])
            if ten_bit:  # older chips (like the DS918+) only encode 8-bit HEVC
                attempts.append(head + ["-vaapi_device", dev, "-i", src, "-vf", "format=nv12,hwupload",
                                        *copy, *enc, *tail])
        return attempts
    if encoder == "hevc_amf":
        fmt = ["-pix_fmt", "p010le", "-profile:v", "main10"] if ten_bit else ["-pix_fmt", "nv12"]
        modes = []
        if budget:
            modes.append(["-c:v", "hevc_amf", "-quality", "quality", "-rc", "vbr_peak",
                          "-b:v", str(budget["target"]), *cap])
        modes.append(["-c:v", "hevc_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", q, "-qp_p", q])
        attempts = []
        for enc in modes:
            attempts.append(head + ["-hwaccel", "d3d11va", "-i", src, *copy, *enc, *fmt, *tail])
            attempts.append(head + ["-i", src, *copy, *enc, *fmt, *tail])
        if ten_bit:  # older AMD cards only encode 8-bit HEVC
            attempts.append(head + ["-i", src, *copy, *modes[-1], "-pix_fmt", "nv12", *tail])
        return attempts
    if encoder == "hevc_qsv" and WINDOWS:
        fmt = "p010le" if ten_bit else "nv12"
        modes = []
        if budget:
            modes.append(["-c:v", "hevc_qsv", "-b:v", str(budget["target"]), *cap, "-preset", "medium"])
        modes.append(["-c:v", "hevc_qsv", "-global_quality", q, "-preset", "medium"])
        return [head + ["-i", src, "-vf", f"format={fmt}", *copy, *enc, *tail] for enc in modes]
    if encoder == "hevc_qsv":
        dev = state.get("qsv_device") or s.vaapi_device
        fmt = "p010le" if ten_bit else "nv12"
        modes = []
        if budget:
            modes.append(["-c:v", "hevc_qsv", "-b:v", str(budget["target"]), *cap, "-preset", "medium"])
        modes.append(["-c:v", "hevc_qsv", "-global_quality", q, "-preset", "medium"])
        return [head + ["-init_hw_device", f"vaapi=va:{dev}", "-init_hw_device", "qsv=hw@va",
                        "-filter_hw_device", "hw", "-i", src,
                        "-vf", f"format={fmt},hwupload=extra_hw_frames=64", *copy, *enc, *tail] for enc in modes]
    crf = str(max(s.quality - 2, 0))
    x265 = "log-level=error"
    if budget:  # constant quality, but never above the ceiling
        x265 += f":vbv-maxrate={budget['maxrate'] // 1000}:vbv-bufsize={budget['bufsize'] // 1000}"
    if fix and budget:  # a playback fix aims for about the original's size rather than a quality level
        enc = ["-c:v", "libx265", "-b:v", str(budget["target"]), "-preset", "medium", "-x265-params", x265]
    else:
        enc = ["-c:v", "libx265", "-crf", crf, "-preset", "medium", "-x265-params", x265]
    if tune in ("animation", "grain"):
        enc += ["-tune", tune]
    if ten_bit:
        enc += ["-pix_fmt", "yuv420p10le"]
    elif fix:
        enc += ["-pix_fmt", "yuv420p"]
    return [head + ["-i", src, *copy, *enc, *tail]]


# ---------------------------------------------------------------- queue

def repair_commands(src: str, dst: str, info: dict, level: float | None = None,
                    video_only: bool = False) -> list[list[str]]:
    """Copy everything as is, but rebuild the HEVC stream headers and drop access unit delimiters.
    With a level, also write that level into the headers (for files labeled higher than they need).
    No re-encoding, so it's fast and lossless."""
    is_mp4 = os.path.splitext(dst)[1].lower() in MP4_EXTS
    maps = ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"] + ([] if is_mp4 else ["-map", "0:t?"])
    if video_only:  # the other tracks are put back afterwards with MKVToolNix
        maps = ["-map", "0:v:0"]
    bsf = "hevc_metadata=aud=remove" + (f":level={level:g}" if level else "")
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", src, *maps, "-c", "copy",
           "-bsf:v:0", bsf, "-map_metadata", "0", "-map_chapters", "0"]
    cmd += ["-tag:v", "hvc1", "-movflags", "+faststart"] if is_mp4 else ["-max_muxing_queue_size", "4096"]
    return [cmd + ["-progress", "pipe:1", "-nostats", dst]]


JOB_KINDS = {"convert": "convert to HEVC", "repair": "repair (no re-encode)", "fix": "re-encode for direct play"}


def enqueue(file_ids: list[int], kind: str = "convert", origin: str | None = None, force: bool = False) -> int:
    """kind: convert (shrink to HEVC), repair (rebuild headers), or fix (whatever makes the file direct play:
    a lossless level fix, a convert, or a re-encode that needn't be smaller)."""
    added = 0
    wanted = kind
    for fid in file_ids:
        f = db.one("SELECT id, path, size, savings, analysis, action FROM files WHERE id=?", (fid,))
        if not f:
            continue
        kind = wanted
        if wanted == "auto":  # "Do what's needed": the job the Library's Needs column suggests
            kind = {"fix_level": "fix", "reencode": "fix", "convert": "convert"}.get(f["action"] or "", "")
            if not kind:
                continue
            wanted_here = kind
        else:
            wanted_here = wanted
        if wanted_here == "fix":
            plan = (db.loads(f["analysis"]) or {}).get("fix") or {}
            kind = {"relabel": "repair", "reencode": "fix"}.get(plan.get("action"), "convert" if f["savings"] else "")
            if not kind:
                continue
        if db.one("SELECT id FROM jobs WHERE file_id=? AND status IN ('queued','running')", (fid,)):
            continue
        new_id = db.execute("INSERT INTO jobs (file_id, path, status, old_size, created_at, kind, origin, force) "
                            "VALUES (?,?, 'queued', ?, ?, ?, ?, ?)",
                            (fid, f["path"], f["size"], db.now(), kind, origin, 1 if force else 0))
        event(new_id, f"Queued: {JOB_KINDS.get(kind, kind)}" + (" (automatically, as a new file)" if origin == "auto" else "")
              + (", without the picture check (Convert anyway)" if force else ""))
        added += 1
    _wake.set()
    return added


def cancel(job_id: int) -> None:
    j = db.one("SELECT status, worker, path FROM jobs WHERE id=?", (job_id,))
    if not j:
        return
    event(job_id, "Cancelled by you")
    if j["status"] == "running" and j["worker"]:
        # On a remote worker: stop it here; the worker hears about it at its next progress report.
        db.execute("UPDATE jobs SET status='cancelled', finished_at=?, progress=0, message=NULL, lease_until=NULL "
                   "WHERE id=?", (db.now(), job_id))
        from . import remote
        remote._remove_staged(job_id, j["path"])
    elif j["status"] == "queued":
        db.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=?", (db.now(), job_id))
    elif j["status"] == "running":
        _cancel.add(job_id)
        _wake.set()


def set_paused(paused: bool) -> None:
    state["paused"] = paused
    _wake.set()


def in_window(s: config.Settings, now: datetime | None = None, worker: bool = False) -> bool:
    if worker and s.worker_schedule == "always":
        return True
    custom = worker and s.worker_schedule == "custom"
    if not custom and not s.schedule_enabled:
        return True
    now = now or datetime.now()
    try:
        start = datetime.strptime(s.worker_schedule_start if custom else s.schedule_start, "%H:%M").time()
        end = datetime.strptime(s.worker_schedule_end if custom else s.schedule_end, "%H:%M").time()
    except ValueError:
        return True
    t = now.time()
    return start <= t < end if start < end else (t >= start or t < end)


def _blocked(s: config.Settings, job: dict | None = None, worker: bool = False) -> str | None:
    if state["paused"]:
        return "Paused"
    repair = bool(job and job.get("kind") == "repair")  # repairs are quick copies, so they skip the schedule
    if not repair and not in_window(s, worker=worker):
        if worker and s.worker_schedule == "custom":
            return f"Waiting for the worker hours ({s.worker_schedule_start}–{s.worker_schedule_end})"
        return f"Waiting for schedule ({s.schedule_start}–{s.schedule_end})"
    if s.pause_when_streaming and plex.configured(s) and plex.active_streams(s) > 0:
        return "Waiting: someone is watching Plex"
    return None


def _verify(src_info: dict, out_path: str) -> str | None:
    try:
        out = probe.probe(out_path)
    except probe.ProbeError as e:
        return f"Output can't be read: {e}"
    if not out["video"] or out["video"][0]["codec"] != "hevc":
        return "Output has no HEVC video"
    if abs(out["duration"] - src_info.get("duration", 0)) > max(2.0, src_info.get("duration", 0) * 0.01):
        return f"Length changed ({src_info.get('duration', 0):.0f}s → {out['duration']:.0f}s)"
    if len(out["audio"]) != len(src_info.get("audio") or []):
        return "Audio tracks missing in output"
    if len(out["subtitles"]) != len(src_info.get("subtitles") or []):
        return "Subtitle tracks missing in output"
    return None


def _seconds(value: str) -> float | None:
    """Parse ffmpeg times: '1234567' microseconds or 'HH:MM:SS.ffffff'."""
    value = (value or "").strip()
    if not value or value.startswith(("N/A", "-")):
        return None
    if ":" in value:
        try:
            h, m, sec = value.split(":")
            return int(h) * 3600 + int(m) * 60 + float(sec)
        except ValueError:
            return None
    try:
        return int(value) / 1e6
    except ValueError:
        return None


def progress_from(report: dict[str, str], duration: float, fps: float) -> tuple[float | None, float | None]:
    """Percent done and speed from one ffmpeg -progress block. Counting encoded video frames is the most
    reliable (copied audio can run ahead of the video, and some builds report the time as N/A)."""
    pct = None
    try:
        frame = int(report.get("frame", "0") or 0)
    except ValueError:
        frame = 0
    if frame > 0 and fps > 0 and duration > 0:
        pct = frame / (duration * fps) * 100
    else:
        t = _seconds(report.get("out_time_us", "")) or _seconds(report.get("out_time", ""))
        if t is not None and duration > 0:
            pct = t / duration * 100
    speed = None
    raw = (report.get("speed") or "").strip().rstrip("x")
    try:
        speed = float(raw) if raw and raw != "N/A" else None
    except ValueError:
        speed = None
    if pct is not None:
        pct = max(0.0, min(pct, 99.9))
    return pct, speed


def _pause_note(reason: str) -> str:
    if reason == "Paused":
        return "Paused by you. Click Resume to continue."
    return "Paused while someone watches Plex. Continues by itself when playback stops."


def _hold(proc: subprocess.Popen, job_id: int, s: config.Settings) -> None:
    """Freeze ffmpeg until the pause ends (Resume clicked, playback stopped) or the job is cancelled."""
    proc.send_signal(signal.SIGSTOP)
    note = None
    try:
        while job_id not in _cancel:
            reason = _blocked(s)
            if not reason or "schedule" in reason:
                break
            if _pause_note(reason) != note:
                note = _pause_note(reason)
                state["detail"] = note
                db.execute("UPDATE jobs SET message=? WHERE id=?", (note, job_id))
            _wake.wait(5 if reason == "Paused" else 15)  # Resume and Cancel wake this up at once
            _wake.clear()
    finally:
        proc.send_signal(signal.SIGCONT)
        state["detail"] = ""
        db.execute("UPDATE jobs SET message=NULL WHERE id=?", (job_id,))


SIGNALS = {9: "it was killed (often the system running out of memory)", 15: "it was stopped",
           11: "ffmpeg crashed", 6: "ffmpeg crashed"}


def ffmpeg_error(code: int, lines: list[str]) -> str:
    """A readable reason for a failed ffmpeg run: its last real error lines, or what ended it."""
    useful = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith(("libva info", "frame="))]
    if useful:
        return "\n".join(useful[-4:])
    if code < 0:
        return f"ffmpeg stopped: {SIGNALS.get(-code, f'signal {-code}')}"
    return f"ffmpeg stopped with exit code {code} and no error message"


def event(job_id: int | None, text: str, level: str = "info") -> None:
    """Add a line to a job's timeline (shown on the Convert page) and to the log."""
    if not job_id:
        return
    getattr(log, "warning" if level == "warning" else "error" if level == "error" else "info")(
        "Job %s: %s", job_id, text)
    try:
        db.execute("INSERT INTO job_events (job_id, at, level, text) VALUES (?,?,?,?)",
                   (job_id, db.now(), level, text[:4000]))
    except Exception:  # the timeline must never break a conversion
        log.exception("Couldn't record a job event")


CHECK_EVERY = 30.0          # seconds between checks for Plex streams, the schedule and workers
_handoff: set[int] = set()   # NAS conversions stopped so a faster worker can take them
HANDOFF_BEFORE = 75.0        # only hand over jobs that are less than this % done


def _run_ffmpeg(cmd: list[str], job_id: int, duration: float, s: config.Settings,
                fps: float = 0.0, can_hand_off: bool = False) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    last_check = 0.0
    stderr_tail: list[str] = []

    def read_err():
        for line in proc.stderr:  # type: ignore[union-attr]
            stderr_tail.append(line.rstrip())
            del stderr_tail[:-20]

    threading.Thread(target=read_err, daemon=True).start()
    report: dict[str, str] = {}
    last_write = 0.0
    done_pct = 0.0
    for line in proc.stdout:  # type: ignore[union-attr]
        key, sep, value = line.strip().partition("=")
        if sep:
            report[key] = value
        if key == "progress":  # end of one progress block (about every half second)
            # Kept for troubleshooting: shown in /api/status as worker.last_progress.
            state["last_progress"] = {k: report.get(k) for k in ("frame", "fps", "out_time_us", "out_time", "speed")}
            if time.time() - last_write > PROGRESS_EVERY or value == "end":
                last_write = time.time()
                pct, speed = progress_from(report, duration, fps)
                if pct is not None:
                    done_pct = pct
                    note = None
                    if speed and speed > 0 and duration:
                        left = duration * (1 - pct / 100) / speed
                        note = f"{speed:.1f}× real time · about {_eta(left)} left"
                    db.execute("UPDATE jobs SET progress=?, message=? WHERE id=?", (round(pct, 1), note, job_id))
            report = {}
        if job_id in _cancel:
            proc.send_signal(signal.SIGCONT)
            proc.terminate()
            break
        now = time.time()
        if state["paused"] or now - last_check > CHECK_EVERY:  # manual pause right away; Plex every 30 s
            last_check = now
            reason = "Paused" if state["paused"] else (_blocked(s) if s.pause_when_streaming else None)
            if reason and "schedule" not in reason:
                _hold(proc, job_id, s)
            if can_hand_off and done_pct < HANDOFF_BEFORE:
                from . import remote
                if not remote.nas_should_convert(config.load()) and remote.online():
                    log.info("Job %s: a worker is online, handing it over", job_id)
                    _handoff.add(job_id)
                    proc.terminate()
                    break
    proc.wait()
    return proc.returncode, ffmpeg_error(proc.returncode, stderr_tail)


def process(job: dict[str, Any], s: config.Settings) -> None:
    jid, src = job["id"], job["path"]
    current = db.one("SELECT path FROM files WHERE id=?", (job["file_id"],))
    if current and current["path"] != src:  # the file was renamed after it was queued
        src = current["path"]
        db.execute("UPDATE jobs SET path=? WHERE id=?", (src, jid))
    db.execute("UPDATE jobs SET status='running', started_at=?, progress=0, message=NULL WHERE id=?", (db.now(), jid))
    state.update(job_id=jid, status="running", detail=os.path.basename(src))

    def finish(status: str, message: str = "", new_size: int | None = None):
        if status == "failed":  # a failure must always say why
            message = (message or "").strip() or "Stopped without an error message; the container log has details"
        event(jid, f"{status.capitalize()}{': ' + message if message else ''}",
              "error" if status == "failed" else "info")
        db.execute("UPDATE jobs SET status=?, message=?, new_size=?, finished_at=?, progress=? WHERE id=?",
                   (status, message, new_size, db.now(), 100 if status == "done" else 0, jid))

    if not os.path.exists(src):
        return finish("failed", "File no longer exists (renamed or deleted?)")
    try:
        info = probe.probe(src)
    except probe.ProbeError as e:
        return finish("failed", str(e))

    repair = job.get("kind") == "repair"
    fix = job.get("kind") == "fix"
    if repair and (info.get("video") or [{}])[0].get("codec") != "hevc":
        return finish("failed", "Repair only works on HEVC video")
    level = relabel_for(info, s) if repair else None
    encoder = "copy (repair)" if repair else choose_encoder(s)
    db.execute("UPDATE jobs SET encoder=? WHERE id=?", (encoder, jid))
    event(jid, f"Started on the NAS with {ENCODER_NAMES.get(encoder, encoder)}"
               + (f", level relabel to {level:g}" if level else ""))
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tune, vf, budget_scale = None, None, 1.0
    if not repair:
        space = space_problem(src, os.path.getsize(src), s, temp_dir=str(config.CACHE_DIR))
        if space:
            return finish("failed", space)
    if not repair and not fix:
        kind_c = content.for_file(src, info, s)
        blocked = content.blocks_conversion(kind_c)
        if blocked:
            db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
            return finish("skipped", blocked)
        adj = content.adjust(kind_c, s)
        if adj["note"]:
            event(jid, adj["note"])
        s, tune = s.model_copy(update={"quality": adj["quality"]}), adj["tune"]
        if telecine.candidate(info):
            tc = telecine.check_source(FFMPEG, src, info)
            event(jid, telecine.note(tc, info))
            vf, _hb = telecine.plan(info, tc, False)
        elif (info.get("video") or [{}])[0].get("interlaced"):
            vf = telecine.FFMPEG_DEINTERLACE
            event(jid, "Interlaced video: deinterlacing at the original frame rate")
        else:
            # Flagged progressive: the flags can be wrong (Spring Training's DVD, Moby Dick's VC-1), so look.
            fields = telecine.check_source(FFMPEG, src, info)
            vf, _hb = telecine.plan(info, fields, False)
            event(jid, telecine.nas_progressive_note(fields, vf))
        job = {**job, "picture_filter": vf}
    if fix and not (info.get("video") or [{}])[0].get("bitrate"):
        measured = probe.measure_video_bitrate(src, info)  # MKVs often don't record it; the whole file's would count audio
        if measured:
            info = {**info, "video": [{**info["video"][0], "bitrate": measured}, *info["video"][1:]]}
            event(jid, f"Measured the original video's bitrate: {measured / 1e6:.2f} Mbps")
    if not repair and not fix and s.quality_check != "off" and not job.get("force"):
        try:
            clip = clip_test_here(jid, src, info, encoder, s, tune, vf)
        except _Stopped:
            return finish("cancelled")
        if clip:
            if not clip["passed"] and s.quality_check == "keep":
                db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
                db.execute("UPDATE jobs SET quality=? WHERE id=?", (clip["summary"][:500], jid))
                scanner.reanalyze_all()
                return finish("skipped", clip_failed_message(clip["summary"]))
            s = s.model_copy(update={"quality": clip["quality"]})
            budget_scale = clip.get("budget_scale", 1.0)
            job = {**job, "clip_checked": True}
            db.execute("UPDATE jobs SET clip_checked=1, quality=? WHERE id=?", (clip["summary"][:500], jid))
    t0 = time.time()
    ext = os.path.splitext(src)[1].lower() if repair and os.path.splitext(src)[1].lower() in KEEP_EXTS else output_ext(src)
    tmp = str(config.CACHE_DIR / f"job-{jid}{ext}")
    final_tmp = tmp
    # Tracks ffmpeg can't copy (WebVTT subtitles in MKV): encode only the video, then MKVToolNix puts the rest back.
    split = mkv.needs_mkvmerge(info) and mkv.is_mkv(tmp)
    if split and not mkv.available():
        return finish("failed", mkv.missing_message())
    if split:
        tmp = str(config.CACHE_DIR / f"job-{jid}.video.mkv")
    err = "ffmpeg failed"
    ok = False
    commands = (repair_commands(src, tmp, info, level, video_only=split) if repair
                else build_commands(src, tmp, encoder, s, info, fix, tune, vf, video_only=split,
                                    budget_scale=budget_scale))
    for cmd in commands:
        log.info("Encoding %s with %s", src, encoder)
        fps = float((info.get("video") or [{}])[0].get("fps") or 0)
        code, err = _run_ffmpeg(cmd, jid, info.get("duration") or 0, s, fps, can_hand_off=not repair)
        if jid in _cancel:
            _cancel.discard(jid)
            _cleanup(tmp)
            return finish("cancelled")
        if jid in _handoff:  # back in the queue for the worker
            _handoff.discard(jid)
            event(jid, "A remote worker came online, so the NAS stopped and put this back in the queue for it")
            _cleanup(tmp)
            db.execute("UPDATE jobs SET status='queued', progress=0, started_at=NULL, message=? WHERE id=?",
                       ("Handed to a remote worker, which is faster", jid))
            _wake.set()
            return
        if code == 0:
            ok = True
            event(jid, f"Finished encoding in {_eta(time.time() - t0)}")
            break
        event(jid, f"An encoding attempt failed, trying the next method: {err}", "warning")
    if not ok:
        _cleanup(tmp)
        return finish("failed", err or "ffmpeg failed")
    if split:
        err = put_tracks_back(jid, tmp, src, final_tmp, info, ((info.get("video") or [{}])[0]).get("stereo_mode"))
        _cleanup(tmp)
        if err:
            _cleanup(final_tmp)
            return finish("failed", "Putting the original tracks back failed: " + err)
        tmp = final_tmp

    finalize({**job, "relabel": level}, src, info, tmp, s, repair, finish)


def _free(path: str) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def space_problem(src: str, size: int, s: config.Settings, staging_too: bool = False,
                  temp_dir: str | None = None) -> str | None:
    """Is there room for the encode? A clear message if not, before hours of work, instead of a failure at 90%.
    Guesses the new file at 80% of the original (most come out well under); staging_too: a worker's result
    and the NAS's remux of it sit next to the original for a moment, so about twice that."""
    est = int(size * 0.8)
    margin = max(0, int(s.min_free_gb or 0)) * 1024**3
    checks = [(os.path.dirname(src), est * (2 if staging_too else 1))]
    if temp_dir:
        checks.append((temp_dir, est))
    for folder, need in checks:
        free = _free(folder)
        if free is not None and free < need + margin:
            return (f"Not enough free space in {folder}: {free / 1e9:.1f} GB free, about "
                    f"{(need + margin) / 1e9:.1f} GB needed (the new file, plus the {s.min_free_gb} GB to keep free "
                    "set in Settings). Free some space, or lower that setting, and queue it again.")
    return None


def put_tracks_back(jid: int, video: str, src: str, dst: str, info: dict, stereo_mode: str | None = None) -> str:
    """The new video plus the original's audio, subtitles, fonts and chapters, into dst. With ffmpeg, or with
    MKVToolNix for files whose tracks ffmpeg doesn't know (WebVTT subtitles: Lazarus). Returns an error or ''."""
    from . import handbrake
    if mkv.needs_mkvmerge(info) and mkv.is_mkv(dst):
        if not mkv.available():
            return mkv.missing_message()
        names = ", ".join(sorted({f"{x.get('codec')} ({x.get('language')})" for k in ("audio", "subtitles")
                                  for x in info.get(k) or [] if x.get("unknown_to_ffmpeg")}))
        event(jid, f"Some tracks are in a format ffmpeg can't copy ({names}), so MKVToolNix puts the tracks back")
        return mkv.remux(video, src, dst, stereo_mode)
    r = subprocess.run(handbrake.remux_command(FFMPEG, video, src, dst, stereo_mode), stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, errors="replace")
    if r.returncode != 0 or not os.path.exists(dst):
        return ffmpeg_error(r.returncode, r.stderr.splitlines())
    return ""


class _Stopped(Exception):
    pass


def clip_failed_message(summary: str) -> str:
    return (f"{summary}, so the original was kept and the full encode wasn't run. "
            "If the original looks no better to you, use Convert anyway.")


BUDGET_STEP = 1.25  # each clip-test step for a size-target encoder: a quarter more bits


def clip_test_here(jid: int, src: str, info: dict, encoder: str, s: config.Settings,
                   tune: str | None = None, vf: str | None = None) -> dict | None:
    """The clip test on the NAS, with the NAS's own ffmpeg settings. None if it couldn't run (the whole file
    is then checked afterwards, as before). Raises _Stopped if the job was cancelled meanwhile."""
    from . import cliptest
    # A size target (VBR) doesn't change with the quality number, so then there's only one setting to test.
    # Encoders working to a size target (VBR, like the DS918+'s VAAPI) don't change with the quality number, so
    # each step raises the size target by a quarter instead (It's Spring Training, Charlie Brown! had one try).
    by_size = not (encoder in ("libx265", "hevc_nvenc") or not size_budget(info))

    def scale(q: int) -> float:
        return BUDGET_STEP ** ((s.quality - q) / cliptest.STEP) if by_size else 1.0

    def encode(clip: str, out: str, q: int) -> tuple[bool, str, tuple[int, int]]:
        last = "ffmpeg failed"
        for cmd in build_commands(clip, out, encoder, s.model_copy(update={"quality": q}), info, False, tune, vf,
                                  budget_scale=scale(q)):
            try:
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                   timeout=1800, creationflags=NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired) as e:
                last = str(e)
                continue
            if r.returncode == 0 and os.path.exists(out):
                return True, "", (0, 0)
            last = ffmpeg_error(r.returncode, r.stderr.splitlines())
        return False, last, (0, 0)

    def check() -> None:
        if jid in _cancel:
            _cancel.discard(jid)
            raise _Stopped()

    db.execute("UPDATE jobs SET message=? WHERE id=?", ("Testing the settings on short clips", jid))
    work = cliptest.workdir_for(config.CACHE_DIR, jid)
    try:

        def reference(clip: str, out: str) -> bool:
            r = subprocess.run(telecine.reference_command(FFMPEG, clip, out, vf or ""), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=1800, creationflags=NO_WINDOW)
            return r.returncode == 0

        r = cliptest.run(FFMPEG, src, info, work, s.quality, s.quality_min, encode, reference if vf else None,
                         search=True, describe=(lambda q: f"{scale(q) * 100:.0f}% of the size target") if by_size
                         else None,
                         note=lambda text: event(jid, text), check=check,
                         pictures=review.picture_path(jid, 0).replace("-s0.jpg", "-s{n}.jpg"))
    except cliptest.ClipTestError as e:
        event(jid, f"The clip test couldn't run ({e}); the whole file will be checked afterwards instead", "warning")
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    event(jid, r["summary"], "info" if r["passed"] else "warning")
    event(jid, r["report"], "detail")
    r["budget_scale"] = scale(r["quality"])
    if not r["passed"]:
        review.save(jid, review.clip_data(r, s.quality_min, r.get("pictures") or {}))
    return r


def _finisher(jid: int):
    def finish(status: str, message: str = "", new_size: int | None = None):
        if status == "failed":
            message = (message or "").strip() or "Stopped without an error message; the container log has details"
        event(jid, f"{status.capitalize()}{': ' + message if message else ''}",
              "error" if status == "failed" else "info")
        db.execute("UPDATE jobs SET status=?, message=?, new_size=?, finished_at=?, progress=? WHERE id=?",
                   (status, message, new_size, db.now(), 100 if status == "done" else 0, jid))
    return finish


def convert_anyway(jid: int) -> int:
    """Queue the job's file again, converting without the picture check."""
    j = db.one("SELECT file_id FROM jobs WHERE id=?", (jid,))
    if not j:
        return 0
    db.execute("UPDATE files SET no_convert=0 WHERE id=?", (j["file_id"],))
    db.execute("UPDATE jobs SET reviewed=1 WHERE id=?", (jid,))
    return enqueue([j["file_id"]], "convert", force=True)


def _keep_for_review(jid: int, src: str, produced: str) -> str | None:
    """Move an encode that failed the picture check next to the original, hidden (Nativarr's scans and
    Plex skip names starting with a dot), so a person can still use it instead of converting again."""
    dest = os.path.join(os.path.dirname(src), f".nativarr-review-job{jid}{os.path.splitext(produced)[1]}")
    try:
        if os.path.dirname(os.path.abspath(produced)) == os.path.dirname(os.path.abspath(src)):
            os.replace(produced, dest)
        else:
            shutil.move(produced, dest)
    except OSError as e:
        log.warning("Couldn't keep job %s's encode for review: %s", jid, e)
        _cleanup(produced)
        return None
    db.execute("UPDATE jobs SET review_path=? WHERE id=?", (dest, jid))
    return dest


def use_kept(jid: int) -> None:
    """Swap in the encode that was kept for review, with the usual checks except the picture comparison."""
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j or not j.get("review_path") or not os.path.exists(j["review_path"]):
        raise ValueError("The kept file isn't there anymore")
    f = db.one("SELECT path FROM files WHERE id=?", (j["file_id"],))
    src = f["path"] if f else j["path"]
    if not os.path.exists(src):
        raise ValueError("The original isn't there anymore")
    info = probe.probe(src)
    kept = j["review_path"]
    db.execute("UPDATE jobs SET status='running', message='Using the kept file', review_path=NULL, reviewed=1 "
               "WHERE id=?", (jid,))
    event(jid, "Using the kept file instead of the original, as asked (the picture check is skipped this time)")
    s = config.load()

    def go() -> None:
        try:
            finalize({**j, "force": True}, src, info, kept, s, False, _finisher(jid), staged=True)
        except Exception as e:  # never leave it running
            log.exception("Using the kept file for job %s failed", jid)
            _finisher(jid)("failed", f"Unexpected error: {e}")
    threading.Thread(target=go, daemon=True, name=f"use-kept-{jid}").start()


def discard_kept(jid: int) -> None:
    j = db.one("SELECT review_path FROM jobs WHERE id=?", (jid,))
    if j and j.get("review_path"):
        _cleanup(j["review_path"])
        db.execute("UPDATE jobs SET review_path=NULL, reviewed=1 WHERE id=?", (jid,))
        event(jid, "Discarded the kept file; the original stays")


def finalize(job: dict[str, Any], src: str, info: dict, produced: str, s: config.Settings, repair: bool,
             finish, staged: bool = False) -> None:
    """Check a finished encode and swap it in for the original. Used for local jobs and for results that a
    remote worker has written next to the original (staged=True: already in the right folder)."""
    jid = job["id"]
    event(jid, "Checking the result (readable, HEVC, same length and tracks)")
    problem = _verify(info, produced)
    if problem:
        _cleanup(produced)
        return finish("failed", "Check failed: " + problem)

    old_size, new_size = os.path.getsize(src), os.path.getsize(produced)
    fix = job.get("kind") == "fix"
    if fix and new_size > old_size * FIX_MAX_GROWTH:
        _cleanup(produced)
        return finish("skipped", f"Came out {new_size * 100 / old_size - 100:.0f}% larger than the original, "
                                 "so the original was kept", new_size)
    if not repair and not fix and new_size > old_size * (1 - s.min_savings_percent / 100):
        _cleanup(produced)
        return skip_too_big(job, old_size, new_size, s, finish)

    if not repair and s.quality_check != "off" and (job.get("clip_checked") or job.get("force")):
        event(jid, "The picture was checked on short clips before the encode, so it isn't compared again"
              if job.get("clip_checked") else "Converted without the picture check, as asked")
    elif not repair and s.quality_check != "off":
        from . import quality
        db.execute("UPDATE jobs SET message=? WHERE id=?", ("Checking picture quality", jid))
        pictures = config.CONFIG_DIR / "quality"
        pictures.mkdir(parents=True, exist_ok=True)
        # If the encode was deinterlaced (HandBrake found combing), compare with a deinterlaced original, so
        # removing the combing isn't counted as damage.
        deint = int(job.get("deinterlaced") or 0)
        ref_filter = quality.DEINTERLACE if deint and deint * 50 >= max(1, int(job.get("frames") or 0)) else ""
        if job.get("picture_filter"):  # detelecined or deinterlaced with ffmpeg: compare with the same
            ref_filter = job["picture_filter"]
        if ref_filter:
            event(jid, "The encode was deinterlaced, so the original is deinterlaced the same way for the comparison")

        q = quality.compare(FFMPEG, src, produced, info, str(pictures / f"job-{jid}.jpg"), ref_filter,
                            s.quality_min, review.picture_path(jid, 0).replace("-s0.jpg", "-s{n}.jpg")
                            if s.quality_check == "keep" else None)
        if not q:
            event(jid, "The picture quality couldn't be measured, so the check was skipped", "warning")
        if q:
            event(jid, f"Picture quality: {q['label']} ({q['detail']}); minimum {s.quality_min} (VMAF scale)"
                       + ("; the worst sample's frame is shown below, converted on the left" if q.get("picture") else ""))
            if q.get("report"):
                event(jid, q["report"], "detail")
            db.execute("UPDATE jobs SET quality=? WHERE id=?", (f"{q['label']} ({q['detail']})", jid))
            if s.quality_check == "keep" and not quality.passes(q, s.quality_min):
                kept = _keep_for_review(jid, src, produced)
                review.save(jid, review.whole_file_data(q, s.quality_min, q.get("pictures") or {}))
                if kept:
                    event(jid, "Kept the new file for review: see the Review page, where you can watch it in VLC "
                               "and use it anyway if it looks fine")
                if not fix:
                    db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
                    scanner.reanalyze_all()
                worst = f"VMAF {q['worst']:.0f}" if q["method"] == "vmaf" else f"SSIM {q['worst']:.3f}"
                return finish("skipped", f"Picture quality dropped too much ({worst} in the worst sample; "
                                         f"{q['detail']}), so the original was kept", new_size)

    try:
        final = replace_original(src, produced, s, staged=staged, jid=jid)
    except OSError as e:
        _cleanup(produced)
        return finish("failed", f"Couldn't replace the original: {e}")

    event(jid, f"Replaced the original: {os.path.basename(final)}")
    st = os.stat(final)
    db.execute("UPDATE files SET path=? WHERE id=?", (final, job["file_id"]))
    lib = next((lb for lb in s.libraries if final.startswith(lb.path.rstrip("/") + "/")), None)
    scanner.scan_file(final, lib.path if lib else os.path.dirname(final), lib.type if lib else "movies",
                      st.st_size, st.st_mtime)
    if final != src:
        db.execute("UPDATE jobs SET path=? WHERE id=?", (final, jid))
    if repair and job.get("relabel"):
        finish("done", f"Level fixed to {job['relabel']:g}: headers rewritten, nothing re-encoded", new_size)
    elif repair:
        finish("done", "Repaired: stream headers rebuilt, nothing re-encoded", new_size)
    elif fix:
        change = (f"saved {_human(old_size - new_size)}" if new_size <= old_size
                  else f"{_human(new_size - old_size)} larger")
        finish("done", f"Re-encoded for direct play ({change})", new_size)
    else:
        finish("done", f"Saved {_human(old_size - new_size)} ({100 - new_size * 100 / old_size:.0f}%)", new_size)
    if s.refresh_plex_after_changes and plex.configured(s):
        def report(text: str, jid: int = jid) -> None:
            event(jid, text)
            db.execute("UPDATE jobs SET message=COALESCE(message, '') || ? WHERE id=?", (" · " + text, jid))
        plex.after_change(src, final, lib.plex_section if lib else None, report)


FIX_MAX_GROWTH = 1.15  # a playback fix may come out a little bigger; direct play matters more


def relabel_for(info: dict, s: config.Settings) -> float | None:
    """Level to write during a repair, when the file is labeled above what the device supports."""
    from . import analyze, profiles
    return analyze.relabel_level(info, profiles.get(s.device_profile))


def skip_too_big(job: dict[str, Any], old_size: int, new_size: int, s: config.Settings, finish) -> None:
    """Keep the original, and stop suggesting this file for conversion."""
    db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
    scanner.reanalyze_all()
    if new_size >= old_size:
        note = "Came out larger than the original, so the original was kept"
    else:
        note = f"Only {100 - new_size * 100 / old_size:.0f}% smaller (needs {s.min_savings_percent}%), so the original was kept"
    finish("skipped", note, new_size)


def _eta(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} sec"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 90 else f"{minutes // 60} h {minutes % 60} min"


def _human(n: float) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB" if n >= 1e6 else f"{n / 1e3:.0f} KB"


def replace_original(src: str, tmp: str, s: config.Settings, staged: bool = False, jid: int | None = None) -> str:
    """Copy the new file next to the original, then swap it in atomically. With staged=True the new file is
    already in the original's folder (written there by a remote worker) and is renamed into place."""
    folder = os.path.dirname(src)
    final = os.path.splitext(src)[0] + os.path.splitext(tmp)[1]
    if staged:
        staging = tmp
    else:
        staging = os.path.join(folder, f".nativarr-{os.path.basename(final)}.part")
        shutil.copyfile(tmp, staging)
    st = os.stat(src)
    try:
        os.chmod(staging, st.st_mode & 0o777)
        os.chown(staging, st.st_uid, st.st_gid)
    except OSError:
        pass  # best effort; not allowed when running as a normal user
    backup = backup_original(src, s) if s.backup_dir else None
    os.replace(staging, final)
    if backup and jid:
        db.execute("UPDATE jobs SET backup_path=? WHERE id=?", (backup, jid))
    if backup:
        try:
            os.utime(backup)  # the clock for "delete backups after N days" starts now
        except OSError:
            pass
    if final != src:
        os.remove(src)
    _cleanup(tmp)
    return final


def backup_original(src: str, s: config.Settings) -> str:
    """Keep the original in the backup folder, under its show or movie folder's name. On the same disk it's a
    hard link (instant, no extra space until the original is replaced); elsewhere, a copy."""
    folder = os.path.join(s.backup_dir, os.path.basename(os.path.dirname(src)) or "files")
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, os.path.basename(src))
    if os.path.exists(dest):
        stem, ext = os.path.splitext(dest)
        dest = f"{stem} ({datetime.now():%Y-%m-%d %H%M%S}){ext}"
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)
    return dest


def clean_backups(s: config.Settings, now: float | None = None) -> int:
    """Delete backups older than backup_days. Returns how many were deleted."""
    if not s.backup_dir or not s.backup_days or not os.path.isdir(s.backup_dir):
        return 0
    cutoff = (now or time.time()) - s.backup_days * 86400
    gone = 0
    for root, dirs, files in os.walk(s.backup_dir, topdown=False):
        for name in files:
            p = os.path.join(root, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    gone += 1
            except OSError:
                pass
        if root != s.backup_dir and not os.listdir(root):
            try:
                os.rmdir(root)
            except OSError:
                pass
    if gone:
        log.info("Deleted %d backup(s) older than %d days", gone, s.backup_days)
    return gone


def _cleanup(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def next_job(s: config.Settings) -> tuple[dict | None, str | None]:
    """The next job for the NAS itself. Repairs come first. Conversions are left to remote workers while
    one is online, unless the NAS is set to convert as well."""
    from . import remote
    remote.reap()
    kinds = "" if remote.nas_should_convert(s) else " AND kind='repair'"
    job = db.one(f"SELECT * FROM jobs WHERE status='queued' AND worker IS NULL{kinds} "
                 "ORDER BY CASE kind WHEN 'repair' THEN 0 ELSE 1 END, id LIMIT 1")
    if not job and kinds and db.one("SELECT id FROM jobs WHERE status='queued' LIMIT 1"):
        return None, "Remote workers are handling conversions"
    return job, None


def worker_loop() -> None:
    detect_encoders()
    while True:
        s = config.load()
        state["encoder"] = choose_encoder(s)
        job, note = next_job(s)
        if not job:
            state.update(status="idle", detail=note or "", job_id=None)
            _wake.wait(30 if note else 60)
            _wake.clear()
            continue
        reason = _blocked(s, job)
        if reason:
            state.update(status="waiting", detail=reason, job_id=None)
            _wake.wait(60)
            _wake.clear()
            continue
        # Claim it, unless a remote worker took it a moment ago.
        if not db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='queued'", (job["id"],)):
            continue
        try:
            process(job, s)
        except Exception as e:  # never let one bad file kill the worker
            log.exception("Job %s crashed", job["id"])
            db.execute("UPDATE jobs SET status='failed', message=?, finished_at=? WHERE id=?",
                       (f"Unexpected error: {e}", db.now(), job["id"]))
        state.update(status="idle", detail="", job_id=None)
