"""Remote workers, NAS side: other computers (a gaming PC, a laptop with a good GPU) take conversion jobs
from this queue, encode on their own hardware, and write the result next to the original. The NAS still
checks every result, swaps it in, refreshes Plex and pauses work while someone is watching.

A job is lent to a worker for LEASE_SECONDS at a time. The worker reports progress every few seconds,
which renews the lease. If it goes quiet (laptop closed, Wi-Fi gone), the job goes back to the queue."""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any

from . import __version__, config, content, converter, db, probe, telecine

log = logging.getLogger("nativarr.remote")

LEASE_SECONDS = 600       # a worker that hasn't reported for this long loses its job (workers report every 5 s)
ONLINE_SECONDS = 90       # a worker counts as online if it checked in this recently
STAGED_PREFIX = ".nativarr-job"
_lock = threading.Lock()  # one claim at a time, so two workers never get the same job


class WorkerError(Exception):
    """Raised for requests the NAS refuses; the message is shown on the worker."""


# ---------------------------------------------------------------- token

def token() -> str:
    """The shared secret workers use. Created on first use and kept in settings.json."""
    s = config.load()
    if not s.worker_token:
        s = s.model_copy(update={"worker_token": secrets.token_urlsafe(24)})
        config.save(s)
    return s.worker_token


def new_token() -> str:
    s = config.load().model_copy(update={"worker_token": secrets.token_urlsafe(24)})
    config.save(s)
    return s.worker_token


def token_ok(header: str) -> bool:
    s = config.load()
    if not s.worker_token or not header:
        return False
    given = header[7:] if header.lower().startswith("bearer ") else header
    return secrets.compare_digest(given.strip(), s.worker_token)


# ---------------------------------------------------------------- helpers

def staged_name(job_id: int, src: str) -> str:
    """Name of the file a worker writes into the original's folder. Hidden (starts with a dot), so Plex and
    the scanner ignore it, and it keeps the final extension so the NAS can check it like any video."""
    return f"{STAGED_PREFIX}{job_id}.part{converter.output_ext(src)}"


def staged_path(job_id: int, src: str) -> str:
    return os.path.join(os.path.dirname(src), staged_name(job_id, src))


def video_staged_name(job_id: int) -> str:
    """Where a worker that sends only the new video (HandBrake) writes it; the NAS adds the other tracks."""
    return f"{STAGED_PREFIX}{job_id}.video.part.mkv"


def video_staged_path(job_id: int, src: str) -> str:
    return os.path.join(os.path.dirname(src), video_staged_name(job_id))


def clips_dir(job_id: int, src: str) -> str:
    """Where the NAS puts a job's test clips for its worker: hidden, next to the original."""
    return os.path.join(os.path.dirname(src), f"{STAGED_PREFIX}{job_id}-clips")


def _remove_staged(job_id: int, src: str) -> None:
    for path in (staged_path(job_id, src), video_staged_path(job_id, src)):
        try:
            os.remove(path)
        except OSError:
            pass
    _remove_clips(job_id, src)


def _remove_clips(job_id: int, src: str) -> None:
    _clip_jobs.pop(job_id, None)
    shutil.rmtree(clips_dir(job_id, src), ignore_errors=True)


_clip_jobs: dict[int, dict[str, Any]] = {}  # job id -> {"state": working|ready|failed, "clips", "error"}


def clips(wid: str, job_id: int) -> dict[str, Any]:
    """Cut a job's test clips on the NAS, from its own disk: much faster than a worker reading the original
    over the network, especially for files without a seek index. The first call starts the cut; the worker
    calls again until the clips are ready, then reads them through its folder mapping."""
    job = _own_job(wid, job_id)
    if not job:
        raise WorkerError("The NAS took this job back")
    state = _clip_jobs.get(job_id)
    if state is None:
        state = _clip_jobs[job_id] = {"state": "working", "clips": [], "error": ""}
        threading.Thread(target=_cut_clips, args=(job_id, job["path"], state), daemon=True,
                         name=f"clips-{job_id}").start()
    return {"state": state["state"], "clips": state["clips"], "error": state["error"]}


def _cut_clips(job_id: int, src: str, state: dict[str, Any]) -> None:
    from . import cliptest
    folder = clips_dir(job_id, src)

    def check() -> None:
        if _clip_jobs.get(job_id) is not state:  # the job was cancelled, finished or taken back
            raise cliptest.ClipTestError("stopped")
    try:
        info = probe.probe(src)
        shutil.rmtree(folder, ignore_errors=True)
        paths = cliptest.cut_all(converter.FFMPEG, src, cliptest.points(float(info.get("duration") or 0)), folder,
                                 note=lambda text: converter.event(job_id, "NAS: " + text), check=check)
        state.update(state="ready", clips=paths)
    except (cliptest.ClipTestError, probe.ProbeError, OSError) as e:
        state.update(state="failed", error=str(e)[:500])
        if _clip_jobs.get(job_id) is not state:
            shutil.rmtree(folder, ignore_errors=True)


def _worker(wid: str) -> dict[str, Any]:
    w = db.one("SELECT * FROM workers WHERE id=?", (wid,))
    if not w:
        raise WorkerError("This worker isn't registered. Restart it to connect again.")
    return w


def _touch(wid: str, status: str | None = None, job_id: int | None = None) -> None:
    db.execute("UPDATE workers SET last_seen=?, status=COALESCE(?, status), job_id=? WHERE id=?",
               (db.now(), status, job_id, wid))


def online(include_paused: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM workers WHERE last_seen > ?" + ("" if include_paused else " AND paused=0")
    return db.rows(sql, (db.now() - ONLINE_SECONDS,))


STARTED = time.time()
STARTUP_GRACE = 240     # after Nativarr starts, wait this long for workers to reconnect...
RECENT_BEFORE = 1800    # ...if they were seen this recently before the restart


def workers_expected() -> bool:
    """A worker is online, or Nativarr just restarted and a worker that was around will be back shortly
    (workers keep trying to reconnect; an update shouldn't let the slow NAS grab the next conversion)."""
    if online():
        return True
    if time.time() - STARTED < STARTUP_GRACE:
        return bool(db.one("SELECT id FROM workers WHERE paused=0 AND last_seen > ?", (STARTED - RECENT_BEFORE,)))
    return False


def nas_should_convert(s: config.Settings) -> bool:
    """Whether the NAS's own queue takes conversion jobs (repairs always run on the NAS)."""
    return s.nas_converts_with_workers or not workers_expected()


def _in_library(path: str, s: config.Settings) -> bool:
    real = os.path.realpath(path)
    return any(real.startswith(os.path.realpath(lb.path).rstrip("/") + "/") for lb in s.libraries)


# ---------------------------------------------------------------- worker API

def hello(data: dict[str, Any], address: str = "") -> dict[str, Any]:
    wid = str(data.get("id") or "").strip()[:64]
    if not wid:
        raise WorkerError("Missing worker id")
    name = str(data.get("name") or "Worker").strip()[:60]
    now = db.now()
    fields = (name, str(data.get("platform") or "")[:60], str(data.get("version") or "")[:20],
              json.dumps(data.get("hardware") or [])[:1000], json.dumps(data.get("encoders") or [])[:500],
              address[:60], now)
    if db.one("SELECT id FROM workers WHERE id=?", (wid,)):
        db.execute("UPDATE workers SET name=?, platform=?, version=?, hardware=?, encoders=?, address=?, last_seen=?, "
                   "status='Connected' WHERE id=?", (*fields, wid))
    else:
        db.execute("INSERT INTO workers (name, platform, version, hardware, encoders, address, last_seen, id, "
                   "first_seen, status) VALUES (?,?,?,?,?,?,?,?,?, 'Connected')", (*fields, wid, now))
    s = config.load()
    log.info("Worker %s (%s) connected from %s", name, wid, address)
    return {"worker_id": wid, "server_version": __version__,
            "libraries": [lb.path for lb in s.libraries],
            "media_root": media_root(s),
            "lease_seconds": LEASE_SECONDS}


def media_root(s: config.Settings) -> str:
    """The folder all libraries share (e.g. /media), which the worker maps to a network share."""
    paths = [lb.path.rstrip("/") for lb in s.libraries]
    if not paths:
        return ""
    common = os.path.commonpath(paths) if len(paths) > 1 else os.path.dirname(paths[0])
    return common or "/"


def claim(wid: str) -> dict[str, Any]:
    """Hand the next conversion job to a worker, or say why there's nothing to do right now."""
    w = _worker(wid)
    if w["paused"]:
        _touch(wid, "Paused from the NAS")
        return {"job": None, "reason": "Paused from the Nativarr Workers page"}
    s = config.load()
    with _lock:
        reap()
        candidates = db.rows("SELECT * FROM jobs WHERE status='queued' AND kind IN ('convert','fix') ORDER BY id LIMIT 20")
        if not candidates:
            _touch(wid, "Waiting for work")
            return {"job": None, "reason": "Nothing in the queue"}
        reason = converter._blocked(s, candidates[0], worker=True)
        if reason:
            _touch(wid, reason)
            return {"job": None, "reason": reason}
        for job in candidates:
            current = db.one("SELECT path FROM files WHERE id=?", (job["file_id"],))
            src = current["path"] if current else job["path"]
            if not os.path.exists(src) or not _in_library(src, s):
                db.execute("UPDATE jobs SET status='failed', message=?, finished_at=? WHERE id=?",
                           ("File no longer exists (renamed or deleted?)", db.now(), job["id"]))
                continue
            try:
                info = probe.probe(src)
            except probe.ProbeError:
                info = {}
            kind_c = content.for_file(src, info, s) if info else {}
            blocked = content.blocks_conversion(kind_c) if kind_c and job["kind"] != "fix" else None
            if blocked:
                db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
                db.execute("UPDATE jobs SET status='skipped', message=?, finished_at=? WHERE id=?",
                           (blocked, db.now(), job["id"]))
                converter.event(job["id"], f"Skipped: {blocked}")
                continue
            space = converter.space_problem(src, os.path.getsize(src), s, staging_too=True)
            if space:
                db.execute("UPDATE jobs SET status='failed', message=?, finished_at=? WHERE id=?",
                           (space, db.now(), job["id"]))
                converter.event(job["id"], space, "error")
                continue
            adj = content.adjust(kind_c, s) if kind_c and job["kind"] != "fix" else {"quality": s.quality, "tune": None, "note": ""}
            taken = db.execute("UPDATE jobs SET status='running', worker=?, lease_until=?, started_at=?, progress=0, "
                               "message=?, path=? WHERE id=? AND status='queued'",
                               (wid, db.now() + LEASE_SECONDS, db.now(), f"Sent to {w['name']}", src, job["id"]))
            if not taken:
                continue  # the NAS's own queue took it a moment ago
            _remove_staged(job["id"], src)  # leftovers from an earlier attempt
            _touch(wid, f"Converting {os.path.basename(src)}", job["id"])
            converter.event(job["id"], f"Sent to {w['name']}")
            if adj["note"]:
                converter.event(job["id"], adj["note"])
            return {"job": {"id": job["id"], "path": src, "staged_name": staged_name(job["id"], src),
                            "video_staged_name": video_staged_name(job["id"]),
                            "kind": job["kind"] or "convert", "max_growth": converter.FIX_MAX_GROWTH,
                            "quality": adj["quality"], "tune": adj["tune"], "min_savings_percent": s.min_savings_percent,
                            "size": os.path.getsize(src), "min_free_gb": s.min_free_gb,
                            "stereo_mode": ((info.get("video") or [{}])[0]).get("stereo_mode"),
                            "clip_test": {"mode": s.quality_check, "min": s.quality_min,
                                          "force": bool(job.get("force")), "nas_cuts": True}}}
    _touch(wid, "Waiting for work")
    return {"job": None, "reason": "Nothing in the queue"}


def _own_job(wid: str, job_id: int) -> dict[str, Any] | None:
    job = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or job["status"] != "running" or job["worker"] != wid:
        return None
    return job


def progress(wid: str, job_id: int, pct: float | None, message: str | None, encoder: str | None = None,
             event: str | None = None, level: str = "info") -> dict[str, Any]:
    """Record progress and tell the worker whether to keep going, pause, or stop."""
    w = _worker(wid)
    job = _own_job(wid, job_id)
    if job and event:  # a line for the job's timeline, from the worker
        converter.event(job_id, f"{w['name']}: {event}"[:1500], level if level in ("info", "warning", "error") else "info")
    if not job:
        _touch(wid, "Job taken back", None)
        return {"action": "cancel", "reason": "The NAS took this job back (cancelled, or the worker was gone too long)"}
    if job_id in converter._cancel:
        converter._cancel.discard(job_id)
        converter.event(job_id, f"Cancelled; {w['name']} was told to stop")
        db.execute("UPDATE jobs SET status='cancelled', finished_at=?, progress=0, message=NULL WHERE id=?",
                   (db.now(), job_id))
        _remove_staged(job_id, job["path"])
        _touch(wid, "Cancelled", None)
        return {"action": "cancel", "reason": "Cancelled on the NAS"}

    s = config.load()
    reason = None
    if w["paused"]:
        reason = "Paused from the Workers page"
    else:
        blocked = converter._blocked(s)
        if blocked and "schedule" not in blocked:  # like the NAS: a started job finishes even past the window
            reason = blocked
    if reason:
        note = converter._pause_note(reason) if reason in ("Paused",) or "watching" in reason else reason
        db.execute("UPDATE jobs SET lease_until=?, message=? WHERE id=?", (db.now() + LEASE_SECONDS, note, job_id))
        _touch(wid, note, job_id)
        return {"action": "pause", "reason": note}

    updates = ["lease_until=?"]
    params: list[Any] = [db.now() + LEASE_SECONDS]
    if pct is not None:
        updates.append("progress=?")
        params.append(round(max(0.0, min(float(pct), 99.9)), 1))
    updates.append("message=?")
    params.append(f"{w['name']}: {message}" if message else f"On {w['name']}")
    if encoder:
        updates.append("encoder=?")
        params.append(str(encoder)[:40])
    db.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id=?", (*params, job_id))
    _touch(wid, f"Converting {os.path.basename(job['path'])}", job_id)
    return {"action": "continue"}


def complete(wid: str, job_id: int, encoder: str | None = None, deinterlaced: int = 0,
             frames: int = 0, video_only: bool = False, clip_checked: bool = False,
             clip_summary: str | None = None, picture_filter: str | None = None) -> dict[str, Any]:
    """The worker has written its result next to the original. The NAS checks it and swaps it in, in the
    background: the quality check on a long movie can take many minutes on a NAS, and the worker shouldn't
    sit waiting (and look gone) meanwhile. While the NAS checks, the job has no lease, so it isn't taken
    back from the worker."""
    w = _worker(wid)
    job = _own_job(wid, job_id)
    if not job:
        raise WorkerError("The NAS took this job back, so the result wasn't used")
    src = job["path"]
    _remove_clips(job_id, src)
    produced = video_staged_path(job_id, src) if video_only else staged_path(job_id, src)
    if not os.path.exists(produced):
        db.execute("UPDATE jobs SET status='failed', message=?, finished_at=?, progress=0, lease_until=NULL "
                   "WHERE id=?", (f"{w['name']} finished, but its file didn't reach the NAS", db.now(), job_id))
        _touch(wid, "Waiting for work", None)
        return {"status": "failed", "message": "The finished file wasn't found next to the original on the NAS"}
    # Claim the check once, even if the worker sends "complete" twice (a retry after a network hiccup).
    started = db.execute("UPDATE jobs SET message=?, progress=99.9, encoder=COALESCE(?, encoder), lease_until=NULL "
                         "WHERE id=? AND status='running' AND worker=? AND lease_until IS NOT NULL",
                         ("Checking the result on the NAS", encoder, job_id, wid))
    _touch(wid, "Waiting for work", None)
    if started:
        converter.event(job_id, f"{w['name']} finished encoding" + (f" with {converter.ENCODER_NAMES.get(encoder, encoder)}" if encoder else "")
                        + " and copied the result next to the original")
        if clip_checked:
            db.execute("UPDATE jobs SET clip_checked=1, quality=? WHERE id=?", ((clip_summary or "")[:500], job_id))
        job = {**dict(job), "deinterlaced": int(deinterlaced or 0), "frames": int(frames or 0),
               "video_only": bool(video_only), "clip_checked": bool(clip_checked),
               "picture_filter": picture_filter if picture_filter in (None, telecine.FFMPEG_DETELECINE,
                                                                      telecine.FFMPEG_DEINTERLACE) else None}
        threading.Thread(target=_finish_remote, args=(job, w, wid, produced), daemon=True,
                         name=f"check-{job_id}").start()
    return {"status": "checking", "message": "Sent back; the NAS is checking it before it replaces the original"}


def _finish_remote(job: dict[str, Any], w: dict[str, Any], wid: str, produced: str) -> None:
    job_id, src = job["id"], job["path"]
    s = config.load()
    result: dict[str, Any] = {}

    def finish(status: str, message: str = "", new_size: int | None = None):
        if status == "failed":
            message = (message or "").strip() or "Checking the result failed without an error message"
        converter.event(job_id, f"{status.capitalize()}{': ' + message if message else ''}",
                        "error" if status == "failed" else "info")
        db.execute("UPDATE jobs SET status=?, message=?, new_size=?, finished_at=?, progress=?, lease_until=NULL "
                   "WHERE id=?", (status, message, new_size, db.now(), 100 if status == "done" else 0, job_id))
        result.update(status=status, message=message)

    try:
        info = probe.probe(src)
        if job.get("video_only"):  # put the original's audio, subtitles, fonts and chapters back, here on the NAS
            from . import handbrake
            converter.event(job_id, "Putting the original audio, subtitles and chapters back (on the NAS, where "
                                    "the original is)")
            db.execute("UPDATE jobs SET message=? WHERE id=?", ("Putting the original tracks back", job_id))
            full = staged_path(job_id, src)
            stereo = ((probe.probe(src).get("video") or [{}])[0]).get("stereo_mode")
            r = subprocess.run(handbrake.remux_command(converter.FFMPEG, produced, src, full, stereo),
                               capture_output=True, text=True, errors="replace")
            try:
                os.remove(produced)
            except OSError:
                pass
            if r.returncode != 0 or not os.path.exists(full):
                _remove_staged(job_id, src)
                return finish("failed", "Putting the original tracks back failed: "
                                        + converter.ffmpeg_error(r.returncode, r.stderr.splitlines()))
            produced = full
        converter.finalize(job, src, info, produced, s, False, finish, staged=True)
    except probe.ProbeError as e:
        _remove_staged(job_id, src)
        finish("failed", f"Couldn't read the original anymore: {e}")
    except Exception as e:  # never leave the job stuck as running
        log.exception("Finishing job %s from %s failed", job_id, w["name"])
        _remove_staged(job_id, src)
        finish("failed", f"Unexpected error: {e}")
    if result.get("status") == "done":
        j = db.one("SELECT old_size, new_size FROM jobs WHERE id=?", (job_id,)) or {}
        saved = max(0, (j.get("old_size") or 0) - (j.get("new_size") or 0))
        db.execute("UPDATE workers SET done=done+1, saved=saved+? WHERE id=?", (saved, wid))


def too_big(wid: str, job_id: int, new_size: int) -> dict[str, Any]:
    """The worker's result wasn't small enough, so it was never sent. Same outcome as on the NAS."""
    w_name = _worker(wid)["name"]
    job = _own_job(wid, job_id)
    if not job:
        raise WorkerError("The NAS took this job back")
    result: dict[str, Any] = {}

    def finish(status: str, message: str = "", size: int | None = None):
        converter.event(job_id, f"{w_name} finished encoding, but the result wasn't sent to the NAS: {message}")
        db.execute("UPDATE jobs SET status=?, message=?, new_size=?, finished_at=?, progress=0, lease_until=NULL "
                   "WHERE id=?", (status, message, size, db.now(), job_id))
        result.update(status=status, message=message)

    old_size = os.path.getsize(job["path"])
    if job["kind"] == "fix":
        finish("skipped", f"Came out {int(new_size) * 100 / old_size - 100:.0f}% larger than the original, "
                          "so the original was kept", int(new_size))
    else:
        converter.skip_too_big(dict(job), old_size, int(new_size), config.load(), finish)
    _touch(wid, "Waiting for work", None)
    return result


def clip_failed(wid: str, job_id: int, summary: str, pictures: dict[str, str] | None = None,
                data: dict[str, Any] | None = None) -> dict[str, Any]:
    """The worker's clip test didn't pass even at the best quality it tried, so the full encode was never run."""
    w = _worker(wid)
    job = _own_job(wid, job_id)
    if not job:
        raise WorkerError("The NAS took this job back")
    _remove_clips(job_id, job["path"])
    from . import review
    saved: dict[int, str] = {}
    for n, b64 in (pictures or {}).items():  # the clips' worst frames, for the Review page
        try:
            import base64
            path = review.picture_path(job_id, int(n))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            raw = base64.b64decode(b64)
            if raw[:2] == b"\xff\xd8" and len(raw) < 5_000_000:  # a JPEG, of sensible size
                with open(path, "wb") as fh:
                    fh.write(raw)
                saved[int(n)] = path
        except (ValueError, OSError):
            pass
    if data:
        review.save(job_id, review.clip_data(data, config.load().quality_min, saved))
    message = converter.clip_failed_message(summary)
    db.execute("UPDATE files SET no_convert=1, savings=0 WHERE id=?", (job["file_id"],))
    from . import scanner
    scanner.reanalyze_all()
    converter.event(job_id, f"Skipped on {w['name']}: {message}")
    db.execute("UPDATE jobs SET status='skipped', message=?, finished_at=?, progress=0, lease_until=NULL, quality=? "
               "WHERE id=?", (message, db.now(), (summary or "")[:500], job_id))
    _touch(wid, "Waiting for work", None)
    return {"status": "skipped", "message": message}


def fail(wid: str, job_id: int, message: str) -> dict[str, Any]:
    w = _worker(wid)
    job = _own_job(wid, job_id)
    if job:
        _remove_staged(job_id, job["path"])
        converter.event(job_id, f"{w['name']} reported a failure: {(message or 'ffmpeg failed')[:1500]}", "error")
        db.execute("UPDATE jobs SET status='failed', message=?, finished_at=?, progress=0, lease_until=NULL WHERE id=?",
                   (f"On {w['name']}: {(message or 'ffmpeg failed')[:600]}", db.now(), job_id))
    _touch(wid, "Waiting for work", None)
    return {"ok": True}


def release(wid: str, job_id: int) -> dict[str, Any]:
    """The worker is shutting down (app closed, computer going to sleep): put its job straight back."""
    w = _worker(wid)
    job = _own_job(wid, job_id)
    if job:
        _remove_staged(job_id, job["path"])
        converter.event(job_id, f"{w['name']} was closed, so the job went back in the queue")
        db.execute("UPDATE jobs SET status='queued', worker=NULL, lease_until=NULL, progress=0, started_at=NULL, "
                   "message=? WHERE id=?", (f"{w['name']} stopped, so this went back in the queue", job_id))
        converter._wake.set()
    db.execute("UPDATE workers SET job_id=NULL, status='Stopped', last_seen=? WHERE id=?",
               (db.now() - ONLINE_SECONDS - 1, wid))  # show it as offline right away
    return {"ok": True}


def reap() -> int:
    """Put jobs back in the queue when their worker stopped reporting."""
    stale = db.rows("SELECT j.id, j.path, w.name FROM jobs j LEFT JOIN workers w ON w.id=j.worker "
                    "WHERE j.status='running' AND j.worker IS NOT NULL AND j.lease_until < ?", (db.now(),))
    for j in stale:
        _remove_staged(j["id"], j["path"])
        db.execute("UPDATE jobs SET status='queued', worker=NULL, lease_until=NULL, progress=0, started_at=NULL, "
                   "message=? WHERE id=? AND status='running'",
                   (f"{j['name'] or 'A worker'} stopped responding, so this went back in the queue", j["id"]))
        db.execute("UPDATE workers SET job_id=NULL WHERE job_id=?", (j["id"],))
        converter.event(j["id"], f"{j['name'] or 'The worker'} hadn't reported for {LEASE_SECONDS // 60} minutes, "
                                 "so the job went back in the queue", "warning")
    if stale:
        converter._wake.set()
    return len(stale)


# ---------------------------------------------------------------- Workers page

def listing() -> list[dict[str, Any]]:
    cutoff = db.now() - ONLINE_SECONDS
    out = []
    for w in db.rows("SELECT * FROM workers ORDER BY last_seen DESC"):
        w["hardware"] = db.loads(w["hardware"]) or []
        w["encoders"] = db.loads(w["encoders"]) or []
        w["online"] = (w["last_seen"] or 0) > cutoff
        w["job"] = db.one("SELECT id, path, progress, message, encoder FROM jobs WHERE id=? AND status='running'",
                          (w["job_id"],)) if w["job_id"] else None
        out.append(w)
    return out


def set_paused(wid: str, paused: bool) -> None:
    db.execute("UPDATE workers SET paused=? WHERE id=?", (1 if paused else 0, wid))
    converter._wake.set()


def remove(wid: str) -> None:
    """Forget a worker. A job it was running goes back to the queue."""
    for j in db.rows("SELECT id, path FROM jobs WHERE status='running' AND worker=?", (wid,)):
        _remove_staged(j["id"], j["path"])
        db.execute("UPDATE jobs SET status='queued', worker=NULL, lease_until=NULL, progress=0, message=NULL "
                   "WHERE id=?", (j["id"],))
    db.execute("DELETE FROM workers WHERE id=?", (wid,))
    converter._wake.set()
