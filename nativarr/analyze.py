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

# HEVC levels (main tier): max picture size (luma samples), max samples per second, max bitrate (kbps).
HEVC_LEVELS = {3.1: (983_040, 33_177_600, 10_000), 4.0: (2_228_224, 66_846_720, 12_000),
               4.1: (2_228_224, 133_693_440, 20_000), 5.0: (8_912_896, 267_386_880, 25_000),
               5.1: (8_912_896, 534_773_760, 40_000), 5.2: (8_912_896, 1_069_547_520, 60_000),
               6.0: (35_651_584, 1_069_547_520, 60_000), 6.1: (35_651_584, 2_139_095_040, 120_000),
               6.2: (35_651_584, 4_278_190_080, 240_000)}
# Video problems a re-encode to HEVC fixes (resolution needs scaling, which Nativarr doesn't do).
REENCODE_FIXES = ("AV1 video", "video isn't supported", "Hi10P", "-bit HEVC isn't supported", "level",
                  "color isn't supported")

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
            ntsc = abs(float(v.get("fps") or 0) - 29.97) < 0.05
            issues.append(_issue(INFO, "video", "Interlaced video",
                                 "Plays, but may look combed. Converting fixes it: Nativarr checks the fields first, "
                                 "restores the original 23.976 film frames if it's telecined film (NTSC DVDs of movies "
                                 "and cartoons), and deinterlaces otherwise" if ntsc else
                                 "Plays, but may look combed. Converting deinterlaces it"))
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

    fix = fix_plan(info, profile, issues, savings)
    if fix and fix["action"] == "relabel":
        for i in issues:
            if i["category"] == "video" and "level" in i["message"]:
                i["fix"] = (f"The video fits level {fix['level']:g}, so the label is likely wrong: "
                            "Fix level rewrites it in seconds, without re-encoding")
    issues.sort(key=lambda i: SEVERITY_RANK[i["severity"]])
    status = "ok"
    if any(i["severity"] == TRANSCODE for i in issues):
        status = TRANSCODE
    elif any(i["severity"] == WARNING for i in issues):
        status = WARNING
    return {"status": status, "issues": issues, "savings": savings, "fix": fix}


def relabel_level(info: dict[str, Any], profile: dict[str, Any]) -> float | None:
    """The level to write into an HEVC file that claims a higher level than the device supports, if the video
    provably fits it. Many encoders stamp 1080p files with level 6.x; the label alone makes players refuse.

    Safe only when the picture is at most a quarter of the level's maximum (then any reference-frame count an
    HEVC stream can have still fits the decoder), and the frame rate and average bitrate are well inside it."""
    v = (info.get("video") or [{}])[0]
    target = profile.get("video", {}).get("hevc_max_level")
    level = v.get("level")
    if v.get("codec") != "hevc" or not level or not target or level <= target + 0.01:
        return None
    limits = HEVC_LEVELS.get(round(float(target), 1))
    if not limits or (v.get("bit_depth") or 8) > 10:
        return None
    max_ps, max_sr, max_kbps = limits
    pic = (v.get("width") or 0) * (v.get("height") or 0)
    rate = pic * (v.get("fps") or 0)
    duration = info.get("duration") or 0
    bps = v.get("bitrate") or info.get("bitrate") or ((info.get("size") or 0) * 8 / duration if duration else 0)
    if not pic or not rate or not bps:
        return None
    if pic * 4 <= max_ps and rate <= max_sr and bps <= max_kbps * 1000 / 2:
        return float(target)
    return None


def fix_plan(info: dict[str, Any], profile: dict[str, Any], issues: list[dict[str, str]],
             savings: dict[str, Any]) -> dict[str, Any] | None:
    """How to make a file direct play when converting for space doesn't apply (for example it's already HEVC).
    relabel: correct the level in the headers (lossless, seconds). reencode: convert to HEVC even if the
    result isn't smaller."""
    video = [i for i in issues if i["severity"] == TRANSCODE and i["category"] == "video"]
    if not video or not all(any(k in i["message"] for k in REENCODE_FIXES) for i in video):
        return None
    if all("level" in i["message"] for i in video):
        level = relabel_level(info, profile)
        if level:
            return {"action": "relabel", "level": level, "label": f"Fix level ({level:g}, lossless)"}
    if savings.get("candidate"):
        return None  # Convert to HEVC already fixes it
    return {"action": "reencode", "label": "Re-encode for direct play"}


# What a file needs, in one word: the Library's "Needs" column and filter.
NEEDS = {"fix_level": "Fix level", "reencode": "Re-encode", "convert": "Convert", "manual": "Needs a look",
         "check": "Check", "none": "Nothing", "unreadable": "Unreadable"}


def needs(a: dict[str, Any]) -> dict[str, str]:
    """Sum up an analysis as the one thing to do about the file, with a short reason."""
    fix = a.get("fix") or {}
    sav = a.get("savings") or {}
    issues = a.get("issues") or []
    blocking = [i for i in issues if i["severity"] == TRANSCODE]
    video = [i for i in blocking if i["category"] == "video"]
    others = [i for i in blocking if i["category"] != "video"]
    also = f" · also: {others[0]['message']}" if others else ""

    def out(kind: str, detail: str) -> dict[str, str]:
        return {"kind": kind, "label": NEEDS[kind], "detail": detail}

    if fix.get("action") == "relabel":
        lvl = next((i["message"].split(" is above")[0] for i in video if "level" in i["message"]), "Level")
        return out("fix_level", f"{lvl} is mislabeled → relabel to {fix['level']:g} (lossless, seconds){also}")
    if fix.get("action") == "reencode":
        what = video[0]["message"] if video else "Video the device can't decode"
        return out("reencode", f"{what} → re-encode to HEVC{also}")
    if video and sav.get("candidate"):
        return out("convert", f"{video[0]['message']} → converting fixes it and saves about {_size(sav['bytes'])}{also}")
    if blocking:
        i = blocking[0]
        return out("manual", i["message"] + (f" → {i['fix']}" if i.get("fix") else ""))
    if sav.get("candidate"):
        return out("convert", f"Plays fine · converting to HEVC saves about {_size(sav['bytes'])}")
    warnings = [i for i in issues if i["severity"] == WARNING]
    if warnings:
        return out("check", warnings[0]["message"])
    return out("none", "")


def estimate_savings(info: dict[str, Any], settings: Any = None) -> dict[str, Any]:
    min_size = (getattr(settings, "min_file_size_mb", 700) or 0) * 1024 * 1024
    no = {"candidate": False, "bytes": 0, "reason": ""}
    videos = info.get("video") or []
    if not videos:
        return {**no, "reason": "No video"}
    v = videos[0]
    codec = v.get("codec")
    if v.get("stereo") == "mvc":
        return {**no, "reason": "3D Blu-ray (MVC): converting would lose the 3D"}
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
