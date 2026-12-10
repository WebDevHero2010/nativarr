import httpx

from nativarr import updates


def test_newer():
    assert updates.newer("0.5.10", "0.5.9")
    assert not updates.newer("0.5.4", "0.5.4")
    assert not updates.newer("0.4.9", "0.5.0")


def test_check(monkeypatch):
    def fake_get(url, **kw):
        assert url.endswith("/main/nativarr/__init__.py")
        return httpx.Response(200, text='import os\n\n__version__ = "99.0.0"\n', request=httpx.Request("GET", url))
    monkeypatch.setattr(updates.httpx, "get", fake_get)
    st = updates.check()
    assert st["latest"] == "99.0.0" and st["available"] and st["error"] is None


def test_check_offline(monkeypatch):
    def boom(url, **kw):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(updates.httpx, "get", boom)
    monkeypatch.setitem(updates.state, "available", False)
    st = updates.check()
    assert st["error"] and not st["available"]
