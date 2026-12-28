"""Web server: JSON API plus the dashboard."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (__version__, analyze, config, converter, db, headers, playback, plex, posters, probe, profiles,
               logbuf, notify, remote, renamer, review, scanner, testclip, updates)

logging.basicConfig(level=os.environ.get("NATIVARR_LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nativarr")
logbuf.install()

STATIC = Path(__file__).parent / "static"
USER = os.environ.get("NATIVARR_USERNAME", "")
PASSWORD = os.environ.get("NATIVARR_PASSWORD", "")
TOKEN_MASK = "••••••••"
HDR_NAMES = {"hdr10": "HDR10", "hlg": "HLG", "dolby_vision": "Dolby Vision"}

app = FastAPI(title="Nativarr", version=__version__)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    # Remote workers use their own token (checked in each /api/worker/ route), not the dashboard password.
    if PASSWORD and request.url.path != "/health" and not request.url.path.startswith("/api/worker/"):
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, USER or user) and secrets.compare_digest(pw, PASSWORD)
            except (ValueError, UnicodeDecodeError):
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Nativarr"'})
    return await call_next(request)


@app.on_event("startup")
def startup() -> None:
    db.init()
    if plex.configured():  # load Plex's file list now, so posters are ready when the page opens
        plex.refresh_metadata_soon()
    if db.one("SELECT id FROM files WHERE action IS NULL LIMIT 1"):  # first start of 0.7.0: fill in "Needs"
        threading.Thread(target=scanner.reanalyze_all, daemon=True, name="needs").start()
    threading.Thread(target=converter.worker_loop, daemon=True, name="convert").start()
    threading.Thread(target=scanner.scheduler_loop, daemon=True, name="scheduler").start()
    threading.Thread(target=playback.loop, daemon=True, name="playback").start()
    threading.Thread(target=updates.loop, daemon=True, name="updates").start()
    notify.start()
    log.info("Nativarr %s started. Config: %s", __version__, config.CONFIG_DIR)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/")
def index():
    # Version the script and stylesheet URLs so browsers load new ones after an update.
    html = (STATIC / "index.html").read_text()
    for name in ("app.js", "style.css"):
        html = html.replace(f"/static/{name}", f"/static/{name}?v={__version__}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------- status & summary

@app.get("/api/status")
def status():
    s = config.load()
    return {"version": __version__, "now": time.time(), "scan": scanner.state, "worker": converter.state,
            "deep": headers.bulk, "playback": playback.state, "update": updates.state,
            "libraries": len(s.libraries), "plex": plex.configured(s),
            "workers_online": len(remote.online()),
            "review": review.count(),
            "transcode_alerts": playback.open_alerts(), "new_files": scanner.newfiles,
            "profile": profiles.get(s.device_profile).get("name")}


@app.get("/api/summary")
def summary():
    totals = db.one("SELECT COUNT(*) n, COALESCE(SUM(size),0) size, COALESCE(SUM(savings),0) savings, "
                    "SUM(savings > 0) candidates FROM files WHERE ignored=0") or {}
    by_status = {r["status"]: r["n"] for r in
                 db.rows("SELECT status, COUNT(*) n FROM files WHERE ignored=0 GROUP BY status")}
    by_status["ignored"] = (db.one("SELECT COUNT(*) n FROM files WHERE ignored=1") or {}).get("n", 0)
    issues: dict[str, dict[str, Any]] = {}
    for r in db.rows("SELECT analysis FROM files WHERE analysis IS NOT NULL AND ignored=0"):
        for i in json.loads(r["analysis"])["issues"]:
            if i["category"] == "space":
                continue
            key = i["message"].split("(")[0].strip()
            entry = issues.setdefault(key, {"message": key, "severity": i["severity"], "count": 0, "fix": i["fix"]})
            entry["count"] += 1
    by_needs = {r["action"]: r["n"] for r in
                db.rows("SELECT action, COUNT(*) n FROM files WHERE ignored=0 GROUP BY action")}
    saved = db.one("SELECT COALESCE(SUM(old_size - new_size),0) saved, COUNT(*) n FROM jobs WHERE status='done'") or {}
    return {"files": totals.get("n", 0), "size": totals.get("size", 0), "savings": totals.get("savings", 0),
            "candidates": totals.get("candidates") or 0, "by_status": by_status, "by_needs": by_needs,
            "issues": sorted(issues.values(), key=lambda x: ({"transcode": 0, "warning": 1}.get(x["severity"], 2), -x["count"])),
            "saved": saved.get("saved", 0), "converted": saved.get("n", 0)}


# ---------------------------------------------------------------- files

SORTS = {"path": "path", "size": "size DESC", "savings": "savings DESC", "status": "status",
         "needs": "CASE action WHEN 'fix_level' THEN 0 WHEN 'reencode' THEN 1 WHEN 'convert' THEN 2 "
                  "WHEN 'manual' THEN 3 WHEN 'check' THEN 4 ELSE 5 END, path"}


def group_of(path: str, library: str) -> str:
    """The show (TV) or movie folder a file belongs to: the first folder under the library."""
    rel = path[len(library.rstrip("/")) + 1:] if path.startswith(library.rstrip("/") + "/") else os.path.basename(path)
    first, sep, _ = rel.partition("/")
    return first if sep else os.path.splitext(first)[0]


def _file_filters(status: str, q: str, issue: str, candidates: bool, needs: str, library: str = "",
                  group: str = "") -> tuple[str, list]:
    where, params = [], []
    if library and group:  # one show / movie folder
        root = library.rstrip("/")
        where.append("library=? AND (path LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\')")
        esc = lambda t: t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params += [library, f"{esc(root)}/{esc(group)}/%", f"{esc(root)}/{esc(group)}.%"]
    if needs == "any":  # everything that has something to do
        where.append("action IN ('fix_level','reencode','convert','manual')")
    elif needs:
        where.append("action=?")
        params.append(needs)
    if status == "ignored":
        where.append("ignored=1")
    else:
        where.append("ignored=0")
        if status:
            where.append("status=?")
            params.append(status)
    if q:
        where.append("path LIKE ?")
        params.append(f"%{q}%")
    if issue:
        where.append("analysis LIKE ?")
        params.append(f"%{issue}%")
    if candidates:
        where.append("savings > 0")
    return ("WHERE " + " AND ".join(where)) if where else "", params


@app.get("/api/files")
def files(status: str = "", q: str = "", issue: str = "", candidates: bool = False, sort: str = "path",
          limit: int = 100, offset: int = 0, needs: str = "", library: str = "", group: str = ""):
    clause, params = _file_filters(status, q, issue, candidates, needs, library, group)
    total = db.one(f"SELECT COUNT(*) n FROM files {clause}", params)["n"]
    rows = db.rows(f"SELECT id, path, library, kind, size, status, savings, analysis, probe, probe_error, ignored, "
                   f"(SELECT status FROM jobs WHERE jobs.file_id=files.id AND jobs.status IN ('queued','running') "
                   f"ORDER BY id DESC LIMIT 1) AS job FROM files "
                   f"{clause} ORDER BY {SORTS.get(sort, 'path')} LIMIT ? OFFSET ?", [*params, min(limit, 500), offset])
    items = []
    for r in rows:
        p = json.loads(r["probe"]) if r["probe"] else {}
        a = json.loads(r["analysis"]) if r["analysis"] else {"issues": []}
        v = (p.get("video") or [{}])[0]
        items.append({
            "id": r["id"], "path": r["path"], "name": os.path.basename(r["path"]),
            "folder": os.path.relpath(os.path.dirname(r["path"]), r["library"]),
            "size": r["size"], "status": r["status"], "savings": r["savings"],
            "error": probe.explain(r["probe_error"]), "ignored": bool(r["ignored"]),
            "codec": v.get("codec"),
            "video": "—" if not v else f"{probe.codec_name(v.get('codec'))} {v.get('height') or ''}p"
                     + (f" {HDR_NAMES.get(v['hdr'], v['hdr'])}" if v.get("hdr") else ""),
            "audio": ", ".join(sorted({probe.codec_name(a.get("codec")) for a in p.get("audio") or []})),
            "issues": a["issues"],
            "fix": (a.get("fix") or {}).get("action"),
            "job": r["job"],
            "needs": a.get("needs") or ({"kind": "unreadable", "label": "Unreadable", "detail": ""}
                                        if r["probe_error"] else None),
        })
    return {"total": total, "items": items}


@app.get("/api/files/groups")
def file_groups(status: str = "", q: str = "", issue: str = "", candidates: bool = False, needs: str = "",
                limit: int = 100, offset: int = 0, sort: str = "name"):
    """Files grouped by show (or movie folder), with what each group needs. Uses the same filters as the list."""
    clause, params = _file_filters(status, q, issue, candidates, needs)
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in db.rows(f"SELECT id, path, library, kind, size, savings, action, status FROM files {clause} "
                     f"ORDER BY path", params):
        key = (r["library"], group_of(r["path"], r["library"]))
        g = groups.get(key)
        if not g:
            g = groups[key] = {"library": r["library"], "group": key[1], "kind": r["kind"], "files": 0, "size": 0,
                               "savings": 0, "needs": {}, "transcode": 0, "first_id": r["id"], "doable": 0}
        g["files"] += 1
        g["size"] += r["size"] or 0
        g["savings"] += r["savings"] or 0
        a = r["action"] or "none"
        g["needs"][a] = g["needs"].get(a, 0) + 1
        g["doable"] += a in ("fix_level", "reencode", "convert")
        g["transcode"] += r["status"] == "transcode"
    items = list(groups.values())
    order = {"name": lambda g: g["group"].lower(), "size": lambda g: -g["size"],
             "needs": lambda g: (-g["doable"], -g["transcode"], g["group"].lower()),
             "savings": lambda g: -g["savings"]}
    items.sort(key=order.get(sort, order["name"]))
    for g in items:
        g["library_name"] = os.path.basename(g["library"].rstrip("/"))
    return {"total": len(items), "items": items[offset:offset + min(limit, 500)]}


@app.post("/api/jobs/group")
def queue_group(data: dict = Body(...)):
    """Do what's needed for every file in one show or movie folder."""
    clause, params = _file_filters("", "", "", False, "", str(data.get("library", "")), str(data.get("group", "")))
    if not data.get("library") or not data.get("group"):
        raise HTTPException(400, "Pick a show")
    ids = [r["id"] for r in db.rows(f"SELECT id FROM files {clause}", params)]
    return {"added": converter.enqueue(ids, kind="auto"), "files": len(ids)}


@app.get("/api/files/needs")
def needs_counts():
    """How many files need each kind of action (for the Library filter)."""
    return {r["action"] or "none": r["n"] for r in
            db.rows("SELECT action, COUNT(*) n FROM files WHERE ignored=0 GROUP BY action")}


@app.get("/api/files/{fid}")
def file_detail(fid: int):
    r = db.one("SELECT * FROM files WHERE id=?", (fid,))
    if not r:
        raise HTTPException(404)
    r["probe"] = db.loads(r["probe"])
    r["analysis"] = db.loads(r["analysis"])
    r["error_explained"] = probe.explain(r["probe_error"])
    r["sidecars"] = [os.path.basename(p) for p in renamer.sidecars(r["path"])] if os.path.exists(r["path"]) else []
    clips = testclip.clip_dir(r["library"])
    r["test_clips"] = sum(len(f) for _, _, f in os.walk(clips)) if os.path.isdir(clips) else 0
    from . import content
    r["picture"] = content.classify(r["path"], r["probe"] or {}, override=r.get("content"))
    r["has_backup"] = bool(review.latest_backup(fid))
    return r


@app.put("/api/files/{fid}/content")
def set_file_content(fid: int, data: dict = Body(...)):
    """Set what kind of picture a file has, for its encode settings (or back to auto)."""
    value = data.get("content") or None
    if value not in (None, "auto", "animation_classic", "animation_digital", "live"):
        raise HTTPException(400, "Unknown picture type")
    db.execute("UPDATE files SET content=? WHERE id=?", (None if value == "auto" else value, fid))
    return {"ok": True}


NO_POSTER = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")


@app.get("/api/poster/{fid}")
def poster(fid: int):
    try:
        data = posters.get(fid)
    except plex.NotReady:  # Plex's file list is still loading: ask the page to try again shortly
        return Response(status_code=503, headers={"Cache-Control": "no-store", "Retry-After": "3"})
    if not data:
        # No artwork: a transparent pixel, so the page shows its placeholder without retrying. Not cached
        # long, since Plex may match the file soon.
        return Response(NO_POSTER, media_type="image/gif", headers={"Cache-Control": "max-age=300"})
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})


@app.post("/api/files/{fid}/recheck")
def recheck(fid: int):
    """Probe one file again (picks up details added in newer versions without a full rescan)."""
    f = db.one("SELECT path, library, kind FROM files WHERE id=?", (fid,))
    if not f or not os.path.exists(f["path"]):
        raise HTTPException(404, "File not found")
    st = os.stat(f["path"])
    scanner.scan_file(f["path"], f["library"], f["kind"], st.st_size, st.st_mtime)
    return file_detail(fid)


@app.post("/api/files/{fid}/plex-analyze")
def plex_analyze(fid: int):
    f = db.one("SELECT path FROM files WHERE id=?", (fid,))
    if not f:
        raise HTTPException(404, "File not found")
    if not plex.configured():
        raise HTTPException(400, "Connect Plex in Settings first")
    try:
        found = plex.reanalyze_path(f["path"])
    except plex.PlexError as e:
        raise HTTPException(502, str(e)) from e
    if not found:
        raise HTTPException(404, "Plex doesn't list this file. Check the path mapping in Settings, or scan the library in Plex.")
    return {"ok": True}


@app.post("/api/plex/reanalyze")
def plex_reanalyze_many(data: dict = Body(...)):
    """Have Plex re-read several files (for example ones fixed before Nativarr told Plex by itself)."""
    if not plex.configured():
        raise HTTPException(400, "Connect Plex in Settings first")
    ids = [int(i) for i in data.get("file_ids", [])][:2000]
    paths = [r["path"] for r in (db.one("SELECT path FROM files WHERE id=?", (i,)) for i in ids) if r]
    try:
        known = [p for p in paths if plex.item_for(p)]
    except plex.PlexError as e:
        raise HTTPException(502, str(e)) from e

    def run():
        for p in known:
            try:
                plex.reanalyze_path(p)
            except plex.PlexError as e:
                log.warning("Plex re-analyze failed for %s: %s", p, e)
            time.sleep(0.5)  # Plex queues these; don't flood it
    threading.Thread(target=run, daemon=True, name="plex-reanalyze").start()
    return {"asked": len(known), "unknown": len(paths) - len(known)}


@app.post("/api/files/{fid}/deep-check")
def deep_check(fid: int):
    """Read the video's internal headers (tier, hidden Dolby Vision layers, HDR10+)."""
    f = db.one("SELECT path, probe FROM files WHERE id=?", (fid,))
    if not f or not os.path.exists(f["path"]):
        raise HTTPException(404, "File not found")
    result = headers.deep_check(f["path"])
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Deep check failed"))
    info = json.loads(f["probe"]) if f["probe"] else {}
    info["deep"] = result
    s = config.load()
    a = analyze.analyze(info, profiles.get(s.device_profile), s)
    db.execute("UPDATE files SET probe=?, analysis=?, status=?, savings=? WHERE id=?",
               (json.dumps(info), json.dumps(a), a["status"],
                a["savings"]["bytes"] if a["savings"]["candidate"] else 0, fid))
    return file_detail(fid)


@app.post("/api/files/{fid}/test-clip")
def make_test_clip(fid: int):
    """Make a 10-minute copy with rebuilt headers and simple audio, to try on the TV."""
    result = testclip.make(fid)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Couldn't make the clip"))
    return result


@app.delete("/api/files/{fid}/test-clips")
def delete_test_clips(fid: int):
    f = db.one("SELECT library FROM files WHERE id=?", (fid,))
    if not f:
        raise HTTPException(404)
    return {"deleted": testclip.delete_all(f["library"])}


@app.post("/api/deep-check/all")
def deep_check_all(scope: str = "4k", only_new: bool = True):
    """Deep check many files in the background (4K HEVC by default)."""
    return {"started": headers.start_bulk("hevc" if scope == "hevc" else "4k", only_new)}


@app.post("/api/deep-check/stop")
def deep_check_stop():
    headers.bulk["stopping"] = True
    return {"ok": True}


@app.get("/api/plex/match")
def plex_match(refresh: bool = False):
    """Do Plex's file paths line up with ours? Suggests a path mapping when they don't."""
    s = config.load()
    if not plex.configured(s):
        return {"configured": False}
    paths = [r["path"] for r in db.rows("SELECT path FROM files")]
    try:
        return {"configured": True, **plex.match_report(paths, refresh=refresh)}
    except plex.PlexError as e:
        return {"configured": True, "error": str(e)}


@app.api_route("/api/hooks/new-files", methods=["GET", "POST"])
async def new_files_hook(request: Request):
    """For Sonarr/Radarr (Settings → Connect → Webhook, On Import and On Upgrade): check for new files soon.
    The body isn't needed; Nativarr looks at the library folders itself, so no path mapping is involved."""
    event = ""
    try:
        body = await request.json()
        event = str(body.get("eventType") or "")
    except Exception:
        pass
    if event == "Test":
        return {"ok": True, "message": "Nativarr received the test"}
    scanner.request_check(f"{event or 'hook'} from {request.headers.get('user-agent', 'a webhook').split('/')[0]}")
    return {"ok": True}


@app.post("/api/new-files/check")
def new_files_check_now():
    scanner.request_check("you")
    return {"ok": True}


@app.get("/api/plex/activity")
def plex_activity():
    """What the Plex server is busy with: scans, intro/credits detection, analysis, thumbnails..."""
    if not plex.configured():
        return {"configured": False, "activities": []}
    try:
        return {"configured": True, "activities": plex.activities()}
    except plex.PlexError as e:
        return {"configured": True, "activities": [], "error": str(e)}


@app.get("/api/alerts/transcodes")
def transcode_alerts():
    return {"items": playback.recent_transcodes(), "days": playback.ALERT_DAYS}


@app.post("/api/alerts/transcodes/{fid}/dismiss")
def dismiss_alert(fid: int):
    playback.dismiss(fid)
    return {"ok": True}


@app.get("/api/playback")
def playback_history(limit: int = 100, transcodes_only: bool = False):
    where = "WHERE video='transcode' OR audio='transcode'" if transcodes_only else ""
    rows = db.rows(f"SELECT e.*, f.status AS current_status FROM playback_events e "
                   f"LEFT JOIN files f ON f.id = e.file_id {where} ORDER BY e.at DESC LIMIT ?", (min(limit, 500),))
    return {"events": rows, "watching": playback.state}


@app.post("/api/updates/check")
def check_updates():
    return updates.check()


@app.post("/api/files/{fid}/ignore")
def ignore_file(fid: int, data: dict = Body(default={})):
    """Hide a file from reports, counts and conversions, and stop scanning it (or undo that)."""
    ignored = 1 if data.get("ignored", True) else 0
    if not db.one("SELECT id FROM files WHERE id=?", (fid,)):
        raise HTTPException(404)
    db.execute("UPDATE files SET ignored=? WHERE id=?", (ignored, fid))
    if ignored:
        db.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE file_id=? AND status='queued'",
                   (db.now(), fid))
    return {"ok": True, "ignored": bool(ignored)}


@app.delete("/api/files/{fid}")
def delete_file(fid: int, sidecars: bool = True):
    """Delete a video (and, by default, its matching subtitle and artwork files) from disk."""
    f = db.one("SELECT * FROM files WHERE id=?", (fid,))
    if not f:
        raise HTTPException(404)
    s = config.load()
    lib = next((lb for lb in s.libraries if lb.path == f["library"]), None)
    if not lib or not os.path.abspath(f["path"]).startswith(os.path.abspath(lib.path) + os.sep):
        raise HTTPException(400, "Only files inside your libraries can be deleted")
    if db.one("SELECT id FROM jobs WHERE file_id=? AND status='running'", (fid,)):
        raise HTTPException(400, "This file is being converted right now; cancel that first")
    removed = []
    targets = ([*renamer.sidecars(f["path"])] if sidecars and os.path.exists(f["path"]) else []) + [f["path"]]
    bin_root = recycle_bin(f["path"])
    for p in targets:
        try:
            if bin_root:  # Synology Recycle Bin is on for this share: move there so it can be restored
                dest = os.path.join(bin_root, "#recycle", os.path.relpath(p, bin_root))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.exists(dest):
                    base, ext = os.path.splitext(dest)
                    dest = f"{base} ({int(time.time())}){ext}"
                shutil.move(p, dest)
            else:
                os.remove(p)
            removed.append(os.path.basename(p))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise HTTPException(400, f"Couldn't delete {os.path.basename(p)}: {e}") from e
    renamer._remove_empty_dirs(os.path.dirname(f["path"]), lib.path)
    db.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE file_id=? AND status='queued'", (db.now(), fid))
    db.execute("DELETE FROM files WHERE id=?", (fid,))
    if lib.plex_section and s.refresh_plex_after_changes and plex.configured(s):
        plex.refresh(lib.plex_section)
    log.info("%s %s", "Moved to Recycle Bin:" if bin_root else "Deleted", ", ".join(removed))
    return {"deleted": removed, "recycle_bin": bool(bin_root)}


def recycle_bin(path: str) -> str | None:
    """The shared folder root that has a Synology Recycle Bin (#recycle), if any, above this file."""
    d = os.path.dirname(os.path.abspath(path))
    while d and d != "/":
        if os.path.isdir(os.path.join(d, "#recycle")):
            return d
        d = os.path.dirname(d)
    return None


@app.post("/api/scan")
def scan(full: bool = False):
    if not config.load().libraries:
        raise HTTPException(400, "Add a library folder in Settings first")
    return {"started": scanner.start_scan(full)}


@app.post("/api/scan/stop")
def scan_stop():
    return {"stopping": scanner.stop_scan()}


# ---------------------------------------------------------------- settings

@app.get("/api/settings")
def get_settings():
    data = config.load().model_dump()
    data.pop("worker_token", None)  # shown on the Workers page instead
    for secret in ("plex_token", "smtp_password", "notify_discord"):  # never sent back to the page
        if data.get(secret):
            data[secret] = TOKEN_MASK
    return data


@app.put("/api/settings")
def put_settings(data: dict = Body(...)):
    current = config.load()
    for secret in ("plex_token", "smtp_password", "notify_discord"):
        if data.get(secret) == TOKEN_MASK:
            data[secret] = getattr(current, secret)
    data.pop("worker_token", None)  # only changed with "New token" on the Workers page
    try:
        new = config.Settings.model_validate({**current.model_dump(), **data})
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    for lib in new.libraries:
        if not os.path.isdir(lib.path):
            raise HTTPException(400, f"Folder not found inside the container: {lib.path}")
    config.save(new)
    plex.clear_cache()
    if new.encoder != current.encoder or new.vaapi_device != current.vaapi_device:
        converter.detect_encoders(new)
    threading.Thread(target=scanner.reanalyze_all, daemon=True).start()
    return get_settings()


@app.get("/api/profiles")
def list_profiles():
    return [{"id": k, "name": v.get("name", k)} for k, v in profiles.all_profiles().items()]


@app.get("/api/browse")
def browse(path: str = "/"):
    """List folders so libraries can be picked in the UI."""
    path = os.path.abspath(path or "/")
    try:
        dirs = sorted(d for d in os.listdir(path) if os.path.isdir(os.path.join(path, d))
                      and not d.startswith((".", "@", "#")))
    except OSError as e:
        raise HTTPException(400, str(e)) from e
    return {"path": path, "parent": os.path.dirname(path) if path != "/" else None, "dirs": dirs}


@app.post("/api/plex/test")
def plex_test(data: dict = Body(default={})):
    s = config.load()
    trial = s.model_copy(update={k: v for k, v in data.items() if k in ("plex_url", "plex_token") and v and v != TOKEN_MASK})
    try:
        info = plex.test(trial)
        return {"ok": True, **info, "sections": plex.sections(trial)}
    except plex.PlexError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.post("/api/plex/import")
def plex_import():
    """Create libraries from Plex's own sections (paths translated with the path mappings)."""
    s = config.load()
    try:
        secs = plex.sections(s)
    except plex.PlexError as e:
        raise HTTPException(400, str(e)) from e
    added, missing, linked = [], [], []
    existing = {lb.path for lb in s.libraries}
    libs = list(s.libraries)
    for sec in secs:
        for loc in sec["locations"]:
            local = config.map_plex_path(loc, s)
            if not os.path.isdir(local):
                missing.append({"plex": loc, "local": local, "title": sec["title"]})
                continue
            if local in existing:
                libs = [lb.model_copy(update={"plex_section": sec["key"]}) if lb.path == local else lb for lb in libs]
                linked.append(local)
                continue
            libs.append(config.Library(path=local, type=sec["type"], plex_section=sec["key"]))
            added.append(local)
    config.save(s.model_copy(update={"libraries": libs}))
    return {"added": added, "missing": missing, "linked": linked}


# ---------------------------------------------------------------- renames

@app.post("/api/renames/preview")
def rename_preview():
    return renamer.build_preview()


@app.get("/api/renames")
def rename_list(status: str = "pending", q: str = ""):
    order = "r.applied_at DESC, r.old_path" if status == "applied" else "r.old_path"
    sql = ("SELECT r.*, f.library FROM renames r LEFT JOIN files f ON f.id = r.file_id WHERE r.status=?"
           + (" AND (r.old_path LIKE ? OR r.new_path LIKE ?)" if q else "") + f" ORDER BY {order} LIMIT 5000")
    rows = db.rows(sql, (status, f"%{q}%", f"%{q}%") if q else (status,))
    for r in rows:  # the show (or movie folder) each rename belongs to, for grouping on the page
        lib = r.get("library") or os.path.dirname(os.path.dirname(r["old_path"]))
        r["group"] = group_of(r["new_path"] or r["old_path"], lib) if status in ("pending", "applied") and r["new_path"] \
            else group_of(r["old_path"], lib)
    return rows


@app.get("/api/renames/counts")
def rename_counts():
    return {r["status"]: r["n"] for r in db.rows("SELECT status, COUNT(*) n FROM renames GROUP BY status")}


@app.post("/api/renames/undo")
def rename_undo_many(data: dict = Body(...)):
    return renamer.undo_many([int(i) for i in data.get("ids", [])][:5000])


@app.post("/api/renames/apply")
def rename_apply(data: dict = Body(...)):
    return renamer.apply([int(i) for i in data.get("ids", [])])


@app.post("/api/renames/dismiss")
def rename_dismiss(data: dict = Body(...)):
    renamer.dismiss([int(i) for i in data.get("ids", [])])
    return {"ok": True}


@app.post("/api/renames/{rid}/undo")
def rename_undo(rid: int):
    return renamer.undo(rid)


# ---------------------------------------------------------------- convert queue

@app.get("/api/log")
def recent_log(level: str = "info", q: str = "", limit: int = 500):
    return logbuf.recent(level, q, min(limit, 2000))


@app.get("/api/log/download")
def download_log():
    return Response(logbuf.as_text(), media_type="text/plain",
                    headers={"Content-Disposition": 'attachment; filename="nativarr-log.txt"'})


@app.get("/api/jobs/{jid}/compare.jpg")
def job_compare_picture(jid: int):
    path = config.CONFIG_DIR / "quality" / f"job-{int(jid)}.jpg"
    if not path.exists():
        raise HTTPException(404, "No picture for this job")
    return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{jid}/events")
def job_events(jid: int):
    return db.rows("SELECT at, level, text FROM job_events WHERE job_id=? ORDER BY id", (jid,))


@app.get("/api/jobs")
def jobs(limit: int = 200):
    return db.rows("SELECT jobs.*, workers.name AS worker_name FROM jobs LEFT JOIN workers ON workers.id=jobs.worker "
                   "ORDER BY CASE jobs.status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, "
                   "COALESCE(jobs.finished_at, jobs.created_at) DESC LIMIT ?", (limit,))


@app.post("/api/jobs")
def add_jobs(data: dict = Body(...)):
    ids = [int(i) for i in data.get("file_ids", [])]
    if data.get("all_candidates"):
        ids = [r["id"] for r in db.rows("SELECT id FROM files WHERE savings > 0 AND ignored=0 ORDER BY savings DESC")]
    kind = data.get("kind") if data.get("kind") in ("repair", "fix", "auto") else "convert"
    return {"added": converter.enqueue(ids, kind)}


@app.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: int):
    converter.cancel(jid)
    return {"ok": True}


@app.post("/api/notify/test")
def notify_test():
    """Send a test notification to every channel that's set up, with what's in Settings now."""
    s = config.load()
    if not notify.channels(s):
        raise HTTPException(400, "No notifications are set up yet: add a Discord webhook, an ntfy topic or email")
    errors = notify.send("Test notification", "Nativarr can reach you here. 🎬", s)
    if errors:
        raise HTTPException(502, "; ".join(errors))
    return {"sent": notify.channels(s)}


@app.get("/api/review")
def review_items():
    return review.items()


@app.post("/api/review/{jid}/dismiss")
def review_dismiss(jid: int):
    """Keep the original as it is and take the item off the Review page."""
    review.mark_reviewed(jid)
    converter.event(jid, "Kept the original, as you chose on the Review page")
    return {"ok": True}


@app.get("/api/review/{jid}/picture/{n}")
def review_picture(jid: int, n: int):
    path = review.picture_path(jid, n)
    if not os.path.exists(path):
        raise HTTPException(404, "No picture")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.get("/api/review/{jid}/vlc.xspf")
def review_playlist(jid: int, request: Request):
    """A playlist that opens in VLC: the kept file, then the original, from the flagged moment."""
    try:
        xml, name = review.playlist(jid, str(request.base_url))
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return Response(xml, media_type="application/xspf+xml",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/files/{fid}/vlc.xspf")
def file_playlist(fid: int, request: Request, compare: bool = False):
    """0.9.8: a playlist that opens the file in VLC; with compare, the original from the backup folder too."""
    try:
        xml, name = review.file_playlist(fid, str(request.base_url), compare)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return Response(xml, media_type="application/xspf+xml",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/files/{fid}/stream")
def file_stream(fid: int, request: Request):
    f = db.one("SELECT path FROM files WHERE id=?", (fid,))
    if not f or not os.path.exists(f["path"]):
        raise HTTPException(404, "The file isn't there anymore")
    return _stream(f["path"], request)


@app.get("/api/jobs/{jid}/backup")
def job_backup(jid: int, request: Request):
    j = db.one("SELECT backup_path FROM jobs WHERE id=?", (jid,))
    if not j or not j["backup_path"] or not os.path.exists(j["backup_path"]):
        raise HTTPException(404, "The original isn't in the backup folder anymore")
    return _stream(j["backup_path"], request)


@app.get("/api/review/{jid}/kept.mkv")
def review_kept(jid: int, request: Request):
    j = db.one("SELECT review_path FROM jobs WHERE id=?", (jid,))
    if not j or not j["review_path"] or not os.path.exists(j["review_path"]):
        raise HTTPException(404, "The kept file isn't there anymore")
    return _stream(j["review_path"], request)


@app.get("/api/review/{jid}/original")
def review_original(jid: int, request: Request):
    j = db.one("SELECT f.path FROM jobs j JOIN files f ON f.id = j.file_id WHERE j.id=?", (jid,))
    if not j or not os.path.exists(j["path"]):
        raise HTTPException(404, "The original isn't there anymore")
    return _stream(j["path"], request)


def _stream(path: str, request: Request):
    """Serve a video with HTTP range requests, so VLC can start in the middle and skip around."""
    size = os.path.getsize(path)
    kind = "video/x-matroska" if path.lower().endswith(".mkv") else "video/mp4"
    m = re.match(r"bytes=(\d*)-(\d*)$", request.headers.get("range", "").strip())
    start, end = 0, size - 1
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:  # the last N bytes
            start = max(0, size - int(m.group(2)))
        if start > end or start >= size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def chunks(first: int = start, last: int = end):
        with open(path, "rb") as fh:
            fh.seek(first)
            left = last - first + 1
            while left > 0:
                block = fh.read(min(1 << 20, left))
                if not block:
                    break
                left -= len(block)
                yield block
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
    if m:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=206 if m else 200, media_type=kind, headers=headers)


@app.post("/api/jobs/{jid}/convert-anyway")
def convert_anyway(jid: int):
    """Convert regardless of the picture check (after the clips didn't pass, or the check misjudged a file)."""
    return {"added": converter.convert_anyway(jid)}


@app.post("/api/jobs/{jid}/use-kept")
def use_kept(jid: int):
    """Use an encode that was kept for review after failing the picture check."""
    try:
        converter.use_kept(jid)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/jobs/{jid}/discard-kept")
def discard_kept(jid: int):
    converter.discard_kept(jid)
    return {"ok": True}


@app.delete("/api/jobs/finished")
def clear_finished():
    for j in db.rows("SELECT id FROM jobs WHERE review_path IS NOT NULL AND status IN ('done','failed','skipped','cancelled')"):
        converter.discard_kept(j["id"])  # clearing the list also removes encodes kept for review
    db.execute("DELETE FROM jobs WHERE status IN ('done','failed','skipped','cancelled')")
    db.execute("DELETE FROM job_events WHERE job_id NOT IN (SELECT id FROM jobs)")
    keep = {r["id"] for r in db.rows("SELECT id FROM jobs")}
    for pic in (config.CONFIG_DIR / "quality").glob("job-*.jpg"):
        if pic.stem.split("-")[-1].isdigit() and int(pic.stem.split("-")[-1]) not in keep:
            pic.unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/queue/pause")
def pause():
    converter.set_paused(True)
    return converter.state


@app.post("/api/queue/resume")
def resume():
    converter.set_paused(False)
    return converter.state


@app.post("/api/encoders/detect")
def encoders():
    return {"available": converter.detect_encoders()}


# ---------------------------------------------------------------- remote workers

def _worker_call(request: Request, fn, *args):
    if not remote.token_ok(request.headers.get("authorization", "")):
        raise HTTPException(401, "Wrong worker token. Copy it again from the Workers page in Nativarr.")
    try:
        return fn(*args)
    except remote.WorkerError as e:
        raise HTTPException(409, str(e)) from e


@app.post("/api/worker/hello")
def worker_hello(request: Request, data: dict = Body(...)):
    address = request.client.host if request.client else ""
    return _worker_call(request, remote.hello, data, address)


@app.post("/api/worker/claim")
def worker_claim(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.claim, str(data.get("worker_id", "")))


@app.post("/api/worker/progress")
def worker_progress(request: Request, data: dict = Body(...)):
    pct = data.get("progress")
    return _worker_call(request, remote.progress, str(data.get("worker_id", "")), int(data.get("job_id", 0)),
                        float(pct) if pct is not None else None, data.get("message"), data.get("encoder"),
                        data.get("event"), str(data.get("level") or "info"))


@app.post("/api/worker/complete")
def worker_complete(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.complete, str(data.get("worker_id", "")), int(data.get("job_id", 0)),
                        data.get("encoder"), int(data.get("deinterlaced") or 0), int(data.get("frames") or 0),
                        bool(data.get("video_only")), bool(data.get("clip_checked")), data.get("clip_summary"),
                        data.get("picture_filter"))


@app.post("/api/worker/clips")
def worker_clips(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.clips, str(data.get("worker_id", "")), int(data.get("job_id", 0)))


@app.post("/api/worker/clip-failed")
def worker_clip_failed(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.clip_failed, str(data.get("worker_id", "")), int(data.get("job_id", 0)),
                        str(data.get("summary") or ""), data.get("pictures") or {}, data.get("data"))


@app.post("/api/worker/too-big")
def worker_too_big(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.too_big, str(data.get("worker_id", "")), int(data.get("job_id", 0)),
                        int(data.get("new_size", 0)))


@app.post("/api/worker/release")
def worker_release(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.release, str(data.get("worker_id", "")), int(data.get("job_id", 0)))


@app.post("/api/worker/fail")
def worker_fail(request: Request, data: dict = Body(...)):
    return _worker_call(request, remote.fail, str(data.get("worker_id", "")), int(data.get("job_id", 0)),
                        str(data.get("message") or ""))


@app.get("/api/workers")
def workers():
    s = config.load()
    return {"workers": remote.listing(), "token": remote.token(), "media_root": remote.media_root(s),
            "nas_converts_with_workers": s.nas_converts_with_workers, "lease_seconds": remote.LEASE_SECONDS}


@app.post("/api/workers/token")
def workers_new_token():
    return {"token": remote.new_token()}


@app.put("/api/workers/settings")
def workers_settings(data: dict = Body(...)):
    s = config.load().model_copy(update={"nas_converts_with_workers": bool(data.get("nas_converts_with_workers"))})
    config.save(s)
    converter._wake.set()
    return {"nas_converts_with_workers": s.nas_converts_with_workers}


@app.post("/api/workers/{wid}/pause")
def worker_pause(wid: str):
    remote.set_paused(wid, True)
    return {"ok": True}


@app.post("/api/workers/{wid}/resume")
def worker_resume(wid: str):
    remote.set_paused(wid, False)
    return {"ok": True}


@app.delete("/api/workers/{wid}")
def worker_remove(wid: str):
    remote.remove(wid)
    return {"ok": True}
