"""Server and remote worker together: the worker reads the library through a "share" (a symlink standing in
for \\\\nas\\Plex), encodes, copies the result back, and the server checks it and swaps it in."""
import os
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import HAS_FFMPEG, make_video

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


@pytest.fixture()
def setup(env, monkeypatch):
    from nativarr import config, converter, main, remote, scanner, worker
    media = env / "media"
    movies = media / "Movies"
    make_video(movies / "Big (2019)" / "Big (2019).mp4", seconds=4, size="640x360", subs="mov_text")
    share = env / "share"                      # how the worker computer sees the NAS's /media
    os.symlink(media, share)
    s = config.Settings(libraries=[config.Library(path=str(movies), type="movies")], min_file_size_mb=0,
                        encoder="libx265", schedule_enabled=False, min_savings_percent=0,
                        pause_when_streaming=False, quality_check="off")
    config.save(s)
    scanner.run_scan()
    monkeypatch.setattr(converter, "state", {**converter.state, "encoders_available": ["libx265"], "paused": False})
    monkeypatch.setattr(worker, "REPORT_EVERY", 0.0)
    monkeypatch.setattr(worker, "PAUSE_POLL", 0.2)
    client = TestClient(main.app)
    tok = remote.token()
    cfg = worker.WorkerConfig(server="http://testserver", token=tok, name="Laptop",
                              mappings=[worker.Mapping(str(media), str(share))], temp_dir=str(env / "worker-temp"),
                              encoder="libx265")
    w = worker.Worker(cfg, server=worker.Server(cfg, client=client))
    w.encoders = ["libx265"]
    w.hardware = ["Test CPU"]
    return {"env": env, "movies": movies, "client": client, "worker": w, "cfg": cfg}


def _queue():
    from nativarr import converter, db
    f = db.one("SELECT * FROM files")
    converter.enqueue([f["id"]])
    return db.one("SELECT * FROM jobs")


def _settled(timeout=30):
    """Wait for the NAS's background check of a worker's result."""
    from nativarr import db
    for _ in range(int(timeout * 10)):
        j = db.one("SELECT status, message FROM jobs ORDER BY id DESC LIMIT 1")
        if not (j and j["status"] == "running" and (j["message"] or "").startswith(("Checking", "Putting"))):
            return j
        time.sleep(0.1)
    return j


def _claim(w):
    w.hello()
    answer = w.server.call("claim")
    assert answer["job"], answer
    return answer["job"]


def test_path_mapping():
    from nativarr.worker import Mapping, to_local
    maps = [Mapping("/media", r"\\192.168.1.81\Plex")]
    assert to_local("/media/Movies/A (2000)/a.mkv", maps) == r"\\192.168.1.81\Plex\Movies\A (2000)\a.mkv"
    assert to_local("/mediax/a.mkv", maps) is None
    assert to_local("/media/TV/S/e.mkv", [Mapping("/media", "/mnt/plex/")]) == "/mnt/plex/TV/S/e.mkv"
    # the longest matching folder wins
    maps2 = [Mapping("/media", "/a"), Mapping("/media/TV", "/b")]
    assert to_local("/media/TV/x.mkv", maps2) == "/b/x.mkv"


def test_worker_converts_and_server_swaps_in(setup):
    from nativarr import db, probe
    w = setup["worker"]
    _queue()
    job = _claim(w)
    assert db.one("SELECT status, worker FROM jobs")["worker"] == w.cfg.id
    w.run_job(job)
    _settled()
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    out = setup["movies"] / "Big (2019)" / "Big (2019).mp4"
    info = probe.probe(str(out))
    assert info["video"][0]["codec"] == "hevc"
    assert len(info["audio"]) == 1 and len(info["subtitles"]) == 1
    assert not [p for p in os.listdir(out.parent) if p.startswith(".nativarr")]  # no leftovers on the NAS
    assert not list((setup["env"] / "worker-temp").glob("*"))                     # or on the worker
    wk = db.one("SELECT * FROM workers")
    assert wk["done"] == 1 and wk["job_id"] is None
    listing = setup["client"].get("/api/workers").json()
    assert listing["workers"][0]["name"] == "Laptop" and listing["workers"][0]["online"]
    assert setup["client"].get("/api/jobs").json()[0]["worker_name"] == "Laptop"


def test_wrong_token_is_refused(setup):
    from nativarr import worker
    cfg = setup["cfg"]
    bad = worker.WorkerConfig(server=cfg.server, token="nope", mappings=cfg.mappings)
    srv = worker.Server(bad, client=setup["client"])
    with pytest.raises(worker.ServerError, match="token"):
        srv.call("hello", id="x", name="x")


def test_worker_token_skips_dashboard_password(setup, monkeypatch):
    from nativarr import main
    monkeypatch.setattr(main, "PASSWORD", "secret")
    assert setup["client"].get("/api/status").status_code == 401
    setup["worker"].hello()  # token auth still works


def test_cancel_on_nas_stops_worker(setup):
    from nativarr import converter, db
    w = setup["worker"]
    job_row = _queue()
    job = _claim(w)

    class CancelOnce:
        done = False

        def hold_reason(self):
            return None

        def busy(self, b):
            pass

        def changed(self, state):
            if state["status"] == "working" and state.get("progress") and not self.done:
                self.done = True
                converter.cancel(job_row["id"])

    w.hooks = CancelOnce()
    w.run_job(job)
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "cancelled", j
    original = setup["movies"] / "Big (2019)" / "Big (2019).mp4"
    assert probe_codec(original) == "h264"  # untouched
    assert not [p for p in os.listdir(original.parent) if p.startswith(".nativarr")]


def probe_codec(path):
    from nativarr import probe
    return probe.probe(str(path))["video"][0]["codec"]


def test_pause_from_nas_then_resume(setup):
    from nativarr import converter, db
    w = setup["worker"]
    _queue()
    job = _claim(w)
    converter.state["paused"] = True
    seen = []

    class Watch:
        def hold_reason(self):
            return None

        def busy(self, b):
            pass

        def changed(self, state):
            seen.append(state["status"])

    w.hooks = Watch()
    threading.Timer(1.0, lambda: converter.state.update(paused=False)).start()
    w.run_job(job)
    _settled()
    assert "paused" in seen
    assert db.one("SELECT status FROM jobs")["status"] == "done"


def test_quiet_worker_loses_its_job(setup):
    from nativarr import db, remote
    w = setup["worker"]
    _queue()
    job = _claim(w)
    staged = setup["movies"] / "Big (2019)" / job["staged_name"]
    staged.write_bytes(b"partial")
    db.execute("UPDATE jobs SET lease_until=?", (time.time() - 1,))
    assert remote.reap() == 1
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "queued" and j["worker"] is None and "stopped responding" in j["message"]
    assert not staged.exists()
    # The old worker's next report is told to stop.
    from nativarr.worker import Cancelled
    with pytest.raises(Cancelled):
        w._report(job["id"], 50, "", "libx265")


def test_nas_leaves_conversions_to_online_workers(setup):
    from nativarr import config, converter, db
    _queue()
    s = config.load()
    assert converter.next_job(s)[0] is not None   # no worker yet: the NAS converts
    setup["worker"].hello()
    job, note = converter.next_job(s)
    assert job is None and "workers" in note
    f = db.one("SELECT id FROM files")
    db.execute("DELETE FROM jobs")
    converter.enqueue([f["id"]], kind="repair")
    assert converter.next_job(s)[0]["kind"] == "repair"   # repairs stay on the NAS
    config.save(s.model_copy(update={"nas_converts_with_workers": True}))
    db.execute("DELETE FROM jobs")
    _queue()
    assert converter.next_job(config.load())[0] is not None


def test_worker_never_gets_repairs_or_paused(setup):
    from nativarr import converter, db, remote
    w = setup["worker"]
    w.hello()
    f = db.one("SELECT id FROM files")
    converter.enqueue([f["id"]], kind="repair")
    assert w.server.call("claim")["job"] is None
    db.execute("DELETE FROM jobs")
    _queue()
    remote.set_paused(w.cfg.id, True)
    answer = w.server.call("claim")
    assert answer["job"] is None and "Paused" in answer["reason"]


def test_too_big_result_is_not_uploaded(setup):
    from nativarr import config, db
    config.save(config.load().model_copy(update={"min_savings_percent": 99}))
    w = setup["worker"]
    _queue()
    job = _claim(w)
    w.run_job(job)
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "skipped", j
    assert db.one("SELECT no_convert FROM files")["no_convert"] == 1
    assert probe_codec(setup["movies"] / "Big (2019)" / "Big (2019).mp4") == "h264"


def test_unreachable_share_fails_clearly(setup):
    from nativarr import db, worker
    w = setup["worker"]
    w.cfg.mappings = [worker.Mapping(str(setup["env"] / "media"), str(setup["env"] / "missing"))]
    _queue()
    job = _claim(w)
    w.run_job(job)
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "failed" and "can't open" in j["message"]


def test_quitting_worker_hands_its_job_back(setup):
    from nativarr import db
    w = setup["worker"]
    _queue()
    job = _claim(w)

    class StopSoon:
        def hold_reason(self):
            return None

        def busy(self, b):
            pass

        def changed(self, state):
            if state["status"] == "working" and state.get("progress"):
                w.stop()

    w.hooks = StopSoon()
    w.run_job(job)
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "queued" and j["worker"] is None and "stopped" in j["message"], j
    assert not db.one("SELECT * FROM workers WHERE last_seen > ?", (db.now() - 60,))  # shown offline


def test_worker_takes_playback_fix_jobs(setup):
    from nativarr import db
    w = setup["worker"]
    f = db.one("SELECT id FROM files")
    db.execute("INSERT INTO jobs (file_id, path, status, old_size, created_at, kind) "
               "SELECT id, path, 'queued', size, 0, 'fix' FROM files WHERE id=?", (f["id"],))
    job = _claim(w)
    assert job["kind"] == "fix"
    w.run_job(job)
    _settled()
    j = db.one("SELECT * FROM jobs")
    assert j["status"] in ("done", "skipped") and j["kind"] == "fix", j
    if j["status"] == "done":
        assert "direct play" in j["message"]


def test_nas_waits_for_workers_after_a_restart(setup, monkeypatch):
    from nativarr import config, db, remote
    w = setup["worker"]
    w.hello()
    db.execute("UPDATE workers SET last_seen=?", (time.time() - 600,))   # quiet while the NAS was restarting
    monkeypatch.setattr(remote, "STARTED", time.time() - 30)
    assert not remote.nas_should_convert(config.load())                  # give it time to come back
    monkeypatch.setattr(remote, "STARTED", time.time() - 3600)
    assert remote.nas_should_convert(config.load())                      # long gone: the NAS carries on


def test_nas_hands_running_conversion_to_worker(setup, monkeypatch):
    from nativarr import config, converter, db
    w = setup["worker"]
    monkeypatch.setattr(converter, "CHECK_EVERY", 0.0)
    _queue()
    job = db.one("SELECT * FROM jobs")
    db.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
    w.hello()                                   # the laptop comes online while the NAS is converting
    converter.process(job, config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "queued" and "Handed to a remote worker" in j["message"], j
    assert not list((setup["env"] / "cache").glob("job-*")) if (setup["env"] / "cache").exists() else True
    job = _claim(w)                             # and the worker takes it
    w.run_job(job)
    assert _settled()["status"] == "done"


def test_slow_check_on_nas_doesnt_lose_the_job(setup, monkeypatch):
    """The NAS's check of a worker's result can take longer than the lease; the job must not be taken back."""
    from nativarr import converter, db, remote
    w = setup["worker"]
    _queue()
    job = _claim(w)
    real = converter.finalize
    gate = threading.Event()

    def slow_finalize(*a, **kw):
        gate.wait(10)  # "checking" for a long time
        return real(*a, **kw)
    monkeypatch.setattr(converter, "finalize", slow_finalize)
    w.run_job(job)                                            # returns right away: the NAS checks in the background
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "running" and j["lease_until"] is None and "Checking" in j["message"]
    db.execute("UPDATE workers SET last_seen=?", (time.time() - 3600,))
    assert remote.reap() == 0                                 # no lease while checking: never taken back
    gate.set()
    for _ in range(100):
        if db.one("SELECT status FROM jobs")["status"] != "running":
            break
        time.sleep(0.1)
    assert db.one("SELECT status FROM jobs")["status"] == "done"


def test_job_timeline_tells_the_whole_story(setup):
    from nativarr import db
    w = setup["worker"]
    _queue()
    job = _claim(w)
    w.run_job(job)
    _settled()
    events = setup["client"].get(f"/api/jobs/{job['id']}/events").json()
    text = " | ".join(e["text"] for e in events)
    for step in ("Queued", "Sent to Laptop", "Laptop finished encoding", "Checking the result",
                 "Replaced the original", "Done"):
        assert step in text, text
    log = setup["client"].get("/api/log", params={"level": "info"}).json()
    assert any("Sent to Laptop" in x["text"] for x in log)
    assert "Sent to Laptop" in setup["client"].get("/api/log/download").text
    assert db.one("SELECT COUNT(*) n FROM job_events")["n"] >= 6


def test_lost_lease_is_explained(setup):
    from nativarr import db, remote
    w = setup["worker"]
    _queue()
    job = _claim(w)
    db.execute("UPDATE jobs SET lease_until=?", (time.time() - 1,))
    remote.reap()
    events = setup["client"].get(f"/api/jobs/{job['id']}/events").json()
    assert events[-1]["level"] == "warning" and "hadn't reported for 10 minutes" in events[-1]["text"]


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_worker_encodes_with_handbrake(setup):
    """HandBrake encodes the video (deinterlacing combed frames); the original's other tracks are copied back."""
    import subprocess
    from nativarr import converter, db, handbrake, probe, scanner
    movies = setup["movies"]
    src = movies / "Tele (2011)" / "Tele (2011).mkv"
    src.parent.mkdir(parents=True)
    srt = movies / "sub.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:02,000\nHello\n")
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=720x480:rate=60000/1001:duration=4",
                    "-f", "lavfi", "-i", "sine=duration=4", "-i", str(srt),
                    "-vf", "tinterlace=interleave_top,fieldorder=tff", "-c:v", "libx264", "-flags", "+ildct+ilme",
                    "-b:v", "8M", "-c:a", "aac", "-c:s", "srt", "-map", "0", "-map", "1", "-map", "2", str(src)], check=True)
    srt.unlink()
    from nativarr import config
    config.save(config.load().model_copy(update={"quality_check": "keep", "quality_min": 80}))
    db.execute("DELETE FROM files")
    scanner.run_scan()
    f = db.one("SELECT * FROM files WHERE path LIKE '%Tele%'")
    converter.enqueue([f["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    j = _settled()
    assert j["status"] == "done", j
    row = db.one("SELECT encoder FROM jobs WHERE id=?", (job["id"],))
    assert row["encoder"].startswith("HandBrake"), row
    info = probe.probe(str(src))
    assert info["video"][0]["codec"] == "hevc" and len(info["audio"]) == 1 and len(info["subtitles"]) == 1
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    # The settings were tested on a clip first (with a HandBrake-made lossless reference), so the whole file
    # isn't compared again afterwards.
    assert "Testing the settings on 1 short clips" in text and "Clips passed at quality" in text, text
    assert "Asking the NAS to cut the clips" in text and "NAS: Cutting 1 clips" in text, text
    assert "Clip test details" in text and "reference: the clip through HandBrake" in text, text
    assert "found combing" in text and "checked on short clips before the encode" in text, text
    assert "Picture quality:" not in text, text
    assert "Putting the original audio, subtitles and chapters back (on the NAS" in text, text
    assert db.one("SELECT quality FROM jobs WHERE id=?", (job["id"],))["quality"].startswith("Clips passed")
    assert not [p for p in os.listdir(w.cfg.temp_folder()) if "clips" in p]
    assert not [p for p in os.listdir(src.parent) if p.startswith(".nativarr")]   # nothing left behind


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_handbrake_with_older_nas_puts_tracks_back_on_worker(setup, monkeypatch):
    """Against a NAS older than 0.8.3 the worker remuxes itself, and keeps reporting while it does."""
    from nativarr import converter, db, handbrake, probe, worker
    w = setup["worker"]
    w.hb = handbrake.find()
    _queue()
    job = _claim(w)
    w.server_version = "0.8.2"
    monkeypatch.setattr(worker, "REPORT_EVERY", 0.2)
    beats = []
    real_report = w._report
    monkeypatch.setattr(w, "_report", lambda *a, **k: beats.append(a[2]) or real_report(*a, **k))
    real_run = subprocess_run = __import__("subprocess").run

    def slow_remux(cmd, *a, **k):  # the remux takes a while (big file over the network)
        if "-map_chapters" in cmd:
            time.sleep(1.2)
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(worker.subprocess, "run", slow_remux)
    w.run_job(job)
    assert _settled()["status"] == "done"
    assert beats.count("Putting the original audio and subtitles back") >= 2   # heartbeat during the remux
    info = probe.probe(db.one("SELECT path FROM files")["path"])
    assert info["video"][0]["codec"] == "hevc" and len(info["audio"]) == 1


def test_silent_handbrake_is_stopped(setup, monkeypatch):
    """A HandBrake that hangs without printing anything must not stall the worker forever."""
    import sys
    from nativarr import worker
    monkeypatch.setattr(worker, "HANDBRAKE_SILENCE", 2)
    w = setup["worker"]
    _queue()
    job = _claim(w)
    cmd = [sys.executable, "-c", "import time; time.sleep(120)", "-i", "stuck.mkv"]
    t0 = time.time()
    code, err, _ = w._run_handbrake(cmd, job["id"], "HandBrake (x265)", {"duration": 10, "video": [{"fps": 24}]})
    assert code != 0 and time.time() - t0 < 30


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_worker_clip_test_failure_skips_the_full_encode(setup, monkeypatch):
    """The clips can't pass even at better settings: reported within minutes, no full encode, original kept."""
    from nativarr import cliptest, config, converter, db, handbrake, probe, scanner
    movies = setup["movies"]
    src = movies / "Hard (2011)" / "Hard (2011).mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
                    "-c:v", "libx264", "-b:v", "6M", str(src)], check=True)
    config.save(config.load().model_copy(update={"quality_check": "keep", "quality_min": 85}))
    monkeypatch.setattr(cliptest, "score", lambda *a, **k: {"method": "vmaf", "score": 50.0, "spread": {},
                                                           "passed": False})
    full = []
    w = setup["worker"]
    real = w._run_handbrake
    monkeypatch.setattr(w, "_run_handbrake", lambda *a, **k: full.append(1) or real(*a, **k))
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Hard%'")["id"]])
    w.hb = handbrake.find()
    job = _claim(w)
    assert job["clip_test"] == {"mode": "keep", "min": 85, "force": False, "nas_cuts": True}
    w.run_job(job)
    j = db.one("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert j["status"] == "skipped" and "didn't reach the minimum" in j["message"], j
    assert "tried 24, 22, 20, 18" in j["message"] and "Convert anyway" in j["message"], j
    assert not full                                                       # the full encode never ran
    assert probe.probe(str(src))["video"][0]["codec"] == "h264"
    assert db.one("SELECT no_convert FROM files WHERE path LIKE '%Hard%'")["no_convert"] == 1
    assert not [p for p in os.listdir(src.parent) if p.startswith(".nativarr")]
    assert not [p for p in os.listdir(w.cfg.temp_folder()) if "clip" in p]   # clips and their pictures
    # The Review page has it, with the clip's picture sent over from the worker.
    [it] = setup["client"].get("/api/review").json()
    assert it["kind"] == "clips" and it["samples"][0]["picture_url"], it
    assert setup["client"].get(it["samples"][0]["picture_url"]).content[:2] == b"\xff\xd8"


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_worker_keeps_3d_and_gets_the_animation_settings(setup):
    """A side-by-side 3D cartoon through HandBrake on a worker: animation settings, 3D flag kept."""
    from nativarr import config, converter, db, handbrake, probe, scanner
    movies = setup["movies"]
    src = movies / "Cartoon Animation (2015)" / "Cartoon Animation (2015) 3D SBS.mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
                    "-c:v", "libx264", "-b:v", "6M", "-metadata:s:v:0", "stereo_mode=left_right", str(src)], check=True)
    config.save(config.load().model_copy(update={"quality_check": "off"}))
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Cartoon%'")["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    assert job["tune"] == "animation" and job["quality"] == config.load().quality + 2, job
    assert job["stereo_mode"] == "left_right" and job["min_free_gb"] == 5
    w.run_job(job)
    j = _settled()
    assert j["status"] == "done", j
    v = probe.probe(str(src))["video"][0]
    assert v["codec"] == "hevc" and v["stereo_mode"] == "left_right" and (v["width"], v["height"]) == (640, 360)
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert "Digital animation" in text and "3D side by side" in text and "keeps its exact shape" in text, text


def test_worker_checks_its_own_free_space(setup, monkeypatch):
    from collections import namedtuple
    from nativarr import converter, db, scanner, worker
    src = setup["movies"] / "Roomy (2011)" / "Roomy (2011).mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=1",
                    "-c:v", "libx264", str(src)], check=True)
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Roomy%'")["id"]])
    w = setup["worker"]
    job = _claim(w)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda p: usage(10, 10, 1000))
    w.run_job(job)
    j = db.one("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert j["status"] == "failed" and "Not enough free space on this computer" in j["message"], j


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_worker_restores_film_frames_with_ffmpeg_not_handbrake(setup):
    """Telecined NTSC DVD on a HandBrake worker: ffmpeg's field matching instead of HandBrake (which dropped
    and wove frames in testing), clip-tested against clips detelecined the same way."""
    import sys
    sys.path.insert(0, os.path.dirname(__file__))
    from test_telecine import dvd, frames
    from nativarr import config, converter, db, handbrake, probe, scanner
    src = setup["movies"] / "Snoopy (1982)" / "Snoopy (1982).mkv"
    dvd(src, True, seconds=40)
    config.save(config.load().model_copy(update={"quality_check": "keep", "quality_min": 80}))
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Snoopy%'")["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    j = _settled()
    assert j["status"] == "done", j
    assert not (db.one("SELECT encoder FROM jobs WHERE id=?", (job["id"],))["encoder"] or "").startswith("HandBrake")
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert "Telecined film: 40%" in text and "Encoding with ffmpeg on this computer's GPU" in text, text
    assert "Clips passed at quality" in text, text
    v = probe.probe(str(src))["video"][0]
    assert v["codec"] == "hevc" and abs(v["fps"] - 23.976) < 0.01, v
    assert abs(frames(src) - 40 * 24000 / 1001) <= 3


def _encoders():
    from nativarr import converter
    return subprocess.run([converter.FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
@pytest.mark.skipif("libsvtav1" not in _encoders(), reason="no AV1 encoder in this ffmpeg")
def test_handbrake_playback_fix_stays_about_the_same_size(setup):
    """Beyblade: a lean AV1 file re-encoded to HEVC for the Shield came out 162% bigger, because HandBrake used a
    fixed quality. Playback fixes now aim for about the original's bitrate."""
    from nativarr import converter, db, handbrake, probe, scanner
    src = setup["movies"] / "Beyblade (2001)" / "Beyblade - s01e01.mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=30",
                    "-f", "lavfi", "-i", "sine=duration=30", "-vf", "noise=alls=18:allf=t",
                    "-c:v", "libsvtav1", "-b:v", "400k", "-pix_fmt", "yuv420p10le", "-c:a", "aac", str(src)], check=True)
    old = os.path.getsize(src)
    db.execute("DELETE FROM files")
    scanner.run_scan()
    f = db.one("SELECT * FROM files WHERE path LIKE '%Beyblade%'")
    converter.enqueue([f["id"]], "fix")
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    j = _settled()
    assert j["status"] == "done", j
    assert probe.probe(str(src))["video"][0]["codec"] == "hevc"
    assert os.path.getsize(src) <= old * 1.15, (old, os.path.getsize(src))
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert "Playback fix: aiming for about" in text and "(measured from the file)" in text, text


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_handbrake_skips_deinterlacing_when_nothing_is_interlaced(setup, monkeypatch):
    """Assassination Classroom: clean progressive digital anime, yet HandBrake 'found combing' in 434 frames and
    softened them. When the field check finds no interlacing, decomb is off."""
    from nativarr import config, converter, db, handbrake, scanner
    src = setup["movies"] / "Clean Anime (2015)" / "Clean Anime (2015).mkv"
    src.parent.mkdir(parents=True)
    # A slow pan over a still picture: progressive, and nothing idet could mistake for combing (testsrc2's
    # moving gradients fool it).
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "smptehdbars=size=1280x720:rate=24:duration=6",
                    "-vf", "crop=640:360:x='t*40':y=100", "-c:v", "libx264", "-preset", "ultrafast", "-qp", "8", str(src)], check=True)
    config.save(config.load().model_copy(update={"quality_check": "off", "min_savings_percent": 0}))
    seen = []
    real = handbrake.video_command
    monkeypatch.setattr(handbrake, "video_command", lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Clean%'")["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    assert _settled()["status"] == "done"
    assert seen and all("--decomb" not in c and "--comb-detect" not in c for c in seen), seen
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert "No interlacing in the sampled frames" in text and "deinterlacing any frames" not in text, text


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
def test_progressive_dvd_keeps_handbrake_deinterlacing_off(setup, monkeypatch):
    """0.9.9, What a Nightmare: an MPEG-2 29.97 DVD flagged progressive, with no interlacing in 867 sampled frames.
    HandBrake still 'found combing' in 32% of them (grain and pencil lines) and softened them."""
    from nativarr import config, converter, db, handbrake, scanner
    src = setup["movies"] / "Nightmare (1978)" / "Nightmare (1978).mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "smptehdbars=size=720x480:rate=30000/1001:duration=6",
                    "-vf", "crop=640:360:x='t*40':y=60,scale=720:480,setfield=prog", "-c:v", "mpeg2video", "-b:v", "6M",
                    str(src)], check=True)
    config.save(config.load().model_copy(update={"quality_check": "off", "min_savings_percent": 0}))
    seen = []
    real = handbrake.video_command
    monkeypatch.setattr(handbrake, "video_command", lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Nightmare%'")["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    assert _settled()["status"] == "done"
    assert seen and all("--decomb" not in c and "--comb-detect" not in c for c in seen), seen
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert "flagged progressive" in text and "No interlacing in the sampled frames" in text, text


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
@pytest.mark.skipif("libsvtav1" not in _encoders(), reason="no AV1 encoder in this ffmpeg")
def test_fix_retries_once_when_the_encoder_overshoots(setup, monkeypatch):
    """Beyblade on 0.9.3: NVENC made 1.04 Mbps of the 0.93 asked for, and the file came out 23% larger. The
    worker now tries once more at a bitrate scaled by the overshoot."""
    from nativarr import converter, db, handbrake, probe, scanner
    src = setup["movies"] / "Beyblade (2001)" / "Beyblade - s01e02.mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=30",
                    "-f", "lavfi", "-i", "sine=duration=30", "-vf", "noise=alls=18:allf=t",
                    "-c:v", "libsvtav1", "-b:v", "400k", "-pix_fmt", "yuv420p10le", "-c:a", "aac", str(src)], check=True)
    old = os.path.getsize(src)
    real = handbrake.video_command
    calls = []

    def overshooting(*a, **k):  # the first encode gets 80% more than asked, like a sloppy hardware encoder
        cmd = real(*a, **k)
        if "--vb" in cmd:
            calls.append(int(cmd[cmd.index("--vb") + 1]))
            if len(calls) == 1:
                cmd[cmd.index("--vb") + 1] = str(int(calls[0] * 1.8))
        return cmd
    monkeypatch.setattr(handbrake, "video_command", overshooting)
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%s01e02%'")["id"]], "fix")
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    j = _settled()
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert len(calls) == 2 and calls[1] < calls[0], (calls, text)
    assert "so trying once more at" in text, text
    assert j["status"] == "done", (j, text)
    assert os.path.getsize(src) <= old * 1.15 and probe.probe(str(src))["video"][0]["codec"] == "hevc"


@pytest.mark.skipif(not __import__("nativarr.handbrake", fromlist=["find"]).find(), reason="HandBrakeCLI not installed")
@pytest.mark.skipif(not __import__("nativarr.mkv", fromlist=["available"]).available(), reason="MKVToolNix not installed")
def test_worker_conversion_keeps_webvtt_subtitles(setup):
    """Lazarus: HandBrake encoded fine, then putting the tracks back failed with 'Subtitle codec 0 is not
    supported' (WebVTT muxed as S_TEXT/WEBVTT). The NAS now puts them back with MKVToolNix."""
    import sys
    sys.path.insert(0, os.path.dirname(__file__))
    from test_mkv import codec_ids, lazarus
    from nativarr import config, converter, db, handbrake, scanner
    src = setup["movies"] / "Lazarus (2025)" / "Lazarus (2025) - S01E02.mkv"
    lazarus(src)
    config.save(config.load().model_copy(update={"quality_check": "off", "min_savings_percent": 0}))
    db.execute("DELETE FROM files")
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files WHERE path LIKE '%Lazarus%'")["id"]])
    w = setup["worker"]
    w.hb = handbrake.find()
    job = _claim(w)
    w.run_job(job)
    j = _settled()
    text = " | ".join(e["text"] for e in setup["client"].get(f"/api/jobs/{job['id']}/events").json())
    assert j["status"] == "done", (j, text)
    assert "MKVToolNix puts the tracks back" in text, text
    assert codec_ids(src) == ["V_MPEGH/ISO/HEVC", "A_AAC", "S_TEXT/ASS", "S_TEXT/WEBVTT"]
