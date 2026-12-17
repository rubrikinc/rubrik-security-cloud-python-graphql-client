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

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")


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
    monkeypatch.setattr("rsc.auth._WARNED", set())
    monkeypatch.setattr("rsc.auth._FALLBACK_CACHE", {})
    monkeypatch.setattr("rsc.auth._REJECTED", {})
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


@posix_only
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


@posix_only
def test_readable_cache_file_is_ignored_and_tightened(home):
    tmp_path, issued = home
    tm = TokenManager(_config())
    tm.get_token()
    cache = tm._cache_file
    os.chmod(cache, 0o644)
    # A file others can read is not trusted: get a new token...
    assert TokenManager(_config()).get_token() == "tok-1"
    # ...and the save replaces it with a 0600 file.
    assert _mode(cache) == 0o600
    assert json.loads(cache.read_text())["access_token"] == "tok-1"


@posix_only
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


# --- review follow-ups: Windows, symlinks, other owners, concurrency, 401 ---

def test_non_posix_skips_mode_and_owner_checks(home, monkeypatch):
    """On Windows st_mode reads 0o666 and there is no fchmod before 3.13:
    the cache must still be reused, not rejected on every run."""
    tmp_path, issued = home
    monkeypatch.setattr("rsc.auth._POSIX", False)
    monkeypatch.delattr(os, "fchmod", raising=False)
    tm = TokenManager(_config())
    assert tm.get_token() == "tok-0"
    if os.name == "posix":
        os.chmod(tm._cache_file, 0o666)   # what Windows reports for a writable file
    assert TokenManager(_config()).get_token() == "tok-0"
    assert issued == ["tok-0"]


@posix_only
def test_symlinked_cache_file_is_replaced_not_followed(home):
    tmp_path, issued = home
    tm = TokenManager(_config())
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    target.chmod(0o600)
    tm._cache_file.symlink_to(target)
    assert tm.get_token() == "tok-0"           # the link is not trusted
    assert not tm._cache_file.is_symlink()     # the save replaced the link
    assert target.read_text() == "{}"          # and wrote nothing through it
    assert _mode(tm._cache_file) == 0o600
    assert TokenManager(_config()).get_token() == "tok-0"


@posix_only
def test_cache_file_of_another_user_is_replaced(home, monkeypatch):
    tmp_path, issued = home
    tm = TokenManager(_config())
    tm.get_token()
    inode = tm._cache_file.stat().st_ino
    real_uid = os.getuid()
    # The file now looks as if another user (for example root under sudo) owns it.
    monkeypatch.setattr("rsc.auth.os.getuid", lambda: real_uid + 1)
    assert TokenManager(_config()).get_token() == "tok-1"
    assert tm._cache_file.stat().st_ino != inode   # a new file, not a failed write
    assert not list((tmp_path / ".rsc").glob(".token_cache_*.tmp"))


def test_concurrent_memory_clients_sign_in_once(home, monkeypatch):
    import threading
    _, issued = home
    real_post = __import__("rsc.auth", fromlist=["requests"]).requests.post

    def slow_post(url, **kwargs):
        time.sleep(0.05)
        return real_post(url, **kwargs)

    monkeypatch.setattr("rsc.auth.requests.post", slow_post)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        TokenManager(_config(), token_cache="memory").get_token())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert issued == ["tok-0"] and results == ["tok-0"] * 8


@pytest.mark.parametrize("mode", ["memory", "file"])
def test_invalidate_keeps_a_newer_token(home, mode):
    _, issued = home
    tm = TokenManager(_config(), token_cache=mode)
    tm.get_token()                       # tok-0
    tm.invalidate()
    tm.get_token()                       # tok-1, stored by "another client"
    tm.invalidate(stale_token="tok-0")   # a late 401 for the old token
    assert tm.get_token() == "tok-1"
    tm.invalidate(stale_token="tok-1")
    assert tm.get_token() == "tok-2"


def test_401_in_memory_mode_refreshes_through_execute(home, monkeypatch):
    import rsc.client as client_mod
    _, issued = home
    calls = []

    class Endpoint:
        def __init__(self, url, headers, timeout=None, urlopen=None):
            self.base_headers = headers
            self.token = headers["Authorization"].removeprefix("Bearer ")

        def __call__(self, operation, variables=None):
            calls.append(self.token)
            if self.token == "tok-0":         # RSC revoked the first token
                return {"data": None, "errors": [{"message": "HTTP Error 401", "status": 401}]}
            return {"data": {"accountId": "acct"}}

    monkeypatch.setattr(client_mod, "HTTPEndpoint", Endpoint)
    client = RSCClient(config=_config(), token_cache="memory")
    assert client.execute("query { accountId }")["data"] == {"accountId": "acct"}
    assert calls == ["tok-0", "tok-1"] and issued == ["tok-0", "tok-1"]
    # A second client in the process uses the new shared token.
    RSCClient(config=_config(), token_cache="memory").execute("query { accountId }")
    assert issued == ["tok-0", "tok-1"]


# --- second review: best-effort cache, warn once, temp files, shared clients ---

@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_unwritable_cache_folder_still_returns_the_token(home, capsys):
    tmp_path, issued = home
    TokenManager(_config())                   # creates ~/.rsc
    rsc_dir = tmp_path / ".rsc"
    rsc_dir.chmod(0o500)                      # like a folder another user owns
    try:
        tm = TokenManager(_config())
        for _ in range(5):
            assert tm.get_token() == "tok-0"
        # A new client in the same process reuses it too: one sign-in in all.
        assert TokenManager(_config()).get_token() == "tok-0"
        assert issued == ["tok-0"]
        err = capsys.readouterr().err
        assert err.count("could not write the token cache") == 1  # warned once
    finally:
        rsc_dir.chmod(0o700)


def test_failed_rename_still_returns_the_token(home, monkeypatch, capsys):
    """On Windows, os.replace fails while another process reads the cache file."""
    tmp_path, issued = home

    def busy(src, dst):
        raise PermissionError("the file is in use")

    monkeypatch.setattr("rsc.auth.os.replace", busy)
    tm = TokenManager(_config())
    assert tm.get_token() == "tok-0"
    assert "could not write the token cache" in capsys.readouterr().err
    assert not list((tmp_path / ".rsc").glob(".token_cache_*.tmp"))   # temp file removed


def test_invalidate_survives_an_undeletable_cache(home, monkeypatch, capsys):
    tm = TokenManager(_config())
    tm.get_token()

    def denied(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr("rsc.auth.Path.unlink", denied)
    tm.invalidate()                           # no exception
    assert "could not delete the token cache" in capsys.readouterr().err


def test_read_only_home_still_signs_in(home, monkeypatch, capsys):
    def denied(self, *a, **k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr("rsc.auth.Path.mkdir", denied)
    monkeypatch.setattr("rsc.auth._POSIX", False)
    assert TokenManager(_config()).get_token() == "tok-0"
    assert "could not create" in capsys.readouterr().err


@posix_only
def test_foreign_folder_warning_prints_once_per_process(home, monkeypatch, capsys):
    TokenManager(_config())
    real_uid = os.getuid()
    monkeypatch.setattr("rsc.auth.os.getuid", lambda: real_uid + 1)
    for _ in range(3):
        TokenManager(_config())
    assert capsys.readouterr().err.count("belongs to another user") == 1


def test_stale_temp_files_are_removed(home):
    tmp_path, _ = home
    tm = TokenManager(_config())
    old = tm._cache_file.with_name(f".{tm._cache_file.name}.1.aaaa.tmp")
    new = tm._cache_file.with_name(f".{tm._cache_file.name}.2.bbbb.tmp")
    for f in (old, new):
        f.write_text('{"access_token": "leftover"}')
    past = time.time() - 3600
    os.utime(old, (past, past))
    TokenManager(_config())
    assert not old.exists()                   # left by a killed process
    assert new.exists()                       # may be another process's write in progress


def test_late_401_keeps_a_token_another_thread_stored(home, monkeypatch):
    """Threads sharing one client: a 401 for the old token must not drop the new one."""
    import rsc.auth
    import rsc.client as client_mod
    _, issued = home
    client = RSCClient(config=_config(), token_cache="memory")
    key = client._token_manager._memory_key
    rsc.auth._MEMORY_CACHE[key] = {"access_token": "old", "expires_at": time.time() + 3600}
    calls = []

    class Endpoint:
        def __init__(self, url, headers, timeout=None, urlopen=None):
            self.base_headers = headers
            self.token = headers["Authorization"].removeprefix("Bearer ")

        def __call__(self, operation, variables=None):
            calls.append(self.token)
            if self.token == "old":
                # Meanwhile another thread got and stored a new token.
                rsc.auth._MEMORY_CACHE[key] = {"access_token": "newer", "expires_at": time.time() + 3600}
                return {"data": None, "errors": [{"message": "HTTP Error 401", "status": 401}]}
            return {"data": {"accountId": "acct"}}

    monkeypatch.setattr(client_mod, "HTTPEndpoint", Endpoint)
    assert client.execute("query { accountId }")["data"] == {"accountId": "acct"}
    assert calls == ["old", "newer"] and issued == []   # no extra sign-in


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_revoked_token_in_an_undeletable_file_is_not_reused(home, monkeypatch):
    """A 401 where the cache file cannot be deleted must not loop on the revoked token."""
    import rsc.client as client_mod
    tmp_path, issued = home
    tm = TokenManager(_config())
    tm._cache_file.write_text(json.dumps({"access_token": "revoked", "expires_at": time.time() + 3600}))
    tm._cache_file.chmod(0o600)
    (tmp_path / ".rsc").chmod(0o500)           # the file can be read, not deleted or replaced
    calls = []

    class Endpoint:
        def __init__(self, url, headers, timeout=None, urlopen=None):
            self.base_headers = headers
            self.token = headers["Authorization"].removeprefix("Bearer ")

        def __call__(self, operation, variables=None):
            calls.append(self.token)
            if self.token == "revoked":
                return {"data": None, "errors": [{"message": "HTTP Error 401", "status": 401}]}
            return {"data": {"accountId": "acct"}}

    monkeypatch.setattr(client_mod, "HTTPEndpoint", Endpoint)
    try:
        client = RSCClient(config=_config())
        assert client.execute("query { accountId }")["data"] == {"accountId": "acct"}
        assert client.execute("query { accountId }")["data"] == {"accountId": "acct"}
        assert calls == ["revoked", "tok-0", "tok-0"] and issued == ["tok-0"]
    finally:
        (tmp_path / ".rsc").chmod(0o700)


def test_fallback_is_dropped_once_the_file_can_be_written(home, monkeypatch):
    import rsc.auth
    tmp_path, issued = home
    real_replace = os.replace
    monkeypatch.setattr("rsc.auth.os.replace", lambda a, b: (_ for _ in ()).throw(PermissionError("busy")))
    tm = TokenManager(_config())
    tm.get_token()
    assert rsc.auth._FALLBACK_CACHE
    monkeypatch.setattr("rsc.auth.os.replace", real_replace)
    tm.invalidate(stale_token="tok-0")
    assert tm.get_token() == "tok-1"
    assert not rsc.auth._FALLBACK_CACHE        # the file holds it now
    assert json.loads(tm._cache_file.read_text())["access_token"] == "tok-1"
