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
