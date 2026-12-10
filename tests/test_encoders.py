from directarr import config, converter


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
