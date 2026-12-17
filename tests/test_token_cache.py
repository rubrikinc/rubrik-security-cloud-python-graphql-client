"""Token cache modes and file permissions.

"file" (the default) keeps the access token in ~/.rsc so short-lived processes
reuse it. "memory" never writes it to disk. A cache file must be mode 0600 and
owned by the current user, or the client ignores it and gets a new token.

No network access: the token endpoint is faked.
"""
import json
import os
import stat
import time

import pytest

from rsc.auth import TokenManager, resolve_token_cache
from rsc.client import RSCClient
from rsc.config import Config

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


class FakeResponse:
    status_code = 200

    def __init__(self, token):
        self._token = token

    def raise_for_status(self):
        pass

    def json(self):
        return {"access_token": self._token, "expires_in": 3600}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("rsc.auth.Path.home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr("rsc.auth._MEMORY_CACHE", {})
    monkeypatch.delenv("RSC_TOKEN_CACHE", raising=False)
    issued = []

    def fake_post(url, **kwargs):
        token = f"tok-{len(issued)}"
        issued.append(token)
        return FakeResponse(token)

    monkeypatch.setattr("rsc.auth.requests.post", fake_post)
    return tmp_path, issued


def _config():
    return Config(url="https://rsc.example.com", client_id="id", client_secret="secret")


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_default_is_file_cache(home):
    tmp_path, issued = home
    tm = TokenManager(_config())
    assert tm.token_cache == "file"
    assert tm.get_token() == "tok-0"
    files = list((tmp_path / ".rsc").glob("token_cache_*.json"))
    assert len(files) == 1 and _mode(files[0]) == 0o600
    # A second process (new TokenManager) reuses the cached token.
    assert TokenManager(_config()).get_token() == "tok-0"
    assert issued == ["tok-0"]


def test_memory_cache_writes_nothing(home):
    tmp_path, issued = home
    tm = TokenManager(_config(), token_cache="memory")
    assert tm.get_token() == "tok-0"
    assert tm.get_token() == "tok-0"          # reused within the process
    assert issued == ["tok-0"]
    assert not (tmp_path / ".rsc").exists()
    tm.invalidate()
    assert tm.get_token() == "tok-1"


def test_memory_cache_is_shared_in_the_process(home):
    _, issued = home
    # A service that builds a new client per request signs in once.
    for _ in range(3):
        RSCClient(config=_config(), token_cache="memory")._token_manager.get_token()
    assert issued == ["tok-0"]
    other = Config(url="https://rsc.example.com", client_id="other", client_secret="s")
    assert TokenManager(other, token_cache="memory").get_token() == "tok-1"


def test_env_selects_memory(home, monkeypatch):
    tmp_path, _ = home
    monkeypatch.setenv("RSC_TOKEN_CACHE", "memory")
    client = RSCClient(config=_config())
    assert client._token_manager.token_cache == "memory"
    client._token_manager.get_token()
    assert not (tmp_path / ".rsc").exists()


def test_argument_overrides_env(home, monkeypatch):
    monkeypatch.setenv("RSC_TOKEN_CACHE", "memory")
    assert RSCClient(config=_config(), token_cache="file")._token_manager.token_cache == "file"


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        resolve_token_cache("disk")


def test_readable_cache_file_is_ignored_and_tightened(home):
    tmp_path, issued = home
    tm = TokenManager(_config())
    tm.get_token()
    cache = tm._cache_file
    os.chmod(cache, 0o644)
    # A file others can read is not trusted: get a new token...
    assert TokenManager(_config()).get_token() == "tok-1"
    # ...and the write sets the existing file back to 0600.
    assert _mode(cache) == 0o600
    assert json.loads(cache.read_text())["access_token"] == "tok-1"


def test_existing_wide_folder_is_tightened(home):
    tmp_path, _ = home
    rsc_dir = tmp_path / ".rsc"
    rsc_dir.mkdir(mode=0o755)
    os.chmod(rsc_dir, 0o755)
    TokenManager(_config())
    assert _mode(rsc_dir) == 0o700


def test_expired_memory_token_is_refetched(home):
    _, issued = home
    tm = TokenManager(_config(), token_cache="memory")
    tm.get_token()
    import rsc.auth
    rsc.auth._MEMORY_CACHE[tm._memory_key]["expires_at"] = time.time() + 10   # inside the 60 s margin
    assert tm.get_token() == "tok-1"
