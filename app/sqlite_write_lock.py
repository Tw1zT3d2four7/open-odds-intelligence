"""Process-local serialization for SQLite writes to a shared database file.

SQLite still coordinates writers across processes; this lock prevents the
application's own background jobs and request handlers from competing for
the same file at the same time.
"""
from contextlib import contextmanager
from functools import wraps
import os
import threading

_registry_guard = threading.Lock()
_path_locks = {}


def _lock_for(path):
    key = os.path.normcase(os.path.realpath(os.fspath(path)))
    with _registry_guard:
        return _path_locks.setdefault(key, threading.RLock())


@contextmanager
def database_write_lock(path):
    """Hold the shared write lock for one database path."""
    lock = _lock_for(path)
    with lock:
        yield


def serialize_database_writes(method):
    """Serialize a database object's write operation with every peer on its path."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with database_write_lock(self.path):
            return method(self, *args, **kwargs)
    return wrapped
