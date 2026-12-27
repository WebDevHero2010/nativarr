"""The Windows worker keeps itself on the same version as the NAS.

When the NAS is newer, the worker downloads that release's Setup from GitHub, checks it against the
SHA-256 checksum published with the release (a broken or tampered download is never run), waits until it
isn't converting, and runs the Setup silently with /AUTOUPDATE=1: Setup closes the worker, replaces it,
keeps its settings and starts it again. It follows the NAS's version, not GitHub's newest, because the two
must speak the same language."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import httpx

log = logging.getLogger("nativarr.updater")
REPO = "WebDevHero2010/nativarr"
SETUP = "Nativarr-Worker-Setup.exe"
FIRST_AUTO_UPDATE = (0, 9, 0)  # releases from this one on publish a checksum next to the Setup


class UpdateError(Exception):
    pass


def version_tuple(text: str | None) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(text or ""))[:3]
    return tuple(int(p) for p in parts) if parts else (0,)


def wanted(current: str, server: str | None) -> str | None:
    """The version to update to (the NAS's), or None when this worker is current, newer, or the NAS's
    version is unknown or older than the first release that can be installed automatically."""
    if not server or version_tuple(server) <= version_tuple(current):
        return None
    if version_tuple(server) < FIRST_AUTO_UPDATE:
        return None
    return ".".join(str(x) for x in version_tuple(server))


def urls(version: str) -> tuple[str, str]:
    base = f"https://github.com/{REPO}/releases/download/v{version}/{SETUP}"
    return base, base + ".sha256"


def download(version: str, folder: str | None = None, get: Callable[..., httpx.Response] | None = None,
             stream: Callable | None = None) -> Path:
    """Download the Setup for a version and check its SHA-256. Returns its path. Raises UpdateError."""
    setup_url, sum_url = urls(version)
    get = get or (lambda url, **k: httpx.get(url, follow_redirects=True, timeout=60, **k))
    try:
        r = get(sum_url)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise UpdateError(f"couldn't get the checksum for v{version}: {e}") from e
    m = re.match(r"\s*([0-9a-fA-F]{64})\b", r.text)
    if not m:
        raise UpdateError(f"the checksum file for v{version} doesn't look right")
    expected = m.group(1).lower()
    folder = folder or os.path.join(tempfile.gettempdir(), "Nativarr Worker", "update")
    os.makedirs(folder, exist_ok=True)
    path = Path(folder) / f"Nativarr-Worker-Setup-{version}.exe"
    part = path.with_suffix(".part")
    digest = hashlib.sha256()
    stream = stream or (lambda url: httpx.stream("GET", url, follow_redirects=True, timeout=120))
    try:
        with stream(setup_url) as resp:
            resp.raise_for_status()
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes(1 << 20):
                    fh.write(chunk)
                    digest.update(chunk)
    except (httpx.HTTPError, OSError) as e:
        _rm(part)
        raise UpdateError(f"couldn't download v{version}: {e}") from e
    if digest.hexdigest() != expected:
        _rm(part)
        raise UpdateError(f"the download of v{version} doesn't match its checksum, so it wasn't installed")
    os.replace(part, path)
    return path


def command(setup: Path) -> list[str]:
    return [str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOUPDATE=1",
            f"/LOG={setup.with_suffix('.log')}"]


def launch(setup: Path) -> None:
    """Start the Setup on its own (it closes this app, so it mustn't be our child)."""
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(command(setup), close_fds=True, creationflags=flags)


def _rm(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass
