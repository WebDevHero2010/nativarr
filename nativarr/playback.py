"""Live playback check: watch Plex's Now Playing list and record how each file was really streamed.

A file Nativarr rates "Direct play" that Plex transcodes anyway gets a finding, which is the proof that
the file (or the player's settings) needs attention. The latest playback of a file wins, so a file that
direct plays after a repair is cleared automatically."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from . import analyze, config, db, plex, profiles

log = logging.getLogger("nativarr.playback")

POLL_SECONDS = 30
state: dict[str, Any] = {"last_poll": None, "watching": 0, "error": None}
_seen: dict[str, str] = {}  # session id -> last recorded decision, to avoid rewriting every poll


def _decision(item: dict) -> tuple[str, str]:
    """Return (video, audio) decisions: 'direct play', 'copy' (direct stream) or 'transcode'."""
    ts = item.get("TranscodeSession")
    if not ts:
        return "direct play", "direct play"
    return ts.get("videoDecision") or "copy", ts.get("audioDecision") or "copy"


def _file_of(item: dict, s: config.Settings) -> str | None:
    for media in item.get("Media", []) or []:
        for part in media.get("Part", []) or []:
            if part.get("file"):
                return config.map_plex_path(part["file"], s)
    key = item.get("ratingKey")
    if not key:
        return None
    try:  # some Plex versions leave the file out of the session; look it up
        meta = plex._get(f"/library/metadata/{key}", s).get("Metadata", [{}])[0]
    except plex.PlexError:
        return None
    for media in meta.get("Media", []) or []:
        for part in media.get("Part", []) or []:
            if part.get("file"):
                return config.map_plex_path(part["file"], s)
    return None


def record(local_path: str, player: str, video: str, audio: str, when: float | None = None,
           title: str | None = None, user: str | None = None) -> bool:
    """Store the latest playback result on a file and re-run its findings. Returns True if the file is known."""
    f = db.one("SELECT id, probe FROM files WHERE path=?", (local_path,))
    if not f or not f["probe"]:
        return False
    info = json.loads(f["probe"])
    stamp = datetime.fromtimestamp(when or time.time())
    info["playback"] = {"player": player, "video": video, "audio": audio, "at": stamp.timestamp(),
                        "when": stamp.strftime("%b %-d")}
    s = config.load()
    a = analyze.analyze(info, profiles.get(s.device_profile), s)
    a["needs"] = analyze.needs(a)
    db.execute("UPDATE files SET probe=?, analysis=?, status=?, savings=?, action=? WHERE id=?",
               (json.dumps(info), json.dumps(a), a["status"],
                a["savings"]["bytes"] if a["savings"]["candidate"] else 0, a["needs"]["kind"], f["id"]))
    db.execute("INSERT INTO playback_events (file_id, path, title, player, user, video, audio, at) "
               "VALUES (?,?,?,?,?,?,?,?)", (f["id"], local_path, title, player, user, video, audio, stamp.timestamp()))
    db.execute("DELETE FROM playback_events WHERE id <= (SELECT MAX(id) - 2000 FROM playback_events)")
    return True


ALERT_DAYS = 30  # how far back "Recently transcoded" looks


def recent_transcodes(days: int = ALERT_DAYS) -> list[dict[str, Any]]:
    """Files Plex transcoded recently that haven't been dealt with.

    state "open": the last play transcoded and nothing changed since.
    state "fixed": Nativarr fixed or converted the file after that play; play it again to confirm.
    A file drops off once a later play direct plays (or direct streams), or when it's dismissed."""
    since = time.time() - days * 86400
    rows = db.rows(
        "SELECT e.*, f.analysis, f.status AS file_status, f.ignored FROM playback_events e "
        "JOIN files f ON f.id = e.file_id "
        "WHERE e.at > ? AND e.id = (SELECT MAX(id) FROM playback_events x WHERE x.file_id = e.file_id) "
        "AND (e.video = 'transcode' OR e.audio = 'transcode') "
        "AND NOT EXISTS (SELECT 1 FROM alert_dismissals d WHERE d.file_id = e.file_id AND d.at >= e.at) "
        "ORDER BY e.at DESC LIMIT 100", (since,))
    out = []
    for r in rows:
        if r["ignored"]:
            continue
        fixed = db.one("SELECT kind, message, finished_at FROM jobs WHERE file_id=? AND status='done' AND finished_at > ? "
                       "ORDER BY finished_at DESC LIMIT 1", (r["file_id"], r["at"]))
        active = db.one("SELECT status FROM jobs WHERE file_id=? AND status IN ('queued','running') LIMIT 1",
                        (r["file_id"],))
        a = json.loads(r["analysis"]) if r["analysis"] else {}
        what = "video" if r["video"] == "transcode" else "audio"
        out.append({"file_id": r["file_id"], "title": r["title"] or r["path"].rsplit("/", 1)[-1],
                    "path": r["path"], "player": r["player"], "user": r["user"], "at": r["at"],
                    "what": what, "video": r["video"], "audio": r["audio"],
                    "state": "fixed" if fixed else "open", "fixed": fixed, "job": (active or {}).get("status"),
                    "needs": a.get("needs"), "file_status": r["file_status"]})
    return out


def open_alerts() -> int:
    return sum(1 for a in recent_transcodes() if a["state"] == "open")


def dismiss(file_id: int) -> None:
    db.execute("INSERT INTO alert_dismissals (file_id, at) VALUES (?, ?) "
               "ON CONFLICT(file_id) DO UPDATE SET at=excluded.at", (file_id, time.time()))


def title_of(item: dict) -> str:
    if item.get("type") == "episode":
        return (f"{item.get('grandparentTitle', '')} · S{int(item.get('parentIndex') or 0):02}"
                f"E{int(item.get('index') or 0):02} · {item.get('title', '')}")
    year = f" ({item['year']})" if item.get("year") else ""
    return f"{item.get('title', '')}{year}"


def poll_once() -> int:
    s = config.load()
    if not (s.watch_playback and plex.configured(s)):
        return 0
    items = plex._get("/status/sessions", s).get("Metadata", []) or []
    state.update(watching=len(items), last_poll=time.time(), error=None)
    recorded = 0
    for item in items:
        if item.get("type") not in ("movie", "episode"):
            continue
        player = (item.get("Player") or {})
        name = player.get("title") or player.get("product") or "a player"
        if (player.get("state") or "") == "buffering" and not item.get("TranscodeSession"):
            continue  # too early to know; Plex may still fall back to a transcode
        video, audio = _decision(item)
        # The Plex app keeps one session id for everything played until it restarts, so the item is part of the key.
        session = f"{(item.get('Session') or {}).get('id') or name}:{item.get('ratingKey')}"
        signature = f"{video}/{audio}"
        if _seen.get(session) == signature:
            continue
        path = _file_of(item, s)
        user = (item.get("User") or {}).get("title")
        if path and record(path, name, video, audio, title=title_of(item), user=user):
            _seen[session] = signature
            recorded += 1
            log.info("Playback on %s: video %s, audio %s (%s)", name, video, audio, path)
    if len(_seen) > 500:
        _seen.clear()
    return recorded


def loop() -> None:
    while True:
        try:
            poll_once()
        except plex.PlexError as e:
            state["error"] = str(e)
        except Exception as e:  # never let this stop the app
            log.exception("Playback check failed")
            state["error"] = str(e)
        time.sleep(POLL_SECONDS)
