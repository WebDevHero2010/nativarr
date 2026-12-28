"""Scan, rename and convert real (tiny) video files."""
import os

import pytest

from conftest import HAS_FFMPEG, make_video

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def setup_library(env, files):
    from nativarr import config
    movies = env / "media" / "Movies"
    for rel, kwargs in files.items():
        make_video(movies / rel, **kwargs)
    # Quality check off: tiny synthetic clips aren't meaningful to score (the quality tests turn it on).
    s = config.Settings(libraries=[config.Library(path=str(movies), type="movies")], min_file_size_mb=0,
                        encoder="libx265", schedule_enabled=False, min_savings_percent=0, quality_check="off")
    config.save(s)
    return movies, s


def test_scan_rename_undo(env):
    from nativarr import db, renamer, scanner
    movies, _ = setup_library(env, {"Inception.2010.1080p.BluRay.x264/inception.mkv": {"subs": "srt"}})
    (movies / "Inception.2010.1080p.BluRay.x264" / "inception.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    assert f["status"] == "ok", f

    counts = renamer.build_preview()
    assert counts["pending"] == 1
    r = db.one("SELECT * FROM renames WHERE status='pending'")
    assert r["new_path"].endswith("Inception (2010)/Inception (2010).mkv")

    assert renamer.apply([r["id"]])["renamed"] == 1
    assert os.path.exists(r["new_path"])
    assert os.path.exists(movies / "Inception (2010)" / "Inception (2010).en.srt")
    assert not (movies / "Inception.2010.1080p.BluRay.x264").exists()  # empty folder removed

    assert renamer.undo(r["id"])["ok"]
    assert os.path.exists(r["old_path"])
    assert (movies / "Inception.2010.1080p.BluRay.x264" / "inception.en.srt").exists()


def test_flags_problem_files(env):
    from nativarr import db, scanner
    import subprocess
    from conftest import FFMPEG
    encoders = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    files = {"Styled (2021)/Styled (2021).mkv": {"subs": "ass"}}
    if "libsvtav1" in encoders:
        files["AV1 Movie (2020)/AV1 Movie (2020).mkv"] = {"vcodec": "libsvtav1", "size": "640x360"}
    elif "libaom-av1" in encoders:
        files["AV1 Movie (2020)/AV1 Movie (2020).mkv"] = {"vcodec": "libaom-av1", "extra": ["-cpu-used", "8"]}
    setup_library(env, files)
    scanner.run_scan()
    by_name = {os.path.basename(r["path"]): r["status"] for r in db.rows("SELECT path, status FROM files")}
    assert by_name["Styled (2021).mkv"] == "ok"  # the Shield draws styled ASS subtitles itself
    if "AV1 Movie (2020).mkv" in by_name:  # only if this ffmpeg has an AV1 encoder
        assert by_name["AV1 Movie (2020).mkv"] == "transcode"


def test_convert_h264_to_hevc(env):
    from nativarr import config, converter, db, scanner
    movies, s = setup_library(env, {"Big (2019)/Big (2019).mp4": {"seconds": 3, "size": "640x360",
                                                                   "subs": "mov_text"}})
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    assert f["savings"] > 0
    converter.enqueue([f["id"]])
    job = db.one("SELECT * FROM jobs")
    converter.state["encoders_available"] = ["libx265"]
    converter.process(job, config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done", job
    from nativarr import probe
    out = probe.probe(str(movies / "Big (2019)" / "Big (2019).mp4"))
    assert out["video"][0]["codec"] == "hevc"
    assert len(out["audio"]) == 1 and len(out["subtitles"]) == 1
    assert not list((env / "cache").glob("*"))  # temp file cleaned up


def test_schedule_window():
    from datetime import datetime
    from nativarr import config, converter
    s = config.Settings(schedule_enabled=True, schedule_start="23:00", schedule_end="06:00")
    assert converter.in_window(s, datetime(2026, 1, 1, 2, 0))
    assert not converter.in_window(s, datetime(2026, 1, 1, 12, 0))
    s2 = config.Settings(schedule_enabled=True, schedule_start="01:00", schedule_end="07:00")
    assert converter.in_window(s2, datetime(2026, 1, 1, 3, 0))
    assert not converter.in_window(s2, datetime(2026, 1, 1, 8, 0))


def test_stopping_while_listing_keeps_known_files(env, monkeypatch):
    from nativarr import db, scanner
    setup_library(env, {"A (2001)/A (2001).mkv": {}, "B (2002)/B (2002).mkv": {}})
    scanner.run_scan()
    assert db.one("SELECT COUNT(*) n FROM files")["n"] == 2

    def stopped(*a, **k):
        raise scanner.ScanStopped()
    monkeypatch.setattr(scanner, "walk_library", stopped)
    scanner.run_scan()
    assert db.one("SELECT COUNT(*) n FROM files")["n"] == 2  # an incomplete listing must not delete anything
    assert scanner.state["last_result"]["stopped"] and not scanner.state["running"]


def test_repair_rebuilds_headers(env):
    from nativarr import config, converter, db, headers, scanner
    movies, s = setup_library(env, {"Goblet (2005)/Goblet (2005).mkv": {
        "vcodec": "libx265", "size": "640x272", "subs": "srt",
        "extra": ["-x265-params", "log-level=error:aud=1:repeat-headers=1"]}})
    config.save(s.model_copy(update={"schedule_enabled": True, "schedule_start": "00:00", "schedule_end": "00:01"}))
    scanner.run_scan()
    path = str(movies / "Goblet (2005)" / "Goblet (2005).mkv")
    assert 35 in headers.deep_check(path, frames=10)["nal_types"]
    fid = db.one("SELECT id FROM files")["id"]
    converter.enqueue([fid], "repair")
    job = db.one("SELECT * FROM jobs")
    assert converter._blocked(config.load(), job) is None  # repairs ignore the convert schedule
    converter.process(job, config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done", job
    h = headers.deep_check(path, frames=10)
    assert 35 not in h["nal_types"]
    from nativarr import probe
    out = probe.probe(path)
    assert len(out["audio"]) == 1 and len(out["subtitles"]) == 1


def test_progress_updates_while_converting(env, monkeypatch):
    from nativarr import config, converter, db, scanner
    movies, s = setup_library(env, {"Long (2019)/Long (2019).mkv": {"seconds": 12, "size": "640x360"}})
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    converter.enqueue([f["id"]])
    job = db.one("SELECT * FROM jobs")
    converter.state["encoders_available"] = ["libx265"]
    monkeypatch.setattr(converter, "PROGRESS_EVERY", 0)
    seen = []
    real = db.execute

    def spy(sql, params=()):
        if sql.startswith("UPDATE jobs SET progress=?, message=?"):
            seen.append(params[0])
        return real(sql, params)
    monkeypatch.setattr(converter.db, "execute", spy)
    converter.process(job, config.load())
    assert db.one("SELECT status FROM jobs")["status"] == "done"
    middle = [p for p in seen if 1 < p < 99]
    assert middle, f"progress never moved between 1% and 99%: {seen}"
    assert seen == sorted(seen)  # only goes up


def test_pause_and_resume(env, monkeypatch):
    import threading
    import time
    from nativarr import config, converter, db, scanner
    setup_library(env, {"Pause (2019)/Pause (2019).mkv": {"seconds": 20, "size": "640x360"}})
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    job = db.one("SELECT * FROM jobs")
    converter.state["encoders_available"] = ["libx265"]
    t = threading.Thread(target=converter.process, args=(job, config.load()))
    t.start()
    time.sleep(1.5)
    converter.set_paused(True)
    time.sleep(1.5)
    msg = db.one("SELECT message FROM jobs")["message"] or ""
    assert msg.startswith("Paused by you"), msg
    p1 = db.one("SELECT progress FROM jobs")["progress"]
    time.sleep(1.5)
    assert db.one("SELECT progress FROM jobs")["progress"] == p1  # frozen while paused
    converter.set_paused(False)
    t.join(120)
    assert db.one("SELECT status FROM jobs")["status"] == "done"


def test_conversion_never_comes_out_bigger(env, tmp_path):
    """A noisy, efficiently compressed source at a very high quality setting would grow without the cap."""
    import subprocess
    from conftest import FFMPEG
    from nativarr import config, converter, db, scanner
    movies = env / "media" / "Movies"
    src = movies / "Noisy (2010)" / "Noisy (2010).mkv"
    src.parent.mkdir(parents=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=6",
                    "-vf", "noise=alls=40:allf=t", "-c:v", "libx264", "-b:v", "1500k", "-an", str(src)], check=True)
    # Pure noise can't be squeezed without visible loss, so the quality check (tested separately) would
    # rightly refuse this; here only the size cap is under test.
    config.save(config.Settings(libraries=[config.Library(path=str(movies))], min_file_size_mb=0, quality=10,
                                encoder="libx265", schedule_enabled=False, min_savings_percent=0,
                                quality_check="off"))
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    converter.enqueue([f["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done", job
    assert job["new_size"] < job["old_size"]


def test_quality_check_keeps_original_when_quality_drops(env):
    from nativarr import config, converter, db, probe, scanner
    movies, s = setup_library(env, {"Q (2020)/Q (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "keep", "quality_min": 99, "quality": 51}))  # can't pass
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    converter.enqueue([f["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    job = db.one("SELECT * FROM jobs")
    # Found on the short clips, before the full encode, after trying better quality settings.
    assert job["status"] == "skipped" and "didn't reach the minimum" in job["message"], job
    assert "tried 51, 49, 47, 45" in job["message"] and ("SSIM" in job["quality"] or "VMAF" in job["quality"]), job
    assert probe.probe(f["path"])["video"][0]["codec"] == "h264"           # original untouched
    assert not [p for p in os.listdir(os.path.dirname(f["path"])) if p.startswith(".nativarr")]
    assert not os.listdir(config.CACHE_DIR) or not [p for p in os.listdir(config.CACHE_DIR) if "clips" in p]
    # Convert anyway: queued again without the picture check, and it goes through.
    from fastapi.testclient import TestClient
    from nativarr import main
    c = TestClient(main.app)
    assert c.post(f"/api/jobs/{job['id']}/convert-anyway").json() == {"added": 1}
    again = db.one("SELECT * FROM jobs WHERE status='queued'")
    assert again["force"] == 1
    converter.process(again, config.load())
    done = db.one("SELECT * FROM jobs WHERE id=?", (again["id"],))
    assert done["status"] == "done", done
    text = " | ".join(e["text"] for e in c.get(f"/api/jobs/{again['id']}/events").json())
    assert "without the picture check" in text and "short clips" not in text, text
    assert probe.probe(done["path"])["video"][0]["codec"] == "hevc"


def test_clip_test_raises_quality_until_it_passes(env, monkeypatch):
    """ab-av1 style: a clip that falls short is tried again at a better setting; the full encode uses it."""
    from nativarr import cliptest, config, converter, db, scanner
    movies, s = setup_library(env, {"S (2020)/S (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "keep", "quality": 26}))
    real = cliptest.score
    def fake(ffmpeg, encoded, reference, info, workdir, name, floor):
        r = real(ffmpeg, encoded, reference, info, workdir, name, floor)
        q = int(name.split("-q")[-1])
        return {**r, "method": "vmaf", "score": 90.0 if q <= 22 else 70.0, "passed": q <= 22}
    monkeypatch.setattr(cliptest, "score", fake)
    used = []
    real_build = converter.build_commands
    monkeypatch.setattr(converter, "build_commands",
                        lambda src, dst, enc, st, info, fix=False, tune=None, vf=None, **k: used.append(st.quality) or real_build(src, dst, enc, st, info, fix, tune, vf, **k))
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done" and job["clip_checked"] == 1, job
    assert used == [26, 24, 22, 22], used               # clips at 26, 24, 22; then the full file at 22
    assert job["quality"].startswith("Clips passed at quality 22: VMAF 90.0") and "tried 26, 24, 22" in job["quality"]
    events = db.rows("SELECT level, text FROM job_events WHERE job_id=?", (job["id"],))
    assert any(e["level"] == "detail" and e["text"].startswith("Clip test details") for e in events), events
    assert any("so trying quality 24" in e["text"] for e in events)
    assert any("checked on short clips before the encode" in e["text"] for e in events)


def test_clips_are_cut_in_one_pass_without_a_seek_index(tmp_path, monkeypatch):
    """Moby Dick: no seek index, so each seek read the file from the start over the network and timed out.
    After one slow seek, the remaining clips come from a single pass through the file."""
    import subprocess
    from nativarr import cliptest, converter
    src = tmp_path / "noindex.mkv"
    ff = converter.FFMPEG
    # Written to a pipe, the MKV has no cues (seek index), like many older rips.
    with open(src, "wb") as out:
        subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=60",
                        "-c:v", "libx264", "-g", "24", "-f", "matroska", "-"], stdout=out, check=True)
    wanted = cliptest.points(60.0)
    real = cliptest.cut
    calls = []

    def slow_after_first(*a, **k):
        calls.append(a[2])
        if len(calls) > 1:
            raise cliptest._TimedOut()
        return real(*a, **k)
    monkeypatch.setattr(cliptest, "cut", slow_after_first)
    notes = []
    paths = cliptest.cut_all(ff, str(src), wanted, str(tmp_path / "clips"), note=notes.append)
    assert len(paths) == 3 and all(os.path.getsize(p) > 1000 for p in paths)
    assert any("no seek index" in n for n in notes), notes
    for p, (start, length) in zip(paths, wanted):
        out = subprocess.run([ff, "-v", "error", "-i", p, "-map", "0:v:0", "-f", "null", "-", "-progress", "pipe:1"],
                             capture_output=True, text=True).stdout
        frames = int([ln for ln in out.splitlines() if ln.startswith("frame=")][-1].split("=")[1])
        assert abs(frames - length * 24) <= 26, (p, frames)  # within a keyframe interval of 8 s
    assert sorted(os.listdir(tmp_path / "clips")) == ["clip0.mkv", "clip1.mkv", "clip2.mkv"]  # no pieces left


def test_failed_whole_file_check_keeps_the_encode_for_review(env, monkeypatch):
    """When the whole file is compared (the clip test couldn't run) and fails, the encode is kept, hidden."""
    from fastapi.testclient import TestClient
    from nativarr import config, converter, db, main, probe, quality, scanner
    movies, s = setup_library(env, {"K (2020)/K (2020).mkv": {"seconds": 3, "size": "640x360"},
                                    "L (2020)/L (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "keep"}))
    monkeypatch.setattr(converter, "clip_test_here", lambda *a: None)
    monkeypatch.setattr(quality, "compare", lambda *a, **k: {
        "method": "vmaf", "score": 60.0, "worst": 40.0, "label": "VMAF 60.0", "samples": 3, "each": [40.0],
        "offsets": [0], "drifts": [0], "picture": None, "detail": "samples 40.0", "report": "", "fps": 24,
        "pictures": {}, "diagnostics": [{"at": 1.0, "score": 40.0, "nearby": {0: 0.99, 1: 0.8},
                                         "spread": {"under": 30, "frames": 36, "min_at": 12,
                                                    "under_first_half": 30, "under_second_half": 0}}]})
    scanner.run_scan()
    c = TestClient(main.app)
    converter.state["encoders_available"] = ["libx265"]
    jobs = {}
    for name in ("K", "L"):
        f = db.one("SELECT * FROM files WHERE path LIKE ?", (f"%/{name} (2020).mkv",))
        converter.enqueue([f["id"]])
        converter.process(db.one("SELECT * FROM jobs WHERE status='queued'"), config.load())
        jobs[name] = (f, db.one("SELECT * FROM jobs WHERE file_id=?", (f["id"],)))
    for f, j in jobs.values():
        assert j["status"] == "skipped" and j["review_path"] and os.path.exists(j["review_path"]), j
        assert os.path.basename(j["review_path"]).startswith(".nativarr-review-job")
        assert probe.probe(f["path"])["video"][0]["codec"] == "h264"
    assert db.one("SELECT COUNT(*) AS n FROM files WHERE path LIKE '%nativarr-review%'")["n"] == 0  # hidden from scans
    scanner.run_scan()
    assert db.one("SELECT COUNT(*) AS n FROM files WHERE path LIKE '%nativarr-review%'")["n"] == 0
    # Both are on the Review page; the frames lined up, so it's not called a false alarm.
    items = TestClient(main.app).get("/api/review").json()
    assert len(items) == 2 and all(i["kind"] == "kept" and not i["verdict"]["false_alarm"] for i in items), items
    assert "may have changed" in items[0]["verdict"]["headline"] and items[0]["samples"][0]["grade"]["label"] == "Poor"
    # Use it anyway: swapped in (in the background), with the other checks but no picture comparison.
    f, j = jobs["K"]
    assert c.post(f"/api/jobs/{j['id']}/use-kept").json() == {"ok": True}
    import time
    for _ in range(100):
        if db.one("SELECT status FROM jobs WHERE id=?", (j["id"],))["status"] != "running":
            break
        time.sleep(0.1)
    k = db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
    assert k["status"] == "done" and not k["review_path"], k
    assert probe.probe(db.one("SELECT path FROM files WHERE id=?", (f["id"],))["path"])["video"][0]["codec"] == "hevc"
    assert not os.path.exists(j["review_path"])
    # Discard: the kept file goes, the original stays.
    f, j = jobs["L"]
    assert c.post(f"/api/jobs/{j['id']}/discard-kept").json() == {"ok": True}
    assert not os.path.exists(j["review_path"]) and probe.probe(f["path"])["video"][0]["codec"] == "h264"
    assert c.post(f"/api/jobs/{j['id']}/use-kept").status_code == 409
    assert c.get("/api/review").json() == []


def test_quality_check_reports_score(env):
    from nativarr import config, converter, db, scanner
    movies, s = setup_library(env, {"R (2020)/R (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "report", "quality_min": 99}))
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    job = db.one("SELECT * FROM jobs")
    assert job["status"] == "done" and job["quality"], job


def test_bulk_undo_and_counts(env):
    from fastapi.testclient import TestClient
    from nativarr import db, main, renamer, scanner
    movies, _ = setup_library(env, {"Inception.2010.1080p/inception.mkv": {},
                                    "Arrival.2016.2160p/arrival.mkv": {}})
    scanner.run_scan()
    renamer.build_preview()
    ids = [r["id"] for r in db.rows("SELECT id FROM renames WHERE status='pending'")]
    assert len(ids) == 2 and renamer.apply(ids)["renamed"] == 2
    c = TestClient(main.app)
    assert c.get("/api/renames/counts").json() == {"applied": 2}
    assert len(c.get("/api/renames?status=applied&q=Arrival").json()) == 1
    assert {r["group"] for r in c.get("/api/renames?status=applied").json()} == {"Inception (2010)", "Arrival (2016)"}
    r = c.post("/api/renames/undo", json={"ids": ids}).json()
    assert r["undone"] == 2 and not r["errors"]
    assert (movies / "Inception.2010.1080p" / "inception.mkv").exists()
    assert (movies / "Arrival.2016.2160p" / "arrival.mkv").exists()
    assert c.get("/api/renames/counts").json() == {"undone": 2}


def test_quality_check_realigns_samples(tmp_path, monkeypatch):
    """A perfect encode whose timestamps land one frame off must not be judged damaged."""
    import subprocess
    from nativarr import converter, probe, quality
    ref, shifted = tmp_path / "ref.mkv", tmp_path / "shifted.mkv"
    ff = converter.FFMPEG
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=40",
                    "-c:v", "libx264", "-crf", "18", str(ref)], check=True)
    # 37 frames (about 1.5 s) apart, like a VC-1 file whose timestamps send the jump to the wrong moment.
    subprocess.run([ff, "-v", "error", "-i", str(ref), "-vf", "trim=start_frame=37,setpts=PTS-STARTPTS",
                    "-c:v", "libx264", "-crf", "16", str(shifted)], check=True)
    pic = tmp_path / "pic.jpg"
    q = quality.compare(ff, str(ref), str(shifted), probe.probe(str(ref)), str(pic))
    good = 90 if q["method"] == "vmaf" else 0.98
    assert q["worst"] > good and q["offsets"] == [37, 37, 37], q
    assert q["drifts"] == [0, 0, 0] and q["picture"] == str(pic) and pic.stat().st_size > 1000
    # The details report: one line per sample, with the nearby-frame check and per-frame spread.
    lines = q["report"].splitlines()
    assert lines[0].startswith("Quality details") and len(lines) == 4, q["report"]
    assert all("nearby frames SSIM [-2:" in x and "per frame: lowest" in x and "0 of " in x for x in lines[1:]), q["report"]
    # Failing (an impossible bar): a picture of every sample, for the Review page.
    monkeypatch.setattr(quality, "ssim_floor", lambda floor: 1.01)
    q2 = quality.compare(ff, str(ref), str(shifted), probe.probe(str(ref)), None, floor=101,
                         sample_pictures=str(tmp_path / "s{n}.jpg"))
    assert sorted(q2["pictures"]) == [0, 1, 2] and all(os.path.getsize(p) > 1000 for p in q2["pictures"].values())
    assert all(d["chosen"] == d["expected"] + 37 and d["spread"]["frames"] > 20 for d in q["diagnostics"]), q["diagnostics"]


def test_refine_fixes_a_match_that_is_one_frame_off(tmp_path):
    """Moby Dick: the thumbnails matched one frame late in a moving sea scene and VMAF fell to 34."""
    import subprocess
    from nativarr import converter, quality
    ref, enc = tmp_path / "ref.mkv", tmp_path / "enc.mkv"
    ff = converter.FFMPEG
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=12",
                    "-c:v", "libx264", "-crf", "16", str(ref)], check=True)
    subprocess.run([ff, "-v", "error", "-i", str(ref), "-c:v", "libx264", "-crf", "20", str(enc)], check=True)
    # Sample at 6 s, original window from 1 s: the right answer is 120 frames in. Start from a wrong guess.
    for wrong in (119, 121, 122):
        assert quality.refine(ff, str(ref), str(enc), 6.0, 4.0, 1.0, 10.0, wrong) == 120


@pytest.mark.skipif(not os.environ.get("NATIVARR_QUALITY_FFMPEG"), reason="only in the Docker image")
def test_image_quality_check_uses_vmaf(tmp_path):
    import subprocess
    from nativarr import converter, probe, quality
    ref, enc = tmp_path / "ref.mkv", tmp_path / "enc.mkv"
    subprocess.run([converter.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=8",
                    "-c:v", "libx264", "-crf", "16", str(ref)], check=True)
    subprocess.run([converter.FFMPEG, "-v", "error", "-i", str(ref), "-c:v", "libx265", "-crf", "20",
                    "-x265-params", "log-level=error", str(enc)], check=True)
    q = quality.compare(converter.FFMPEG, str(ref), str(enc), probe.probe(str(ref)))
    assert q["method"] == "vmaf" and q["label"].startswith("VMAF") and q["worst"] > 85, q
    assert all(d["spread"].get("frames", 0) > 5 for d in q["diagnostics"]), q["diagnostics"]  # per-frame VMAF log


MOBY = """Quality details (VMAF, frames under 85.0 count as low): original vc1 1920x1080 23.976 fps, flagged progressive, original deinterlaced for the comparison
Sample 1 at 0:37:19: score 97.5; picture match frame 120 (timestamps said 120, difference 8.53), nearby frames SSIM [-2: 0.7774, -1: 0.8746, +0: 0.9914, +1: 0.8731, +2: 0.7733], used 120, drift +0, 144 frames vs 384 in the window; per frame: lowest 89.7 at frame 0, 10th percentile 95.2, median 97.5, 0 of 72 low (0 in the first half, 0 in the second)
Sample 2 at 1:33:19: score 93.2; picture match frame 120 (timestamps said 120, difference 7.51), nearby frames SSIM [-2: 0.7551, -1: 0.8439, +0: 0.9913, +1: 0.8479, +2: 0.7871], used 120, drift +0, 144 frames vs 384 in the window; per frame: lowest 80.5 at frame 28, 10th percentile 85.0, median 94.0, 8 of 72 low (3 in the first half, 5 in the second)
Sample 3 at 2:29:18: score 41.5; picture match frame 121 (timestamps said 120, difference 8.94), nearby frames SSIM [-2: 0.5676, -1: 0.6708, +0: 0.7657, +1: 0.8054, +2: 0.5903], used 122, drift -1, 144 frames vs 384 in the window; per frame: lowest 0.0 at frame 68, 10th percentile 1.3, median 15.5, 56 of 72 low (29 in the first half, 27 in the second); picture shows frame 68"""


def test_review_page_reads_older_results_and_spots_the_false_alarm(env):
    """Moby Dick's real 0.8.5 report: graded, and recognised as frames that didn't line up."""
    from fastapi.testclient import TestClient
    from nativarr import config, converter, db, main, review, scanner
    movies, s = setup_library(env, {"MOBY DICK (2011)/MOBY DICK (2011) - S01E01-02.mkv": {"seconds": 2}})
    scanner.run_scan()
    f = db.one("SELECT * FROM files")
    kept = os.path.join(os.path.dirname(f["path"]), ".nativarr-review-job1.mkv")
    with open(kept, "wb") as fh:
        fh.write(bytes(range(256)) * 400)
    jid = db.execute("INSERT INTO jobs (file_id, path, status, old_size, new_size, created_at, finished_at, kind, "
                     "message, review_path) VALUES (?,?, 'skipped', 45500000000, 17700000000, ?, ?, 'convert', ?, ?)",
                     (f["id"], f["path"], db.now(), db.now(),
                      "Picture quality dropped too much (VMAF 42 in the worst sample; samples 97.5, 93.2, 41.5), "
                      "so the original was kept", kept))
    converter.event(jid, MOBY, "detail")
    c = TestClient(main.app)
    assert c.get("/api/status").json()["review"] == 1
    [it] = c.get("/api/review").json()
    assert it["kind"] == "kept" and it["verdict"]["false_alarm"], it["verdict"]
    assert "couldn't line up the frames" in it["verdict"]["headline"] and "0.81" in it["verdict"]["text"]
    assert [s["grade"]["label"] for s in it["samples"]] == ["Excellent", "Excellent", "Poor"]
    assert it["samples"][2]["picture_url"] == f"/api/jobs/{jid}/compare.jpg"          # the old single picture
    assert abs(it["watch_at"] - (2 * 3600 + 29 * 60 + 18 + 68 / 23.976 - 10)) < 0.5
    # Watch in VLC: a playlist with the kept file then the original, from the flagged moment.
    r = c.get(f"/api/review/{jid}/vlc.xspf")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and ".xspf" in r.headers["content-disposition"]
    assert f"/api/review/{jid}/kept.mkv</location>" in r.text and f"/api/review/{jid}/original</location>" in r.text
    assert "start-time=8950" in r.text and r.text.index("kept.mkv") < r.text.index("/original<")
    # Streaming with ranges, so VLC can start in the middle.
    whole = open(kept, "rb").read()
    r = c.get(f"/api/review/{jid}/kept.mkv", headers={"Range": "bytes=1000-1999"})
    assert r.status_code == 206 and r.content == whole[1000:2000]
    assert r.headers["content-range"] == f"bytes 1000-1999/{len(whole)}"
    r = c.get(f"/api/review/{jid}/kept.mkv", headers={"Range": "bytes=-100"})
    assert r.status_code == 206 and r.content == whole[-100:]
    assert c.get(f"/api/review/{jid}/kept.mkv").content == whole
    assert c.get(f"/api/review/{jid}/kept.mkv", headers={"Range": f"bytes={len(whole) + 5}-"}).status_code == 416
    assert c.get(f"/api/review/{jid}/original", headers={"Range": "bytes=0-99"}).status_code == 206
    # Discard: off the page, the original stays.
    assert c.post(f"/api/jobs/{jid}/discard-kept").json() == {"ok": True}
    assert c.get("/api/review").json() == [] and c.get("/api/status").json()["review"] == 0
    assert not os.path.exists(kept) and os.path.exists(f["path"])


def test_review_page_for_clip_failures(env):
    """A clip test that couldn't pass: graded clips with pictures; Keep the original takes it off the page."""
    from fastapi.testclient import TestClient
    from nativarr import config, converter, db, main, scanner
    movies, s = setup_library(env, {"C (2020)/C (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "keep", "quality_min": 99, "quality": 51}))
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["libx265"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    c = TestClient(main.app)
    [it] = c.get("/api/review").json()
    assert it["kind"] == "clips" and not it["verdict"]["false_alarm"], it
    assert "test clips didn't pass" in it["verdict"]["headline"] and "reliable" in it["verdict"]["text"]
    [clip] = it["samples"]
    assert clip["tries"] and [t[0] for t in clip["tries"]] == [51, 49, 47, 45]
    assert clip["picture_url"] and c.get(clip["picture_url"]).headers["content-type"] == "image/jpeg"
    r = c.get(f"/api/review/{it['job_id']}/vlc.xspf")
    assert "kept.mkv" not in r.text and "/original</location>" in r.text   # only the original to watch
    assert c.post(f"/api/review/{it['job_id']}/dismiss").json() == {"ok": True}
    assert c.get("/api/review").json() == []


def test_clip_test_lines_up_a_clip_that_is_a_frame_off(tmp_path):
    """It's Spring Training, Charlie Brown! on the NAS: the encode was one frame off from its reference (the
    hardware decoder treated the clip's first frame differently), so in a cartoon drawn on twos every new
    drawing was compared with the one before: scattered zeros, VMAF 73-79. Clips are lined up first now."""
    import subprocess
    from nativarr import cliptest, converter, probe
    clip, enc = tmp_path / "clip.mkv", tmp_path / "enc.mkv"
    ff = converter.FFMPEG
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=12:duration=8", "-vf", "fps=24",
                    "-c:v", "libx264", "-crf", "14", str(clip)], check=True)          # each drawing held 2 frames
    subprocess.run([ff, "-v", "error", "-i", str(clip), "-vf",
                    "trim=start_frame=1,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop=1",
                    "-c:v", "libx264", "-crf", "22", str(enc)], check=True)          # same length, one frame late
    r = cliptest.score(ff, str(enc), str(clip), probe.probe(str(clip)), str(tmp_path), "t", 85)
    assert r["offset"] == 1 and r["frames"][0] == r["frames"][1], r
    assert r["nearby"][1] > r["nearby"][0] + 0.03, r["nearby"]
    assert r["passed"] and r["spread"]["min"] > (85 if r["method"] == "vmaf" else 0.95), r



def test_nas_size_target_encoder_raises_the_target_when_clips_fall_short(env, monkeypatch):
    """VAAPI on the DS918+ works to a size target, so 'a better quality number' changed nothing and the clip
    test gave up after one try. Each step now gives it a quarter more bits."""
    from nativarr import cliptest, config, converter, db, scanner
    movies, s = setup_library(env, {"V (2020)/V (2020).mkv": {"seconds": 3, "size": "640x360"}})
    config.save(s.model_copy(update={"quality_check": "keep"}))
    scales = []
    real_build = converter.build_commands

    def fake_build(src, dst, enc, st, info, fix=False, tune=None, vf=None, video_only=False, budget_scale=1.0):
        scales.append(round(budget_scale, 4))
        return real_build(src, dst, "libx265", st, info, fix, tune, vf, video_only)  # encode in software here
    monkeypatch.setattr(converter, "build_commands", fake_build)
    monkeypatch.setattr(converter, "size_budget", lambda info, fix=False: {"target": 2_000_000, "maxrate": 3_000_000,
                                                                          "bufsize": 4_000_000})
    real_score = cliptest.score

    def fake_score(*a, **k):  # passes once the target has been raised twice
        r = real_score(*a, **k)
        ok = scales[-1] >= 1.5
        return {**r, "method": "vmaf", "score": 90.0 if ok else 70.0, "passed": ok}
    monkeypatch.setattr(cliptest, "score", fake_score)
    scanner.run_scan()
    converter.enqueue([db.one("SELECT id FROM files")["id"]])
    converter.state["encoders_available"] = ["hevc_vaapi"]
    converter.process(db.one("SELECT * FROM jobs"), config.load())
    j = db.one("SELECT * FROM jobs")
    assert j["status"] == "done", j
    assert scales == [1.0, 1.25, 1.5625, 1.5625], scales          # clips at 100%, 125%, 156%; full file at 156%
    ev = " | ".join(e["text"] for e in db.rows("SELECT text FROM job_events WHERE job_id=?", (j["id"],)))
    assert "so trying 125% of the size target" in ev and "Clips passed at 156% of the size target" in ev, ev
