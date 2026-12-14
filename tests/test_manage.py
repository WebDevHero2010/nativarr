"""Unreadable files: plain-language errors, ignoring, and deleting."""
import os

import pytest
from fastapi.testclient import TestClient

from conftest import HAS_FFMPEG, make_video
from nativarr import config, db, probe, scanner

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def library(env, recycle=False):
    root = env / "share"
    movies = root / "Movies"
    make_video(movies / "Good (2000)" / "Good (2000).mkv")
    bad = movies / "Broken (2001)" / "Broken (2001).mkv"
    bad.parent.mkdir(parents=True)
    # Not random bytes: once in a while those look like some format to ffprobe and the test flakes.
    bad.write_bytes(b"this is not a video file, just an interrupted download\n" * 80)
    (bad.parent / "Broken (2001).en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    if recycle:
        (root / "#recycle").mkdir()
    config.save(config.Settings(libraries=[config.Library(path=str(movies))]))
    scanner.run_scan()
    from nativarr import main
    return TestClient(main.app), movies, bad


def test_explain():
    assert "interrupted download" in probe.explain("x: Invalid data found when processing input")
    assert "MP4" in probe.explain("moov atom not found")
    assert probe.explain(None) == ""


def test_unreadable_listed_and_ignored(env):
    c, movies, bad = library(env)
    assert scanner.state["last_result"]["unreadable"] == 1
    items = c.get("/api/files?status=error").json()["items"]
    assert len(items) == 1 and "damaged" in items[0]["error"].lower()
    fid = items[0]["id"]
    assert c.post(f"/api/files/{fid}/ignore", json={"ignored": True}).json()["ignored"]
    assert c.get("/api/files?status=error").json()["total"] == 0
    assert c.get("/api/files?status=ignored").json()["total"] == 1
    summary = c.get("/api/summary").json()
    assert summary["files"] == 1 and summary["by_status"]["ignored"] == 1
    scanner.run_scan(full=True)  # ignored files are never probed again
    assert scanner.state["last_result"]["unreadable"] == 0
    c.post(f"/api/files/{fid}/ignore", json={"ignored": False})
    assert c.get("/api/files?status=error").json()["total"] == 1


def test_delete_permanently(env):
    c, movies, bad = library(env)
    fid = c.get("/api/files?status=error").json()["items"][0]["id"]
    detail = c.get(f"/api/files/{fid}").json()
    assert detail["sidecars"] == ["Broken (2001).en.srt"] and detail["error_explained"]
    r = c.delete(f"/api/files/{fid}").json()
    assert sorted(r["deleted"]) == ["Broken (2001).en.srt", "Broken (2001).mkv"] and not r["recycle_bin"]
    assert not bad.parent.exists()  # empty folder removed
    assert db.one("SELECT COUNT(*) n FROM files")["n"] == 1


def test_delete_uses_recycle_bin(env):
    c, movies, bad = library(env, recycle=True)
    fid = c.get("/api/files?status=error").json()["items"][0]["id"]
    assert c.delete(f"/api/files/{fid}").json()["recycle_bin"]
    assert (env / "share" / "#recycle" / "Movies" / "Broken (2001)" / "Broken (2001).mkv").exists()
    assert not bad.exists()


def test_delete_refuses_outside_library(env):
    c, movies, bad = library(env)
    fid = c.get("/api/files?status=error").json()["items"][0]["id"]
    db.execute("UPDATE files SET path=? WHERE id=?", ("/etc/hostname", fid))
    assert c.delete(f"/api/files/{fid}").status_code == 400
    assert os.path.exists("/etc/hostname")
