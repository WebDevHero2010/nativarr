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
        updates.append((json.dumps(a), a["status"], a["savings"]["bytes"] if a["savings"]["candidate"] else 0, r["id"]))
    db.executemany("UPDATE files SET analysis=?, status=?, savings=? WHERE id=?", updates)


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
        db.execute(
            """INSERT INTO files (path, library, kind, size, mtime, probe, analysis, status, savings, probe_error, scanned_at)
               VALUES (?,?,?,?,?,?,?,?,?,NULL,?)
               ON CONFLICT(path) DO UPDATE SET library=excluded.library, kind=excluded.kind, size=excluded.size,
               mtime=excluded.mtime, probe=excluded.probe, analysis=excluded.analysis, status=excluded.status,
               savings=excluded.savings, probe_error=NULL, scanned_at=excluded.scanned_at, no_convert=0""",
            (path, library, kind, size, mtime, json.dumps(info), json.dumps(a), a["status"],
             a["savings"]["bytes"] if a["savings"]["candidate"] else 0, db.now()))
    except probe.ProbeError as e:
        db.execute(
            """INSERT INTO files (path, library, kind, size, mtime, status, probe_error, scanned_at)
               VALUES (?,?,?,?,?,'error',?,?)
               ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status='error',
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


def scheduler_loop() -> None:
    """Rescan on an interval so new downloads show up without clicking anything."""
    last = 0.0
    while True:
        hours = config.load().scan_interval_hours
        if hours > 0 and time.time() - last > hours * 3600:
            last = time.time()
            run_scan()
        time.sleep(60)
