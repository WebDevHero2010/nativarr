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
    tier = next(i for i in a["issues"] if "High tier" in i["message"])
    assert tier["severity"] == "info"   # direct plays on the Shield (confirmed on real hardware)
    assert a["status"] == "ok"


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


def _trace(extra_level, stream_level):
    t = "[trace_headers @ 0x1] Extradata\n"
    t += "[trace_headers @ 0x1] Sequence Parameter Set\n"
    t += f"[trace_headers @ 0x1] 136         general_level_idc        10011001 = {extra_level}\n"
    t += "[trace_headers @ 0x1] 50          general_tier_flag        0 = 0\n"
    t += "[trace_headers @ 0x1] Packet: 100 bytes, key frame, pts 0.\n"
    t += "[trace_headers @ 0x1] Sequence Parameter Set\n"
    t += f"[trace_headers @ 0x1] 136         general_level_idc        10011001 = {stream_level}\n"
    t += "[trace_headers @ 0x1] 50          general_tier_flag        0 = 0\n"
    return t


def test_header_mismatch_detection():
    same = headers.parse_trace(_trace(153, 153))
    assert headers.compare_params(same["params"]) == []
    diff = headers.parse_trace(_trace(153, 150))
    out = headers.compare_params(diff["params"])
    assert out and "general_level_idc 153→150" in out[0]
    f = headers.findings({"ok": True, "tier": "Main", "dolby_vision_rpu": False, "dolby_vision_el": False,
                          "t35_metadata": False, "header_mismatch": out, "nal_types": {}}, {"video": [{}]})
    assert any(i["severity"] == "warning" and "don't match" in i["message"] for i in f)


def test_bulk_deep_check(env):
    from nativarr import config, db, scanner
    movies = env / "media" / "Movies"
    make_video(movies / "Wide (2005)" / "Wide (2005).mkv", vcodec="libx265", size="3840x1600", seconds=1,
               extra=["-x265-params", "log-level=error:aud=1:repeat-headers=1", "-preset", "ultrafast"])
    make_video(movies / "Small (2001)" / "Small (2001).mkv")
    config.save(config.Settings(libraries=[config.Library(path=str(movies))]))
    scanner.run_scan()
    headers.run_bulk("4k")
    assert headers.bulk["total"] == 1 and headers.bulk["done"] == 1 and headers.bulk["found"] == 1
    import json
    wide = [json.loads(r["probe"]) for r in db.rows("SELECT path, probe FROM files") if "Wide" in r["path"]][0]
    assert wide["deep"]["delimiters"]
    headers.run_bulk("4k")  # already checked files are skipped
    assert headers.bulk["total"] == 0


def test_delimited_4k_warns_on_shield():
    h = {"ok": True, "tier": "Main", "dolby_vision_rpu": False, "dolby_vision_el": False, "t35_metadata": False,
         "header_mismatch": [], "nal_types": {"35": 50}}
    shield = profiles.get("nvidia_shield_2019")
    four_k = {"video": [{"width": 3840, "height": 1600}]}
    hd = {"video": [{"width": 1920, "height": 1080}]}
    assert headers.findings(h, four_k, shield)[0]["severity"] == "warning"
    assert headers.findings(h, hd, shield)[0]["severity"] == "info"
    assert headers.findings(h, four_k, {})[0]["severity"] == "info"
