import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

from .config import Config
from ._version import _user_agent


TOKEN_CACHE_MODES = ("file", "memory")

# Memory cache, shared by every client in this process and keyed like the
# file cache, so a service that creates a new RSCClient per request still
# signs in to RSC once per credential, not once per request.
_MEMORY_CACHE: dict = {}
_MEMORY_LOCK = threading.Lock()


def resolve_token_cache(token_cache: Optional[str] = None) -> str:
    """Pick the token cache mode: the argument, else RSC_TOKEN_CACHE, else "file".

    "file" keeps the access token in ~/.rsc (mode 0600) so short-lived
    processes, such as scheduled jobs that start a new process for each run,
    reuse one token instead of signing in to RSC on every run. "memory" keeps
    the token in this process only (shared by all clients in the process
    that use the same credential) and never writes it to disk; use it for
    long-running services.
    """
    mode = token_cache or os.environ.get("RSC_TOKEN_CACHE") or "file"
    mode = mode.strip().lower()
    if mode not in TOKEN_CACHE_MODES:
        raise ValueError(
            f"Unknown token cache mode {mode!r}; use one of: {', '.join(TOKEN_CACHE_MODES)}"
        )
    return mode


class TokenManager:
    def __init__(self, config: Config, token_cache: Optional[str] = None):
        self._config = config
        self._mode = resolve_token_cache(token_cache)
        self._cache_file: Optional[Path] = None
        # Key on the credential, not just the tenant, so a service account and a
        # PAT for the same tenant never share (and silently swap) a cached token.
        cache_key = f"{config.url}|{config.client_id}"
        key_hash = hashlib.sha256(cache_key.encode()).hexdigest()[:12]
        self._memory_key = key_hash
        if self._mode == "memory":
            return
        self._rsc_dir = Path.home() / ".rsc"
        self._rsc_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # mkdir's mode applies only when it creates the folder; tighten a
        # folder that already exists with a wider mode.
        try:
            if self._rsc_dir.stat().st_mode & 0o077:
                os.chmod(self._rsc_dir, 0o700)
        except OSError:
            pass
        self._cache_file = self._rsc_dir / f"token_cache_{key_hash}.json"

    @property
    def token_cache(self) -> str:
        return self._mode

    def get_token(self) -> str:
        cached = self._load_cache()
        if cached and cached.get("expires_at", 0) > time.time() + 60:
            return cached["access_token"]
        return self._fetch_token()

    def invalidate(self) -> None:
        """Drop the cached access token, so the next get_token() fetches a new one.

        Call this when RSC rejects the token (HTTP 401): RSC revokes issued
        tokens when a credential is rotated or deleted, before they expire.
        """
        if self._mode == "memory":
            with _MEMORY_LOCK:
                _MEMORY_CACHE.pop(self._memory_key, None)
            return
        try:
            self._cache_file.unlink()
        except FileNotFoundError:
            pass

    def _load_cache(self) -> Optional[dict]:
        if self._mode == "memory":
            with _MEMORY_LOCK:
                return _MEMORY_CACHE.get(self._memory_key)
        try:
            st = self._cache_file.stat()
        except OSError:
            return None
        # Do not trust a token file that other users can read or that belongs
        # to another user: get a new token, and the write below resets it to 0600.
        if st.st_mode & 0o077 or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            return None
        try:
            with open(self._cache_file) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def _save_cache(self, cache: dict) -> None:
        if self._mode == "memory":
            with _MEMORY_LOCK:
                _MEMORY_CACHE[self._memory_key] = cache
            return
        fd = os.open(self._cache_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        # O_CREAT's mode applies only to a new file; set 0600 on every write.
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cache, f)

    def _fetch_token(self) -> str:
        # `requests` and `urllib` (used for the GraphQL calls in client.py) each
        # consult a different default trust store, so `verify` must be threaded
        # through here explicitly rather than relying on an ambient env var.
        # When ca_cert_path is unset, `verify=True` reproduces today's default
        # behavior (validate against the certifi bundle) exactly.
        resp = requests.post(
            self._config.token_uri,
            json={
                "client_id": self._config.client_id,
                "client_secret": self._config.client_secret,
                "grant_type": "client_credentials",
            },
            headers={"User-Agent": _user_agent()},
            timeout=30,
            verify=self._config.ca_cert_path or True,
        )
        token_path = urlparse(self._config.token_uri).path.rstrip("/")
        if resp.status_code == 403 and token_path.endswith("/api/pat_login"):
            # RSC returns 403 (not 401) when the tenant hasn't enabled personal
            # access tokens; surface that rather than a generic HTTP error.
            raise PermissionError(
                "Personal access token login was rejected (HTTP 403). The "
                "Personal Access Token feature may not be enabled on this RSC "
                f"tenant: {resp.text}"
            ) from requests.HTTPError(response=resp)
        resp.raise_for_status()
        data = resp.json()
        token = data["access_token"]
        expires_in = data.get("expires_in", 3600)
        self._save_cache({"access_token": token, "expires_at": time.time() + expires_in})
        return token
