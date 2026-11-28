"""Opt the file-payment transaction into the supported upgraded database formats."""
import sqlite3

from daily_order_rounds import current, daily, exists, scope_token
from sqlite_identity import canonical
from sqlite_timing import Connection, attach
from work_repository import Conflict


def is_import(plan):
    return bool(plan.get('files') and plan['plans']) and not plan.get('daily_payment_claim') and all(
        p['stage'] == 'payment' and not p['payload'].get('manual_correction')
        for p in plan['plans']
    )


def canonical_payment_path(path):
    return canonical(path, create=False)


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
    """Check the format under the same SQLite write lock as the business save."""
    if not db.in_transaction:
        raise RuntimeError('付款保存须在原事务内核验资料格式')
    if not upgraded(db):
        return False
    if exists(db, 'host_format'):
        if db.execute('SELECT version FROM host_format').fetchall() != [(1,)]:
            raise Conflict('此资料格式超出本修复版支持范围，请使用建立该资料的工作台')
        db.create_function('host_writer_version', 0, lambda: 1, deterministic=True)
    if exists(db, 'daily_migration_keys') and exists(db, 'daily_cutover_changes'):
        db.create_function('daily_writer_version', 0, lambda: 1, deterministic=True)
    return True


def preview_basis(db, head):
    if upgraded(db) and daily(db, head):
        return scope_token(db, head, 'payment')
    return None


def check_preview(db, item):
    expected = preview_basis(db, item['head'])
    if expected != item.get('payment_warehouse_basis'):
        raise Conflict('付款预览后仓单或资料格式已更新，请重新读取原付款文件并核对保存')
    if expected is not None:
        pointer = current(db, item['head'], 'payment')
        if pointer and not item['changed'] and item['expected'] <= pointer['floor']:
            raise Conflict('这笔付款已随仓单改版转入历史，请在新版核对原付款依据')
