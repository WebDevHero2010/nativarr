"""Small SQLite layer. One connection per call keeps things thread-safe and simple."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import config

_write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    library TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    probe TEXT,
    analysis TEXT,
    status TEXT,
    savings INTEGER DEFAULT 0,
    probe_error TEXT,
    scanned_at REAL
);
CREATE INDEX IF NOT EXISTS files_status ON files(status);

CREATE TABLE IF NOT EXISTS renames (
    id INTEGER PRIMARY KEY,
    file_id INTEGER,
    old_path TEXT NOT NULL,
    new_path TEXT NOT NULL,
    source TEXT,
    status TEXT NOT NULL,
    note TEXT,
    moves TEXT,
    created_at REAL,
    applied_at REAL
);

CREATE TABLE IF NOT EXISTS playback_events (
    id INTEGER PRIMARY KEY,
    file_id INTEGER,
    path TEXT,
    title TEXT,
    player TEXT,
    user TEXT,
    video TEXT,
    audio TEXT,
    at REAL
);
CREATE INDEX IF NOT EXISTS playback_at ON playback_events(at);
CREATE INDEX IF NOT EXISTS playback_file ON playback_events(file_id);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER,
    at REAL,
    level TEXT,               -- info, warning, error
    text TEXT
);
CREATE INDEX IF NOT EXISTS job_events_job ON job_events(job_id);

CREATE TABLE IF NOT EXISTS alert_dismissals (
    file_id INTEGER PRIMARY KEY,
    at REAL               -- plays before this time are no longer shown as alerts
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    file_id INTEGER,
    path TEXT NOT NULL,
    status TEXT NOT NULL,
    progress REAL DEFAULT 0,
    encoder TEXT,
    old_size INTEGER,
    new_size INTEGER,
    message TEXT,
    created_at REAL,
    started_at REAL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,          -- chosen by the worker and kept in its own settings
    name TEXT,
    platform TEXT,
    version TEXT,
    hardware TEXT,                -- JSON list, e.g. ["NVIDIA GPU (NVENC)"]
    encoders TEXT,                -- JSON list of encoders that work on that machine
    address TEXT,
    status TEXT,                  -- what the worker last said it was doing
    job_id INTEGER,
    paused INTEGER DEFAULT 0,     -- paused from the Workers page
    done INTEGER DEFAULT 0,
    saved INTEGER DEFAULT 0,      -- bytes saved by this worker's conversions
    first_seen REAL,
    last_seen REAL
);
"""


def _path():
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    new = config.CONFIG_DIR / "nativarr.db"
    old = config.CONFIG_DIR / "directarr.db"  # name used before 0.3.0
    if old.exists() and not new.exists():
        for suffix in ("", "-wal", "-shm"):
            src = config.CONFIG_DIR / f"directarr.db{suffix}"
            if src.exists():
                src.rename(config.CONFIG_DIR / f"nativarr.db{suffix}")
    return new


@contextmanager
def connect(write: bool = False) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    # Safe with WAL, and avoids a disk flush after every file on NAS hard drives.
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        if write:
            with _write_lock:
                yield conn
                conn.commit()
        else:
            yield conn
    finally:
        conn.close()


BACKUPS_KEPT = 5


def backup_before_upgrade() -> Path | None:
    """0.9.7: when a new version starts on an existing database, copy it to backups/ first (named by the
    version it came from), so an upgrade that goes wrong can't lose the job history, review items or
    settings. Uses SQLite's own backup, which is safe while the file is open. Keeps the last few."""
    from . import __version__
    path = _path()
    if not path.exists() or path.stat().st_size == 0:
        return None
    with connect() as c:
        has_meta = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        row = c.execute("SELECT value FROM meta WHERE key='app_version'").fetchone() if has_meta else None
    previous = row[0] if row else "before-0.9.7"
    if previous == __version__:
        return None
    folder = config.CONFIG_DIR / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"nativarr-{previous}-{time.strftime('%Y%m%d-%H%M%S')}.db"
    src, out = sqlite3.connect(path, timeout=30), sqlite3.connect(dest)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    for old in sorted(folder.glob("nativarr-*.db"), key=lambda p: p.stat().st_mtime)[:-BACKUPS_KEPT]:
        old.unlink(missing_ok=True)
    return dest


def init() -> None:
    from . import __version__
    try:
        backup_before_upgrade()
    except (OSError, sqlite3.Error) as e:  # never stop the app from starting over a backup
        print(f"Nativarr: couldn't back up the database before upgrading: {e}", flush=True)
    with connect(write=True) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
        if "ignored" not in cols:
            c.execute("ALTER TABLE files ADD COLUMN ignored INTEGER DEFAULT 0")
        if "no_convert" not in cols:  # databases from early builds
            c.execute("ALTER TABLE files ADD COLUMN no_convert INTEGER DEFAULT 0")
        if "action" not in cols:  # 0.7.0: what each file needs; filled in by scanner.reanalyze_all at startup
            c.execute("ALTER TABLE files ADD COLUMN action TEXT")
        jcols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        if "kind" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN kind TEXT DEFAULT 'convert'")
        if "quality" not in jcols:  # 0.7.0: quality check result, e.g. "VMAF 94.1"
            c.execute("ALTER TABLE jobs ADD COLUMN quality TEXT")
        if "origin" not in jcols:  # 0.7.0: 'auto' for jobs queued by the new-file check
            c.execute("ALTER TABLE jobs ADD COLUMN origin TEXT")
        if "worker" not in jcols:  # 0.6.0: remote workers
            c.execute("ALTER TABLE jobs ADD COLUMN worker TEXT")
            c.execute("ALTER TABLE jobs ADD COLUMN lease_until REAL")
        if "force" not in jcols:  # 0.8.5: "Convert anyway", clip-tested results, encodes kept for review
            c.execute("ALTER TABLE jobs ADD COLUMN force INTEGER DEFAULT 0")
            c.execute("ALTER TABLE jobs ADD COLUMN clip_checked INTEGER DEFAULT 0")
            c.execute("ALTER TABLE jobs ADD COLUMN review_path TEXT")
        fcols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
        if "content" not in fcols:  # 0.8.8: the picture type, when set by hand (classic/digital animation, live)
            c.execute("ALTER TABLE files ADD COLUMN content TEXT")
        if "backup_path" not in jcols:  # 0.9.8: where the original was kept, for "Compare with the original"
            c.execute("ALTER TABLE jobs ADD COLUMN backup_path TEXT")
        if "reviewed" not in jcols:  # 0.8.7: the Review page
            c.execute("ALTER TABLE jobs ADD COLUMN reviewed INTEGER DEFAULT 0")
            c.execute("ALTER TABLE jobs ADD COLUMN review_data TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS files_action ON files(action)")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            # 0.5.8: conversions are now capped below the original's bitrate, so files skipped before
            # (often because the old fixed-quality encode came out bigger) get another chance.
            c.execute("UPDATE files SET no_convert=0")
            c.execute("PRAGMA user_version=1")
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('app_version', ?)", (__version__,))
        # Jobs that were running here when the app stopped go back to the queue. Jobs on a remote worker
        # keep going: the worker is still encoding and reports back, or its lease runs out.
        c.execute("UPDATE jobs SET status='queued', progress=0 WHERE status='running' AND worker IS NULL")
        # ...and ones the NAS was checking for a worker (no lease while checking) start over.
        c.execute("UPDATE jobs SET status='queued', progress=0, worker=NULL, message='Nativarr restarted while "
                  "checking this, so it went back in the queue' WHERE status='running' AND worker IS NOT NULL "
                  "AND lease_until IS NULL")


def rows(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    with connect() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def one(sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
    with connect() as c:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None


def execute(sql: str, params: tuple | list = ()) -> int:
    with connect(write=True) as c:
        cur = c.execute(sql, params)
        return cur.lastrowid or cur.rowcount


def executemany(sql: str, seq: list) -> None:
    with connect(write=True) as c:
        c.executemany(sql, seq)


def loads(value: str | None) -> Any:
    return json.loads(value) if value else None


def now() -> float:
    return time.time()
