"""Measure lock-external queueing, SQLite write lock acquisition and commit completion."""
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from sqlite_identity import host_folder, identity
from work_admission import shared

_lock = threading.Lock()
_writer = threading.local()
MUTATIONS = frozenset(('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
DDL = frozenset(('CREATE', 'ALTER', 'DROP', 'REINDEX'))


def ready(request, path):
    try:
        key = identity(path)[0]
    except OSError:
        return
    _writer.pending = (request, key, time.time_ns())


def released(request):
    pending = getattr(_writer, 'pending', None)
    if pending and pending[0] == request:
        _writer.pending = None


def record(value):
    target = host_folder() / '事务时序' / (str(os.getpid()) + '.jsonl')
    data = json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n'
    try:
        with _lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size > 12 * 1024**2:
                os.replace(target, target.with_suffix('.previous.jsonl'))
            with target.open('a', encoding='utf8') as stream:
                stream.write(data)
    except OSError:
        pass


class Connection(sqlite3.Connection):
    _started = None
    _file = None
    _queued = None
    _ddl = False

    def _finish(self, state, commit_started):
        if self._started is None or self.in_transaction:
            return
        finished = time.time_ns()
        queue, locked, changes, submitted, request = self._started
        changed = self.total_changes != changes or self._ddl
        self._started = self._queued = None
        self._ddl = False
        pending = getattr(_writer, 'pending', None)
        if request and pending and pending[0] == request:
            _writer.pending = (request, self._identity, finished)
        if self._file:
            if changed and state == 'commit':
                entered = getattr(self, '_workbench_timing', {}).get('writer_queued_ns', submitted)
                shared.observe(max(0, queue-entered)/1e9, max(0, locked-queue)/1e9, max(0, finished-locked)/1e9)
            record(dict(file=str(self._file), file_id=self._identity, pid=os.getpid(),
                        request=request, submitted_ns=submitted, queue_ns=queue, locked_ns=locked,
                        commit_started_ns=commit_started, finished_ns=finished, outcome=state, changed=changed,
                        **getattr(self, '_workbench_timing', {})))

    def _call(self, func, sql, *params):
        parts = sql.lstrip().split(None, 1)
        code = parts[0].upper().rstrip(';') if parts else ''
        begin = code == 'BEGIN' and any(word in sql.upper() for word in ('IMMEDIATE', 'EXCLUSIVE'))
        write = begin or code in MUTATIONS or code in DDL
        end = code in ('COMMIT', 'END', 'ROLLBACK')
        if not end and not (write and self._started is None):
            if code in DDL and self._started is not None:
                result = func(sql, *params)
                self._ddl = True
                return result
            return func(sql, *params)
        stamp = time.time_ns()
        changes = self.total_changes
        try:
            result = func(sql, *params)
        except sqlite3.OperationalError as exc:
            if (write and self._started is None and self._queued is None
                    and getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                self._queued = stamp
            raise
        if write and self.in_transaction and self._started is None:
            queue = self._queued or stamp
            pending = getattr(_writer, 'pending', None)
            request, submitted = None, queue
            if self._file and pending and pending[1] == self._identity:
                request, submitted = pending[0], min(pending[2], queue)
            self._started = (queue, time.time_ns(), changes, submitted, request)
            self._queued = None
            self._ddl = code in DDL
        if end:
            self._finish('rollback' if code == 'ROLLBACK' else 'commit', stamp)
        return result

    def execute(self, sql, parameters=(), /):
        return self._call(super().execute, sql, parameters)

    def executemany(self, sql, parameters, /):
        return self._call(super().executemany, sql, parameters)

    def commit(self):
        stamp = time.time_ns()
        result = super().commit()
        self._finish('commit', stamp)
        return result

    def rollback(self):
        stamp = time.time_ns()
        result = super().rollback()
        self._finish('rollback', stamp)
        self._queued = None
        return result

    def __exit__(self, kind, exc, tb):
        stamp = time.time_ns()
        try:
            result = super().__exit__(kind, exc, tb)
        except BaseException:
            self._finish('rollback_failed' if kind else 'commit_failed', stamp)
            raise
        self._finish('rollback' if kind else 'commit', stamp)
        return result

    def close(self):
        if self._started and self.in_transaction:
            self.rollback()
        return super().close()


def attach(handle):
    file = handle.execute('PRAGMA database_list').fetchone()[2]
    if file:
        handle._file = Path(file)
        handle._identity = identity(handle._file)[0]
