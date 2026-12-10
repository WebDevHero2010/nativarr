"""Decide whether a file will direct play on a device, and whether it is worth shrinking."""
from __future__ import annotations

from typing import Any

from .probe import codec_name, container_name

# Severity order, worst first.
TRANSCODE = "transcode"  # the device can't play it as is; Plex will transcode
WARNING = "warning"  # plays, but with a caveat (lower quality, possible burn-in, buffering)
INFO = "info"
SEVERITY_RANK = {TRANSCODE: 0, WARNING: 1, INFO: 2}

# Codecs worth re-encoding to HEVC for space.
SHRINKABLE = {"h264", "mpeg4", "mpeg2video", "vc1", "msmpeg4v3", "wmv3"}
# Roughly how much smaller HEVC makes the video track at similar quality.
HEVC_SAVINGS = {"h264": 0.45, "mpeg4": 0.6, "mpeg2video": 0.65, "vc1": 0.55, "msmpeg4v3": 0.6, "wmv3": 0.55}
# Below this many bits per pixel per frame, the source is already lean: HEVC (especially from hardware
# encoders) can't shrink it much without visible loss. 0.07 is about 2.6 Mbps for 1080p at 24 fps.
MIN_BPP = 0.07

CONTAINER_NAMES = {"matroska,webm": "matroska", "mov,mp4,m4a,3gp,3g2,mj2": "mp4"}


def _container(name: str) -> str:
    return CONTAINER_NAMES.get(name, name.split(",")[0])


def _size(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def _issue(severity: str, category: str, message: str, fix: str = "") -> dict[str, str]:
    return {"severity": severity, "category": category, "message": message, "fix": fix}


def analyze(info: dict[str, Any], profile: dict[str, Any], settings: Any = None) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    vp = profile.get("video", {})
    container = _container(info.get("container", ""))

    if container not in profile.get("containers", []):
        issues.append(_issue(TRANSCODE, "container", f"{container_name(container) if container else 'Unknown'} container isn't supported",
                             "Remux to MKV (no quality loss)"))
    elif container in profile.get("legacy_containers", []):
        issues.append(_issue(INFO, "container", f"Older {container_name(container)} container",
                             "Remux to MKV for better seeking and track support"))

    videos = info.get("video") or []
    if not videos:
        issues.append(_issue(WARNING, "video", "No video track found", "Check the file isn't damaged"))
    for v in videos[:1]:
        codec = v.get("codec") or "unknown"
        if codec == "av1":
            issues.append(_issue(TRANSCODE, "video", "AV1 video: this device has no AV1 hardware decoder",
                                 "Re-encode to HEVC"))
        elif codec not in vp.get("codecs", []):
            issues.append(_issue(TRANSCODE, "video", f"{codec_name(codec)} video isn't supported", "Re-encode to HEVC"))
        elif codec in vp.get("legacy_codecs", []):
            issues.append(_issue(INFO, "video", f"Older {codec_name(codec)} video", "Re-encode to HEVC to save space"))

        if codec == "h264" and v.get("bit_depth", 8) > vp.get("h264_max_bit_depth", 8):
            issues.append(_issue(TRANSCODE, "video", "10-bit H.264 (Hi10P) has no hardware decoding",
                                 "Re-encode to HEVC"))
        if codec == "hevc" and v.get("bit_depth", 8) > vp.get("hevc_max_bit_depth", 10):
            issues.append(_issue(TRANSCODE, "video", f"{v['bit_depth']}-bit HEVC isn't supported",
                                 "Re-encode to 10-bit HEVC"))
        level = v.get("level")
        max_level = vp.get(f"{codec}_max_level")
        if level and max_level and level > max_level + 0.01:
            issues.append(_issue(TRANSCODE, "video",
                                 f"{codec_name(codec)} level {level:g} is above what the device can decode (max {max_level:g})",
                                 "Re-encode, or remux with the level corrected if the file is mislabeled"))
        from .probe import chroma
        c = chroma(v.get("pix_fmt"))
        if vp.get("chroma") and c not in vp["chroma"]:
            issues.append(_issue(TRANSCODE, "video", f"{c} color isn't supported by the hardware decoder",
                                 "Re-encode to 4:2:0"))
        if v.get("interlaced"):
            issues.append(_issue(INFO, "video", "Interlaced video", "Plays, but may look combed; deinterlace when converting"))
        if v.get("width", 0) > vp.get("max_width", 99999) or v.get("height", 0) > vp.get("max_height", 99999):
            issues.append(_issue(TRANSCODE, "video", f"Resolution {v['width']}x{v['height']} is above what the device supports",
                                 "Downscale to 4K"))

        hdr = profile.get("hdr", {})
        if v.get("hdr") == "dolby_vision":
            p = v.get("dv_profile")
            if p in hdr.get("dolby_vision_profiles", []):
                pass
            elif p in hdr.get("dolby_vision_base_layer_profiles", []):
                issues.append(_issue(INFO, "hdr", f"Dolby Vision profile {p}: plays as HDR10 (base layer only)",
                                     "No action needed; convert to profile 8 only if you want DV on this device"))
            else:
                issues.append(_issue(TRANSCODE, "hdr", f"Dolby Vision profile {p} isn't supported",
                                     "Convert to profile 8, or use an HDR10 version"))
        elif v.get("hdr") == "hdr10" and not hdr.get("hdr10"):
            issues.append(_issue(TRANSCODE, "hdr", "HDR10 isn't supported (tone mapping)", ""))
        elif v.get("hdr") == "hlg" and not hdr.get("hlg"):
            issues.append(_issue(TRANSCODE, "hdr", "HLG isn't supported", ""))

    audio = info.get("audio") or []
    ok_audio = profile.get("audio", {}).get("codecs", [])
    if audio:
        bad = [a for a in audio if a.get("codec") not in ok_audio]
        if len(bad) == len(audio):
            names = ", ".join(sorted({codec_name(a.get("codec")) for a in bad}))
            issues.append(_issue(TRANSCODE, "audio", f"No playable audio track ({names})",
                                 "Add an AC3 or AAC track"))
        elif bad:
            names = ", ".join(sorted({codec_name(a.get("codec")) for a in bad}))
            sev = WARNING if bad[0] is audio[0] or any(a.get("default") for a in bad) else INFO
            issues.append(_issue(sev, "audio", f"Some audio tracks need transcoding ({names})",
                                 "Make a supported track the default"))
    else:
        issues.append(_issue(INFO, "audio", "No audio track", ""))

    sp = profile.get("subtitles", {})
    for s in info.get("subtitles") or []:
        c = s.get("codec")
        if c in sp.get("may_burn_in", []):
            issues.append(_issue(WARNING, "subtitles",
                                 f"Styled {codec_name(c)} subtitles ({s.get('language')}) may be burned in, forcing a transcode",
                                 "Convert to SRT if styling isn't needed"))
            break
        if c not in sp.get("codecs", []) and c not in sp.get("may_burn_in", []):
            issues.append(_issue(WARNING, "subtitles",
                                 f"{codec_name(c)} subtitles ({s.get('language')}) will be burned in when turned on",
                                 "Convert to SRT"))
            break

    bitrate_mbps = (info.get("bitrate") or 0) / 1_000_000
    if bitrate_mbps > profile.get("max_bitrate_mbps", 9999):
        issues.append(_issue(WARNING, "bitrate", f"Very high bitrate ({bitrate_mbps:.0f} Mbps)",
                             "May buffer; use wired Ethernet"))
    elif bitrate_mbps > profile.get("wifi_warning_mbps", 9999):
        issues.append(_issue(INFO, "bitrate", f"High bitrate ({bitrate_mbps:.0f} Mbps)",
                             "Use wired Ethernet to avoid buffering"))

    savings = estimate_savings(info, settings)
    if savings["candidate"]:
        issues.append(_issue(INFO, "space", f"Could save about {_size(savings['bytes'])} as HEVC",
                             "Add to the convert queue"))

    if info.get("deep"):
        from .headers import findings  # imported here to avoid a circular import
        issues += findings(info["deep"], info, profile)

    pb = info.get("playback")
    if pb and pb.get("video") == "transcode":
        issues.append(_issue(TRANSCODE, "playback",
                             f"Plex transcoded the video on {pb.get('player') or 'a player'} ({pb.get('when', '')})",
                             "Seen during real playback. Try Make test clip, then Repair, or check that player's settings"))
    elif pb and pb.get("audio") == "transcode":
        issues.append(_issue(WARNING, "playback",
                             f"Plex transcoded the audio on {pb.get('player') or 'a player'} ({pb.get('when', '')})",
                             "Usually the audio track or the player's audio output settings"))

    issues.sort(key=lambda i: SEVERITY_RANK[i["severity"]])
    status = "ok"
    if any(i["severity"] == TRANSCODE for i in issues):
        status = TRANSCODE
    elif any(i["severity"] == WARNING for i in issues):
        status = WARNING
    return {"status": status, "issues": issues, "savings": savings}


def estimate_savings(info: dict[str, Any], settings: Any = None) -> dict[str, Any]:
    min_size = (getattr(settings, "min_file_size_mb", 700) or 0) * 1024 * 1024
    no = {"candidate": False, "bytes": 0, "reason": ""}
    videos = info.get("video") or []
    if not videos:
        return {**no, "reason": "No video"}
    v = videos[0]
    codec = v.get("codec")
    if codec not in SHRINKABLE:
        return {**no, "reason": f"Already {codec_name(codec)}" if codec else "Unknown codec"}
    size = info.get("size") or 0
    if size < min_size:
        return {**no, "reason": "Below minimum size"}
    duration = info.get("duration") or 0
    audio_bps = sum(a.get("bitrate") or 0 for a in info.get("audio") or [])
    total_bps = info.get("bitrate") or (size * 8 / duration if duration else 0)
    video_bps = v.get("bitrate") or max(total_bps - audio_bps, total_bps * 0.7)
    pixels_per_sec = (v.get("width") or 0) * (v.get("height") or 0) * (v.get("fps") or 24)
    if pixels_per_sec and video_bps / pixels_per_sec < MIN_BPP:
        return {**no, "reason": "Already low bitrate"}
    video_bytes = video_bps / 8 * duration if duration else size * 0.85
    est = int(min(video_bytes, size) * HEVC_SAVINGS.get(codec, 0.4))
    return {"candidate": est > 0, "bytes": est, "reason": f"{codec_name(codec)} to HEVC"}
