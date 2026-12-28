"""0.9.5: tracks ffmpeg can't copy (WebVTT subtitles in MKV: Lazarus) are put back with MKVToolNix."""
import os
import subprocess

import pytest

from conftest import HAS_FFMPEG

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def mkvmerge_here():
    from nativarr import mkv
    return mkv.available()


def lazarus(path, codec="libx264", seconds=4):
    """An MKV like a streaming release: H.264, AAC, ASS subtitles and WebVTT subtitles muxed the modern way
    (S_TEXT/WEBVTT), which ffmpeg 6/7 calls 'unknown' and can't copy."""
    from nativarr import converter, mkv
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / "_parts"
    tmp.mkdir()
    (tmp / "s.vtt").write_text("WEBVTT\n\n00:00:00.500 --> 00:00:02.000\nHello from WebVTT\n")
    (tmp / "s.ass").write_text("[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize\n"
                               "Style: Default,Arial,20\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
                               "Dialogue: 0,0:00:00.50,0:00:02.00,Default,Hello from ASS\n")
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=25:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:v", codec, "-b:v", "3M",
                    *(["-x265-params", "log-level=error"] if codec == "libx265" else []), "-c:a", "aac",
                    str(tmp / "av.mkv")], check=True)
    subprocess.run([mkv.MKVMERGE, "-q", "-o", str(path), str(tmp / "av.mkv"), "--language", "0:eng", str(tmp / "s.ass"),
                    "--language", "0:eng", str(tmp / "s.vtt")], check=True)
    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()


def codec_ids(path):
    from nativarr import mkv
    return [t["codec_id"] for t in mkv.identify(str(path))]


@pytest.mark.skipif(not mkvmerge_here(), reason="MKVToolNix not installed")
def test_probe_names_webvtt_and_the_shield_can_show_it(tmp_path):
    from nativarr import analyze, probe, profiles
    f = tmp_path / "Lazarus (2025) - S01E02.mkv"
    lazarus(f)
    info = probe.probe(str(f))
    assert [s["codec"] for s in info["subtitles"]] == ["ass", "webvtt"] and info["needs_mkvmerge"]
    assert info["subtitles"][1]["codec_id"] == "S_TEXT/WEBVTT"
    a = analyze.analyze(info, profiles.get("nvidia_shield_2019"))
    assert not [i for i in a["issues"] if "burned in" in i["message"]], a["issues"]   # was "? subtitles … burned in"


@pytest.mark.skipif(not mkvmerge_here(), reason="MKVToolNix not installed")
def test_nas_converts_a_file_with_webvtt(env):
    from nativarr import config, converter, db, scanner
    lib = env / "media" / "Anime TV Series"
    src = lib / "Lazarus (2025)" / "Season 1" / "Lazarus (2025) - S01E02.mkv"
    lazarus(src)
    config.save(config.Settings(libraries=[config.Library(path=str(lib), type="tv")], min_file_size_mb=0,
                                encoder="libx265", schedule_enabled=False, min_savings_percent=0, quality_check="off"))
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "MKVToolNix puts the tracks back" in ev and "webvtt (eng)" in ev, ev
    assert codec_ids(j["path"]) == ["V_MPEGH/ISO/HEVC", "A_AAC", "S_TEXT/ASS", "S_TEXT/WEBVTT"]
    assert not [p for p in os.listdir(config.CACHE_DIR) if p.startswith("job-")]


@pytest.mark.skipif(not mkvmerge_here(), reason="MKVToolNix not installed")
def test_nas_repairs_a_file_with_webvtt(env):
    from nativarr import config, converter, db, scanner
    lib = env / "media" / "Anime TV Series"
    src = lib / "Lazarus (2025)" / "Season 1" / "Lazarus (2025) - S01E03.mkv"
    lazarus(src, codec="libx265")
    config.save(config.Settings(libraries=[config.Library(path=str(lib), type="tv")], min_file_size_mb=0,
                                schedule_enabled=False, quality_check="off"))
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]], "repair")
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    assert codec_ids(j["path"]) == ["V_MPEGH/ISO/HEVC", "A_AAC", "S_TEXT/ASS", "S_TEXT/WEBVTT"]


def test_without_mkvtoolnix_the_error_says_what_to_do(env, monkeypatch):
    from nativarr import converter, mkv
    monkeypatch.setattr(mkv, "MKVMERGE", "")
    info = {"needs_mkvmerge": True, "subtitles": [{"codec": "unknown", "unknown_to_ffmpeg": True}]}
    err = converter.put_tracks_back(1, "/x/video.mkv", "/x/src.mkv", "/x/out.mkv", info)
    assert "MKVToolNix" in err and "Update the Nativarr container" in err
