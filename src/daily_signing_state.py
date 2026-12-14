"""Restore a draft's own signed warehouses. No state is inferred from the day alone."""
from collections import defaultdict
from contextlib import closing
import logging
import sqlite3

import work_repository as wr

IDENTITY = ('day', 'store', 'oid', 'warehouse', 'number', 'revision', 'digest',
            'child_revision', 'snapshot_digest', 'execution_epoch')


def writable(host):
    return not host.readonly and host.job_day == wr.today() and not host.input_dirty


def key(head):
    return tuple(head.get(k) for k in IDENTITY)


def files_match(receipt, heads):
    """A damaged/partial/mixed receipt cannot silently add another shop to the scope."""
    expected = {key(h) for h in heads}
    files = receipt.get('files') or ()
    seen = set()
    for item in files:
        head = item.get('head') or {}
        if any(item.get(k) != head.get(k) for k in ('day', 'store', 'warehouse')):
            return False
        token = key(head)
        if token not in expected or token in seen:
            return False
        seen.add(token)
    return bool(seen)


def active_heads(db, parents):
    import archive_orders
    import warehouse_execution
    hidden = {k: v for oid in {p['oid'] for p in parents}
              for k, v in archive_orders.states(db, oid=oid).items()}
    return [h for h in warehouse_execution.heads(db, parents, with_names=False)
            if not hidden.get((h['oid'], h['warehouse']), {}).get('deleted')]


def require_current(path, heads):
    """Recheck after the file chooser too. A different window may have revised a child."""
    import warehouse_execution as execution
    from warehouse_orders import child_number
    if not heads:
        raise wr.Conflict('本轮没有可用的签发仓单。')
    with closing(wr.read_connection(path, timeout=.25)) as db:
        db.execute('BEGIN')
        for h in heads:
            execution.validate_visibility(db, h)
            parent = db.execute("SELECT day,store,number FROM normal_orders "
                                "WHERE oid=? AND kind='normal_model'", (h['oid'],)).fetchone()
            if not parent or (parent[0], parent[1], child_number(parent[2], h['warehouse'])) != (
                    h['day'], h['store'], h['number']):
                raise wr.Conflict('门店或仓单号已变更，请按原补货单号在订单跟踪核对。')
            if execution.has_parent(db, h['oid']):
                active = db.execute(
                    'SELECT source_revision,child_revision,snapshot_digest FROM warehouse_execution_revisions '
                    'WHERE oid=? AND warehouse=? AND source_revision=?',
                    (h['oid'], h['warehouse'], h['revision'])).fetchone()
                if active != (h['revision'], h.get('child_revision'), h.get('snapshot_digest')):
                    raise wr.Conflict('签发仓单已变更。请按原补货单号到订单跟踪核对当前版本。')


def _own_export(path, receipt, revision):
    """For pre-r88 exports require the exact work revision embedded in each signed order."""
    if 'work_revision' in receipt:
        return receipt['work_revision'] == revision
    if not receipt.get('signed'):
        return False
    import storage_chunks
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        refs = {(f['head']['oid'], f['head']['revision'], f['head']['digest'])
                for f in receipt['files']}
        for oid, version, digest in refs:
            row = db.execute('SELECT payload FROM normal_revisions WHERE oid=? AND revision=? AND digest=?',
                             (oid, version, digest)).fetchone()
            field = ('work_revision',)
            if not row or storage_chunks.load(row[0], db, paths=[field], binding=digest).get(field) != revision:
                return False
    return True


def resume(path, record, cancel=None):
    # Run on the existing work-I/O process. Never hash a day's rows on the GUI thread.
    import normal_orders
    import export_receipts
    from preissue import draft_needs_review
    from runtime_support import checkpoint

    payload, day = record['payload'], record['day']
    if day != wr.today() or payload.get('input_dirty') or not payload.get('results'):
        return
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='normal_orders'").fetchone():
            return
        parents = [{'store': s, 'oid': oid, 'digest': digest}
                   for s, oid, digest in db.execute(
                       "SELECT o.store,o.oid,r.digest FROM normal_orders o JOIN normal_revisions r "
                       "ON r.oid=o.oid AND r.revision=o.current WHERE o.day=? AND o.kind='normal_model'", (day,))
                   if s in payload['results'] and payload.get('states', {}).get(s, {}).get('state') == '已完成']
        if not parents:
            return
        children = active_heads(db, parents)

    by_store = defaultdict(list)
    for h in children:
        by_store[h['store']].append(h)
    signed, matched = [], []
    for parent in parents:
        checkpoint(cancel)
        code = parent['store']
        result = payload['results'][code]
        if draft_needs_review(result, payload.get('preissue_drafts', {}).get(code)):
            continue
        digest = normal_orders.fingerprint_owned(result, payload.get('new_focus'))
        if digest != parent['digest']:
            continue
        active = [h for h in by_store[code] if h['digest'] == digest]
        if active:
            signed.append(dict(store=code, warehouse_heads=active))
            matched.extend(active)
    if not signed:
        return
    # Transfer evidence outside the editable payload. Never pick an export by date alone.
    record['verified_signatures'] = signed
    if not record.get('revision'):
        return
    try:
        for receipt in export_receipts.recent(path):
            checkpoint(cancel)
            if (receipt.get('kind') == 'merchant' and not receipt.get('pending_signature')
                    and files_match(receipt, matched)
                    and _own_export(path, receipt, record['revision'])):
                record['verified_export'] = receipt
                return
    except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
        logging.warning('签发版本已核对，未恢复不完整的导出记录', exc_info=True)
