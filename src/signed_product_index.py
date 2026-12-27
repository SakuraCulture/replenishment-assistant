"""Derived, read-only projection of a verified warehouse revision.

Even a hit must still have an active warehouse source in this database, the
original revision and manifest, and every single unchanged compressed block.
Kept separate from authorization, prices in later ledgers and allocations.
"""
from contextlib import closing
from hashlib import sha256
import sqlite3

import fulfillment_io_policy as policy
import fulfillment_row_cache as cache
from io_stages import timed, trace
import storage_chunks as chunks
import warehouse_execution as execution


def _leaves(tree):
    kind, nodes = tree[:2]
    if kind == 'ref':
        yield nodes, tree[2]
    elif kind == 'dict':
        for _, child in nodes:
            yield from _leaves(child)
    elif kind in ('array', 'map'):
        for child in nodes:
            yield from _leaves(child)
    else:
        raise ValueError('未知的签发快照内容')


@timed
def index(db, database, head):
    """Owned read transaction also covers the authoritative full read on a miss."""
    try:
        if not db.in_transaction or not policy.read(db).imports:
            return None
        if not head.get('warehouse') or not execution.has_parent(db, head['oid']):
            return None
        _, digest, saved, raw = execution.active_snapshot_source(db, head)
        if head.get('snapshot_digest', digest) != digest:
            return None
        manifest = chunks.require_manifest(raw)
        if manifest.get('binding') != digest or manifest['size'] > 48*cache.MiB:
            return None
        facts = []
        size = 0
        for key, length in dict.fromkeys(_leaves(manifest['tree'])):
            row = db.execute('SELECT size,data FROM snapshot_chunks WHERE hash=?', (key,)).fetchone()
            if row is None or row[0] != length:
                return None
            facts.append(sha256(row[1]).hexdigest())
            size += len(row[1])
        trace('核对签发商品投影来源', blocks=len(facts), bytes=size)
        basis = [head[k] for k in ('oid','day','store','warehouse','revision','digest')]
        basis.extend([saved, digest, sha256(raw).hexdigest(), facts])
        return cache.address(database, 'signed-products', 'r130.1', basis)
    except (TypeError, KeyError, ValueError, OSError, IndexError, sqlite3.Error):
        return None


def remember(entry, order):
    if not entry:
        return
    try:
        from lifecycle_facts import product_columns
        projection = product_columns(order, order['warehouse'], False)
        if cache.write(entry, projection):
            trace('留存已验证签发商品投影', rows=len(projection['products']))
    except (TypeError, KeyError, ValueError, ArithmeticError, MemoryError):
        # Reading a projection is optional. The original reader is authoritative.
        trace('保留原读取方式')


@timed
def lookup(repo, head):
    with closing(repo.work.connect()) as db:
        db.execute('BEGIN')
        entry = index(db, repo.work.path, head)
        if entry:
            value = cache.read(entry)
            if (isinstance(value, dict) and set(value) <= {'products','store_consumable_skus'}
                    and isinstance(value.get('products'), dict)):
                trace('复用签发商品投影', rows=len(value['products']))
                return value
        order = execution.get_order(repo, head, view='export', db=db)
    if not order or order['digest'] != head['digest']:
        from work_repository import Conflict
        raise Conflict('签发快照已变化')
    from lifecycle_facts import product_columns
    value = product_columns(order, head['warehouse'], False)
    if entry:
        cache.write(entry, value)
    return value
