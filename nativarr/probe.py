"""Run ffprobe and boil its output down to the facts that decide direct play."""
from __future__ import annotations

import json
import os
import subprocess
from typing import Any

FFPROBE = os.environ.get("NATIVARR_FFPROBE", "ffprobe")
# On Windows (the worker app), keep ffmpeg/ffprobe from flashing a console window for every call.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ProbeError(Exception):
    pass


CODEC_NAMES = {
    "h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8", "mpeg4": "MPEG-4",
    "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "vc1": "VC-1", "msmpeg4v3": "DivX 3", "wmv3": "WMV 9",
    "aac": "AAC", "ac3": "AC3", "eac3": "E-AC3", "dts": "DTS", "truehd": "TrueHD", "flac": "FLAC", "opus": "Opus",
    "mp3": "MP3", "mp2": "MP2", "vorbis": "Vorbis", "alac": "ALAC", "wmapro": "WMA Pro", "wmav2": "WMA",
    "pcm_s16le": "PCM", "pcm_s24le": "PCM", "pcm_bluray": "PCM",
    "subrip": "SRT", "hdmv_pgs_subtitle": "PGS", "dvd_subtitle": "VobSub", "ass": "ASS", "ssa": "SSA",
    "mov_text": "MP4 text", "webvtt": "WebVTT", "eia_608": "CEA-608",
}
CONTAINER_NAMES = {"matroska": "MKV", "matroska,webm": "MKV", "mov,mp4,m4a,3gp,3g2,mj2": "MP4", "mp4": "MP4",
                   "avi": "AVI", "mpegts": "MPEG-TS", "asf": "WMV", "mpeg": "MPEG-PS", "flv": "FLV", "webm": "WebM"}


def codec_name(codec: str | None) -> str:
    """'h264' -> 'H.264', 'subrip' -> 'SRT' and so on; unknown codecs are shown in capitals."""
    return CODEC_NAMES.get(codec or "", (codec or "?").upper())


def container_name(fmt: str | None) -> str:
    return CONTAINER_NAMES.get(fmt or "", (fmt or "?").split(",")[0].upper())


FRIENDLY_ERRORS = [
    ("moov atom not found", "Incomplete MP4: the download or copy didn't finish"),
    ("EBML header parsing failed", "Damaged MKV: the start of the file is missing or corrupt"),
    ("Invalid data found when processing input", "Damaged or incomplete file (often an interrupted download)"),
    ("Permission denied", "Nativarr isn't allowed to read this file (check the share permissions and PUID)"),
    ("No such file", "The file disappeared while it was being checked"),
    ("timed out", "Reading the file took too long (it may be on a sleeping or very slow drive)"),
    ("End of file", "The file ends too early (incomplete download or copy)"),
]


def explain(error: str | None) -> str:
    """Turn an ffprobe error into a plain sentence."""
    if not error:
        return ""
    for needle, text in FRIENDLY_ERRORS:
        if needle.lower() in error.lower():
            return text
    return "ffmpeg couldn't read this file; it is probably damaged or not a real video"


def run_ffprobe(path: str, timeout: int = 120) -> dict[str, Any]:
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired as e:
        raise ProbeError("ffprobe timed out") from e
    if out.returncode != 0:
        raise ProbeError((out.stderr or "ffprobe failed").strip()[-500:])
    return json.loads(out.stdout or "{}")


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _fps(rate: str | None) -> float:
    if not rate or rate in ("0/0",):
        return 0.0
    try:
        num, _, den = rate.partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _bit_depth(s: dict) -> int:
    if s.get("bits_per_raw_sample"):
        return _int(s["bits_per_raw_sample"], 8)
    pix = s.get("pix_fmt") or ""
    for depth in (12, 10):
        if f"{depth}le" in pix or f"{depth}be" in pix:
            return depth
    return 8


def _hdr(s: dict) -> tuple[str | None, int | None]:
    dv_profile = None
    for sd in s.get("side_data_list") or []:
        if "DOVI" in (sd.get("side_data_type") or "") or "dv_profile" in sd:
            dv_profile = _int(sd.get("dv_profile"), 0) or None
    trc = s.get("color_transfer")
    if dv_profile:
        return "dolby_vision", dv_profile
    if trc == "smpte2084":
        return "hdr10", None
    if trc == "arib-std-b67":
        return "hlg", None
    return None, None


def level_number(codec: str | None, raw: Any) -> float | None:
    """ffprobe reports HEVC level 5.1 as 153 and H.264 level 5.1 as 51."""
    n = _int(raw, 0)
    if n <= 0:
        return None
    if codec == "hevc":
        return round(n / 30, 1)
    if codec == "h264":
        return round(n / 10, 1)
    return None


def _packet_stats(path: str, interval: str | None) -> tuple[int, float]:
    """(bytes, seconds) of the video packets in an interval (ffprobe -read_intervals syntax), or the whole file."""
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0"]
    if interval:
        cmd += ["-read_intervals", interval]
    cmd += ["-show_entries", "packet=size,pts_time", "-of", "csv=p=0", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=900,
                             creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0, 0.0
    total, times = 0, []
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        try:
            t, size = float(parts[0]), int(parts[1])
        except ValueError:
            continue
        times.append(t)
        total += size
    if len(times) < 10:
        return 0, 0.0
    span = max(times) - min(times)
    span += span / max(1, len(times) - 1)  # include the last frame's own duration
    return total, span


WHOLE_FILE_MEASURE = 4 * 1024**3  # up to this size, every packet is counted; larger files are sampled


def measure_video_bitrate(path: str, info: dict[str, Any] | None = None) -> int | None:
    """The video track's real bitrate (bits/s) from its packet sizes, for files that don't record it (common in
    MKV). Smaller files: every packet. Larger ones: five 20-second stretches spread over the file, not just
    the start (an anime opening is the costliest part of an episode: Beyblade measured 1.31 Mbps from its first
    two minutes in a file averaging 0.91 Mbps). Never more than the whole file's own average."""
    info = info or {}
    size = int(info.get("size") or 0) or (os.path.getsize(path) if os.path.exists(path) else 0)
    duration = float(info.get("duration") or 0)
    if size and size <= WHOLE_FILE_MEASURE or not duration:
        total, span = _packet_stats(path, None)
    else:
        total, span = 0, 0.0
        for f in (0.1, 0.3, 0.5, 0.7, 0.9):
            b, sp = _packet_stats(path, f"{duration * f:.1f}%+20")
            total, span = total + b, span + sp
    if not span:
        return None
    bps = total * 8 / span
    if size and duration:  # the video can't be bigger than the file
        known_audio = sum(a.get("bitrate") or 0 for a in info.get("audio") or [])
        bps = min(bps, max(size * 8 / duration - known_audio, size * 8 / duration * 0.5) * 0.99)
    return int(bps)


def chroma(pix_fmt: str | None) -> str:
    p = pix_fmt or ""
    return "4:4:4" if "444" in p else "4:2:2" if "422" in p else "4:2:0"


STEREO_MODES = {"left_right": "sbs", "right_left": "sbs", "top_bottom": "ou", "bottom_top": "ou",
                "block_lr": "mvc", "block_rl": "mvc", "row_interleaved_lr": "rows", "col_interleaved_lr": "cols",
                "checkerboard_lr": "checkerboard"}


def _stereo(s: dict) -> str | None:
    """3D: 'sbs' (side by side), 'ou' (over-under), 'mvc' (3D Blu-ray: a second view in the stream), others,
    or None for 2D. From the MKV's StereoMode, the stream's 3D side data, or an MVC profile."""
    mode = ((s.get("tags") or {}).get("stereo_mode") or "").lower()
    if mode in STEREO_MODES:
        return STEREO_MODES[mode]
    for sd in s.get("side_data_list") or []:
        if "stereo" in (sd.get("side_data_type") or "").lower():
            kind = (sd.get("type") or "").lower()
            return "ou" if "top" in kind else "sbs" if "side" in kind else "3d"
    profile = (s.get("profile") or "").lower()
    if "stereo high" in profile or "multiview" in profile:
        return "mvc"
    return None


def _lang(s: dict) -> str:
    return (s.get("tags") or {}).get("language", "und")


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    video, audio, subs = [], [], []
    for s in streams:
        kind = s.get("codec_type")
        disp = s.get("disposition") or {}
        if kind == "video":
            if disp.get("attached_pic"):
                continue  # cover art, not a real video track
            hdr, dv = _hdr(s)
            video.append({
                "codec": s.get("codec_name"),
                "profile": s.get("profile"),
                "width": _int(s.get("width")),
                "height": _int(s.get("height")),
                "bit_depth": _bit_depth(s),
                "pix_fmt": s.get("pix_fmt"),
                "level": level_number(s.get("codec_name"), s.get("level")),
                "interlaced": (s.get("field_order") or "progressive") not in ("progressive", "unknown"),
                "fps": round(_fps(s.get("avg_frame_rate") or s.get("r_frame_rate")), 3),
                "bitrate": _int(s.get("bit_rate")) or _int((s.get("tags") or {}).get("BPS")),
                "hdr": hdr,
                "dv_profile": dv,
                "stereo": _stereo(s),
                "stereo_mode": (s.get("tags") or {}).get("stereo_mode"),  # the MKV's own 3D flag, kept as is
            })
        elif kind == "audio":
            audio.append({
                "codec": s.get("codec_name"),
                "profile": s.get("profile"),
                "channels": _int(s.get("channels")),
                "language": _lang(s),
                "bitrate": _int(s.get("bit_rate")) or _int((s.get("tags") or {}).get("BPS")),
                "default": bool(disp.get("default")),
                "title": (s.get("tags") or {}).get("title"),
            })
        elif kind == "subtitle":
            subs.append({
                "codec": s.get("codec_name"),
                "language": _lang(s),
                "forced": bool(disp.get("forced")),
                "default": bool(disp.get("default")),
                "title": (s.get("tags") or {}).get("title"),
            })
    return {
        "container": fmt.get("format_name", ""),
        "duration": float(fmt.get("duration") or 0),
        "size": _int(fmt.get("size")),
        "bitrate": _int(fmt.get("bit_rate")),
        "video": video,
        "audio": audio,
        "subtitles": subs,
        "attachments": sum(1 for s in streams if s.get("codec_type") == "attachment"),
    }


def probe(path: str) -> dict[str, Any]:
    from . import mkv  # names the tracks ffprobe calls "unknown" (WebVTT in MKV, for one)
    return mkv.name_unknown_tracks(path, normalize(run_ffprobe(path)))
