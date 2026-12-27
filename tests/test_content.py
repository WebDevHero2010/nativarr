"""0.8.8: animation / live action / 3D, free space, notifications, worker hours, backups."""
import os
import subprocess
import time

import pytest

from conftest import HAS_FFMPEG, make_video


def _settings(**kw):
    from nativarr import config
    return config.Settings(libraries=[config.Library(path="/media/Anime"), config.Library(path="/media/Movies"),
                                      config.Library(path="/media/Cartoons", content="animation_classic"),
                                      config.Library(path="/media/Docs", content="live")], **kw)


@pytest.mark.parametrize("path, meta, label, tune, q", [
    ("/media/Anime/Cowboy Bebop (1998)/Cowboy Bebop - S01E01.mkv", {}, "Classic animation", "grain", 24),
    ("/media/Anime/Demon Slayer (2019)/S01E01.mkv", {}, "Digital animation", "animation", 26),
    ("/media/Movies/Spirited Away (2001)/Spirited Away (2001).mkv", {"genres": ["Anime"], "year": 2001},
     "Digital animation", "animation", 26),
    ("/media/Movies/Bambi (1942)/Bambi (1942).mkv", {"genres": ["Animation", "Family"], "year": 1942},
     "Classic animation", "grain", 24),
    ("/media/Movies/Titanic (1997)/Titanic (1997).mkv", {"genres": ["Drama", "Romance"], "year": 1997},
     "Live action", None, 24),
    ("/media/Cartoons/Tom and Jerry/x.mkv", {}, "Classic animation", "grain", 24),        # the library's setting
    ("/media/Docs/Planet Earth (2006)/x.mkv", {"genres": ["Animation"], "year": 2006}, "Live action", None, 24),
    ("/media/Movies/Unknown/thing.mkv", {}, "Not sure", None, 24),
])
def test_picture_type(path, meta, label, tune, q):
    from nativarr import content
    s = _settings()
    c = content.classify(path, {"video": [{"codec": "h264"}]}, s, meta)
    adj = content.adjust(c, s)
    assert (c["label"], adj["tune"], adj["quality"]) == (label, tune, q), (c, adj)


def test_picture_type_override_and_switch_off():
    from nativarr import content
    s = _settings()
    c = content.classify("/media/Movies/Toy Story (1995)/Toy Story (1995).mkv", {"video": [{}]}, s,
                         {"genres": ["Animation"], "year": 1995}, override="animation_digital")  # CGI, not cel
    assert c["kind"] == "animation_digital" and c["why"] == "set for this file"
    off = content.adjust(c, s.model_copy(update={"content_aware": False}))
    assert off == {"quality": 24, "tune": None, "note": ""}


@pytest.mark.parametrize("name, stereo, expect", [
    ("Avatar (2009) 3D HSBS.mkv", None, "sbs"),
    ("Avatar (2009) 3D Half-OU.mkv", None, "ou"),
    ("Avatar (2009) 3D.mkv", None, "3d"),
    ("Avatar (2009) MVC.mkv", None, "mvc"),
    ("Avatar (2009).mkv", "ou", "ou"),
    ("Avatar (2009).mkv", "mvc", "mvc"),
    ("Out of Africa (1985).mkv", None, None),            # "Out" isn't OU
    ("Toy Story 3 (2010).mkv", None, None),
])
def test_3d(name, stereo, expect):
    from nativarr import content
    c = content.classify(f"/media/Movies/x/{name}", {"video": [{"codec": "h264", "stereo": stereo}]}, _settings(), {})
    assert c["three_d"] == expect, c
    assert bool(content.blocks_conversion(c)) == (expect == "mvc")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_probe_reads_3d_flags(tmp_path):
    from nativarr import probe
    for mode, short in (("left_right", "sbs"), ("top_bottom", "ou"), ("block_lr", "mvc")):
        p = tmp_path / f"{mode}.mkv"
        make_video(p, extra=["-metadata:s:v:0", f"stereo_mode={mode}"])
        v = probe.probe(str(p))["video"][0]
        assert (v["stereo"], v["stereo_mode"]) == (short, mode)
    make_video(tmp_path / "flat.mkv")
    assert probe.probe(str(tmp_path / "flat.mkv"))["video"][0]["stereo"] is None


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_nas_job_suits_the_encode_keeps_3d_and_skips_mvc(env, monkeypatch):
    from nativarr import config, converter, db, probe, scanner
    root = env / "media"
    make_video(root / "Anime" / "Demon Slayer (2019)" / "Demon Slayer - S01E01.mkv", seconds=2)
    make_video(root / "Movies" / "Avatar (2009)" / "Avatar (2009) 3D HSBS.mkv", seconds=2,
               extra=["-metadata:s:v:0", "stereo_mode=left_right"])
    make_video(root / "Movies" / "Hugo (2011)" / "Hugo (2011) 3D.mkv", seconds=2,
               extra=["-metadata:s:v:0", "stereo_mode=block_lr"])
    config.save(config.Settings(libraries=[config.Library(path=str(root / "Anime"), type="tv"),
                                           config.Library(path=str(root / "Movies"))],
                                min_file_size_mb=0, encoder="libx265", schedule_enabled=False, min_savings_percent=0,
                                quality_check="off"))
    scanner.run_scan()
    # MVC isn't offered for conversion at all.
    hugo = db.one("SELECT * FROM files WHERE path LIKE '%Hugo%'")
    assert not hugo["savings"] and "MVC" in db.loads(hugo["analysis"])["savings"]["reason"]
    seen = []
    real = converter.build_commands
    monkeypatch.setattr(converter, "build_commands", lambda *a, **k: seen.append(a) or real(*a, **k))
    converter.state["encoders_available"] = ["libx265"]
    for f in db.rows("SELECT * FROM files ORDER BY path"):
        converter.enqueue([f["id"]], force=True) if "Hugo" in f["path"] else converter.enqueue([f["id"]])
        converter.process(db.one("SELECT * FROM jobs WHERE status='queued'"), config.load())
    jobs = {os.path.basename(j["path"]): j for j in db.rows("SELECT * FROM jobs")}
    demon = jobs["Demon Slayer - S01E01.mkv"]
    assert demon["status"] == "done", demon
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (demon["id"],)))
    assert "Digital animation (the name says so (Anime), from 2019" in ev and "quality 26 instead of 24" in ev, ev
    cmd = [c for c in seen if "Demon" in c[0]][0]
    assert cmd[3].quality == 26 and cmd[6] == "animation" and cmd[7] is None
    assert "-tune" in real(*cmd)[0] and real(*cmd)[0][real(*cmd)[0].index("-tune") + 1] == "animation"
    avatar = jobs["Avatar (2009) 3D HSBS.mkv"]
    assert avatar["status"] == "done", avatar
    assert probe.probe(avatar["path"])["video"][0]["stereo_mode"] == "left_right"          # 3D flag kept
    hugo_job = jobs["Hugo (2011) 3D.mkv"]
    assert hugo_job["status"] == "skipped" and "MVC" in hugo_job["message"], hugo_job
    assert probe.probe(hugo["path"])["video"][0]["codec"] == "h264"                         # untouched


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_not_enough_space_fails_before_the_encode(env, monkeypatch):
    from collections import namedtuple
    from nativarr import config, converter, db, scanner
    movies = env / "media" / "Movies"
    make_video(movies / "Big (1988)" / "Big (1988).mkv", seconds=2)
    config.save(config.Settings(libraries=[config.Library(path=str(movies))], min_file_size_mb=0, encoder="libx265",
                                schedule_enabled=False, quality_check="off", min_free_gb=5))
    scanner.run_scan()
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(converter.shutil, "disk_usage", lambda p: usage(100 * 1024**3, 98 * 1024**3, 2 * 1024**3))
    started = []
    monkeypatch.setattr(converter, "_run_ffmpeg", lambda *a, **k: started.append(1) or (1, "no"))
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "failed" and "Not enough free space" in j["message"] and "2.1 GB free" in j["message"], j
    assert not started


def test_worker_hours():
    from datetime import datetime
    from nativarr import config, converter
    s = config.Settings(schedule_enabled=True, schedule_start="01:00", schedule_end="07:00",
                        worker_schedule_start="22:00", worker_schedule_end="06:00")
    noon, night = datetime(2026, 12, 27, 12, 0), datetime(2026, 12, 27, 23, 0)
    assert not converter.in_window(s, noon) and not converter.in_window(s, noon, worker=True)     # same
    assert converter.in_window(s.model_copy(update={"worker_schedule": "always"}), noon, worker=True)
    custom = s.model_copy(update={"worker_schedule": "custom"})
    assert converter.in_window(custom, night, worker=True) and not converter.in_window(custom, noon, worker=True)
    assert not converter.in_window(custom, night)                  # the NAS keeps its own hours
    converter.state["paused"] = False
    # _blocked looks at the real clock, so use hours that never include now (2-3 hours ahead).
    start, end = (datetime.now().hour + 2) % 24, (datetime.now().hour + 3) % 24
    later = custom.model_copy(update={"pause_when_streaming": False, "worker_schedule_start": f"{start:02d}:00",
                                      "worker_schedule_end": f"{end:02d}:00"})
    assert f"worker hours ({start:02d}:00–{end:02d}:00)" in converter._blocked(later, None, worker=True)


def test_backups_are_instant_and_cleaned_up(env):
    from nativarr import config, converter
    lib = env / "media" / "Movies" / "Heat (1995)"
    lib.mkdir(parents=True)
    src = lib / "Heat (1995).mkv"
    src.write_bytes(b"original" * 1000)
    new = lib / ".nativarr-new.mkv"
    new.write_bytes(b"new")
    s = config.Settings(backup_dir=str(env / "media" / ".nativarr-backup"), backup_days=14)
    converter.replace_original(str(src), str(new), s, staged=True)
    kept = env / "media" / ".nativarr-backup" / "Heat (1995)" / "Heat (1995).mkv"
    assert kept.read_bytes() == b"original" * 1000 and src.read_bytes() == b"new"
    assert converter.clean_backups(s) == 0                                     # fresh: kept
    assert converter.clean_backups(s, now=time.time() + 15 * 86400) == 1      # 15 days later: gone
    assert not (env / "media" / ".nativarr-backup" / "Heat (1995)").exists()


def test_notifications(env, monkeypatch):
    from nativarr import config, converter, db, notify
    config.save(config.Settings(notify_discord="https://discord.example/webhook", notify_ntfy="https://ntfy.example/movies",
                                notify_on_done=True))
    posts = []

    class Ok:
        def raise_for_status(self):
            pass
    monkeypatch.setattr(notify.httpx, "post", lambda url, **k: posts.append((url, k.get("json"))) or Ok())
    notify._state.update(since=None, sent=set(), batch={"done": 0, "saved": 0, "review": 0, "failed": 0})
    assert notify.check() == []                                       # the first look only sets the start
    now = time.time()

    def job(status, name, message="", review_path=None):
        jid = db.execute("INSERT INTO jobs (file_id, path, status, old_size, new_size, created_at, finished_at, kind, "
                         "message, review_path) VALUES (1, ?, ?, 40000000000, 15000000000, ?, ?, 'convert', ?, ?)",
                         (f"/media/Movies/{name}", status, now, now + 1, message, review_path))
        return jid
    job("done", "Heat (1995).mkv")
    job("failed", "Big (1988).mkv", "ffmpeg failed")
    job("skipped", "Moby Dick.mkv", "Picture quality dropped too much", review_path="/media/x/.nativarr-review-job3.mkv")
    sent = notify.check(now + 5)
    titles = [t for t, _ in sent]
    assert titles == ["Converted: Heat (1995).mkv", "Conversion failed: Big (1988).mkv",
                      "Needs your review: Moby Dick.mkv", "The queue is done"], titles
    assert sent[-1][1] == "1 converted (saved 25.0 GB), 1 needs your review, 1 failed."
    assert len(posts) == 8                                             # 4 messages x Discord and ntfy
    assert posts[0][0] == "https://discord.example/webhook" and "**Converted: Heat (1995).mkv**" in posts[0][1]["content"]
    assert posts[1] == ("https://ntfy.example/", {"topic": "movies", "title": "Converted: Heat (1995).mkv",
                                                  "message": "40.0 GB → 15.0 GB, saved 25.0 GB", "tags": ["clapper"]})
    assert notify.check(now + 10) == []                               # nothing sent twice
    # The test button, and secrets never going back to the page.
    from fastapi.testclient import TestClient
    from nativarr import main
    c = TestClient(main.app)
    assert c.post("/api/notify/test").json() == {"sent": ["Discord", "ntfy"]}
    got = c.get("/api/settings").json()
    assert got["notify_discord"] == main.TOKEN_MASK and got["notify_ntfy"] == "https://ntfy.example/movies"
    c.put("/api/settings", json={**got, "libraries": []})
    assert config.load().notify_discord == "https://discord.example/webhook"   # the mask didn't overwrite it


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_file_picture_type_can_be_set_by_hand(env):
    from fastapi.testclient import TestClient
    from nativarr import config, db, main, scanner
    movies = env / "media" / "Movies"
    make_video(movies / "Toy Story (1995)" / "Toy Story (1995).mkv")
    config.save(config.Settings(libraries=[config.Library(path=str(movies))], min_file_size_mb=0))
    scanner.run_scan()
    fid = db.one("SELECT id FROM files")["id"]
    c = TestClient(main.app)
    assert c.get(f"/api/files/{fid}").json()["picture"]["kind"] == "unknown"
    assert c.put(f"/api/files/{fid}/content", json={"content": "animation_digital"}).json() == {"ok": True}
    pic = c.get(f"/api/files/{fid}").json()["picture"]
    assert pic["kind"] == "animation_digital" and pic["why"] == "set for this file"
    assert c.put(f"/api/files/{fid}/content", json={"content": "nonsense"}).status_code == 400
    c.put(f"/api/files/{fid}/content", json={"content": "auto"})
    assert c.get(f"/api/files/{fid}").json()["picture"]["kind"] == "unknown"



def test_fix_bitrate_follows_the_source():
    from nativarr import converter
    def info(codec, mbps, w=1920, h=1080):
        return {"duration": 1260, "video": [{"codec": codec, "bitrate": int(mbps * 1e6), "width": w, "height": h,
                                             "fps": 29.97}], "audio": []}
    # Lean 1080p sources: the picture floor asks for more, so they get the most a fix may grow (12%).
    assert converter.fix_bitrate(info("av1", 0.9)) == int(0.9e6 * 1.12)             # Beyblade
    assert converter.fix_bitrate(info("h264", 1.2)) == int(1.2e6 * 1.12)            # Assassination Classroom (Hi10P)
    assert converter.fix_bitrate(info("av1", 8)) == int(8e6 * 1.1)                  # AV1 needs a bit more as HEVC
    assert converter.fix_bitrate(info("h264", 8)) == int(8e6 * 0.85)                # H.264 needs less
    assert converter.fix_bitrate(info("hevc", 10)) == 10_000_000
    low = converter.fix_bitrate(info("av1", 0.2))
    assert low == int(0.2e6 * 1.12)               # the picture floor would want more, but a fix may only grow 12%
    assert converter.fix_bitrate({"video": [{"codec": "av1"}], "audio": []}) is None
    b = converter.size_budget(info("av1", 0.9), fix=True)                           # the NAS's own path agrees
    assert b["target"] == converter.fix_bitrate(info("av1", 0.9))


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_nas_playback_fix_measures_the_real_video_bitrate(env):
    """MKVs often don't record the video's bitrate; estimating it from the whole file counted the audio as video."""
    from nativarr import config, converter, db, probe, scanner
    enc = subprocess.run([converter.FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libsvtav1" not in enc:
        pytest.skip("no AV1 encoder")
    movies = env / "media" / "Anime"
    src = movies / "Beyblade (2001)" / "Beyblade - s01e01.mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=20",
                    "-f", "lavfi", "-i", "sine=duration=20", "-vf", "noise=alls=14:allf=t", "-c:v", "libsvtav1",
                    "-b:v", "400k", "-c:a", "aac", "-b:a", "192k", str(src)], check=True)
    assert not probe.probe(str(src))["video"][0]["bitrate"]          # not recorded, like Beyblade
    config.save(config.Settings(libraries=[config.Library(path=str(movies), type="tv")], min_file_size_mb=0,
                                encoder="libx265", schedule_enabled=False, quality_check="off"))
    scanner.run_scan()
    old = os.path.getsize(src)
    converter.enqueue([db.one("SELECT id FROM files")["id"]], "fix")
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "Measured the original video's bitrate" in ev, ev
    assert os.path.getsize(src) <= old * 1.15


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_measured_bitrate_isnt_fooled_by_a_busy_opening(tmp_path):
    """Beyblade: the first two minutes (the opening song) measured 1.31 Mbps in a file averaging 0.91 Mbps."""
    from nativarr import converter, probe
    busy, calm, both = tmp_path / "busy.mkv", tmp_path / "calm.mkv", tmp_path / "episode.mkv"
    ff = converter.FFMPEG
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=30", "-vf",
                    "noise=alls=40:allf=t", "-c:v", "libx264", "-b:v", "3M", "-maxrate", "3M", "-bufsize", "1M",
                    str(busy)], check=True)
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "smptebars=size=640x360:rate=24:duration=200",
                    "-c:v", "libx264", "-b:v", "300k", str(calm)], check=True)
    (tmp_path / "list.txt").write_text(f"file '{busy}'\nfile '{calm}'\n")
    subprocess.run([ff, "-v", "error", "-f", "concat", "-safe", "0", "-i", str(tmp_path / "list.txt"), "-c", "copy",
                    str(both)], check=True)
    info = probe.probe(str(both))
    real = os.path.getsize(both) * 8 / info["duration"]
    m = probe.measure_video_bitrate(str(both), info)
    assert m <= real and m > real * 0.8, (m, real)         # the whole episode, not its opening
    first_two_minutes = probe._packet_stats(str(both), "%+120")   # what 0.9.2 measured
    assert first_two_minutes[0] * 8 / first_two_minutes[1] > real * 1.3   # ...which the opening skewed
    probe.WHOLE_FILE_MEASURE, keep = 0, probe.WHOLE_FILE_MEASURE   # a big file: sampled across it, still capped
    try:
        m2 = probe.measure_video_bitrate(str(both), info)
    finally:
        probe.WHOLE_FILE_MEASURE = keep
    assert m2 <= real, (m2, real)
