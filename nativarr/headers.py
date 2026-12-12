"""Deep check: read the first frames of an HEVC stream and report details ffprobe doesn't show
(tier, hidden Dolby Vision layers, HDR10+ and other embedded metadata)."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from typing import Any

from .converter import FFMPEG

_FIELD = re.compile(r"^\d+\s+(\w+)\s+\S+\s+=\s+(-?\d+)\s*$")
FIELDS = {"general_tier_flag", "general_level_idc", "general_profile_idc", "pic_width_in_luma_samples",
          "pic_height_in_luma_samples", "nal_unit_type", "last_payload_type_byte", "chroma_format_idc"}
PARAM_SETS = ("Video Parameter Set", "Sequence Parameter Set", "Picture Parameter Set")


def parse_trace(text: str) -> dict[str, Any]:
    """Turn ffmpeg trace_headers output into field values, plus the first copy of each parameter set
    stored in the container (extradata) and inside the stream itself."""
    values: dict[str, list[int]] = {}
    params: dict[str, dict[str, list[tuple[str, int]]]] = {"extradata": {}, "stream": {}}
    section, nal, collecting = None, None, None
    for line in text.splitlines():
        at = line.find("[trace_headers @")
        if at < 0:
            continue
        body = line[line.index("]", at) + 1:].strip()
        if body.startswith("Extradata"):
            section, collecting = "extradata", None
            continue
        if body.startswith("Packet:"):
            section, collecting = "stream", None
            continue
        m = _FIELD.match(body)
        if not m:
            nal = body
            collecting = None
            if section and nal in PARAM_SETS and nal not in params[section]:
                params[section][nal] = []
                collecting = params[section][nal]
            continue
        name, value = m.group(1), int(m.group(2))
        if name in FIELDS:
            values.setdefault(name, []).append(value)
        if collecting is not None:
            collecting.append((name, value))
    return {"values": values, "params": params}


def compare_params(params: dict) -> list[str]:
    """Differences between the parameter sets stored in the container and the ones in the stream."""
    diffs = []
    for name in PARAM_SETS:
        a, b = params["extradata"].get(name), params["stream"].get(name)
        if not a or not b:
            continue  # nothing to compare (many files keep these only in the container)
        if a != b:
            da, db_ = dict(a), dict(b)
            fields = [k for k in dict.fromkeys([*da, *db_]) if da.get(k) != db_.get(k)]
            short = name.replace(" Parameter Set", "").replace("Sequence", "SPS").replace("Video", "VPS").replace("Picture", "PPS")
            diffs.append(f"{short}: " + (", ".join(f"{k} {da.get(k)}→{db_.get(k)}" for k in fields[:4])
                                         or "different field order"))
    return diffs


def deep_check(path: str, frames: int = 50, timeout: int = 120) -> dict[str, Any]:
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-i", path, "-map", "0:v:0", "-c", "copy",
           "-bsf:v", "trace_headers", "-frames:v", str(frames), "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stderr
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timed out reading the file"}
    parsed = parse_trace(out)
    values = parsed["values"]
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
        "delimiters": nals.get(35, 0) > 0,
        "header_mismatch": compare_params(parsed["params"]),
        "nal_types": dict(sorted(nals.items())),
        "sei_types": dict(sorted(seis.items())),
    }


def findings(h: dict[str, Any], probe_info: dict[str, Any], profile: dict | None = None) -> list[dict[str, str]]:
    """Plain-language findings from a deep check, in the same shape as analyze issues."""
    out = []
    if not h.get("ok"):
        return out
    dv_declared = any(v.get("dv_profile") for v in probe_info.get("video") or [])
    if h["tier"] == "High":
        # Confirmed on a Shield TV Pro (2019): High tier HEVC direct plays once the level is within 5.1.
        out.append({"severity": "info", "category": "video",
                    "message": "HEVC High tier",
                    "fix": "Direct plays on the NVIDIA Shield; a few other players may refuse it"})
    if h["dolby_vision_el"]:
        out.append({"severity": "warning", "category": "hdr",
                    "message": "Hidden Dolby Vision enhancement layer (profile 7 dual layer) in the video",
                    "fix": "Remove the Dolby Vision layers to make a clean HDR10 file"})
    elif h["dolby_vision_rpu"] and not dv_declared:
        out.append({"severity": "warning", "category": "hdr",
                    "message": "Hidden Dolby Vision metadata in a file labeled HDR10",
                    "fix": "Remove the Dolby Vision metadata, or label it properly as profile 8"})
    if h.get("header_mismatch"):
        out.append({"severity": "warning", "category": "video",
                    "message": "Stream headers stored in the file don't match the video stream",
                    "fix": "Repair (rebuilds the headers, no re-encode). The Shield's player often refuses these"})
    nals = {int(k): v for k, v in (h.get("nal_types") or {}).items()}  # keys are strings after saving
    if nals.get(35):
        v = (probe_info.get("video") or [{}])[0]
        is_4k = (v.get("width") or 0) >= 3000 or (v.get("height") or 0) >= 1500
        if is_4k and (profile or {}).get("warn_delimited_4k"):
            out.append({"severity": "warning", "category": "video",
                        "message": "Blu-ray style 4K stream: may not direct play on this device",
                        "fix": "Make a test clip and play it; if the clip direct plays, Repair the file"})
        else:
            out.append({"severity": "info", "category": "video",
                        "message": "Blu-ray style stream (frame delimiters, repeated headers)",
                        "fix": "Usually fine; if it won't direct play, try Make test clip, then Repair"})
    if h["t35_metadata"]:
        out.append({"severity": "info", "category": "hdr", "message": "HDR10+ or caption metadata embedded",
                    "fix": "Usually harmless"})
    return out


# ---------------------------------------------------------------- deep check many files

log = logging.getLogger("nativarr.deep")
bulk: dict[str, Any] = {"running": False, "total": 0, "done": 0, "found": 0, "current": "", "stopping": False,
                        "started_at": None, "finished_at": None, "scope": ""}
_bulk_lock = threading.Lock()


def _in_scope(probe_info: dict, scope: str) -> bool:
    v = (probe_info.get("video") or [{}])[0]
    if v.get("codec") != "hevc":
        return False
    return scope == "hevc" or (v.get("width") or 0) >= 3000 or (v.get("height") or 0) >= 1500


def run_bulk(scope: str = "4k", only_new: bool = True) -> None:
    from . import analyze, config, db, profiles  # imported here to avoid circular imports
    with _bulk_lock:
        if bulk["running"]:
            return
        bulk.update(running=True, total=0, done=0, found=0, current="", stopping=False, scope=scope,
                    started_at=time.time(), finished_at=None)
    try:
        todo = []
        for r in db.rows("SELECT id, path, probe FROM files WHERE probe IS NOT NULL AND ignored=0"):
            info = json.loads(r["probe"])
            old = info.get("deep") or {}
            fresh = old.get("ok") and "header_mismatch" in old  # checks from older versions lack this
            if _in_scope(info, scope) and not (only_new and fresh):
                todo.append(r)
        bulk["total"] = len(todo)
        s = config.load()
        prof = profiles.get(s.device_profile)
        count_lock = threading.Lock()

        def work(r):
            if bulk["stopping"]:
                return
            bulk["current"] = r["path"].rsplit("/", 1)[-1]
            info = json.loads(r["probe"])
            h = deep_check(r["path"], frames=30)
            if h.get("ok"):
                info["deep"] = h
                a = analyze.analyze(info, prof, s)
                db.execute("UPDATE files SET probe=?, analysis=?, status=?, savings=? WHERE id=?",
                           (json.dumps(info), json.dumps(a), a["status"],
                            a["savings"]["bytes"] if a["savings"]["candidate"] else 0, r["id"]))
                if findings(h, info):
                    with count_lock:
                        bulk["found"] += 1
            with count_lock:
                bulk["done"] += 1

        with ThreadPoolExecutor(max_workers=min(4, max(1, s.scan_threads))) as pool:
            list(pool.map(work, todo))
    except Exception:  # keep the app alive; the UI shows it stopped
        log.exception("Deep check of the library failed")
    finally:
        bulk.update(running=False, current="", stopping=False, finished_at=time.time())


def start_bulk(scope: str = "4k", only_new: bool = True) -> bool:
    if bulk["running"]:
        return False
    threading.Thread(target=run_bulk, args=(scope, only_new), daemon=True, name="deep-check").start()
    return True
