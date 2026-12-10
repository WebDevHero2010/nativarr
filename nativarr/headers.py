"""Deep check: read the first frames of an HEVC stream and report details ffprobe doesn't show
(tier, hidden Dolby Vision layers, HDR10+ and other embedded metadata)."""
from __future__ import annotations

import re
import subprocess
from collections import Counter
from typing import Any

from .converter import FFMPEG

_LINE = re.compile(r"\]\s+\d+\s+(\w+)\s+\S+\s+=\s+(-?\d+)\s*$")
FIELDS = {"general_tier_flag", "general_level_idc", "general_profile_idc", "pic_width_in_luma_samples",
          "pic_height_in_luma_samples", "nal_unit_type", "last_payload_type_byte", "chroma_format_idc"}


def deep_check(path: str, frames: int = 50, timeout: int = 120) -> dict[str, Any]:
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-i", path, "-map", "0:v:0", "-c", "copy",
           "-bsf:v", "trace_headers", "-frames:v", str(frames), "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stderr
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timed out reading the file"}
    values: dict[str, list[int]] = {}
    for line in out.splitlines():
        if "trace_headers" not in line:
            continue
        m = _LINE.search(line)
        if m and m.group(1) in FIELDS:
            values.setdefault(m.group(1), []).append(int(m.group(2)))
    if "general_tier_flag" not in values:
        return {"ok": False, "error": "No HEVC headers found (deep check only works on HEVC video)"}
    nals = Counter(values.get("nal_unit_type", []))
    seis = Counter(values.get("last_payload_type_byte", []))
    first = lambda k: (values.get(k) or [None])[0]  # noqa: E731
    level = first("general_level_idc")
    return {
        "ok": True,
        "frames": frames,
        "tier": "High" if first("general_tier_flag") == 1 else "Main",
        "level": round(level / 30, 1) if level else None,
        "coded_size": f"{first('pic_width_in_luma_samples')}×{first('pic_height_in_luma_samples')}",
        "dolby_vision_rpu": nals.get(62, 0) > 0,  # Dolby Vision metadata layer inside the video
        "dolby_vision_el": nals.get(63, 0) > 0,  # Dolby Vision enhancement layer (profile 7 dual layer)
        "t35_metadata": seis.get(4, 0) > 0,  # HDR10+ (or closed captions)
        "nal_types": dict(sorted(nals.items())),
        "sei_types": dict(sorted(seis.items())),
    }


def findings(h: dict[str, Any], probe_info: dict[str, Any]) -> list[dict[str, str]]:
    """Plain-language findings from a deep check, in the same shape as analyze issues."""
    out = []
    if not h.get("ok"):
        return out
    dv_declared = any(v.get("dv_profile") for v in probe_info.get("video") or [])
    if h["tier"] == "High":
        out.append({"severity": "warning", "category": "video",
                    "message": "HEVC High tier: some players (including Plex on the Shield) refuse it",
                    "fix": "Re-encode, or try marking it Main tier if the bitrate allows"})
    if h["dolby_vision_el"]:
        out.append({"severity": "warning", "category": "hdr",
                    "message": "Hidden Dolby Vision enhancement layer (profile 7 dual layer) in the video",
                    "fix": "Remove the Dolby Vision layers to make a clean HDR10 file"})
    elif h["dolby_vision_rpu"] and not dv_declared:
        out.append({"severity": "warning", "category": "hdr",
                    "message": "Hidden Dolby Vision metadata in a file labeled HDR10",
                    "fix": "Remove the Dolby Vision metadata, or label it properly as profile 8"})
    nals = {int(k): v for k, v in (h.get("nal_types") or {}).items()}  # keys are strings after saving
    if nals.get(35):
        out.append({"severity": "info", "category": "video",
                    "message": "Blu-ray style stream (frame delimiters, repeated headers)",
                    "fix": "If it won't direct play on the Shield, try Make test clip, then Repair"})
    if h["t35_metadata"]:
        out.append({"severity": "info", "category": "hdr", "message": "HDR10+ or caption metadata embedded",
                    "fix": "Usually harmless"})
    return out
