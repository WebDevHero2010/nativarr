"""0.9.8: Play in VLC for any file, Compare with the original (from the backup folder), and the field check's
numbers in the timeline."""
from fastapi.testclient import TestClient


def _file(env, db, name="Heat (1995)"):
    folder = env / "media" / "Movies" / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.mkv"
    path.write_bytes(b"x" * 5000)
    fid = db.execute("INSERT INTO files(path, library, kind, size, mtime) VALUES (?, 'Movies', 'movie', 5000, 0)",
                     (str(path),))
    return fid, path


def test_play_any_file_in_vlc(env):
    from nativarr import db, main
    db.init()
    fid, path = _file(env, db)
    c = TestClient(main.app)
    r = c.get(f"/api/files/{fid}/vlc.xspf")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert f"/api/files/{fid}/stream</location>" in r.text and "<title>Heat (1995)</title>" in r.text
    part = c.get(f"/api/files/{fid}/stream", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and len(part.content) == 100
    assert c.get(f"/api/files/{fid}/vlc.xspf?compare=1").status_code == 404   # no backup yet
    assert c.get(f"/api/files/{fid}").json()["has_backup"] is False


def test_compare_with_the_backed_up_original(env):
    from nativarr import config, converter, db, main
    db.init()
    fid, path = _file(env, db)
    path.write_bytes(b"original" * 1000)
    jid = db.execute("INSERT INTO jobs(file_id, path, status) VALUES (?, ?, 'done')", (fid, str(path)))
    new = path.parent / ".nativarr-new.mkv"
    new.write_bytes(b"new")
    s = config.Settings(backup_dir=str(env / "media" / ".nativarr-backup"), backup_days=14)
    converter.replace_original(str(path), str(new), s, staged=True, jid=jid)
    assert db.one("SELECT backup_path FROM jobs WHERE id=?", (jid,))["backup_path"].endswith("Heat (1995).mkv")
    c = TestClient(main.app)
    assert c.get(f"/api/files/{fid}").json()["has_backup"] is True
    r = c.get(f"/api/files/{fid}/vlc.xspf?compare=1")
    assert r.status_code == 200 and "NEW (converted)" in r.text and f"/api/jobs/{jid}/backup" in r.text
    assert c.get(f"/api/jobs/{jid}/backup").content == b"original" * 1000
    assert c.get(f"/api/files/{fid}/stream").content == b"new"


def test_field_check_numbers_and_disagreement():
    from nativarr import telecine
    info = {"video": [{"fps": 29.97, "codec": "mpeg2video", "interlaced": False}]}
    r = {"telecined": False, "repeated": 0.0, "interlaced": 0.62, "interlaced_strict": 0.03, "frames": 450}
    n = telecine.note(r, info)
    assert "[field check: interlaced 62% usual / 3% strict, repeated fields 0%, 450 frames sampled]" in n
    # Someday You'll Find Her: HandBrake combed 96%, the strict check saw 3%.
    d = telecine.disagreement(r, info, (33527, 34863))
    assert d and "HandBrake found combing in 96%" in d and "only 3%" in d
    assert telecine.disagreement(r, info, (100, 34863)) is None                       # HandBrake agrees
    assert telecine.disagreement({**r, "interlaced_strict": 0.4}, info, (33527, 34863)) is None  # NAS would too
    assert telecine.disagreement(None, info, (33527, 34863)) is None
