"""Cancellable waits at SQLite business transaction boundaries."""
import sqlite3
import time

from runtime_support import checkpoint


BUSY_WAIT = 10.0


class CommitBusy(TimeoutError):
    """COMMIT stayed busy while the original transaction was still open."""


def is_busy(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    return (code & 255) == sqlite3.SQLITE_BUSY if isinstance(code, int) else str(exc).lower() == 'database is locked'


def begin(db, cancel,*,deadline=None,on_wait=None):
    start = time.monotonic()
    end=min(start+BUSY_WAIT,deadline) if deadline is not None else start+BUSY_WAIT
    while True:
        checkpoint(cancel)
        try: db.execute('BEGIN IMMEDIATE'); checkpoint(cancel); return
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower(): raise
            if on_wait is not None:
                on_wait(exc)
                on_wait = None
            if time.monotonic() >= end: raise
            time.sleep(.025)


def commit(db, cancel, *, on_wait=None, deadline=None):
    """Retry a busy COMMIT on the same transaction without replaying writes."""
    deadline = min(deadline, time.monotonic() + BUSY_WAIT) if deadline is not None else time.monotonic() + BUSY_WAIT
    while True:
        checkpoint(cancel)
        try:
            db.commit()
            return
        except sqlite3.OperationalError as exc:
            if not is_busy(exc) or not db.in_transaction:
                raise
            if on_wait is not None:
                on_wait(exc)
                on_wait = None
            if time.monotonic() >= deadline:
                raise CommitBusy('本地资料仍在读取，本次核对结果尚未保存。请稍后重试。') from exc
            time.sleep(.025)
