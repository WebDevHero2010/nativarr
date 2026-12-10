import json

from conftest import HAS_FFMPEG, make_video
import pytest

from nativarr import config, db, playback, plex, scanner

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def session(file, transcode=None, state="playing"):
    item = {"type": "movie", "ratingKey": "1", "Media": [{"Part": [{"file": file}]}],
            "Player": {"title": "SHIELD", "state": state}, "Session": {"id": "abc"}}
    if transcode:
        item["TranscodeSession"] = {"videoDecision": transcode[0], "audioDecision": transcode[1]}
    return {"Metadata": [item]}


def setup(env, monkeypatch, sessions):
    movies = env / "media" / "Movies"
    make_video(movies / "Azkaban (2004)" / "Azkaban (2004).mkv")
    config.save(config.Settings(libraries=[config.Library(path=str(movies))], plex_url="http://plex", plex_token="t",
                                path_mappings=[config.PathMapping(plex="/volume1/Plex/Movies", local=str(movies))]))
    scanner.run_scan()
    feed = iter(sessions)
    monkeypatch.setattr(plex, "_get", lambda path, s=None, **kw: next(feed))
    playback._seen.clear()
    return movies


def status():
    r = db.one("SELECT status, analysis, probe FROM files")
    return r["status"], json.loads(r["analysis"])["issues"], json.loads(r["probe"]).get("playback")


def test_transcode_is_flagged_then_cleared(env, monkeypatch):
    plex_file = "/volume1/Plex/Movies/Azkaban (2004)/Azkaban (2004).mkv"
    setup(env, monkeypatch, [session(plex_file, ("transcode", "transcode")),
                             session(plex_file, ("transcode", "transcode")),
                             {"Metadata": []},
                             session(plex_file)])
    assert status()[0] == "ok"
    assert playback.poll_once() == 1
    st, issues, pb = status()
    assert st == "transcode" and pb["player"] == "SHIELD"
    assert any("Plex transcoded the video on SHIELD" in i["message"] for i in issues)
    assert playback.poll_once() == 0  # same session, nothing new
    playback.poll_once()
    playback._seen.clear()
    assert playback.poll_once() == 1  # a later direct play clears the finding
    assert status()[0] == "ok"


def test_audio_only_and_buffering(env, monkeypatch):
    plex_file = "/volume1/Plex/Movies/Azkaban (2004)/Azkaban (2004).mkv"
    setup(env, monkeypatch, [session(plex_file, state="buffering"), session(plex_file, ("copy", "transcode"))])
    assert playback.poll_once() == 0  # buffering without a transcode yet: wait
    assert playback.poll_once() == 1
    assert status()[0] == "warning"


def test_playback_survives_rescan(env, monkeypatch):
    plex_file = "/volume1/Plex/Movies/Azkaban (2004)/Azkaban (2004).mkv"
    setup(env, monkeypatch, [session(plex_file, ("transcode", "copy"))])
    playback.poll_once()
    scanner.run_scan(full=True)
    assert status()[0] == "transcode"


def test_history(env, monkeypatch):
    from fastapi.testclient import TestClient
    from nativarr import main
    plex_file = "/volume1/Plex/Movies/Azkaban (2004)/Azkaban (2004).mkv"
    first = session(plex_file, ("transcode", "transcode"))
    first["Metadata"][0].update(title="Azkaban", year=2004, User={"title": "Marco"})
    setup(env, monkeypatch, [first, session(plex_file)])
    playback.poll_once()
    playback._seen.clear()
    playback.poll_once()
    c = TestClient(main.app)
    events = c.get("/api/playback").json()["events"]
    assert [e["video"] for e in events] == ["direct play", "transcode"]  # newest first
    assert events[1]["title"] == "Azkaban (2004)" and events[1]["user"] == "Marco"
    only = c.get("/api/playback?transcodes_only=true").json()["events"]
    assert len(only) == 1 and only[0]["current_status"] == "ok"


def test_next_movie_in_same_app_session_is_recorded(env, monkeypatch):
    movies = env / "media" / "Movies"
    make_video(movies / "Chamber (2002)" / "Chamber (2002).mkv")
    a = session("/volume1/Plex/Movies/Azkaban (2004)/Azkaban (2004).mkv", ("transcode", "transcode"))
    b = session("/volume1/Plex/Movies/Chamber (2002)/Chamber (2002).mkv", ("transcode", "transcode"))
    b["Metadata"][0]["ratingKey"] = "2"  # same Session id as the first movie, different item
    setup(env, monkeypatch, [a, b])
    assert playback.poll_once() == 1
    assert playback.poll_once() == 1
    assert db.one("SELECT COUNT(*) n FROM playback_events")["n"] == 2
