"""A revoked access token (HTTP 401) is dropped and the request retried once.

RSC revokes issued tokens at once when a service account's secret is rotated or
the account is deleted. The client caches tokens on disk until they expire, so
without a refresh on 401 every call would fail until the cached token expired.

No network access: token fetches and GraphQL requests are faked.
"""
import json
import time

import pytest

import rsc.client as client_mod
from rsc.auth import TokenManager
from rsc.client import RSCClient
from rsc.config import Config


def _unauthorized():
    return {"data": None, "errors": [{"message": "HTTP Error 401: Unauthorized", "status": 401}]}


class FakeEndpoint:
    """Stands in for sgqlc's HTTPEndpoint. Answers by the bearer token used."""

    calls: list = []
    valid_tokens: set = set()
    pages: dict = {}

    def __init__(self, url, headers, timeout=None, urlopen=None):
        self.token = headers["Authorization"].removeprefix("Bearer ")

    def __call__(self, operation, variables=None):
        FakeEndpoint.calls.append((self.token, dict(variables or {})))
        if self.token not in FakeEndpoint.valid_tokens:
            return _unauthorized()
        after = (variables or {}).get("after")
        return json.loads(json.dumps(FakeEndpoint.pages.get(after, FakeEndpoint.pages[None])))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("rsc.auth.Path.home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(client_mod, "HTTPEndpoint", FakeEndpoint)
    FakeEndpoint.calls = []
    FakeEndpoint.valid_tokens = set()
    FakeEndpoint.pages = {None: {"data": {"accountId": "acct"}}}
    issued = []

    def fake_fetch(self):
        token = f"new-{len(issued)}"
        issued.append(token)
        fd_path = self._cache_file
        fd_path.write_text(json.dumps({"access_token": token, "expires_at": time.time() + 3600}))
        fd_path.chmod(0o600)
        return token

    monkeypatch.setattr(TokenManager, "_fetch_token", fake_fetch)
    config = Config(url="https://rsc.example.com", client_id="id", client_secret="secret")
    client = RSCClient(config=config)
    # Seed the on-disk cache with a token that RSC has since revoked.
    client._token_manager._cache_file.write_text(
        json.dumps({"access_token": "revoked", "expires_at": time.time() + 3600}))
    client._token_manager._cache_file.chmod(0o600)
    return client, issued


def test_revoked_cached_token_is_replaced_and_request_retried(setup):
    client, issued = setup
    FakeEndpoint.valid_tokens = {"new-0"}
    result = client.execute("query { accountId }")
    assert result["data"] == {"accountId": "acct"}
    assert [c[0] for c in FakeEndpoint.calls] == ["revoked", "new-0"]
    assert issued == ["new-0"]
    # The new token is cached for later calls; no second fetch.
    client.execute("query { accountId }")
    assert issued == ["new-0"]


def test_retry_happens_only_once(setup):
    client, issued = setup
    FakeEndpoint.valid_tokens = set()          # credentials themselves are now invalid
    result = client.execute("query { accountId }")
    assert result["errors"][0]["status"] == 401
    assert [c[0] for c in FakeEndpoint.calls] == ["revoked", "new-0"]
    assert issued == ["new-0"]


def test_valid_token_is_not_refreshed(setup):
    client, issued = setup
    FakeEndpoint.valid_tokens = {"revoked"}    # still valid
    client.execute("query { accountId }")
    assert issued == []
    assert len(FakeEndpoint.calls) == 1


def test_other_errors_do_not_trigger_a_refresh(setup):
    client, issued = setup
    FakeEndpoint.valid_tokens = {"revoked"}
    FakeEndpoint.pages = {None: {"data": None, "errors": [{"message": "Forbidden", "status": 403}]}}
    result = client.execute("query { accountId }")
    assert result["errors"][0]["status"] == 403
    assert issued == []


def test_token_revoked_during_pagination_is_refreshed(setup):
    client, issued = setup
    FakeEndpoint.valid_tokens = {"revoked"}
    page1 = {"data": {"things": {"nodes": [1], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}}
    page2 = {"data": {"things": {"nodes": [2], "pageInfo": {"hasNextPage": False, "endCursor": "c2"}}}}
    FakeEndpoint.pages = {None: page1, "c1": page2}

    original_call = FakeEndpoint.__call__

    def revoke_after_first(self, operation, variables=None):
        out = original_call(self, operation, variables)
        FakeEndpoint.valid_tokens = {"new-0"}   # rotation happens between pages
        return out

    FakeEndpoint.__call__ = revoke_after_first
    try:
        result = client.execute("query($after: String) { things(after: $after) { nodes } }")
    finally:
        FakeEndpoint.__call__ = original_call
    assert result["data"]["things"]["nodes"] == [1, 2]
    assert issued == ["new-0"]


def test_invalidate_is_safe_without_a_cache_file(tmp_path, monkeypatch):
    monkeypatch.setattr("rsc.auth.Path.home", staticmethod(lambda: tmp_path))
    manager = TokenManager(Config(url="https://rsc.example.com", client_id="id", client_secret="s"))
    manager.invalidate()                       # no file yet: no error
    manager._cache_file.write_text("{}")
    manager.invalidate()
    assert not manager._cache_file.exists()
