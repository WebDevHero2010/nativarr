"""Settings, stored as JSON in the config folder and editable from the web UI."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

CONFIG_DIR = Path(os.environ.get("NATIVARR_CONFIG_DIR", "/config"))
CACHE_DIR = Path(os.environ.get("NATIVARR_CACHE_DIR", "/cache"))
SETTINGS_FILE = CONFIG_DIR / "settings.json"


class Library(BaseModel):
    path: str
    type: Literal["movies", "tv"] = "movies"
    plex_section: str | None = None  # Plex section key, filled in by "Import from Plex"
    # What's in it, for the encode settings: auto = from Plex's genres and the library's name
    content: Literal["auto", "animation", "animation_classic", "animation_digital", "live"] = "auto"


class PathMapping(BaseModel):
    plex: str  # path as Plex sees it, e.g. /volume1/video
    local: str  # same folder as Nativarr sees it, e.g. /media


class Settings(BaseModel):
    libraries: list[Library] = Field(default_factory=list)
    device_profile: str = "nvidia_shield_2019"

    # Plex (optional, but recommended)
    plex_url: str = ""
    plex_token: str = ""
    path_mappings: list[PathMapping] = Field(default_factory=list)
    refresh_plex_after_changes: bool = True
    watch_playback: bool = True  # record how Plex actually streams each file
    check_for_updates: bool = True  # look on GitHub for a newer version a few times a day

    # Scanning
    scan_interval_hours: int = 12
    # New downloads: a light check that only looks at new or changed files (0 = off; the hook still works)
    new_files_minutes: int = 10
    # What to do on its own with new files: off, lossless (level fixes only), or all (also re-encodes/converts)
    auto_fix_new: Literal["off", "lossless", "all"] = "off"
    scan_threads: int = 4  # files checked at once; mostly waiting on the disk, so more than the CPU count is fine

    # Space-saving candidates
    min_file_size_mb: int = 700
    min_savings_percent: int = 20

    # Conversion
    encoder: Literal["auto", "hevc_nvenc", "hevc_amf", "hevc_vaapi", "hevc_qsv", "libx265"] = "auto"
    quality: int = 24  # VAAPI/QSV quantizer; libx265 uses quality - 2 as CRF
    vaapi_device: str = "/dev/dri/renderD128"  # preferred GPU; others are tried if it doesn't work
    schedule_enabled: bool = True
    schedule_start: str = "01:00"
    schedule_end: str = "07:00"
    pause_when_streaming: bool = True
    # Compare samples of each re-encode with the original: off, report (show the score), keep (keep the
    # original when the worst sample scores below quality_min, on the VMAF scale; SSIM is matched to it)
    quality_check: Literal["off", "report", "keep"] = "keep"
    quality_min: int = 85
    # Remote workers (other computers that convert for this NAS)
    worker_token: str = ""  # created the first time the Workers page is opened
    nas_converts_with_workers: bool = False  # False: the NAS leaves conversions to workers while one is online
    backup_dir: str = ""  # empty = originals are replaced, not kept
    backup_days: int = 14  # backups older than this are deleted (0 = keep them all)
    # When workers may convert: "same" hours as the NAS, "always", or their own "custom" hours
    worker_schedule: Literal["same", "always", "custom"] = "same"
    worker_schedule_start: str = "22:00"
    worker_schedule_end: str = "07:00"
    min_free_gb: int = 5  # leave at least this much free space on each disk an encode writes to
    # Modern digital animation gets a smaller file with x265's animation tuning; classic (cel/film, grainy)
    # animation gets x265's grain tuning at the quality as set; live action keeps the setting as it is. The
    # clip test still checks the result either way.
    content_aware: bool = True
    animation_quality_offset: int = 2  # for digital animation
    classic_animation_before: int = 2000  # animation from before this year counts as classic (cel/film)

    # Notifications: when a conversion needs your review, fails, or the queue is done
    notify_discord: str = ""  # Discord webhook URL
    notify_ntfy: str = ""  # ntfy topic URL, e.g. https://ntfy.sh/my-nativarr
    notify_email_to: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    notify_on_review: bool = True
    notify_on_failed: bool = True
    notify_on_done: bool = False  # every finished conversion
    notify_on_queue_empty: bool = True

    # Renaming
    movie_folder_template: str = "{title} ({year}){ids}"
    movie_file_template: str = "{title} ({year}){edition}"
    tv_folder_template: str = "{show} ({year}){ids}"
    tv_file_template: str = "{show} ({year}) - s{season:02}e{episode:02}{episode_title}"
    include_ids_in_folders: bool = True


_lock = threading.Lock()
_settings: Settings | None = None


def load() -> Settings:
    global _settings
    with _lock:
        if _settings is None:
            if SETTINGS_FILE.exists():
                _settings = Settings.model_validate_json(SETTINGS_FILE.read_text())
            else:
                _settings = Settings()
                # First run: optionally start with a library from the environment.
                default = os.environ.get("NATIVARR_DEFAULT_LIBRARY")
                if default:
                    _settings.libraries.append(Library(path=default))
        return _settings


def save(new: Settings) -> Settings:
    global _settings
    with _lock:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(new.model_dump(), indent=2))
        tmp.replace(SETTINGS_FILE)
        _settings = new
        return new


def map_plex_path(path: str, settings: Settings | None = None) -> str:
    """Translate a path as Plex reports it into the path inside this container."""
    s = settings or load()
    for m in sorted(s.path_mappings, key=lambda m: len(m.plex), reverse=True):
        prefix = m.plex.rstrip("/")
        if path == prefix or path.startswith(prefix + "/"):
            return m.local.rstrip("/") + path[len(prefix):]
    return path
