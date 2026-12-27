"""Walk the libraries, probe new or changed files, and keep the analysis up to date."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import analyze, config, db, probe, profiles

log = logging.getLogger("nativarr.scan")

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm", ".mpg", ".mpeg", ".flv"}
# Synology index folders, recycle bins and other places that never hold real media.
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", ".@__thumb", "@Recycle", ".Trash", "lost+found",
             "Nativarr Test Clips"}
EXTRAS_DIRS = {"extras", "featurettes", "behind the scenes", "deleted scenes", "interviews", "scenes",
               "shorts", "trailers", "other", "samples", "sample"}

# Shared with the web page. phase: listing -> checking -> finishing.
state: dict[str, Any] = {"running": False, "phase": "", "found": 0, "total": 0, "done": 0,
                         "current": "", "library": "", "started_at": None, "phase_started_at": None,
                         "finished_at": None, "last_error": None, "stopping": False, "last_result": None}
_lock = threading.Lock()
_count_lock = threading.Lock()


class ScanStopped(Exception):
    pass


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def walk_library(root: str, track: bool = False) -> list[tuple[str, int, float]]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        if track:
            if state["stopping"]:
                raise ScanStopped()
            state["current"] = os.path.relpath(dirpath, root)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
                       and d.lower() not in EXTRAS_DIRS]
        for name in filenames:
            if name.startswith(".") or not is_video(name):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if "sample" in name.lower() and st.st_size < 300 * 1024 * 1024:
                continue
            found.append((full, st.st_size, st.st_mtime))
            if track:
                state["found"] += 1
    return found


def reanalyze_all() -> None:
    """Re-run the rules on cached probe data (fast; used after settings or profile changes)."""
    s = config.load()
    prof = profiles.get(s.device_profile)
    updates = []
    for r in db.rows("SELECT id, probe, no_convert FROM files WHERE probe IS NOT NULL"):
        a = analyze.analyze(json.loads(r["probe"]), prof, s)
        if r["no_convert"]:
            a = skip_savings(a)
        a["needs"] = analyze.needs(a)
        updates.append((json.dumps(a), a["status"], a["savings"]["bytes"] if a["savings"]["candidate"] else 0,
                        a["needs"]["kind"], r["id"]))
    db.executemany("UPDATE files SET analysis=?, status=?, savings=?, action=? WHERE id=?", updates)
    db.execute("UPDATE files SET action='unreadable' WHERE probe IS NULL AND status='error'")


def skip_savings(a: dict) -> dict:
    """A conversion was already tried and didn't save enough; stop suggesting it."""
    a["issues"] = [i for i in a["issues"] if i["category"] != "space"]
    a["savings"] = {"candidate": False, "bytes": 0, "reason": "Converted before without enough savings"}
    return a


def scan_file(path: str, library: str, kind: str, size: int, mtime: float) -> None:
    s = config.load()
    prof = profiles.get(s.device_profile)
    try:
        info = probe.probe(path)
        info["size"] = info.get("size") or size
        old = db.one("SELECT probe, size, mtime FROM files WHERE path=?", (path,))
        if old and old["probe"] and old["size"] == size and abs(old["mtime"] - mtime) <= 1:
            prev = json.loads(old["probe"])
            for key in ("deep", "playback"):  # keep earlier checks while the file is unchanged
                if prev.get(key):
                    info[key] = prev[key]
        a = analyze.analyze(info, prof, s)
        a["needs"] = analyze.needs(a)
        db.execute(
            """INSERT INTO files (path, library, kind, size, mtime, probe, analysis, status, savings, probe_error,
               scanned_at, action)
               VALUES (?,?,?,?,?,?,?,?,?,NULL,?,?)
               ON CONFLICT(path) DO UPDATE SET library=excluded.library, kind=excluded.kind, size=excluded.size,
               mtime=excluded.mtime, probe=excluded.probe, analysis=excluded.analysis, status=excluded.status,
               savings=excluded.savings, probe_error=NULL, scanned_at=excluded.scanned_at, no_convert=0,
               action=excluded.action""",
            (path, library, kind, size, mtime, json.dumps(info), json.dumps(a), a["status"],
             a["savings"]["bytes"] if a["savings"]["candidate"] else 0, db.now(), a["needs"]["kind"]))
    except probe.ProbeError as e:
        db.execute(
            """INSERT INTO files (path, library, kind, size, mtime, status, probe_error, scanned_at, action)
               VALUES (?,?,?,?,?,'error',?,?,'unreadable')
               ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status='error',
               action='unreadable',
               probe_error=excluded.probe_error, probe=NULL, analysis=NULL, scanned_at=excluded.scanned_at""",
            (path, library, kind, size, mtime, str(e), db.now()))


def run_scan(full: bool = False) -> None:
    with _lock:
        if state["running"]:
            return
        now = time.time()
        state.update(running=True, phase="listing", found=0, total=0, done=0, current="", library="",
                     started_at=now, phase_started_at=now, finished_at=None, last_error=None, stopping=False)
    todo: list = []
    gone: list = []
    stopped = False
    try:
        s = config.load()
        known = {r["path"]: r for r in db.rows("SELECT id, path, size, mtime, ignored FROM files")}
        seen: set[str] = set()
        for lib in s.libraries:
            state["library"] = lib.path
            if not os.path.isdir(lib.path):
                state["last_error"] = f"Library folder not found: {lib.path}"
                log.warning(state["last_error"])
                continue
            for path, size, mtime in walk_library(lib.path, track=True):
                seen.add(path)
                old = known.get(path)
                if old and old["ignored"]:
                    continue  # ignored by the user: never probed again
                if full or not old or old["size"] != size or abs(old["mtime"] - mtime) > 1:
                    todo.append((path, lib.path, lib.type, size, mtime))
        gone = [p for p in known if p not in seen]
        if gone:
            db.executemany("DELETE FROM files WHERE path=?", [(p,) for p in gone])
        state.update(phase="checking", total=len(todo), phase_started_at=time.time(), library="")

        def work(item):
            if state["stopping"]:
                return
            state["current"] = os.path.relpath(item[0], item[1])
            scan_file(*item)
            with _count_lock:
                state["done"] += 1

        with ThreadPoolExecutor(max_workers=min(16, max(1, s.scan_threads))) as pool:
            list(pool.map(work, todo))
        stopped = state["stopping"]
        state.update(phase="finishing", current="Updating results")
        reanalyze_all()
        log.info("Scan %s: %d checked, %d removed", "stopped" if stopped else "finished", state["done"], len(gone))
    except ScanStopped:
        # Stopped while listing: the file list is incomplete, so nothing is removed from the database.
        stopped = True
    except Exception as e:  # keep the app alive, report in the UI
        log.exception("Scan failed")
        state["last_error"] = str(e)
    finally:
        errors = (db.one("SELECT COUNT(*) n FROM files WHERE status='error' AND ignored=0") or {}).get("n", 0)
        state.update(running=False, phase="", current="", library="", finished_at=time.time(), stopping=False,
                     last_result={"checked": state["done"], "to_check": len(todo), "removed": len(gone),
                                  "unreadable": errors, "stopped": stopped,
                                  "seconds": round(time.time() - (state["started_at"] or time.time()))})


def stop_scan() -> bool:
    if not state["running"]:
        return False
    state["stopping"] = True
    return True


def start_scan(full: bool = False) -> bool:
    if state["running"]:
        return False
    threading.Thread(target=run_scan, args=(full,), daemon=True, name="scan").start()
    return True


SETTLE_SECONDS = 120   # a file changed this recently may still be copying; the next check picks it up
newfiles: dict[str, Any] = {"last_check": None, "last_found": 0, "last_new": [], "running": False, "reason": ""}
_new_lock = threading.Lock()
_check_now = threading.Event()


def check_new(reason: str = "timer") -> list[int]:
    """Light check for new downloads: list the library folders and check only files that are new or changed.
    Unlike a scan, nothing is removed and other files aren't re-checked, so it's cheap enough to run often.
    Returns the ids of the files it checked; queues fixes for them if that's turned on."""
    if state["running"] or not _new_lock.acquire(blocking=False):
        return []
    newfiles.update(running=True, reason=reason)
    checked: list[int] = []
    try:
        s = config.load()
        known = {r["path"]: r for r in db.rows("SELECT path, size, mtime, ignored FROM files")}
        now = time.time()
        for lib in s.libraries:
            if not os.path.isdir(lib.path):
                continue
            for path, size, mtime in walk_library(lib.path):
                old = known.get(path)
                if old and (old["ignored"] or (old["size"] == size and abs(old["mtime"] - mtime) <= 1)):
                    continue
                if now - mtime < SETTLE_SECONDS:
                    continue
                if db.one("SELECT id FROM jobs WHERE path=? AND status IN ('queued','running')", (path,)):
                    continue  # Nativarr itself is changing this file
                scan_file(path, lib.path, lib.type, size, mtime)
                row = db.one("SELECT id FROM files WHERE path=?", (path,))
                if row:
                    checked.append(row["id"])
        if checked:
            log.info("New-file check (%s): %d new or changed file(s)", reason, len(checked))
            auto_fix(checked, s)
        newfiles.update(last_found=len(checked), last_new=checked[-20:])
    except Exception:
        log.exception("New-file check failed")
    finally:
        newfiles.update(running=False, last_check=time.time())
        _new_lock.release()
    return checked


def auto_fix(file_ids: list[int], s: config.Settings) -> int:
    """Queue fixes for new files, as allowed by the "Fix new files on their own" setting."""
    if s.auto_fix_new == "off" or not file_ids:
        return 0
    from . import converter  # imported here: converter imports this module
    allowed = {"fix_level"} if s.auto_fix_new == "lossless" else {"fix_level", "reencode", "convert"}
    marks = ",".join("?" * len(file_ids))
    ids = [r["id"] for r in db.rows(f"SELECT id, action FROM files WHERE id IN ({marks}) AND ignored=0",
                                     file_ids) if r["action"] in allowed]
    added = converter.enqueue(ids, kind="auto", origin="auto") if ids else 0
    if added:
        log.info("Queued %d automatic fix(es) for new files", added)
    return added


def request_check(reason: str = "hook") -> None:
    """Ask for a new-file check soon (used by the Sonarr/Radarr hook). Several requests in a row become one check."""
    newfiles["reason"] = reason
    _check_now.set()


def scheduler_loop() -> None:
    """Rescan on an interval, and look for new downloads every few minutes or when Sonarr/Radarr say so."""
    last_scan = 0.0  # scan once at startup, as before
    last_new = 0.0
    last_clean = 0.0
    while True:
        s = config.load()
        if time.time() - last_clean > 3600:
            last_clean = time.time()
            from . import converter
            try:
                converter.clean_backups(s)
            except OSError as e:
                log.warning("Cleaning old backups failed: %s", e)
        if s.scan_interval_hours > 0 and time.time() - last_scan > s.scan_interval_hours * 3600:
            last_scan = time.time()
            run_scan()
            last_new = time.time()
        hooked = _check_now.is_set()
        if hooked or (s.new_files_minutes > 0 and time.time() - last_new > s.new_files_minutes * 60):
            if hooked:
                _check_now.clear()
                time.sleep(SETTLE_SECONDS + 5)  # a freshly copied file counts as settled after this
            last_new = time.time()
            check_new(newfiles["reason"] if hooked else "timer")
        _check_now.wait(30)
