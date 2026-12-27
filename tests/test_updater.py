"""0.9.0: the Windows worker follows the NAS's version, and never runs a download that fails its checksum."""
import hashlib
from contextlib import contextmanager

import httpx
import pytest

from nativarr import updater


@pytest.mark.parametrize("current, server, expect", [
    ("0.9.0", "0.9.1", "0.9.1"),      # the NAS is newer: follow it
    ("0.9.0", "1.0.0", "1.0.0"),
    ("0.9.1", "0.9.1", None),         # same
    ("0.9.2", "0.9.1", None),         # the worker is newer: never go back
    ("0.9.0", "0", None),             # not connected yet
    ("0.9.0", None, None),
    ("0.8.5", "0.8.9", None),         # releases before 0.9.0 have no checksum to check against
    ("0.9.0", "0.10.0", "0.10.0"),    # numbers, not text: 10 > 9
])
def test_which_version(current, server, expect):
    assert updater.wanted(current, server) == expect


def _fake(setup_bytes, checksum_text, status=200):
    calls = []

    def get(url, **k):
        calls.append(url)
        return httpx.Response(200, text=checksum_text, request=httpx.Request("GET", url))

    @contextmanager
    def stream(url):
        calls.append(url)
        r = httpx.Response(status, content=setup_bytes, request=httpx.Request("GET", url))
        yield r
    return get, stream, calls


def test_download_checks_the_checksum(tmp_path):
    exe = b"MZ fake setup" * 1000
    good = hashlib.sha256(exe).hexdigest()
    get, stream, calls = _fake(exe, f"{good}  Nativarr-Worker-Setup.exe\n")
    path = updater.download("0.9.1", str(tmp_path), get=get, stream=stream)
    assert path.read_bytes() == exe and path.name == "Nativarr-Worker-Setup-0.9.1.exe"
    assert calls == ["https://github.com/WebDevHero2010/nativarr/releases/download/v0.9.1/Nativarr-Worker-Setup.exe.sha256",
                     "https://github.com/WebDevHero2010/nativarr/releases/download/v0.9.1/Nativarr-Worker-Setup.exe"]
    assert updater.command(path)[1:5] == ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOUPDATE=1"]


def test_a_tampered_download_is_never_kept(tmp_path):
    get, stream, _ = _fake(b"MZ something else", "0" * 64 + "  Nativarr-Worker-Setup.exe")
    with pytest.raises(updater.UpdateError, match="doesn't match its checksum"):
        updater.download("0.9.1", str(tmp_path), get=get, stream=stream)
    assert list(tmp_path.iterdir()) == []                                   # nothing left to run


def test_bad_checksum_file_or_download(tmp_path):
    get, stream, _ = _fake(b"x", "<html>Not Found</html>")
    with pytest.raises(updater.UpdateError, match="doesn't look right"):
        updater.download("0.9.1", str(tmp_path), get=get, stream=stream)
    get, stream, _ = _fake(b"x", "a" * 64, status=404)
    with pytest.raises(updater.UpdateError, match="couldn't download"):
        updater.download("0.9.1", str(tmp_path), get=get, stream=stream)
    assert list(tmp_path.iterdir()) == []
