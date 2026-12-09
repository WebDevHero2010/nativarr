"""Device profiles: built-in JSON files plus any custom ones in /config/profiles."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config

BUILTIN = Path(__file__).parent / "profiles"


def _dirs() -> list[Path]:
    return [BUILTIN, config.CONFIG_DIR / "profiles"]


def all_profiles() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for d in _dirs():
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text())
                found[data.get("id", f.stem)] = data  # custom files override built-ins
            except (OSError, json.JSONDecodeError):
                continue
    return found


def get(profile_id: str) -> dict[str, Any]:
    profiles = all_profiles()
    return profiles.get(profile_id) or profiles["nvidia_shield_2019"]
