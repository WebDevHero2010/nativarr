"""Plex client against a fake Plex server."""
import httpx

from nativarr import config, plex

SECTIONS = {"MediaContainer": {"Directory": [
    {"key": "1", "type": "movie", "title": "Movies", "Location": [{"path": "/volume1/video/Movies"}]},
    {"key": "2", "type": "show", "title": "TV Shows", "Location": [{"path": "/volume1/video/TV"}]},
    {"key": "3", "type": "artist", "title": "Music", "Location": [{"path": "/volume1/music"}]},
]}}
MOVIES = {"MediaContainer": {"Metadata": [
    {"ratingKey": "101", "title": "Blade Runner 2049", "year": 2017, "Guid": [{"id": "tmdb://335984"}, {"id": "imdb://tt1856101"}],
     "Media": [{"Part": [{"file": "/volume1/video/Movies/br2049.mkv"}]}]},
]}}
SHOWS = {"MediaContainer": {"Metadata": [
    {"ratingKey": "50", "title": "Severance", "year": 2022, "Guid": [{"id": "tvdb://371980"}]},
]}}
EPISODES = {"MediaContainer": {"Metadata": [
    {"grandparentRatingKey": "50", "grandparentTitle": "Severance", "parentIndex": 1, "index": 1,
     "title": "Good News About Hell", "Media": [{"Part": [{"file": "/volume1/video/TV/sev/e1-2.mkv"}]}]},
    {"grandparentRatingKey": "50", "grandparentTitle": "Severance", "parentIndex": 1, "index": 2,
     "title": "Half Loop", "Media": [{"Part": [{"file": "/volume1/video/TV/sev/e1-2.mkv"}]}]},
]}}


ANALYZED: list[str] = []
REFRESHED: list[tuple[str, str]] = []


def handler(request: httpx.Request) -> httpx.Response:
    if request.headers.get("X-Plex-Token") != "secret":
        return httpx.Response(401)
    p, q = request.url.path, dict(request.url.params)
    if p == "/identity":
        return httpx.Response(200, json={"MediaContainer": {"version": "1.41.0", "machineIdentifier": "abc"}})
    if p == "/library/sections":
        return httpx.Response(200, json=SECTIONS)
    if p == "/library/sections/1/all":
        return httpx.Response(200, json=MOVIES)
    if p == "/library/sections/2/all":
        return httpx.Response(200, json=SHOWS if q.get("type") == "2" else EPISODES)
    if p == "/library/metadata/101/analyze" and request.method == "PUT":
        ANALYZED.append("101")
        return httpx.Response(200)
    if p == "/activities":
        return httpx.Response(200, json={"MediaContainer": {"size": 2, "Activity": [
            {"uuid": "a1", "type": "media.generate.credits", "title": "Detecting Credits",
             "subtitle": "Barakamon S01 E01", "progress": 42, "Context": {"librarySectionID": "2"}},
            {"uuid": "a2", "type": "something.new", "title": "Doing a new thing", "progress": 150}]}})
    if p.startswith("/library/sections/") and p.endswith("/refresh"):
        REFRESHED.append((p.split("/")[3], q.get("path", "")))
        return httpx.Response(200)
    if p == "/status/sessions":
        return httpx.Response(200, json={"MediaContainer": {"size": 1}})
    return httpx.Response(404)


def use_fake_plex(monkeypatch, token="secret"):
    real = httpx.Client
    monkeypatch.setattr(plex.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    s = config.Settings(plex_url="http://plex:32400", plex_token=token,
                        path_mappings=[config.PathMapping(plex="/volume1/video", local="/media")])
    config.save(s)
    plex.clear_cache()
    return s


def test_connection_and_sections(env, monkeypatch):
    use_fake_plex(monkeypatch)
    assert plex.test()["version"] == "1.41.0"
    secs = plex.sections()
    assert [s["type"] for s in secs] == ["movies", "tv"]
    assert plex.active_streams() == 1


def test_bad_token(env, monkeypatch):
    use_fake_plex(monkeypatch, token="wrong")
    try:
        plex.test()
        raise AssertionError("should fail")
    except plex.PlexError as e:
        assert "token" in str(e)


def test_metadata_by_path_with_mapping_and_multi_episode(env, monkeypatch):
    use_fake_plex(monkeypatch)
    m = plex.metadata_by_path()
    movie = m["/media/Movies/br2049.mkv"]
    assert movie["title"] == "Blade Runner 2049" and movie["ids"]["tmdb"] == "335984"
    ep = m["/media/TV/sev/e1-2.mkv"]
    assert ep["show"] == "Severance" and ep["episode"] == 1 and ep["episode_end"] == 2
    assert ep["episode_title"] == "Good News About Hell" and ep["ids"]["tvdb"] == "371980"

    from nativarr import naming
    p = naming.target_path(ep, "/media/TV", ".mkv")
    assert p == "/media/TV/Severance (2022) {tvdb-371980}/Season 01/Severance (2022) - s01e01-e02 - Good News About Hell.mkv"


def test_suggest_mapping():
    s = config.Settings()
    plex_paths = ["/volume1/Plex/Movies/A (2000)/A (2000).mkv", "/volume1/Plex/Movies/B (2001)/B (2001).mkv"]
    ours = ["/media/Movies/A (2000)/A (2000).mkv", "/media/Movies/B (2001)/B (2001).mkv"]
    sug = plex.suggest_mapping(plex_paths, ours, s)
    assert sug == {"plex": "/volume1/Plex", "local": "/media", "files": 2}


def test_paging(env, monkeypatch):
    calls = []

    def fake_get(path, s=None, timeout=30, **params):
        start = params["X-Plex-Container-Start"]
        calls.append(start)
        page = [{"n": i} for i in range(start, min(start + plex.PAGE_SIZE, 2500))]
        return {"Metadata": page, "totalSize": 2500}
    monkeypatch.setattr(plex, "_get", fake_get)
    items = plex._get_all("/x", config.Settings())
    assert len(items) == 2500 and calls == [0, 1000, 2000]


def test_match_report(env, monkeypatch):
    use_fake_plex(monkeypatch)
    rep = plex.match_report(["/media/Movies/br2049.mkv", "/media/Movies/other.mkv"], refresh=True)
    assert rep["matched"] == 1 and rep["our_files"] == 2 and rep["plex_files"] == 2


def test_reanalyze_asks_plex_to_reread_the_item(env, monkeypatch):
    use_fake_plex(monkeypatch)
    config.save(config.Settings(plex_url="http://plex:32400", plex_token="secret",
                                path_mappings=[config.PathMapping(plex="/volume1/video", local="/media")]))
    plex.clear_cache()
    ANALYZED.clear()
    assert plex.reanalyze_path("/media/Movies/br2049.mkv") is True
    assert ANALYZED == ["101"]
    assert plex.reanalyze_path("/media/Movies/unknown.mkv") is False


def _wait_for(results, n=1, timeout=5.0):
    import time
    end = time.time() + timeout
    while len(results) < n and time.time() < end:
        time.sleep(0.02)
    return results


def test_after_change_works_without_linked_library(env, monkeypatch):
    use_fake_plex(monkeypatch)
    monkeypatch.setattr(plex, "ANALYZE_DELAYS", (0, 0))
    ANALYZED.clear(); REFRESHED.clear()
    said = []
    plex.after_change("/media/Movies/br2049.mkv", "/media/Movies/br2049.mkv", None, said.append)
    _wait_for(said)
    _wait_for(ANALYZED, 2)
    assert REFRESHED == [("1", "/volume1/video/Movies")]   # Plex's own path for the folder
    assert ANALYZED == ["101", "101"]
    assert said == ["Plex was asked to re-read it"]


def test_after_change_reports_files_plex_doesnt_list(env, monkeypatch):
    use_fake_plex(monkeypatch)
    said = []
    plex.after_change("/media/Movies/nope.mkv", "/media/Movies/nope.mkv", None, said.append)
    assert "doesn't list" in _wait_for(said)[0]


def test_after_change_renamed_file_rescans_folder(env, monkeypatch):
    use_fake_plex(monkeypatch)
    ANALYZED.clear(); REFRESHED.clear()
    said = []
    plex.after_change("/media/Movies/br2049.mkv", "/media/Movies/br2049.mp4", None, said.append)
    assert _wait_for(said)[0] == "Plex was asked to rescan the folder"
    assert REFRESHED == [("1", "/volume1/video/Movies")] and ANALYZED == []


def test_renames_rescan_old_and_new_folders_without_linking(env, monkeypatch):
    use_fake_plex(monkeypatch)
    config.save(config.Settings(plex_url="http://plex:32400", plex_token="secret",
                                libraries=[config.Library(path="/media/Movies", type="movies")],  # not linked
                                path_mappings=[config.PathMapping(plex="/volume1/video", local="/media")]))
    plex.clear_cache()
    REFRESHED.clear()
    new = "/media/Movies/Blade Runner 2049 (2017)/Blade Runner 2049 (2017).mkv"
    assert plex.refresh_folders([("/media/Movies/br2049.mkv", new)]) == 2
    assert sorted(REFRESHED) == [("1", "/volume1/video/Movies"),
                                 ("1", "/volume1/video/Movies/Blade Runner 2049 (2017)")]
    # A file Plex doesn't list yet still finds its Plex library through the other files in that folder.
    assert plex.section_for("/media/Movies/Something New (2024)/Something New (2024).mkv") == "1"


def test_plex_activity(env, monkeypatch):
    use_fake_plex(monkeypatch)
    acts = plex.activities()
    assert acts[0]["name"] == "Credits detection" and acts[0]["subtitle"] == "Barakamon S01 E01"
    assert acts[0]["progress"] == 42 and acts[0]["section"] == "2"
    assert acts[1]["name"] == "Doing a new thing" and acts[1]["progress"] == 100   # unknown kinds keep Plex's title
