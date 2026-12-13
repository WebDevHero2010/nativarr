"""Preview, apply and undo renames. Nothing moves until the user approves it."""
from __future__ import annotations

import json
import logging
import os
import shutil
from typing import Any

from . import config, db, naming, plex

log = logging.getLogger("nativarr.rename")


def sidecars(video_path: str) -> list[str]:
    """Files that belong to a video: Movie.en.srt, Movie.nfo, Movie-poster.jpg and so on."""
    folder, name = os.path.split(video_path)
    stem = os.path.splitext(name)[0]
    out = []
    try:
        entries = os.listdir(folder)
    except OSError:
        return out
    for f in entries:
        if f == name:
            continue
        if f.startswith(stem + ".") or f.startswith(stem + "-"):
            out.append(os.path.join(folder, f))
    return out


def _sidecar_target(sidecar: str, old_video: str, new_video: str) -> str:
    old_stem = os.path.splitext(os.path.basename(old_video))[0]
    new_stem = os.path.splitext(os.path.basename(new_video))[0]
    suffix = os.path.basename(sidecar)[len(old_stem):]
    return os.path.join(os.path.dirname(new_video), new_stem + suffix)


def build_preview() -> dict[str, int]:
    s = config.load()
    plex_meta: dict[str, Any] = {}
    plex_error = None
    if plex.configured(s):
        try:
            plex.clear_cache()
            plex_meta = plex.metadata_by_path()
        except plex.PlexError as e:
            plex_error = str(e)

    db.execute("DELETE FROM renames WHERE status IN ('pending','conflict','unmatched')")
    files = db.rows("SELECT id, path, library, kind FROM files WHERE ignored=0 ORDER BY path")
    dismissed = {(r["old_path"], r["new_path"]) for r in
                 db.rows("SELECT old_path, new_path FROM renames WHERE status='dismissed'")}
    planned: dict[str, int] = {}
    counts = {"pending": 0, "conflict": 0, "unmatched": 0, "already_ok": 0}
    inserts = []
    for f in files:
        meta, source = plex_meta.get(f["path"]), "plex"
        if not meta:
            meta, source = naming.from_filename(f["path"], f["kind"]), "filename"
        ext = os.path.splitext(f["path"])[1]
        target = naming.target_path(meta, f["library"], ext, s) if meta else None
        if not target:
            if (f["path"], "") in dismissed:
                continue
            counts["unmatched"] += 1
            inserts.append((f["id"], f["path"], "", None, "unmatched", "Couldn't work out the title and year"))
            continue
        if target == f["path"]:
            counts["already_ok"] += 1
            continue
        if (f["path"], target) in dismissed:
            continue
        status, note = "pending", ""
        if target in planned or (os.path.exists(target) and not _same(target, f["path"])):
            status, note = "conflict", "Another file already has this name (possible duplicate)"
        planned[target] = f["id"]
        counts[status] += 1
        inserts.append((f["id"], f["path"], target, source, status, note))
    db.executemany(
        "INSERT INTO renames (file_id, old_path, new_path, source, status, note, created_at) VALUES (?,?,?,?,?,?,"
        + str(db.now()) + ")", inserts)
    if plex_error:
        counts["plex_error"] = plex_error  # type: ignore[assignment]
    return counts


def _same(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _move(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst) and not _same(src, dst):
        raise FileExistsError(dst)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.move(src, dst)


def _remove_empty_dirs(start: str, stop: str) -> None:
    d = start
    stop = os.path.abspath(stop)
    while os.path.abspath(d).startswith(stop + os.sep):
        try:
            leftovers = [f for f in os.listdir(d) if f not in ("@eaDir", ".DS_Store", "Thumbs.db")]
            if leftovers:
                return
            eadir = os.path.join(d, "@eaDir")
            if os.path.isdir(eadir):
                shutil.rmtree(eadir, ignore_errors=True)
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def _inside(path: str, root: str) -> bool:
    root = os.path.abspath(root)
    return os.path.abspath(path).startswith(root + os.sep)


def apply(ids: list[int]) -> dict[str, Any]:
    done, errors = 0, []
    changed: list[tuple[str, str]] = []
    s = config.load()
    for rid in ids:
        r = db.one("SELECT * FROM renames WHERE id=?", (rid,))
        if not r or r["status"] != "pending":
            continue
        f = db.one("SELECT * FROM files WHERE id=?", (r["file_id"],))
        old, new = r["old_path"], r["new_path"]
        if not f or not os.path.exists(old):
            db.execute("UPDATE renames SET status='error', note=? WHERE id=?", ("Original file is gone", rid))
            continue
        if not _inside(new, f["library"]):
            db.execute("UPDATE renames SET status='error', note=? WHERE id=?", ("Target is outside the library", rid))
            continue
        moves: list[list[str]] = []
        try:
            extra = [(sc, _sidecar_target(sc, old, new)) for sc in sidecars(old)]
            _move(old, new)
            moves.append([old, new])
            for src, dst in extra:
                if not os.path.exists(dst):
                    _move(src, dst)
                    moves.append([src, dst])
            _remove_empty_dirs(os.path.dirname(old), f["library"])
            db.execute("UPDATE files SET path=? WHERE id=?", (new, f["id"]))
            db.execute("UPDATE renames SET status='applied', moves=?, applied_at=? WHERE id=?",
                       (json.dumps(moves), db.now(), rid))
            done += 1
            changed.append((old, new))
        except OSError as e:
            for src, dst in reversed(moves):  # put back anything already moved
                try:
                    _move(dst, src)
                except OSError:
                    pass
            errors.append(f"{os.path.basename(old)}: {e}")
            db.execute("UPDATE renames SET status='error', note=? WHERE id=?", (str(e), rid))
    plex_note = tell_plex(changed, s)
    return {"renamed": done, "errors": errors, "plex": plex_note}


def tell_plex(changed: list[tuple[str, str]], s) -> str:
    """Have Plex rescan just the folders that changed. Works without linking libraries to Plex."""
    if not changed or not s.refresh_plex_after_changes or not plex.configured(s):
        return ""
    try:
        folders = plex.refresh_folders(changed)
    except plex.PlexError as e:
        return f"Couldn't tell Plex: {e}. Scan the library in Plex instead."
    if not folders:
        return "Plex doesn't list these files (check the path mapping in Settings), so scan the library in Plex."
    return f"Plex is rescanning {folders} folder{'s' if folders != 1 else ''}."


def undo_many(ids: list[int]) -> dict[str, Any]:
    """Undo several renames, then tell Plex once about every folder involved."""
    undone, errors, changed = 0, [], []
    for rid in ids:
        r = undo(rid, tell=False)
        if r["ok"]:
            undone += 1
            changed.append((r["new_path"], r["old_path"]))
        else:
            errors.append(r["error"])
    return {"undone": undone, "errors": errors, "plex": tell_plex(changed, config.load())}


def undo(rid: int, tell: bool = True) -> dict[str, Any]:
    r = db.one("SELECT * FROM renames WHERE id=?", (rid,))
    if not r or r["status"] != "applied":
        return {"ok": False, "error": "Nothing to undo"}
    moves = json.loads(r["moves"] or "[]")
    f = db.one("SELECT * FROM files WHERE id=?", (r["file_id"],))
    try:
        for src, dst in reversed(moves):
            _move(dst, src)
        if f:
            _remove_empty_dirs(os.path.dirname(r["new_path"]), f["library"])
            db.execute("UPDATE files SET path=? WHERE id=?", (r["old_path"], f["id"]))
        db.execute("UPDATE renames SET status='undone' WHERE id=?", (rid,))
        result = {"ok": True, "new_path": r["new_path"], "old_path": r["old_path"]}
        if tell:
            result["plex"] = tell_plex([(r["new_path"], r["old_path"])], config.load())
        return result
    except OSError as e:
        return {"ok": False, "error": f"{os.path.basename(r['new_path'])}: {e}"}


def dismiss(ids: list[int]) -> None:
    db.executemany("UPDATE renames SET status='dismissed' WHERE id=? AND status IN ('pending','conflict','unmatched')",
                   [(i,) for i in ids])
