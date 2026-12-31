"""Explicit, format-checked writer for backported workbench transactions."""
from contextlib import closing, contextmanager, nullcontext
import logging
import sqlite3
import threading
import time

from catalog_write_lock import FileLockBusy, lock_file
from runtime_support import checkpoint
from sqlite_identity import canonical, host_folder, identity
from sqlite_timing import Connection, attach
from sqlite_write import BUSY_WAIT, CommitBusy, begin, commit, is_busy
from work_repository import Conflict
from work_admission import shared


WORKFLOW_TABLES = {'ax_workflows', 'ax_workflow_events', 'ax_schedules', 'ax_workflow_meta'}


class Writer(Connection):
    """Validate the file format after SQLite grants this writer its lock."""

    protected_format = False
    workflow = False
    legacy_workflow = False

    def execute(self, sql, parameters=(), /):
        result = super().execute(sql, parameters)
        if sql.strip().rstrip(';').upper() in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'):
            try:
                self.protected_format = activate(
                    self, workflow=self.workflow, legacy_workflow=self.legacy_workflow)
            except BaseException:
                self.rollback()
                raise
        return result


def connect(path, *, timeout=.1, create=False, workflow=False, legacy_workflow=False, strict_refs=False):
    file = canonical(path, create=create)
    db = sqlite3.connect(file.as_uri()+'?mode=rw', uri=True, timeout=timeout, factory=Writer)
    try:
        db.workflow = workflow
        db.legacy_workflow = legacy_workflow
        db.execute('PRAGMA synchronous=FULL')
        if strict_refs:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA trusted_schema=OFF')
        attach(db)
        return db
    except BaseException:
        db.close()
        raise


def recover_interrupted_read(path):
    """Let SQLite itself recover a hot journal before the startup backup probe.

    Only open an existing file. Do not initialize or upgrade any business
    tables, start a write transaction, or remove sidecars ourselves.
    """
    file = canonical(path, create=False)
    key = identity(file)[0]
    lock = host_folder()/'workbench-write-locks'/(key+'.lock')
    with shared.writing(), lock_file(lock, None, timeout=BUSY_WAIT):
        if identity(file)[0] != key:
            raise Conflict('启动恢复时资料库已变化，请核对资料位置后重试')
        with closing(sqlite3.connect(file.as_uri()+'?mode=rw', uri=True, timeout=10)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall()


def upgraded(db):
    return db.execute("""SELECT 1 FROM sqlite_schema WHERE type='table' AND
                        name IN ('host_format','daily_migration_keys','warehouse_stage_heads')""").fetchone() is not None


def validate_format(db, *, workflow=False, schema='main', legacy_workflow=False):
    """Check format markers without scanning business records or taking a write lock."""
    database = '"' + schema.replace('"', '""') + '"'
    if workflow:
        tables = {row[0] for row in db.execute(f"SELECT name FROM {database}.sqlite_schema WHERE type='table'")}
        if not tables:
            return set()
        if (legacy_workflow and 'ax_workflows' in tables
                and tables < WORKFLOW_TABLES and 'ax_workflow_meta' not in tables
                and not db.execute(f"""SELECT 1 FROM {database}.sqlite_schema WHERE type='trigger'
                                      AND instr(lower(sql),'writer_version')>0""").fetchone()):
            return set()
        if tables != WORKFLOW_TABLES or [row[0] for row in db.execute(f'SELECT version FROM {database}.ax_workflow_meta')] != [1]:
            raise Conflict('翱象批次资料格式不兼容，请从原版本核对原作业')
        return tables
    tables = {row[0] for row in db.execute(f"""SELECT name FROM {database}.sqlite_schema WHERE type='table' AND
              name IN ('host_format','daily_migration_keys','daily_cutover_changes','warehouse_stage_heads')""")}
    if 'host_format' in tables:
        if [row[0] for row in db.execute(f'SELECT version FROM {database}.host_format')] != [1]:
            raise Conflict('此资料格式超出本修复版支持范围，请使用建立该资料的工作台')
    migration = tables & {'daily_migration_keys', 'daily_cutover_changes'}
    if migration:
        if len(migration) != 2 or 'warehouse_stage_heads' not in tables:
            raise Conflict('仓单迁移资料标记不完整，请先核对原迁移记录')
    return tables


def activate(db, *, workflow=False, schema='main', legacy_workflow=False):
    if not db.in_transaction:
        raise RuntimeError('须在本次写事务内核验资料格式')
    tables = validate_format(db, workflow=workflow, schema=schema, legacy_workflow=legacy_workflow)
    if 'host_format' in tables:
        db.create_function('host_writer_version', 0, lambda: 1, deterministic=True)
    if 'ax_workflow_meta' in tables or 'daily_migration_keys' in tables:
        db.create_function('daily_writer_version', 0, lambda: 1, deterministic=True)
    return bool(tables)


@contextmanager
def transaction(path, cancel=None, *, timeout=.1, create=False, workflow=False, legacy_workflow=False,
                operation=None, progress=None, deadline=None, strict_refs=False):
    def sqlite_wait(phase, exc):
        timing.setdefault('sqlite_busy', {}).setdefault(phase, getattr(exc, 'sqlite_errorcode', None))
        if progress is not None:
            progress('资料库暂忙，正在等待'+('提交本单' if phase=='COMMIT' else '写入'))

    def open_writer(until):
        # An exclusive reader/writer can block the initial PRAGMA before BEGIN.
        # Only reopen here, before the caller's business SQL has had a chance to run.
        while True:
            checkpoint(cancel)
            try:
                return connect(path, timeout=timeout, create=create, workflow=workflow,
                               legacy_workflow=legacy_workflow, **({'strict_refs': True} if strict_refs else {}))
            except sqlite3.OperationalError as exc:
                if not operation or not is_busy(exc) or time.monotonic() >= until:
                    raise
                if 'connect' not in timing.get('sqlite_busy', {}):
                    sqlite_wait('connect', exc)
                time.sleep(.025)

    turn = nullcontext()
    timing = {}
    phase = 'queue'
    if operation:
        path = canonical(path, create=create)
        key = identity(path)[0]
        timing.update(operation=operation, thread_id=threading.get_ident(), writer_queued_ns=time.time_ns())
        lock = host_folder()/'workbench-write-locks'/(key+'.lock')
        turn = lock_file(lock, cancel, timeout=BUSY_WAIT,
                         **({'interval': .004} if operation=='odc.month.block' else {}),
                         on_wait=(lambda: progress('正在等待同一资料库的前序写入')) if progress is not None else None)
    try:
        with shared.writing(), turn:
            phase = 'connect'
            if operation:
                timing['writer_turn_ns'] = time.time_ns()
            begin_until = time.monotonic() + BUSY_WAIT
            if deadline is not None:
                begin_until = min(begin_until, deadline)
            with closing(open_writer(begin_until)) as db, db:
                if operation:
                    db._workbench_timing = timing
                try:
                    phase = 'BEGIN'
                    begin(db, cancel, deadline=begin_until if operation else deadline,
                          on_wait=(lambda exc: sqlite_wait('BEGIN', exc)) if operation else None)
                    phase = 'SQL'
                    yield db
                    if (operation or deadline is not None) and db.in_transaction:
                        phase = 'COMMIT'
                        # The caller has crossed its final cancellation checkpoint.
                        commit(db, None, deadline=deadline, on_wait=(lambda exc: sqlite_wait('COMMIT', exc)) if operation else None)
                except sqlite3.OperationalError as exc:
                    if operation and is_busy(exc):
                        timing.setdefault('sqlite_busy', {}).setdefault(phase, getattr(exc, 'sqlite_errorcode', None))
                    raise
    except (sqlite3.OperationalError, CommitBusy, FileLockBusy) as exc:
        if operation and (is_busy(exc) or isinstance(exc, (CommitBusy, FileLockBusy))):
            cause = exc.__cause__ or exc
            logging.getLogger(__name__).info('workbench busy op=%s phase=%s code=%s', operation, phase,
                                              getattr(cause, 'sqlite_errorcode', None))
        raise
