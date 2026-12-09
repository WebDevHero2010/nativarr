import io

from PIL import Image

from conftest import HAS_FFMPEG, make_video
import pytest

from directarr import config, db, posters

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
    from directarr import plex
    movies = env / "media" / "Movies"
    video = make_video(movies / "BR (2017)" / "BR (2017).mkv")
    fid = add_file(video, movies, "movies")
    config.save(config.Settings(plex_url="http://plex:32400", plex_token="t"))
    monkeypatch.setattr(plex, "metadata_by_path", lambda: {str(video): {"thumb": "/library/metadata/5/thumb/1"}})
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), (1, 2, 3)).save(buf, "PNG")
    calls = []
    monkeypatch.setattr(plex, "fetch_image", lambda p: calls.append(p) or buf.getvalue())
    assert Image.open(io.BytesIO(posters.get(fid))).size == (120, 180)
    assert calls == ["/library/metadata/5/thumb/1"]
