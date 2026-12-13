from nativarr import analyze, config, profiles

SHIELD = profiles.get("nvidia_shield_2019")


def info(vcodec="hevc", depth=8, hdr=None, dv=None, audio=("eac3",), subs=(), container="matroska,webm",
         size=4_000_000_000, duration=7200, w=1920, h=1080, bitrate=None):
    return {
        "container": container, "duration": duration, "size": size,
        "bitrate": bitrate or int(size * 8 / duration),
        "video": [{"codec": vcodec, "width": w, "height": h, "bit_depth": depth, "fps": 23.976, "bitrate": 0,
                   "hdr": hdr, "dv_profile": dv}],
        "audio": [{"codec": a, "channels": 6, "language": "eng", "bitrate": 640000, "default": i == 0}
                  for i, a in enumerate(audio)],
        "subtitles": [{"codec": s, "language": "eng"} for s in subs],
    }


def test_hevc_direct_plays():
    a = analyze.analyze(info(), SHIELD, config.Settings())
    assert a["status"] == "ok"
    assert not a["savings"]["candidate"]


def test_av1_transcodes():
    a = analyze.analyze(info(vcodec="av1"), SHIELD)
    assert a["status"] == "transcode"
    assert any("AV1" in i["message"] for i in a["issues"])


def test_hi10p_h264_transcodes():
    assert analyze.analyze(info(vcodec="h264", depth=10), SHIELD)["status"] == "transcode"


def test_dolby_vision_profiles():
    assert analyze.analyze(info(depth=10, hdr="dolby_vision", dv=8), SHIELD)["status"] == "ok"
    p7 = analyze.analyze(info(depth=10, hdr="dolby_vision", dv=7), SHIELD)
    assert p7["status"] == "ok" and any("base layer" in i["message"] for i in p7["issues"])
    assert analyze.analyze(info(depth=10, hdr="dolby_vision", dv=4), SHIELD)["status"] == "transcode"


def test_styled_subtitles():
    # Plex on the Shield draws ASS itself (confirmed: direct play with ASS subtitles on).
    assert analyze.analyze(info(subs=("subrip", "ass")), SHIELD)["status"] == "ok"
    assert analyze.analyze(info(subs=("hdmv_pgs_subtitle",)), SHIELD)["status"] == "ok"
    # Profiles for players that can't still warn.
    burns = {**SHIELD, "subtitles": {"codecs": ["subrip"], "may_burn_in": ["ass", "ssa"]}}
    assert analyze.analyze(info(subs=("subrip", "ass")), burns)["status"] == "warning"


def test_unplayable_audio():
    a = analyze.analyze(info(audio=("wmapro",)), SHIELD)
    assert a["status"] == "transcode"


def test_h264_is_space_candidate():
    a = analyze.analyze(info(vcodec="h264"), SHIELD, config.Settings())
    assert a["status"] == "ok"
    assert a["savings"]["candidate"]
    assert 1_000_000_000 < a["savings"]["bytes"] < 2_000_000_000


def test_small_or_lean_files_are_not_candidates():
    s = config.Settings()
    assert not analyze.estimate_savings(info(vcodec="h264", size=300_000_000), s)["candidate"]
    lean = info(vcodec="h264", size=800_000_000, duration=7200)  # under 1 Mbps for 1080p
    assert not analyze.estimate_savings(lean, s)["candidate"]


def test_hevc_level_and_chroma():
    ok = info(depth=10, hdr="hdr10")
    ok["video"][0].update(level=5.1, pix_fmt="yuv420p10le")
    assert analyze.analyze(ok, SHIELD)["status"] == "ok"
    high = info(depth=10, hdr="hdr10")
    high["video"][0].update(level=6.1, pix_fmt="yuv420p10le")
    a = analyze.analyze(high, SHIELD)
    assert a["status"] == "transcode" and any("level 6.1" in i["message"] for i in a["issues"])
    c422 = info(depth=10)
    c422["video"][0]["pix_fmt"] = "yuv422p10le"
    assert analyze.analyze(c422, SHIELD)["status"] == "transcode"


def test_level_numbers():
    from nativarr.probe import level_number
    assert level_number("hevc", 153) == 5.1 and level_number("hevc", 183) == 6.1
    assert level_number("h264", 51) == 5.1 and level_number("hevc", -99) is None
