import io

from PIL import Image

from conftest import HAS_FFMPEG, make_video
import pytest

from nativarr import config, db, posters

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def jpeg(path, size=(1000, 1500), color=(200, 50, 50)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")
    return path


def add_file(path, library, kind):
    return db.execute("INSERT INTO files (path, library, kind, size, mtime) VALUES (?,?,?,0,0)",
                      (str(path), str(library), kind))


def test_local_movie_poster_is_resized_and_cached(env):
    movies = env / "media" / "Movies"
    video = make_video(movies / "Heat (1995)" / "Heat (1995).mkv")
    jpeg(movies / "Heat (1995)" / "poster.jpg", size=(1000, 1400))  # not exactly 2:3; gets cropped
    fid = add_file(video, movies, "movies")
    data = posters.get(fid)
    img = Image.open(io.BytesIO(data))
    assert img.size == (posters.WIDTH, posters.HEIGHT)
    assert len(list((env / "config" / "posters").glob("*.jpg"))) == 1
    assert posters.get(fid) == data  # served from cache


def test_tv_uses_show_poster(env):
    tv = env / "media" / "TV"
    video = make_video(tv / "Show" / "Season 01" / "Show - s01e01.mkv")
    jpeg(tv / "Show" / "poster.jpg", color=(10, 200, 10))
    jpeg(tv / "Show" / "Season 01" / "folder.jpg", color=(10, 10, 200))
    found = posters.find_local(str(video), str(tv), "tv")
    assert found.endswith("Show/poster.jpg")


def test_no_poster(env):
    movies = env / "media" / "Movies"
    video = make_video(movies / "Plain (2000)" / "Plain (2000).mkv")
    assert posters.get(add_file(video, movies, "movies")) is None


def test_plex_poster(env, monkeypatch):
    from nativarr import plex
    movies = env / "media" / "Movies"
    video = make_video(movies / "BR (2017)" / "BR (2017).mkv")
    fid = add_file(video, movies, "movies")
    config.save(config.Settings(plex_url="http://plex:32400", plex_token="t"))
    monkeypatch.setattr(plex, "metadata_by_path", lambda **kw: {str(video): {"thumb": "/library/metadata/5/thumb/1"}})
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), (1, 2, 3)).save(buf, "PNG")
    calls = []
    monkeypatch.setattr(plex, "fetch_image", lambda p, w=0, h=0: calls.append((p, w, h)) or buf.getvalue())
    assert Image.open(io.BytesIO(posters.get(fid))).size == (120, 180)
    assert calls == [("/library/metadata/5/thumb/1", 240, 360)]   # asks Plex for a small copy


def test_poster_while_plex_list_loads(env, monkeypatch):
    """Posters never wait for Plex's file list: the page is told to try again shortly instead."""
    from fastapi.testclient import TestClient
    from nativarr import main, plex
    movies = env / "media" / "Movies"
    video = make_video(movies / "Wait (2001)" / "Wait (2001).mkv")
    fid = add_file(video, movies, "movies")
    config.save(config.Settings(plex_url="http://plex:32400", plex_token="t"))
    plex.clear_cache()
    started = []
    monkeypatch.setattr(plex, "refresh_metadata_soon", lambda: started.append(1))
    c = TestClient(main.app)
    r = c.get(f"/api/poster/{fid}")
    assert r.status_code == 503 and r.headers["retry-after"] == "3" and started   # loading in the background
    # Once the list exists (even if stale), answers come right away; no artwork -> transparent pixel.
    plex._cache.update(map={"/elsewhere.mkv": {}}, at=0.0)
    r = c.get(f"/api/poster/{fid}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif"


def test_small_copy_from_plex_with_fallback(env, monkeypatch):
    from nativarr import plex
    got = []

    def fake(path, **params):
        got.append((path, params))
        if params:
            raise plex.PlexError("Plex returned 400")
        return b"original"
    monkeypatch.setattr(plex, "_fetch", fake)
    assert plex.fetch_image("/library/metadata/5/thumb/1", 240, 360) == b"original"
    assert got[0][0] == "/photo/:/transcode" and got[0][1]["url"] == "/library/metadata/5/thumb/1"
    assert got[1] == ("/library/metadata/5/thumb/1", {})
