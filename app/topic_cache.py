"""Per-open-library cache for derived counts. Never retain a SQLite read transaction."""
import logging
import sqlite3
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock

_sessions = {}
_lock = Lock()


class CountSession:
    def __init__(self, root):
        self.path = root / "library.sqlite3"
        self.connection = None
        self.results = OrderedDict()

    def version(self):
        # PRAGMA data_version is comparable only on the same connection. All
        # observer access (including close) is serialized by _lock.
        if self.connection is None:
            uri = self.path.absolute().as_uri() + "?mode=ro"
            self.connection = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=0)
        return self.connection.execute("PRAGMA data_version").fetchone()[0]


@contextmanager
def observe_library(root):
    session = CountSession(root)
    with _lock:
        _sessions[root] = session
    try:
        yield
    finally:
        with _lock:
            _sessions.pop(root, None)
            if session.connection is not None:
                session.connection.close()


def snapshot(root):
    with _lock:
        if (session := _sessions.get(root)):
            try:
                return session, session.version()
            except sqlite3.Error as error:
                logging.getLogger("workbench").warning("event=counts_bypass code=%s", error.sqlite_errorname)
    return None


def counts(root, before, sql, args, compute):
    # A commit between the initial sample and the first SELECT means we
    # cannot tell which generation the list transaction sees. Recount in it.
    if not before or snapshot(root) != before:
        return compute()
    session, version = before
    key = version, sql, tuple(args)
    with _lock:
        if key in session.results:
            session.results.move_to_end(key)
            return session.results[key].copy()
    result = compute()
    with _lock:
        session.results[key] = result.copy()
        if len(session.results) > 8:
            session.results.popitem(last=False)
    return result
