from nativarr import config, converter


def cmds(encoder, ten_bit=False, dst="/c/out.mkv"):
    info = {"video": [{"bit_depth": 10 if ten_bit else 8}]}
    return converter.build_commands("/m/in.mkv", dst, encoder, config.Settings(), info)


def test_nvenc_tries_gpu_decode_then_fallbacks():
    attempts = cmds("hevc_nvenc", ten_bit=True)
    assert len(attempts) == 3
    assert "cuda" in attempts[0]
    assert all("hevc_nvenc" in a and "main10" in a for a in attempts)
    assert "p5" not in attempts[2]  # legacy preset for older drivers


def test_vaapi_uses_detected_device(monkeypatch):
    monkeypatch.setitem(converter.state, "vaapi_device", "/dev/dri/renderD129")
    a = cmds("hevc_vaapi")
    assert "/dev/dri/renderD129" in a[0] and "/dev/dri/renderD129" in a[1]


def test_copy_comes_before_encoder():
    for enc in ("hevc_nvenc", "hevc_vaapi", "hevc_qsv", "libx265"):
        for a in cmds(enc):
            assert a.index("copy") < a.index("-c:v"), enc


def test_auto_prefers_fastest(monkeypatch):
    monkeypatch.setitem(converter.state, "encoders_available", ["hevc_nvenc", "hevc_vaapi", "libx265"])
    assert converter.choose_encoder(config.Settings()) == "hevc_nvenc"
    assert converter.choose_encoder(config.Settings(encoder="hevc_vaapi")) == "hevc_vaapi"
    assert converter.choose_encoder(config.Settings(encoder="hevc_qsv")) == "hevc_nvenc"  # not available here


def test_progress_parsing():
    # Frame counting wins: copied audio can put out_time ahead of the video.
    pct, speed = converter.progress_from({"frame": "240", "out_time_us": "50000000", "speed": "2.5x"}, 100, 24)
    assert round(pct) == 10 and speed == 2.5
    # Builds that report the time as N/A still work from frames; time alone works when frames are missing.
    assert round(converter.progress_from({"frame": "1200", "out_time_us": "N/A"}, 100, 24)[0]) == 50
    assert round(converter.progress_from({"out_time": "00:00:25.000000"}, 100, 0)[0]) == 25
    assert converter.progress_from({"out_time_us": "N/A", "speed": "N/A"}, 100, 0) == (None, None)
    assert converter.progress_from({"frame": "99999"}, 100, 24)[0] == 99.9


def lean_1080p():
    return {"duration": 5700, "size": 1_600_000_000, "bitrate": 2_245_000,
            "video": [{"codec": "h264", "width": 1920, "height": 816, "fps": 23.976, "bit_depth": 8,
                       "bitrate": 2_100_000}],
            "audio": [{"codec": "aac", "bitrate": 128_000}]}


def test_size_budget_keeps_output_below_source():
    b = converter.size_budget(lean_1080p())
    assert b["maxrate"] < 2_100_000  # ceiling below the original video bitrate
    assert 1_100_000 <= b["target"] < b["maxrate"]
    assert converter.size_budget({"video": [{}], "duration": 0}) is None  # unknown bitrate: no cap


def test_hardware_encoders_aim_for_a_size():
    va = converter.build_commands("/m/in.mkv", "/c/out.mkv", "hevc_vaapi", config.Settings(), lean_1080p())
    assert "VBR" in va[0] and "-maxrate" in va[0]
    assert any("CQP" in a for a in va)  # fixed quality kept as a fallback
    nv = converter.build_commands("/m/in.mkv", "/c/out.mkv", "hevc_nvenc", config.Settings(), lean_1080p())[0]
    assert "-maxrate" in nv and nv[nv.index("-b:v") + 1] != "0"
    x = converter.build_commands("/m/in.mkv", "/c/out.mkv", "libx265", config.Settings(), lean_1080p())[0]
    assert "vbv-maxrate=" in x[x.index("-x265-params") + 1]
