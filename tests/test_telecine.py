"""0.8.9: telecined film (NTSC DVDs) gets its 23.976 film frames back; real interlaced video is deinterlaced."""
import os
import subprocess

import pytest

from conftest import HAS_FFMPEG

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def dvd(path, telecined=True, seconds=12):
    """An NTSC-DVD-like file: MPEG-2 720x480 29.97 interlaced, with AC3 audio. Telecined: 24 fps film with
    3:2 pulldown (like A Charlie Brown Celebration). Otherwise real 60-field interlaced video."""
    from nativarr import converter
    path.parent.mkdir(parents=True, exist_ok=True)
    if telecined:
        src = ["-f", "lavfi", "-i", f"testsrc2=size=720x480:rate=24000/1001:duration={seconds}"]
        vf = "telecine=pattern=23,setfield=tff"
    else:
        src = ["-f", "lavfi", "-i", f"testsrc2=size=720x480:rate=60000/1001:duration={seconds}"]
        vf = "tinterlace=interleave_top,setfield=tff"
    subprocess.run([converter.FFMPEG, "-v", "error", "-y", *src, "-f", "lavfi", "-i", f"sine=duration={seconds}",
                    "-vf", vf, "-r", "30000/1001", "-c:v", "mpeg2video", "-b:v", "8M", "-flags", "+ilme+ildct",
                    "-c:a", "ac3", "-shortest", str(path)], check=True)


def frames(path):
    from nativarr import converter
    out = subprocess.run([converter.FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "null", "-",
                          "-progress", "pipe:1"], capture_output=True, text=True).stdout
    return int([ln for ln in out.splitlines() if ln.startswith("frame=")][-1].split("=")[1])


def test_detector_tells_film_from_video(tmp_path):
    from nativarr import converter, probe, telecine
    dvd(tmp_path / "film.mkv", True)
    dvd(tmp_path / "video.mkv", False)
    film, video = probe.probe(str(tmp_path / "film.mkv")), probe.probe(str(tmp_path / "video.mkv"))
    assert telecine.candidate(film) and telecine.candidate(video)
    r = telecine.check_source(converter.FFMPEG, str(tmp_path / "film.mkv"), film)
    assert r["telecined"] and 0.35 <= r["repeated"] <= 0.45, r
    r2 = telecine.check_source(converter.FFMPEG, str(tmp_path / "video.mkv"), video)
    assert not r2["telecined"] and r2["repeated"] < 0.05, r2
    assert "Telecined film: 40%" in telecine.note(r, film) and "not telecined film" in telecine.note(r2, video)
    assert telecine.plan(film, r, True) == (telecine.FFMPEG_DETELECINE, False)      # ffmpeg, not HandBrake
    assert telecine.plan(video, r2, True) == (None, True)                           # HandBrake's decomb
    assert telecine.plan(video, r2, False) == (telecine.FFMPEG_DEINTERLACE, False)
    assert not telecine.candidate({"video": [{"fps": 23.976, "codec": "vc1", "interlaced": False}]})  # Moby Dick
    assert not telecine.candidate({"video": [{"fps": 25.0, "codec": "mpeg2video", "interlaced": True}]})  # PAL


def _library(env, quality_check="keep"):
    from nativarr import config
    lib = env / "media" / "Animated Movies"
    config.save(config.Settings(libraries=[config.Library(path=str(lib))], min_file_size_mb=0, encoder="libx265",
                                schedule_enabled=False, min_savings_percent=0, quality_check=quality_check,
                                quality_min=80))
    return lib


def test_nas_restores_the_film_frames(env):
    """A Charlie Brown Celebration: 29.97 interlaced MPEG-2, really 24 fps film. Out comes 23.976 progressive
    HEVC with every film frame, and the clip test compares it with the clips detelecined the same way."""
    from nativarr import config, converter, db, probe, scanner
    lib = _library(env)
    src = lib / "A Charlie Brown Celebration (1982)" / "A Charlie Brown Celebration (1982).mkv"
    dvd(src, True, seconds=60)
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "Telecined film: 40% of the sampled frames repeat a field" in ev, ev
    assert "Clips passed at quality" in ev, ev
    v = probe.probe(j["path"])["video"][0]
    assert v["codec"] == "hevc" and abs(v["fps"] - 23.976) < 0.01, v
    assert abs(frames(j["path"]) - 60 * 24000 / 1001) <= 3                      # every film frame, no repeats
    assert probe.probe(j["path"])["audio"][0]["codec"] == "ac3"


def test_nas_deinterlaces_real_video_at_its_own_rate(env):
    from nativarr import config, converter, db, probe, scanner
    lib = _library(env, "off")
    src = lib / "Live Show (1999)" / "Live Show (1999).mkv"
    dvd(src, False)
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "not telecined film (0% repeated fields): deinterlacing only" in ev, ev
    assert abs(probe.probe(j["path"])["video"][0]["fps"] - 29.97) < 0.01
    # Deinterlaced: no combing left (idet sees progressive frames).
    from nativarr import telecine
    out = subprocess.run([converter.FFMPEG, "-hide_banner", "-nostats", "-i", j["path"], "-vf", "idet", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    import re
    m = list(re.finditer(r"Multi frame detection: TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)", out))[-1]
    assert int(m.group(3)) > 3 * (int(m.group(1)) + int(m.group(2))), m.group(0)


def test_a_chatty_program_cant_stall_the_checks():
    """Charlie Brown on Windows: the old DVD's decoder warnings filled the unread pipe, and ffmpeg waited
    for someone to read it while Nativarr waited for ffmpeg. Messages are now read as they come."""
    import sys
    import time
    from nativarr import cliptest
    flood = "import sys\nfor i in range(100000): sys.stderr.write('[mpeg2video] ac-tex damaged at 12 34 ' + str(i) + '\\n')\n" \
            "sys.stderr.write('Repeated Fields: Neither: 3 Top: 1 Bottom: 1\\n')"
    t0 = time.time()
    code, err = cliptest._run([sys.executable, "-c", flood], 60, lambda: None)
    assert code == 0 and time.time() - t0 < 30
    assert err.rstrip().endswith("Repeated Fields: Neither: 3 Top: 1 Bottom: 1")   # the summary at the end is kept
    assert len(err) < 100_000                                                         # only the tail is held


def test_progressive_dvd_isnt_called_interlaced():
    from nativarr import telecine
    info = {"video": [{"fps": 29.97, "codec": "mpeg2video", "interlaced": False}]}
    n = telecine.note({"telecined": False, "repeated": 0.0, "interlaced": 0.0, "frames": 300}, info)
    assert "flagged progressive" in n and "interlaced video" not in n


def test_plan_deinterlaces_mislabeled_progressive_video():
    """0.9.7, Spring Training: a DVD flagged progressive whose fields are interlaced (HandBrake found combing
    in 54% of the frames). The NAS has to look at the picture, since bwdif alone trusts the flags."""
    from nativarr import telecine
    info = {"video": [{"fps": 29.97, "codec": "mpeg2video", "interlaced": False}]}
    combed = {"telecined": False, "repeated": 0.0, "interlaced": 0.54, "frames": 300}
    clean = {"telecined": False, "repeated": 0.0, "interlaced": 0.004, "frames": 300}
    assert telecine.plan(info, combed, False) == (telecine.FFMPEG_DEINTERLACE_DETECT, False)
    assert telecine.plan(info, combed, True) == (None, True)          # HandBrake's decomb handles it
    assert telecine.plan(info, clean, False) == (None, False)
    assert telecine.plan(info, None, False) == (None, False)          # couldn't check: trust the flags
    # Sharp moving detail that only looks combed at idet's usual threshold: the strict one decides.
    sharp = {**clean, "interlaced": 0.84, "interlaced_strict": 0.0}
    assert telecine.plan(info, sharp, False) == (None, False)
    n = telecine.note(combed, info)
    assert "flagged progressive, but 54% of the sampled frames are interlaced" in n and "nothing to" not in n
    assert "nothing to restore or deinterlace" in telecine.note(clean, info)


def test_detect_filter_leaves_clean_video_alone(tmp_path):
    from nativarr import converter, telecine
    src = tmp_path / "prog.mkv"
    subprocess.run([converter.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=720x480:r=30000/1001:d=4", "-c:v", "ffv1", str(src)], check=True)
    out = subprocess.run([converter.FFMPEG, "-hide_banner", "-nostats", "-i", str(src), "-i", str(src),
                          "-filter_complex", f"[0:v]{telecine.FFMPEG_DEINTERLACE_DETECT}[a];[a][1:v]psnr",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    assert "average:inf" in out, out[-500:]


def test_nas_deinterlaces_a_dvd_flagged_progressive(env):
    from nativarr import config, converter, db, probe, scanner
    lib = _library(env, "off")
    src = lib / "Spring Practice (1997)" / "Spring Practice (1997).mkv"
    src.parent.mkdir(parents=True, exist_ok=True)
    # Real 60-field interlaced video, but encoded as progressive frames and flagged progressive.
    subprocess.run([converter.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=720x480:rate=60000/1001:duration=12", "-f", "lavfi", "-i", "sine=duration=12",
                    "-vf", "tinterlace=interleave_bottom,setfield=prog", "-r", "30000/1001", "-c:v", "mpeg2video",
                    "-b:v", "8M", "-c:a", "ac3", "-shortest", str(src)], check=True)
    assert not probe.probe(str(src))["video"][0].get("interlaced")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "flagged progressive, but" in ev and "deinterlacing the frames that show combing" in ev, ev
    import re
    out = subprocess.run([converter.FFMPEG, "-hide_banner", "-nostats", "-i", j["path"], "-vf", "idet", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    m = list(re.finditer(r"Multi frame detection: TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)", out))[-1]
    assert int(m.group(3)) > 3 * (int(m.group(1)) + int(m.group(2))), m.group(0)
