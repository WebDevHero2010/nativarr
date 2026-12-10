import os

from nativarr import config, naming


def test_clean():
    assert naming.clean("Mission: Impossible") == "Mission - Impossible"
    assert naming.clean('What?  "Is" this*') == "What Is this"


def test_movie_from_plex_metadata():
    s = config.Settings()
    meta = {"kind": "movie", "title": "Blade Runner 2049", "year": 2017, "ids": {"tmdb": "335984"}}
    p = naming.target_path(meta, "/media/Movies", ".MKV", s)
    assert p == "/media/Movies/Blade Runner 2049 (2017) {tmdb-335984}/Blade Runner 2049 (2017).mkv"


def test_movie_without_ids_and_with_edition():
    s = config.Settings(include_ids_in_folders=False)
    meta = {"kind": "movie", "title": "Aliens", "year": 1986, "edition": "Director's Cut"}
    p = naming.target_path(meta, "/m", ".mkv", s)
    assert p == "/m/Aliens (1986)/Aliens (1986) {edition-Director's Cut}.mkv"


def test_episode_paths():
    s = config.Settings()
    meta = {"kind": "episode", "show": "The Office (US)", "year": 2005, "season": 2, "episode": 1,
            "episode_title": "The Dundies", "ids": {"tvdb": "73244"}}
    p = naming.target_path(meta, "/media/TV", ".mkv", s)
    assert p == os.path.join("/media/TV", "The Office (US) (2005) {tvdb-73244}", "Season 02",
                             "The Office (US) (2005) - s02e01 - The Dundies.mkv")


def test_multi_episode_and_specials():
    s = config.Settings(include_ids_in_folders=False)
    meta = {"kind": "episode", "show": "Show", "year": None, "season": 0, "episode": 3, "episode_end": 4,
            "episode_title": "Episode 3"}
    p = naming.target_path(meta, "/tv", ".mp4", s)
    assert p == "/tv/Show/Specials/Show - s00e03-e04.mp4"


def test_guess_from_filename():
    m = naming.from_filename("/media/Movies/Inception.2010.1080p.BluRay.x264-GRP/inception.mkv", "movies")
    assert m["title"] == "Inception" and m["year"] == 2010
    e = naming.from_filename("/media/TV/Breaking.Bad.S01E02.720p.mkv", "tv")
    assert e["show"] == "Breaking Bad" and e["season"] == 1 and e["episode"] == 2


def test_plex_path_mapping():
    s = config.Settings(path_mappings=[config.PathMapping(plex="/volume1/video", local="/media")])
    assert config.map_plex_path("/volume1/video/Movies/a.mkv", s) == "/media/Movies/a.mkv"
    assert config.map_plex_path("/volume1/videos/a.mkv", s) == "/volume1/videos/a.mkv"


def test_upgrade_from_directarr(env, monkeypatch):
    """Databases and environment variables from the old Directarr name keep working."""
    import importlib
    import os
    from nativarr import config, db
    (config.CONFIG_DIR / "nativarr.db").unlink()
    for suffix in ("-wal", "-shm"):
        (config.CONFIG_DIR / f"nativarr.db{suffix}").unlink(missing_ok=True)
    import sqlite3
    con = sqlite3.connect(config.CONFIG_DIR / "directarr.db")
    con.execute("CREATE TABLE marker (x)")
    con.commit()
    con.close()
    db.init()
    assert (config.CONFIG_DIR / "nativarr.db").exists() and not (config.CONFIG_DIR / "directarr.db").exists()
    assert db.rows("SELECT name FROM sqlite_master WHERE name='marker'")

    monkeypatch.setenv("DIRECTARR_PASSWORD", "old")
    # Let monkeypatch remember that NATIVARR_PASSWORD was unset, so it's removed again after this test.
    monkeypatch.setenv("NATIVARR_PASSWORD", "placeholder")
    monkeypatch.delenv("NATIVARR_PASSWORD")
    import nativarr
    importlib.reload(nativarr)
    assert os.environ["NATIVARR_PASSWORD"] == "old"
