"""Explicit, format-checked writer for backported workbench transactions."""
from contextlib import closing, contextmanager
import sqlite3

from sqlite_identity import canonical
from sqlite_timing import Connection, attach
from sqlite_write import begin
from work_repository import Conflict


WORKFLOW_TABLES = {'ax_workflows', 'ax_workflow_events', 'ax_schedules', 'ax_workflow_meta'}


class Writer(Connection):
    """Validate the file format after SQLite grants this writer its lock."""

    protected_format = False
    workflow = False

    def execute(self, sql, parameters=(), /):
        result = super().execute(sql, parameters)
        if sql.strip().rstrip(';').upper() in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'):
            try:
                self.protected_format = activate(self, workflow=self.workflow)
            except BaseException:
                self.rollback()
                raise
        return result


def connect(path, *, timeout=.1, create=False, workflow=False):
    file = canonical(path, create=create)
    db = sqlite3.connect(file.as_uri()+'?mode=rw', uri=True, timeout=timeout, factory=Writer)
    try:
        db.workflow = workflow
        db.execute('PRAGMA synchronous=FULL')
        attach(db)
        return db
    except BaseException:
        db.close()
        raise


def upgraded(db):
    return db.execute("""SELECT 1 FROM sqlite_schema WHERE type='table' AND
                        name IN ('host_format','daily_migration_keys','warehouse_stage_heads')""").fetchone() is not None


def activate(db, *, workflow=False):
    if not db.in_transaction:
        raise RuntimeError('须在本次写事务内核验资料格式')
    if workflow:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not tables:
            return False
        if tables != WORKFLOW_TABLES or [row[0] for row in db.execute('SELECT version FROM ax_workflow_meta')] != [1]:
            raise Conflict('翱象批次资料格式不兼容，请从原版本核对原作业')
        db.create_function('daily_writer_version', 0, lambda: 1, deterministic=True)
        return True
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_schema WHERE type='table' AND
              name IN ('host_format','daily_migration_keys','daily_cutover_changes','warehouse_stage_heads')""")}
    if 'host_format' in tables:
        if [row[0] for row in db.execute('SELECT version FROM host_format')] != [1]:
            raise Conflict('此资料格式超出本修复版支持范围，请使用建立该资料的工作台')
        db.create_function('host_writer_version', 0, lambda: 1, deterministic=True)
    migration = tables & {'daily_migration_keys', 'daily_cutover_changes'}
    if migration:
        if len(migration) != 2 or 'warehouse_stage_heads' not in tables:
            raise Conflict('仓单迁移资料标记不完整，请先核对原迁移记录')
        db.create_function('daily_writer_version', 0, lambda: 1, deterministic=True)
    return bool(tables)


@contextmanager
def transaction(path, cancel=None, *, timeout=.1, create=False):
    with closing(connect(path, timeout=timeout, create=create)) as db, db:
        begin(db, cancel)
        yield db
