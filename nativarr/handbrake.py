"""HandBrake as the video encoder (optional; used by workers that have HandBrakeCLI).

HandBrake brings what plain ffmpeg settings kept getting wrong on difficult sources (VC-1 and MPEG-2 TV
masters, mixed interlaced/film content): it checks every frame for combing and deinterlaces only the frames
that need it, keeps the source's frame timing, and has well-tuned encoder settings.

Nativarr uses HandBrake for the video only. The original's audio, subtitles, fonts and chapters are then put
back with ffmpeg, untouched, so nothing else about the file changes and the NAS's checks still apply.
HandBrake is GPL-licensed and runs as a separate program (https://handbrake.fr)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any

from .probe import NO_WINDOW

# Nativarr encoder -> HandBrake encoder (8-bit, 10-bit)
ENCODERS = {"hevc_nvenc": ("nvenc_h265", "nvenc_h265_10bit"), "hevc_qsv": ("qsv_h265", "qsv_h265_10bit"),
            "hevc_amf": ("vce_h265", "vce_h265_10bit"), "libx265": ("x265", "x265_10bit")}
NAMES = {"nvenc_h265": "NVIDIA NVENC", "qsv_h265": "Intel Quick Sync", "vce_h265": "AMD VCE", "x265": "x265"}
PRESETS = {"nvenc": "slow", "qsv": "quality", "vce": "quality", "x265": "medium"}
PROGRESS = re.compile(r"Encoding: task \d+ of \d+, ([\d.]+) %(?: \(([\d.]+) fps, avg ([\d.]+) fps, ETA (\d+)h(\d+)m(\d+)s\))?")
DECOMB = re.compile(r"decomb: deinterlaced (\d+) \| blended (\d+) \| unfiltered (\d+) \| total (\d+)")


def find() -> str | None:
    """HandBrakeCLI: NATIVARR_HANDBRAKE, next to the Windows app, or on the PATH."""
    for path in (os.environ.get("NATIVARR_HANDBRAKE"), shutil.which("HandBrakeCLI"), shutil.which("HandBrakeCLI.exe")):
        if path and os.path.exists(path):
            return path
    return None


def version(hb: str) -> str:
    try:
        r = subprocess.run([hb, "--version"], capture_output=True, text=True, errors="replace", timeout=60,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(r"HandBrake ([\w.+-]+)", r.stdout + r.stderr)
    return m.group(1) if m else ""


def encoder_for(encoder: str, info: dict[str, Any]) -> str:
    v = (info.get("video") or [{}])[0]
    eight, ten = ENCODERS.get(encoder, ENCODERS["libx265"])
    return ten if (v.get("bit_depth") or 8) > 8 else eight


def label(hb_encoder: str) -> str:
    base = hb_encoder.replace("_10bit", "")
    return f"HandBrake ({NAMES.get(base, base)})"


def video_command(hb: str, src: str, out: str, hb_encoder: str, quality: int, tune: str | None = None,
                  bitrate: int | None = None, decomb: bool = True) -> list[str]:
    """Encode the first video track only, at the source's size and frame timing, deinterlacing combed frames.
    tune='animation' uses x265's animation tuning (the hardware encoders have none).
    bitrate (bits/s): aim for this average instead of a quality level (playback fixes keep about the
    original's size). decomb=False: the field check found no interlacing, so nothing is deinterlaced (comb
    detection can misread fine line art in clean digital animation)."""
    family = hb_encoder.split("_")[0]
    extra = ["--encoder-tune", tune] if tune and family == "x265" else []
    rate = ["--vb", str(max(100, bitrate // 1000))] if bitrate else ["-q", str(quality)]
    return [hb, "-i", src, "-t", "1", "-o", out,  # -t 1: the first (only) title, not a time limit
            "--format", "av_mkv",
            "-e", hb_encoder, *rate, "--encoder-preset", PRESETS.get(family, "medium"), *extra,
            "--audio", "none", "--subtitle", "none", "--no-markers",
            "--crop-mode", "none", "--auto-anamorphic",   # never crop or resize
            *(["--comb-detect", "--decomb"] if decomb else []),  # deinterlace only frames that show combing
            "--vfr"]                                      # keep the source's frame timing


def remux_command(ffmpeg: str, video: str, src: str, dst: str, stereo_mode: str | None = None) -> list[str]:
    """The new video with the original's audio, subtitles, fonts, chapters and metadata, all copied as is.
    stereo_mode: the original's MKV 3D flag (left_right, top_bottom...), put back on the new video."""
    is_mp4 = os.path.splitext(dst)[1].lower() in (".mp4", ".m4v", ".mov")
    maps = ["-map", "0:v:0", "-map", "1:a?", "-map", "1:s?"] + ([] if is_mp4 else ["-map", "1:t?"])
    extra = ["-tag:v", "hvc1", "-movflags", "+faststart"] if is_mp4 else []
    if stereo_mode and not is_mp4:
        extra += ["-metadata:s:v:0", f"stereo_mode={stereo_mode}"]
    return [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", video, "-i", src, *maps, "-c", "copy",
            "-map_metadata", "1", "-map_chapters", "1", *extra, dst]


def progress(line: str) -> tuple[float, float, float] | None:
    """(percent, fps, seconds left) from a HandBrakeCLI progress line."""
    m = PROGRESS.search(line)
    if not m:
        return None
    pct = float(m.group(1))
    fps = float(m.group(3) or m.group(2) or 0)
    eta = int(m.group(4) or 0) * 3600 + int(m.group(5) or 0) * 60 + int(m.group(6) or 0)
    return pct, fps, eta


def deinterlaced(log_text: str) -> tuple[int, int]:
    """(frames deinterlaced or blended, total frames) from HandBrake's log."""
    m = DECOMB.findall(log_text)
    if not m:
        return 0, 0
    d, b, _, total = (int(x) for x in m[-1])
    return d + b, total
