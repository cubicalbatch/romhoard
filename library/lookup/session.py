"""Pooled HTTP sessions for the lookup services."""

import threading
import time
from http.cookiejar import DefaultCookiePolicy

import requests

# Batches reuse connections; after a pause the server or a router may have
# silently dropped them, so an idle session is replaced instead of trusted.
MAX_IDLE_SECONDS = 60.0


class _ThreadSession(threading.local):
    """The calling thread's session and when it was last used."""

    session: requests.Session | None = None
    last_used: float = 0.0


_current = _ThreadSession()


def http_session() -> requests.Session:
    """Return the calling thread's pooled session.

    requests.Session is not thread-safe, and workers and rematch_library call
    the same client from several threads, so every thread gets its own.
    Cookies are never kept: requests stay as independent as requests.get().
    """
    now = time.monotonic()
    if _current.session and now - _current.last_used > MAX_IDLE_SECONDS:
        _current.session.close()
        _current.session = None
    if _current.session is None:
        _current.session = requests.Session()
        _current.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    _current.last_used = now
    return _current.session
