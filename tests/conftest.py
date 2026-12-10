import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FFMPEG = os.environ.get("DIRECTARR_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("DIRECTARR_FFPROBE", "ffprobe")
HAS_FFMPEG = shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh config/cache folders and a clean settings object for each test."""
    from directarr import config

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    monkeypatch.setattr(config, "_settings", None)
    from directarr import db
    db.init()
    return tmp_path


def make_video(path: Path, vcodec="libx264", acodec="aac", seconds=2, size="320x240", subs=None, extra=()):
    """Create a tiny real video file with ffmpeg."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if subs:
        srt = path.with_suffix(".tmp.srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        cmd += ["-i", str(srt)]
    cmd += ["-map", "0:v", "-map", "1:a"]
    if subs:
        cmd += ["-map", "2:s", "-c:s", subs]
    cmd += ["-c:v", vcodec, "-b:v", "4M", "-c:a", acodec, *extra, str(path)]
    subprocess.run(cmd, check=True)
    if subs:
        os.remove(path.with_suffix(".tmp.srt"))
    return path
