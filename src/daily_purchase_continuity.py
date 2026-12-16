"""Only hand off a human-confirmed payment to a local preview.

The business transaction owns the request. The workflow store owns the actual
preview and enforces uniqueness under its own write lock. Recovery reconciles
those two records by the original order identities and payment snapshots.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3


def request_key(heads):
    scope = [(h['oid'], h['warehouse'], h['revision'], h.get('execution_epoch'), h.get('visibility_token', 0),
              h['digest'], h['preview_payment']['version'], h['preview_payment']['digest'],
              h.get('payment_online')) for h in heads]
    return hashlib.sha256(json.dumps(scope, separators=(',', ':')).encode()).hexdigest()


def register(db, receipts):
    from aoxiang_preview_scope import payment_heads
    from aoxiang_workflows import HEAD_FIELDS
    heads = payment_heads(receipts)
    if not heads or not any(r['changed'] and r['stage'] == 'payment' for r in receipts):
        return
    for head in heads:
        kind = db.execute('SELECT kind FROM normal_orders WHERE oid=?', (head['oid'],)).fetchone()
        if not kind or kind[0] != 'normal_model':
            return
    # No product rows, account details, review data or external credentials.
    fields = (*HEAD_FIELDS, 'execution_epoch', 'kind', 'preview_payment', 'payment_online')
    compact = [{k: h[k] for k in fields if k in h} for h in heads]
    db.execute('''CREATE TABLE IF NOT EXISTS daily_purchase_handoffs(
                    request TEXT PRIMARY KEY, heads TEXT NOT NULL)''')
    db.execute('INSERT OR IGNORE INTO daily_purchase_handoffs VALUES(?,?)',
               (request_key(heads), json.dumps(compact, ensure_ascii=False)))


def pending(path):
    file = Path(path).resolve()
    if not file.is_file():
        return []
    with closing(sqlite3.connect(file.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_purchase_handoffs'").fetchone():
            return []
        result = []
        for key, data in db.execute('SELECT request,heads FROM daily_purchase_handoffs ORDER BY rowid'):
            heads = json.loads(data)
            if not heads or request_key(heads) != key:
                raise ValueError('付款接续记录与原仓单不一致，请从已付款范围核对')
            result.append(heads)
        return result


def acknowledge(path, key):
    from workbench_writer import transaction
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_purchase_handoffs'").fetchone():
            return
        if not db.execute('SELECT 1 FROM daily_purchase_handoffs WHERE request=?', (key,)).fetchone():
            return
    with transaction(path, operation='daily-purchase-handoff') as db:
        db.execute('DELETE FROM daily_purchase_handoffs WHERE request=?', (key,))


def monitor_basis(item):
    """Take the frozen component identity, not the latest order for that shop."""
    package, head = item['package'], item['head']
    payment = item['expected_payment']
    raw = Path(package['package_file']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != package['package_sha256']:
        raise ValueError('原采购任务文件摘要不符，请核对采购预览')
    intent = json.loads(raw)
    basis = intent['basis']
    expected = dict(number=head['number'], warehouse=head['warehouse'], store=head['store'],
                    oid=head['oid'], revision=head['revision'], signedDigest=head['digest'],
                    visibilityToken=head['visibility_token'], paymentVersion=payment['version'],
                    paymentDigest=payment['digest'])
    if intent['id'] != package['id'] or any(basis.get(k) != v for k,v in expected.items()):
        raise ValueError('采购预览与原仓单或付款版本不符，请核对后再授权')
    return basis



def reconcile(path, store, heads, progress, cancel):
    """Reconcile *before* enqueue. Even a lost queue COMMIT reply is read back.

    The accepted payment key is not a permission to upload. A replacement is
    restricted to a demonstrably unsubmitted preview of that same order.
    """
    from aoxiang_preview_scope import MAX_ORDERS, enqueue, inspect_scope
    from aoxiang_workflow_ui import replace_unsubmitted_preview
    from platform_order_scope import groups
    from special_settlement import resolve_head
    from runtime_support import checkpoint

    original=request_key(heads)
    values={}
    rows=[]
    for h in heads:
        checkpoint(cancel)
        try:
            value=resolve_head(path,h)
            values.setdefault((value['oid'],value['warehouse']),value)
        except ValueError as exc:
            rows.append(dict(head=h,state='blocked',message=str(exc)))
    materialized=list(values.values())
    if materialized:
        rows.extend(inspect_scope(path,store.folder,materialized,progress=progress,cancel=cancel))
    jobs=[]
    started=set()

    def create(subset):
        if not subset:
            return
        checkpoint(cancel)
        ready=[{**row['head'],'preview_payment':row['payment']} for row in subset]
        try:
            job=enqueue(store,ready,progress=progress,cancel=cancel)
        except ValueError as exc:
            # An identity can change between the initial read and the queue
            # write. A new inspection, never a replay of the old selection.
            if len(subset)==1:
                latest,=inspect_scope(path,store.folder,ready,cancel=cancel)
                if latest['state']=='ready':
                    subset[0].update(state='blocked',message=str(exc))
                else:
                    subset[0].update(latest)
                return
            midpoint=len(subset)//2
            create(subset[:midpoint])
            create(subset[midpoint:])
        else:
            jobs.append(job)
            started.update(h['number'] for h in ready)

    ready=[r for r in rows if r['state']=='ready']
    for entries in groups(path,ready,lambda r:r['head']).values():
        for start in range(0,len(entries),MAX_ORDERS):
            create(entries[start:start+MAX_ORDERS])
    for row in rows:
        checkpoint(cancel)
        if row['state']=='original' and row.get('batch') and row['head'].get('preview_payment'):
            try:
                updated=replace_unsubmitted_preview(path,store,row,cancel)
            except ValueError as exc:
                row.update(requires_review=True,message=str(exc))
                continue
            if updated:
                jobs.append(updated)
                started.add(row['head']['number'])
    originals=list(dict.fromkeys(row['batch'] for row in rows if row.get('batch')
        and row['state']=='original' and row['head']['number'] not in started and not row.get('requires_review')))
    acknowledge(path,original)
    return dict(rows=rows,jobs=jobs,ready=len(started),originals=originals)
