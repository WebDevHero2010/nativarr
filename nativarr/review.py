"""Conversions that need a person: an encode kept after failing the picture check, or a file whose test clips
didn't pass. Each item is graded and explained, so it's clear why Nativarr didn't decide by itself."""
from __future__ import annotations

import json
import os
import re
from typing import Any
from xml.sax.saxutils import escape

from . import config, db, quality

GRADES = [(93, "Excellent", "ok", "looks identical to the original"),
          (85, "Good", "good", "differences are hard to spot"),
          (70, "Fair", "warn", "differences may show in fast or detailed scenes"),
          (0, "Poor", "bad", "visibly different, or the frames didn't line up")]


def grade(method: str, score: float) -> dict[str, str]:
    for floor, label, cls, meaning in GRADES:
        bar = floor if method == "vmaf" else quality.ssim_floor(floor) if floor else 0
        if score >= bar:
            return {"label": label, "cls": cls, "meaning": meaning}
    return {"label": "Poor", "cls": "bad", "meaning": GRADES[-1][3]}


def picture_path(job_id: int, n: int) -> str:
    return str(config.CONFIG_DIR / "quality" / f"job-{int(job_id)}-s{int(n)}.jpg")


def whole_file_data(q: dict[str, Any], floor: float, pictures: dict[int, str]) -> dict[str, Any]:
    """What the review page needs from a whole-file comparison (quality.compare's result)."""
    fps = float(q.get("fps") or 24)
    samples = []
    for i, d in enumerate(q.get("diagnostics") or []):
        near = d.get("nearby") or {}
        sp = d.get("spread") or {}
        frame = d.get("picture_frame", sp.get("min_at"))
        samples.append({"at": d.get("at", 0), "score": d.get("score", 0), "match": max(near.values()) if near else None,
                        "low": sp.get("under"), "frames": sp.get("frames"),
                        "low_halves": [sp.get("under_first_half"), sp.get("under_second_half")] if sp else None,
                        "worst_at": d.get("at", 0) + (frame or 0) / fps, "picture": bool(pictures.get(i))})
    return {"kind": "whole", "method": q.get("method", "vmaf"), "floor": floor, "samples": samples}


def clip_data(result: dict[str, Any], floor: float, pictures: dict[int, str]) -> dict[str, Any]:
    """What the review page needs from a clip test (cliptest.run's result)."""
    return {"kind": "clips", "method": result.get("method", "vmaf"), "floor": floor, "tried": result.get("tried"),
            "quality": result.get("quality"),
            "samples": [{"at": c["at"], "score": c["score"], "tries": c.get("tries"), "worst_at": c.get("worst_at", c["at"]),
                         "picture": bool(pictures.get(i))} for i, c in enumerate(result.get("clips") or [])]}


def save(job_id: int, data: dict[str, Any]) -> None:
    db.execute("UPDATE jobs SET review_data=? WHERE id=?", (json.dumps(data), job_id))


def _legacy(job: dict[str, Any]) -> dict[str, Any] | None:
    """Jobs from 0.8.4-0.8.6 have no saved review data: read it back from the timeline's details line."""
    ev = db.one("SELECT text FROM job_events WHERE job_id=? AND level='detail' AND text LIKE 'Quality details%' "
                "ORDER BY id DESC LIMIT 1", (job["id"],))
    if not ev:
        return None
    text = ev["text"]
    method = "vmaf" if "(VMAF" in text.splitlines()[0] else "ssim"
    fps_m = re.search(r" ([\d.]+) fps", text)
    fps = float(fps_m.group(1)) if fps_m else 24.0
    samples = []
    for line in text.splitlines()[1:]:
        m = re.match(r"Sample (\d+) at (\d+):(\d\d):(\d\d): score ([\d.]+)", line)
        if not m:
            continue
        at = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4))
        near = re.search(r"nearby frames SSIM \[([^\]]*)\]", line)
        match = max((float(x.split(":")[1]) for x in near.group(1).split(", ") if ":" in x), default=None) if near else None
        low = re.search(r"(\d+) of (\d+) low \((\d+) in the first half, (\d+) in the second\)", line)
        frame = re.search(r"picture shows frame (\d+)", line) or re.search(r"lowest [\d.]+ at frame (\d+)", line)
        samples.append({"at": at, "score": float(m.group(5)), "match": match,
                        "low": int(low.group(1)) if low else None, "frames": int(low.group(2)) if low else None,
                        "low_halves": [int(low.group(3)), int(low.group(4))] if low else None,
                        "worst_at": at + (int(frame.group(1)) if frame else 0) / fps,
                        "picture": bool(re.search(r"picture shows frame", line))})
    floor_m = re.search(r"frames under ([\d.]+) count as low", text)
    floor = float(floor_m.group(1)) if floor_m else 85.0
    if method != "vmaf":
        floor = 85.0
    return {"kind": "whole", "method": method, "floor": floor, "samples": samples, "legacy_picture": True}


def _verdict(data: dict[str, Any], kept: bool) -> dict[str, Any]:
    samples = data.get("samples") or []
    method, floor = data.get("method", "vmaf"), float(data.get("floor") or 85)
    bar = floor if method == "vmaf" else quality.ssim_floor(floor)
    low = [s for s in samples if s.get("score", 0) < bar]
    fmt = (lambda x: f"{x:.1f}") if method == "vmaf" else (lambda x: f"{x:.3f}")
    if data.get("kind") == "clips":
        tried = data.get("tried") or []
        return {"false_alarm": False, "headline": "The test clips didn't pass, so the full encode wasn't run",
                "text": (f"Each clip was encoded and compared with itself, so these scores are reliable. Even at the best "
                         f"quality tried ({tried[-1] if tried else '?'}), "
                         + ", ".join(f"the clip at {_clock(s['at'])} scored {fmt(s['score'])}" for s in low)
                         + f", under your minimum of {fmt(bar)}. Converting anyway would shrink the file but lose some "
                         "detail there; keeping the original is the safe choice.")}
    good = [s for s in samples if s.get("match") is not None and s["match"] >= 0.97]
    misaligned = [s for s in low if s.get("match") is not None and s["match"] < 0.9 and good
                  and (not s.get("low_halves") or min(s["low_halves"]) > 0)]
    worst = min(samples, key=lambda s: s.get("score", 0)) if samples else None
    if low and len(misaligned) == len(low):
        s = misaligned[0]
        best = max(x["match"] for x in good)
        return {"false_alarm": True, "headline": "Likely a false alarm: the check couldn't line up the frames",
                "text": (f"At {_clock(s['at'])}, no frame of the new file matched the original closely (best match "
                         f"{s['match']:.2f}, against {best:.2f} in the other samples), and the low scores run through the "
                         "whole sample. That happens when the frame timing slips (fast cuts, water, film grain, older "
                         "VC-1 or interlaced masters), not when the picture is damaged. Watch that moment to be sure.")}
    if worst:
        return {"false_alarm": False, "headline": "The picture may have changed here",
                "text": (f"The lowest sample, at {_clock(worst['at'])}, scored {fmt(worst['score'])} (minimum {fmt(bar)}), "
                         "and its frames lined up, so the difference is probably real. "
                         + ("Watch that moment and compare it with the original before deciding." if kept else ""))}
    return {"false_alarm": False, "headline": "The picture check didn't pass", "text": ""}


def _item(job: dict[str, Any]) -> dict[str, Any]:
    data = json.loads(job["review_data"]) if job.get("review_data") else _legacy(job)
    kept = bool(job.get("review_path") and os.path.exists(job["review_path"]))
    method = (data or {}).get("method", "vmaf")
    samples = []
    for n, s in enumerate((data or {}).get("samples") or []):
        pic = None
        if s.get("picture"):
            if os.path.exists(picture_path(job["id"], n)):
                pic = f"/api/review/{job['id']}/picture/{n}"
            elif (data or {}).get("legacy_picture"):
                pic = f"/api/jobs/{job['id']}/compare.jpg"
        samples.append({**s, "n": n + 1, "at_text": _clock(s.get("at", 0)), "grade": grade(method, s.get("score", 0)),
                        "score_text": f"{s.get('score', 0):.1f}" if method == "vmaf" else f"{s.get('score', 0):.3f}",
                        "picture_url": pic})
    worst = min(samples, key=lambda s: s.get("score", 0)) if samples else None
    return {"job_id": job["id"], "file_id": job["file_id"], "name": os.path.basename(job["path"] or ""),
            "kind": "kept" if kept else "clips", "old_size": job.get("old_size"), "new_size": job.get("new_size"),
            "finished_at": job.get("finished_at"), "worker": job.get("worker_name") or job.get("worker"),
            "method": method.upper(), "minimum": (data or {}).get("floor", 85),
            "samples": samples, "verdict": _verdict(data or {}, kept) if data else
            {"false_alarm": False, "headline": "The picture check didn't pass", "text": job.get("message") or ""},
            "watch_at": max(0.0, (worst or {}).get("worst_at", 0) - 10) if worst else 0, "message": job.get("message")}


def pending_jobs() -> list[dict[str, Any]]:
    """Jobs waiting on a person: kept encodes, and clip-test skips, unless already handled or re-queued."""
    return db.rows(
        "SELECT j.*, w.name AS worker_name FROM jobs j LEFT JOIN workers w ON w.id = j.worker "
        "WHERE j.status='skipped' AND COALESCE(j.reviewed, 0)=0 "
        "AND (j.review_path IS NOT NULL OR j.message LIKE '%didn''t reach the minimum%') "
        "AND NOT EXISTS (SELECT 1 FROM jobs k WHERE k.file_id=j.file_id AND k.id>j.id "
        "                AND k.status IN ('queued','running','done')) ORDER BY j.finished_at DESC")


def items() -> list[dict[str, Any]]:
    backup = bool(config.load().backup_dir)
    return [{**_item(j), "backup": backup} for j in pending_jobs()]


def count() -> int:
    return len(pending_jobs())


def mark_reviewed(job_id: int) -> None:
    db.execute("UPDATE jobs SET reviewed=1 WHERE id=?", (job_id,))


def playlist(job_id: int, base_url: str) -> tuple[str, str]:
    """An XSPF playlist for VLC: the kept file, then the original, both from the flagged moment."""
    job = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job:
        raise ValueError("No such job")
    it = _item(job)
    start = int(it["watch_at"])
    base = base_url.rstrip("/")
    name = os.path.splitext(it["name"])[0]
    tracks = []
    if it["kind"] == "kept":
        tracks.append((f"{base}/api/review/{job_id}/kept.mkv", f"{name} — NEW (converted), from {_clock(start)}"))
    tracks.append((f"{base}/api/review/{job_id}/original", f"{name} — ORIGINAL, from {_clock(start)}"))
    body = "".join(
        f"<track><location>{escape(url)}</location><title>{escape(title)}</title>"
        f'<extension application="http://www.videolan.org/vlc/playlist/0"><vlc:option>start-time={start}</vlc:option>'
        "</extension></track>" for url, title in tracks)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<playlist xmlns="http://xspf.org/ns/0/" '
           'xmlns:vlc="http://www.videolan.org/vlc/playlist/ns/0/" version="1">'
           f"<title>{escape(name)} review</title><trackList>{body}</trackList></playlist>\n")
    safe = re.sub(r"[^\w .-]", "", name).strip() or f"job {job_id}"
    return xml, f"{safe} review.xspf"


def _xspf(name: str, tracks: list[tuple[str, str]], start: int = 0) -> str:
    opt = (f'<extension application="http://www.videolan.org/vlc/playlist/0"><vlc:option>start-time={start}'
           "</vlc:option></extension>") if start else ""
    body = "".join(f"<track><location>{escape(url)}</location><title>{escape(title)}</title>{opt}</track>"
                   for url, title in tracks)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<playlist xmlns="http://xspf.org/ns/0/" '
            'xmlns:vlc="http://www.videolan.org/vlc/playlist/ns/0/" version="1">'
            f"<title>{escape(name)}</title><trackList>{body}</trackList></playlist>\n")


def latest_backup(file_id: int) -> dict | None:
    """The newest conversion of this file whose original is still in the backup folder."""
    for j in db.rows("SELECT id, backup_path FROM jobs WHERE file_id=? AND status='done' AND backup_path IS NOT NULL "
                     "ORDER BY id DESC", (file_id,)):
        if os.path.exists(j["backup_path"]):
            return j
    return None


def file_playlist(file_id: int, base_url: str, compare: bool = False) -> tuple[str, str]:
    """0.9.8: play any library file in VLC (or another player that opens XSPF playlists), streamed from the NAS
    with every track. compare: the original from the backup folder comes second, to switch between them."""
    f = db.one("SELECT path FROM files WHERE id=?", (file_id,))
    if not f or not os.path.exists(f["path"]):
        raise ValueError("The file isn't there anymore")
    base = base_url.rstrip("/")
    name = os.path.splitext(os.path.basename(f["path"]))[0]
    tracks = [(f"{base}/api/files/{file_id}/stream", f"{name} — NEW (converted)" if compare else name)]
    if compare:
        b = latest_backup(file_id)
        if not b:
            raise ValueError("The original isn't in the backup folder anymore")
        tracks.append((f"{base}/api/jobs/{b['id']}/backup", f"{name} — ORIGINAL (from the backup folder)"))
    safe = re.sub(r"[^\w .-]", "", name).strip() or f"file {file_id}"
    return _xspf(name, tracks), f"{safe}{' compare' if compare else ''}.xspf"


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m // 60}:{m % 60:02d}:{s:02d}"
