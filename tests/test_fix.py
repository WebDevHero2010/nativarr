"""Files that will transcode but can't be converted for space (already HEVC, AV1, mislabeled levels)."""
import pytest

from conftest import HAS_FFMPEG, make_video
from nativarr import analyze, profiles

SHIELD = profiles.get("nvidia_shield_2019")


def info(codec="hevc", w=1920, h=1080, level=6.2, bitrate=1_500_000, fps=23.976, pix="yuv420p", depth=8):
    return {"container": "matroska,webm", "duration": 1400, "size": bitrate * 1400 // 8, "bitrate": bitrate,
            "video": [{"codec": codec, "width": w, "height": h, "level": level, "fps": fps, "pix_fmt": pix,
                       "bit_depth": depth, "bitrate": bitrate}],
            "audio": [{"codec": "aac", "channels": 2, "default": True}], "subtitles": []}


def test_mislabeled_1080p_hevc_gets_lossless_level_fix():
    a = analyze.analyze(info(), SHIELD)
    assert a["status"] == "transcode"
    assert a["fix"] == {"action": "relabel", "level": 5.1, "label": "Fix level (5.1, lossless)"}
    assert "Fix level" in next(i for i in a["issues"] if "level" in i["message"])["fix"]


def test_4k_with_too_high_level_needs_reencode():
    # A 4K picture fills level 5.1, so the reference-frame limit could really be exceeded: don't just relabel.
    assert analyze.analyze(info(w=3840, h=2160, bitrate=20_000_000), SHIELD)["fix"]["action"] == "reencode"


def test_very_high_bitrate_isnt_relabeled():
    assert analyze.analyze(info(bitrate=30_000_000), SHIELD)["fix"]["action"] == "reencode"


def test_av1_and_444_get_reencode_fix():
    assert analyze.analyze(info(codec="av1", level=None), SHIELD)["fix"]["action"] == "reencode"
    assert analyze.analyze(info(level=4.1, pix="yuv444p"), SHIELD)["fix"]["action"] == "reencode"


def test_files_that_play_or_convert_get_no_fix():
    assert analyze.analyze(info(level=4.1), SHIELD)["fix"] is None
    big_h264 = info(codec="h264", level=4.1, bitrate=12_000_000)
    assert analyze.analyze(big_h264, SHIELD)["fix"] is None


ffmpeg_only = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def _library(env, name, extra, seconds=3, size="1920x1080"):
    from nativarr import config, scanner
    movies = env / "media" / "TV"
    path = make_video(movies / "Show (2016)" / name, vcodec="libx265", seconds=seconds, size=size,
                      extra=extra)
    config.save(config.Settings(libraries=[config.Library(path=str(movies), type="tv")], min_file_size_mb=0,
                                encoder="libx265", schedule_enabled=False, pause_when_streaming=False, quality_check="off"))
    scanner.run_scan()
    return path


@ffmpeg_only
def test_level_fix_end_to_end(env, monkeypatch):
    from nativarr import config, converter, db, probe
    path = _library(env, "Show - S01E01.mkv", ["-b:v", "1M", "-x265-params", "level-idc=62:log-level=error",
                                               "-preset", "ultrafast"])
    f = db.one("SELECT * FROM files")
    assert f["status"] == "transcode" and f["savings"] == 0
    assert converter.enqueue([f["id"]], kind="fix") == 1
    job = db.one("SELECT * FROM jobs")
    assert job["kind"] == "repair"
    converter.process(job, config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done" and "Level fixed to 5.1" in job["message"], job
    assert probe.probe(str(path))["video"][0]["level"] == pytest.approx(5.1)
    assert db.one("SELECT status FROM files")["status"] == "ok"


@ffmpeg_only
def test_reencode_fix_end_to_end(env, monkeypatch):
    from nativarr import config, converter, db, probe
    monkeypatch.setitem(converter.state, "encoders_available", ["libx265"])
    path = _library(env, "Show - S01E02.mkv", ["-pix_fmt", "yuv444p", "-b:v", "1M", "-preset", "ultrafast",
                                               "-x265-params", "log-level=error"], seconds=12, size="640x360")
    f = db.one("SELECT * FROM files")
    assert f["status"] == "transcode" and f["savings"] == 0
    converter.enqueue([f["id"]], kind="fix")
    job = db.one("SELECT * FROM jobs")
    assert job["kind"] == "fix"
    converter.process(job, config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done" and "direct play" in job["message"], (job["message"], job["old_size"], job["new_size"])
    assert probe.probe(str(path))["video"][0]["pix_fmt"] == "yuv420p"
    assert db.one("SELECT status FROM files")["status"] == "ok"


def test_needs_sums_up_each_file():
    def kind(i):
        a = analyze.analyze(i, SHIELD)
        return analyze.needs(a)["kind"]
    assert kind(info()) == "fix_level"
    assert kind(info(codec="av1", level=None)) == "reencode"
    assert kind(info(level=4.1)) == "none"
    assert kind(info(codec="h264", level=4.1, bitrate=12_000_000)) == "convert"
    dv = info(level=5.1, w=3840, h=2160, bitrate=40_000_000)
    dv["video"][0].update(hdr="dolby_vision", dv_profile=4)
    assert kind(dv) == "manual"
    n = analyze.needs(analyze.analyze(info(), SHIELD))
    assert n["label"] == "Fix level" and "6.2" in n["detail"] and "5.1" in n["detail"]


@ffmpeg_only
def test_new_files_are_found_and_fixed_on_their_own(env, monkeypatch):
    import os
    import shutil
    import time
    from nativarr import config, converter, db, scanner
    path = _library(env, "Show - S01E01.mkv", ["-b:v", "1M", "-x265-params", "level-idc=62:log-level=error",
                                               "-preset", "ultrafast"])
    config.save(config.load().model_copy(update={"auto_fix_new": "lossless"}))
    assert scanner.check_new() == []                      # nothing new since the scan

    new = path.with_name("Show - S01E02.mkv")
    shutil.copyfile(path, new)                            # "downloaded" just now: still settling
    assert scanner.check_new() == []
    old = time.time() - 600
    os.utime(new, (old, old))                             # settled
    ids = scanner.check_new()
    assert len(ids) == 1
    job = db.one("SELECT * FROM jobs WHERE file_id=?", (ids[0],))
    assert job["kind"] == "repair" and job["origin"] == "auto"

    # With auto-fix off, new files are only checked.
    config.save(config.load().model_copy(update={"auto_fix_new": "off"}))
    third = path.with_name("Show - S01E03.mkv")
    shutil.copyfile(path, third)
    os.utime(third, (old, old))
    assert len(scanner.check_new()) == 1
    assert db.one("SELECT COUNT(*) n FROM jobs")["n"] == 1
    converter._wake.clear()


def test_sonarr_hook(env, monkeypatch):
    from fastapi.testclient import TestClient
    from nativarr import main, scanner
    scanner._check_now.clear()
    c = TestClient(main.app)
    assert c.post("/api/hooks/new-files", json={"eventType": "Test"}).json()["message"].startswith("Nativarr")
    assert not scanner._check_now.is_set()
    c.post("/api/hooks/new-files", json={"eventType": "Download"}, headers={"user-agent": "Sonarr/4.0"})
    assert scanner._check_now.is_set() and scanner.newfiles["reason"] == "Download from Sonarr"
    scanner._check_now.clear()


@ffmpeg_only
def test_shows_view_and_queue_whole_show(env):
    import shutil
    from fastapi.testclient import TestClient
    from nativarr import db, main, scanner
    path = _library(env, "Show - S01E01.mkv", ["-b:v", "1M", "-x265-params", "level-idc=62:log-level=error",
                                               "-preset", "ultrafast"])
    shutil.copyfile(path, path.with_name("Show - S01E02.mkv"))
    other = env / "media" / "TV" / "Other_Show (2020)"   # underscore: must not match "Other Show" as a pattern
    other.mkdir()
    shutil.copyfile(path, other / "Other - S01E01.mkv")
    scanner.run_scan()
    c = TestClient(main.app)
    d = c.get("/api/files/groups", params={"sort": "needs"}).json()
    by = {g["group"]: g for g in d["items"]}
    assert by["Show (2016)"]["files"] == 2 and by["Show (2016)"]["needs"] == {"fix_level": 2}
    assert by["Show (2016)"]["doable"] == 2 and by["Show (2016)"]["library_name"] == "TV"
    lib = by["Show (2016)"]["library"]
    files = c.get("/api/files", params={"library": lib, "group": "Show (2016)"}).json()
    assert files["total"] == 2
    r = c.post("/api/jobs/group", json={"library": lib, "group": "Show (2016)"}).json()
    assert r == {"added": 2, "files": 2}
    assert {j["kind"] for j in db.rows("SELECT kind FROM jobs")} == {"repair"}
    assert c.get("/api/files", params={"library": lib, "group": "Other_Show (2020)"}).json()["total"] == 1
