"""Explicit, format-checked writer for backported workbench transactions."""
from contextlib import closing, contextmanager
import sqlite3

from daily_order_rounds import exists
from sqlite_identity import canonical
from sqlite_timing import Connection, attach
from sqlite_write import begin
from work_repository import Conflict


def connect(path, *, timeout):
    db = sqlite3.connect(path, timeout=timeout, factory=Connection)
    try:
        attach(db)
        return db
    except BaseException:
        db.close()
        raise


def upgraded(db):
    return any(exists(db, table) for table in ('host_format', 'daily_migration_keys', 'warehouse_stage_heads'))


def activate(db):
    if not db.in_transaction:
        raise RuntimeError('须在本次写事务内核验资料格式')
    if not upgraded(db):
        return False
    if exists(db, 'host_format'):
        if db.execute('SELECT version FROM host_format').fetchall() != [(1,)]:
            raise Conflict('此资料格式超出本修复版支持范围，请使用建立该资料的工作台')
        db.create_function('host_writer_version', 0, lambda: 1, deterministic=True)
    if exists(db, 'daily_migration_keys') and exists(db, 'daily_cutover_changes'):
        db.create_function('daily_writer_version', 0, lambda: 1, deterministic=True)
    return True


@contextmanager
def transaction(path, cancel=None):
    with closing(connect(canonical(path, create=False), timeout=.1)) as db, db:
        begin(db, cancel)
        activate(db)
        yield db
