import pytest

from conftest import HAS_FFMPEG, make_video
from nativarr import analyze, headers, probe, profiles

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def test_main_tier(tmp_path):
    f = make_video(tmp_path / "main.mkv", vcodec="libx265", size="640x272",
                   extra=["-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error"])
    h = headers.deep_check(str(f), frames=10)
    assert h["ok"] and h["tier"] == "Main" and h["coded_size"].startswith("640")
    assert not h["dolby_vision_rpu"]


def test_high_tier_is_flagged(tmp_path):
    f = make_video(tmp_path / "high.mkv", vcodec="libx265", size="640x272",
                   extra=["-x265-params", "log-level=error:level-idc=51:high-tier=1:vbv-maxrate=60000:vbv-bufsize=60000"])
    h = headers.deep_check(str(f), frames=10)
    assert h["tier"] == "High"
    info = probe.probe(str(f))
    info["deep"] = h
    a = analyze.analyze(info, profiles.get("nvidia_shield_2019"))
    assert any("High tier" in i["message"] for i in a["issues"])
    assert a["status"] == "warning"


def test_not_hevc(tmp_path):
    f = make_video(tmp_path / "h264.mkv")
    assert not headers.deep_check(str(f), frames=5)["ok"]


def test_hidden_dolby_vision_findings():
    base = {"ok": True, "tier": "Main", "dolby_vision_rpu": True, "dolby_vision_el": False, "t35_metadata": False}
    f = headers.findings(base, {"video": [{"dv_profile": None}]})
    assert f and "Hidden Dolby Vision" in f[0]["message"]
    assert not headers.findings(base, {"video": [{"dv_profile": 8}]})  # declared DV is fine
    el = headers.findings({**base, "dolby_vision_el": True}, {"video": [{}]})
    assert "enhancement layer" in el[0]["message"]


def test_test_clip(env):
    from nativarr import config, db, scanner, testclip
    movies = env / "media" / "Movies"
    make_video(movies / "Goblet (2005)" / "Goblet (2005).mkv", vcodec="libx265", size="640x272",
               extra=["-x265-params", "log-level=error:aud=1:repeat-headers=1"])
    config.save(config.Settings(libraries=[config.Library(path=str(movies))]))
    scanner.run_scan()
    fid = db.one("SELECT id FROM files")["id"]
    r = testclip.make(fid, minutes=1)
    assert r["ok"], r
    h = headers.deep_check(r["path"], frames=10)
    assert 35 not in h["nal_types"]  # delimiters removed
    scanner.run_scan()
    assert db.one("SELECT COUNT(*) n FROM files")["n"] == 1  # test clips are not added to the library
    assert testclip.delete_all(str(movies)) == 1
