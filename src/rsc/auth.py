import hashlib
import json
import os
import secrets
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

from .config import Config
from ._version import _user_agent


TOKEN_CACHE_MODES = ("file", "memory")

# File modes and owners are POSIX ideas. On Windows, st_mode reports 0o666 for
# every writable file and os.fchmod exists only from Python 3.13, so the mode
# and owner checks run on POSIX only (the user profile ACL protects ~/.rsc there).
_POSIX = os.name == "posix"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# Memory cache, shared by every client in this process and keyed like the
# file cache, so a service that creates a new RSCClient per request still
# signs in to RSC once per credential, not once per request.
_MEMORY_CACHE: dict = {}
_MEMORY_LOCK = threading.Lock()
# File mode, when the cache file cannot be written (read-only or foreign-owned
# ~/.rsc, full disk): keep the token in this process instead, so a long-running
# process does not sign in on every request.
_FALLBACK_CACHE: dict = {}
# File mode: the last token RSC rejected (401) per credential. Never read it
# back from a cache file that could not be deleted.
_REJECTED: dict = {}
# One lock per credential around "load, fetch, save", so clients that start at
# the same time (or reach the refresh margin together) sign in once.
_FETCH_LOCKS: dict = {}


# Temp files older than this are left over from a process that was killed
# between writing and renaming; younger ones may belong to a running write.
_STALE_TMP_SECONDS = 600
_WARNED: set = set()


def _warn_once(key: str, message: str) -> None:
    """Print a warning once per process (a service may create a client per request)."""
    with _MEMORY_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    print(f"WARNING: {message}", file=sys.stderr)


def _fetch_lock(key: str) -> threading.Lock:
    with _MEMORY_LOCK:
        return _FETCH_LOCKS.setdefault(key, threading.Lock())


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
        try:
            self._rsc_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            # For example a read-only home folder. Sign-in still works; each
            # run signs in again because nothing can be cached.
            _warn_once(f"mkdir:{self._rsc_dir}", f"could not create {self._rsc_dir} for the token cache: {exc}")
        if _POSIX:
            self._tighten_dir()
        self._cache_file = self._rsc_dir / f"token_cache_{key_hash}.json"
        self._remove_stale_temp_files()

    def _remove_stale_temp_files(self) -> None:
        """Delete temp files that a killed process left between write and rename.

        They hold a live token. Only files older than a few minutes, so a
        write that another process is doing now is not disturbed.
        """
        cutoff = time.time() - _STALE_TMP_SECONDS
        try:
            leftovers = list(self._rsc_dir.glob(f".{self._cache_file.name}.*.tmp"))
        except OSError:
            return
        for tmp in leftovers:
            try:
                st = tmp.lstat()
                if st.st_mtime < cutoff and (not _POSIX or st.st_uid == os.getuid()):
                    tmp.unlink()
            except OSError:
                pass

    def _tighten_dir(self) -> None:
        """mkdir's mode applies only to a new folder; tighten one that already exists."""
        try:
            st = self._rsc_dir.stat()
        except OSError:
            return
        if st.st_uid != os.getuid():
            _warn_once(f"owner:{self._rsc_dir}",
                       f"'{self._rsc_dir}' belongs to another user (uid {st.st_uid}); the token "
                       "cache there may not be private or writable.")
            return
        if st.st_mode & 0o077:
            try:
                os.chmod(self._rsc_dir, 0o700)
            except OSError as exc:
                _warn_once(f"chmod:{self._rsc_dir}", f"could not set '{self._rsc_dir}' to 0700: {exc}")

    @property
    def token_cache(self) -> str:
        return self._mode

    def get_token(self) -> str:
        cached = self._load_cache()
        if self._fresh(cached):
            return cached["access_token"]
        with _fetch_lock(self._memory_key):
            # Another client may have fetched while this one waited.
            cached = self._load_cache()
            if self._fresh(cached):
                return cached["access_token"]
            return self._fetch_token()

    @staticmethod
    def _fresh(cached: Optional[dict]) -> bool:
        return bool(cached) and cached.get("expires_at", 0) > time.time() + 60

    def invalidate(self, stale_token: Optional[str] = None) -> None:
        """Drop the cached access token, so the next get_token() fetches a new one.

        Call this when RSC rejects the token (HTTP 401): RSC revokes issued
        tokens when a credential is rotated or deleted, before they expire.
        With stale_token, drop the cache only if it still holds that token, so
        a fresh token that another client just stored is kept.
        """
        if self._mode == "memory":
            with _MEMORY_LOCK:
                entry = _MEMORY_CACHE.get(self._memory_key)
                if entry and (stale_token is None or entry.get("access_token") == stale_token):
                    del _MEMORY_CACHE[self._memory_key]
            return
        on_disk = self._read_file()
        with _MEMORY_LOCK:
            fallback = _FALLBACK_CACHE.get(self._memory_key)
            if fallback and (stale_token is None or fallback.get("access_token") == stale_token):
                del _FALLBACK_CACHE[self._memory_key]
            rejected = stale_token or (on_disk or {}).get("access_token")
            if rejected:
                _REJECTED[self._memory_key] = rejected
        if stale_token is not None and on_disk and on_disk.get("access_token") != stale_token:
            return          # the file already holds a newer token
        try:
            self._cache_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            # The cache is an optimization; the caller still gets a new token
            # from RSC, which then fails to replace this file (warned there).
            _warn_once(f"unlink:{self._cache_file}", f"could not delete the token cache {self._cache_file}: {exc}")

    def _load_cache(self) -> Optional[dict]:
        if self._mode == "memory":
            with _MEMORY_LOCK:
                return _MEMORY_CACHE.get(self._memory_key)
        with _MEMORY_LOCK:
            fallback = _FALLBACK_CACHE.get(self._memory_key)
            rejected = _REJECTED.get(self._memory_key)
        if self._fresh(fallback):
            return fallback
        cached = self._read_file()
        if cached and rejected and cached.get("access_token") == rejected:
            return None
        return cached

    def _read_file(self) -> Optional[dict]:
        if self._cache_file is None:
            return None
        try:
            # O_NOFOLLOW: never read a token through a planted symlink.
            fd = os.open(self._cache_file, os.O_RDONLY | _O_NOFOLLOW)
        except OSError:
            return None
        try:
            if _POSIX:
                st = os.fstat(fd)
                # Do not trust a token file that is not a regular file, that
                # other users can read, or that belongs to another user. Get a
                # new token instead; the save replaces the file.
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
                    return None
            with os.fdopen(fd, "r") as f:
                fd = None
                return json.load(f)
        except (json.JSONDecodeError, OSError, ValueError):
            return None
        finally:
            if fd is not None:
                os.close(fd)

    def _save_cache(self, cache: dict) -> None:
        if self._mode == "memory":
            with _MEMORY_LOCK:
                _MEMORY_CACHE[self._memory_key] = cache
            return
        # Write a new private file next to the cache, then rename it over the
        # cache. The rename replaces a symlink or a file owned by another user
        # (the user owns ~/.rsc) instead of writing through it, and a reader
        # never sees a half-written file.
        tmp = self._cache_file.with_name(
            f".{self._cache_file.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                fd = None
                json.dump(cache, f)
            os.replace(tmp, self._cache_file)
        except BaseException:
            if fd is not None:
                os.close(fd)
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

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
        cache = {"access_token": token, "expires_at": time.time() + expires_in}
        try:
            self._save_cache(cache)
            if self._mode == "file":
                with _MEMORY_LOCK:
                    _FALLBACK_CACHE.pop(self._memory_key, None)
        except OSError as exc:
            with _MEMORY_LOCK:
                _FALLBACK_CACHE[self._memory_key] = cache
            # The cache is only an optimization: a full disk, a read-only or
            # foreign-owned ~/.rsc, or (on Windows) a reader that holds the file
            # open must not fail a call that already has a valid token.
            _warn_once(f"save:{self._cache_file}",
                       f"could not write the token cache {self._cache_file} ({exc}); this "
                       "process keeps the token in memory, but each new process signs in to RSC again.")
        return token
