"""Document-derived home progress. No manual follow-up flags or partial stages."""
import hashlib, json, sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
import work_repository as wr
import archive_orders as ao
import history_snapshot
from lifecycle_facts import current, legacy_return
from app_defaults import WAREHOUSES
from result_semantics import SIGNED_GROUPS, order_quantity, signed_rows
from lifecycle_rules import JST_ORDER, basis_token, document_summary
from lifecycle_stages import CURRENT as ALL_STAGES, STATUSES, progress_state
from jst_shipping import read as read_shipments
from order_keys import warehouse_revision
import receipt_history
import warehouse_execution as execution
from normal_orders import read_repository as repository
from runtime_support import checkpoint
from query_scope import oid_batches


DOCUMENT_STAGES = (*ALL_STAGES, JST_ORDER)


class SnapshotChanged(wr.Conflict):
    """A committed change invalidated the tracking reader's projection."""


def _summary(db, head, stage, document, versions, cancel, fulfilment, prior=None):
    summary = document_summary(document)
    if not fulfilment or not summary:
        return summary
    from fulfillment_data import document_facts
    prices = None
    if stage == 'operations' and not summary['pending']:
        prior_version = versions.get((*warehouse_revision(head), 'return'))
        if prior_version is not None:
            if not prior or basis_token(prior)['version'] != prior_version:
                prior = current(db, head, 'return', prior_version)
            if prior and basis_token(prior) == summary['dependencies'].get('return'):
                prices = prior['payload'].get('basis', {}).get('products')
    summary['fulfilment'] = document_facts(document, stage, cancel, signed_products=prices)
    return summary


def _cold_summaries(db, idx, selected, visibility, versions, keys, cached, cancel, *, fulfilment=False):
    """Decode fixed signed versions without holding a workbench read lock.

    Only the tracking worker retries a changed snapshot. Never cache results
    from different commits, even when an auxiliary tracking DB is unavailable.
    """
    pending = []
    for head in selected:
        warehouse = head.get('warehouse')
        if not warehouse or not head.get('snapshot_digest') or visibility.get((head['oid'], warehouse), {}).get('deleted'):
            continue
        for stage in ('return', 'operations'):
            identity = (*warehouse_revision(head), stage)
            key = keys.get(identity)
            hit = cached.get(key)
            if key is not None and not (hit and '"payment_projection"' not in hit[0]
                                        and hashlib.sha256(hit[0].encode()).hexdigest() == hit[1]):
                pending.append((head, stage, versions[identity], key))
    if not pending:
        return
    version = db.execute('PRAGMA data_version').fetchone()
    db.rollback()
    prepared = {}
    previous = None
    for head, stage, fixed, key in pending:
        checkpoint(cancel)
        # Both stages are self-contained. Payment proofs, active generations
        # and retained receipts still require the original read transaction.
        document = current(db, head, stage, fixed)
        # A return and its dependent operation can be adjacent. The signed
        # reference includes the revision and warehouse. Never share a price
        # basis with the next warehouse, even if both orders have the same SKU.
        prior = previous[1] if previous and previous[0] == warehouse_revision(head) else None
        summary = _summary(db, head, stage, document, versions, cancel, fulfilment, prior)
        previous = (warehouse_revision(head), document) if fulfilment and stage == 'return' else None
        del document, prior
        text = json.dumps(summary, ensure_ascii=False)
        prepared[key] = (text, hashlib.sha256(text.encode()).hexdigest())
    checkpoint(cancel)
    db.execute('BEGIN')
    # Pin the new snapshot before comparing on the same connection.
    db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()
    if db.execute('PRAGMA data_version').fetchone() != version:
        raise SnapshotChanged('仓单作业状态持续变化，原办理范围已保留，请稍后点「查询」。')
    idx.executemany('INSERT OR REPLACE INTO lifecycle_projection VALUES(?,?,?)',
                    ((key, *value) for key, value in prepared.items()))
    cached.update(prepared)


def _signed_parts(profile, rows, needs_legacy):
    found = {}
    for group, row in signed_rows(rows, profile):
        warehouse = ao.warehouse(row)
        groups = found.setdefault(warehouse, {})
        if needs_legacy:
            groups.setdefault(group, {})[row['E']] = {'quantity': order_quantity(row)}
    parts = []
    for warehouse in (*WAREHOUSES, ao.LEGACY):
        if warehouse not in found:
            continue
        part = {'warehouse': warehouse}
        if needs_legacy:
            products = {}
            for group in (*SIGNED_GROUPS,'政策单'):
                products.update(found[warehouse].get(group, {}))
            part['products'] = products
        parts.append(part)
    return parts


def read(path, cache, request, cancel=None, progress=lambda _: None, *, metrics=None):
    start = request.get('from', ''); end = request.get('to', '')
    for value in (start, end):
        if value: date.fromisoformat(value)
    if start and end and start > end: raise ValueError('起始日期不能晚于结束日期')
    order_kind = request.get('order_kind','normal_model')
    repo = repository(path); heads = repo.headers(order_kind=order_kind); cache = Path(cache); cache.parent.mkdir(parents=True, exist_ok=True)
    records = [];basis_tokens={};source=str(Path(path).resolve())
    track_platform=request.get('platform_tracking',False)
    fulfilment = bool(request.get('_fulfillment'))
    if fulfilment:
        from fulfillment_data import document_facts
    if track_platform:import order_tracking_refs
    terms=request.get('search','').strip().lower().split()
    selected = [h for h in heads if (not start or h['day'] >= start) and (not end or h['day'] <= end)]
    if request.get('_profile_store'):
        selected = [h for h in selected if h['store'] == request['_profile_store']]
    selected_parents=list(selected)
    with closing(sqlite3.connect(cache)) as idx, closing(wr.read_connection(path, timeout=10)) as db:
        db.execute('BEGIN'); visibility = ao.states(db)
        managed=execution.managed(db,(h['oid'] for h in selected))
        managed_heads=execution.heads(db,[h for h in selected if h['oid'] in managed],include_material=order_kind!='normal_model',with_summary=fulfilment) if managed else []
        by_parent={}
        for h in managed_heads:by_parent.setdefault(h['oid'],[]).append(h)
        selected=[child for h in selected for child in (by_parent.get(h['oid'],[]) if h['oid'] in managed else [h])]
        idx.execute('CREATE TABLE IF NOT EXISTS lifecycle_projection(k TEXT PRIMARY KEY,payload TEXT,sha TEXT)')
        versions = {}
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        routes={};legacy_keys=set()
        for placeholders,oids in oid_batches(h['oid'] for h in selected):
            if 'lifecycle_routes' in tables:routes.update(((o,r),v) for o,r,v in db.execute('SELECT oid,revision,version FROM lifecycle_routes WHERE oid IN ('+placeholders+')',oids))
            if 'merchant_feedback' in tables:legacy_keys.update(db.execute('SELECT DISTINCT oid,revision FROM merchant_feedback WHERE oid IN ('+placeholders+')',oids))
        if 'lifecycle_versions' in tables:
            for placeholders,oids in oid_batches(h['oid'] for h in selected):
                checkpoint(cancel)
                versions.update(((o,r,w,s),v) for o,r,w,s,v in db.execute('SELECT oid,revision,warehouse,stage,MAX(version) FROM lifecycle_versions WHERE oid IN ('+placeholders+') GROUP BY oid,revision,warehouse,stage',oids))
        if 'jst_allocation_rounds' in tables:
            for placeholders,oids in oid_batches(h['oid'] for h in selected):
                for o,r,w,payment,receipt in db.execute(
                    'SELECT oid,revision,warehouse,payment_version,receipt_version FROM jst_allocation_rounds WHERE oid IN ('+placeholders+')',oids):
                    for stage,floor in (('payment',payment),('receipt',receipt)):
                        identity=(o,r,w,stage)
                        if versions.get(identity,0)<=floor:
                            versions.pop(identity,None)
        retained_candidates = set()
        if 'warehouse_stage_heads' in tables:
            for marks, oids in oid_batches(h['oid'] for h in selected):
                for oid, revision, warehouse, stage, floor in db.execute(
                    'SELECT oid,source_revision,warehouse,stage,floor FROM warehouse_stage_heads WHERE oid IN ('+marks+')',oids):
                    identity=(oid,revision,warehouse,stage)
                    if versions.get(identity,0)<=floor:
                        if stage == 'receipt' and identity in versions:
                            retained_candidates.add(identity)
                        versions.pop(identity,None)
        shipments = read_shipments(db,(o for o,r,w,s in versions if s=='payment'),cancel)
        older=set()
        selected_revisions={(h['oid'],h.get('warehouse')):h['revision'] for h in selected}
        active_generations={}
        if 'jst_active' in tables:
            for marks,oids in oid_batches(o for o,r,w,s in versions if s==JST_ORDER):
                active_generations.update(((o,w),gid) for o,w,gid in db.execute(
                    'SELECT oid,warehouse,gid FROM jst_active WHERE oid IN ('+marks+')',oids))

        def document_key(identity):
            oid, _, warehouse, stage = identity
            prefix=('financial-v2' if track_platform else 'financial-v2-local') if stage=='payment' else 'lifecycle-v2'
            projection='fulfillment-6/' if stage=='receipt' else 'fulfillment-5/' if stage==JST_ORDER else 'fulfillment-3/'
            parts=[(projection+prefix) if fulfilment else prefix,source,*identity,versions[identity]]
            if stage==JST_ORDER:
                parts.append(active_generations.get((oid,warehouse)))
            return wr.dumps(parts)

        doc_keys={}
        for oid,revision,warehouse,stage in versions:
            if revision!=selected_revisions.get((oid,warehouse),selected_revisions.get((oid,None))):older.add((oid,warehouse))
            elif stage in DOCUMENT_STAGES:
                key=(oid,revision,warehouse,stage)
                doc_keys[key]=document_key(key)
        cached_documents={}
        for placeholders,keys in oid_batches(doc_keys.values()):
            checkpoint(cancel)
            cached_documents.update((key,(payload,sha)) for key,payload,sha in idx.execute(
                'SELECT k,payload,sha FROM lifecycle_projection WHERE k IN ('+placeholders+')',keys))
        if metrics is not None and order_kind == 'normal_model':
            _cold_summaries(db, idx, selected, visibility, versions, doc_keys, cached_documents, cancel,
                            fulfilment=fulfilment)
        for n, h in enumerate(selected):
            wh = h.get('warehouse')
            needs_legacy = ((h['oid'], h['revision']) in legacy_keys and
                            (not wh or (h['oid'], h['revision'], wh, 'return') not in versions))
            checkpoint(cancel)
            if (order_kind == 'normal_model' or fulfilment) and wh and h.get('snapshot_digest') and not needs_legacy:
                # The published warehouse head already establishes the scope.
                # Document-derived status does not need archived product rows.
                parts = [{'warehouse': wh, 'name': h['name']}]
                if metrics is not None:
                    metrics['header_orders'] += 1
            else:
                cache_parts = [2, source, h['oid'], h['revision'], h['digest'], needs_legacy]
                if wh:
                    cache_parts.extend([wh, h.get('snapshot_digest'), h.get('execution_epoch')])
                k = wr.dumps(cache_parts)
                hit = idx.execute('SELECT payload,sha FROM lifecycle_projection WHERE k=?', (k,)).fetchone()
                if hit and hashlib.sha256(hit[0].encode()).hexdigest() == hit[1]:
                    parts = json.loads(hit[0])
                else:
                    if metrics is not None:
                        metrics['snapshot_decodes'] += 1
                    result, _, parts = history_snapshot.read(
                        db, h, lambda profile, rows: _signed_parts(profile, rows, needs_legacy),
                        managed=bool(wh), cancel=cancel,
                    )
                    for part in parts:
                        part['name'] = result['store_name']
                    raw = json.dumps(parts, ensure_ascii=False)
                    idx.execute('INSERT OR REPLACE INTO lifecycle_projection VALUES(?,?,?)',
                                (k, raw, hashlib.sha256(raw.encode()).hexdigest()))
            for part in parts:
                wh = part['warehouse']; vis = visibility.get((h['oid'], wh), {})
                if vis.get('deleted'): continue
                head = {**h, 'warehouse': wh}; present = {s: (h['oid'], h['revision'], wh, s) in versions for s in ALL_STAGES}
                legacy = legacy_return(db, head, part['products']) if not present['return'] and (h['oid'],h['revision']) in legacy_keys else None
                if legacy: present['return'] = legacy['complete']
                summaries={}
                for s in DOCUMENT_STAGES:
                    version=versions.get((h['oid'],h['revision'],wh,s))
                    if version is None:summaries[s]=None;continue
                    with_number=track_platform and s=='payment'
                    identity=(*warehouse_revision(head),s)
                    doc_key=doc_keys.get(identity) or document_key(identity)
                    cached=cached_documents.get(doc_key)
                    # Historical correction depends on proof outside the sealed
                    # version. Do not cache it past a missing file or audit event.
                    if (cached and '"payment_projection"' not in cached[0]
                            and hashlib.sha256(cached[0].encode()).hexdigest()==cached[1]):summary=json.loads(cached[0])
                    else:
                        document=current(db,head,s,version)
                        summary=_summary(db,head,s,document,versions,cancel,fulfilment)
                        if with_number:
                            from aoxiang_payment_preflight import payment_row_status
                            summary['purchase_issue_code'], summary['purchase_issue'] = payment_row_status(document,cancel)
                            summary['jst_numbers']=order_tracking_refs.payment_numbers(document)
                        del document
                        text=json.dumps(summary,ensure_ascii=False)
                        idx.execute('INSERT OR REPLACE INTO lifecycle_projection VALUES(?,?,?)',(doc_key,text,hashlib.sha256(text.encode()).hexdigest()))
                    summaries[s]=summary
                required=routes.get((h['oid'],h['revision']),0)>=2 or present['operations']
                if request.get('_with_tokens'):basis_tokens[h['oid'],wh]={s:basis_token(d) for s,d in summaries.items()}
                retained = (receipt_history.retained(db,head,summaries['payment'])
                            if (*warehouse_revision(head),'receipt') in retained_candidates else None)
                if retained:
                    document, reference = retained
                    summary = document_summary(document)
                    if fulfilment:
                        summary['fulfilment'] = document_facts(document,'receipt',cancel)
                    summaries['receipt'] = summary
                    present['receipt'] = True
                shipment = shipments.get(warehouse_revision(head))
                status,next_stage,note,health=progress_state(summaries,legacy,required,shipment=shipment)
                old = (h['oid'],wh) in older
                parent_number=h.get('parent_number',h['number'])
                record = {**h, 'warehouse': wh, 'name': part['name'], 'number': ao.number(parent_number, wh), 'parent_number': parent_number, 'current_revision': h.get('current_revision',h['revision']), 'visibility_token': vis.get('token', 0), 'present': present, 'status': status, 'next': next_stage, 'old_revision': old, 'legacy_return': bool(legacy), 'legacy_incomplete': bool(legacy and not legacy['complete']), 'wait_days': max(0, (date.fromisoformat(wr.today()) - date.fromisoformat(h['saved'][:10])).days)}
                record.update(note=note,health=health,flow_version=2 if required else 1,shipment=shipment)
                payment_summary=summaries.get('payment') or {}
                record['paid_difference']=payment_summary.get('paid_difference',False)
                if audit:=payment_summary.get('payment_projection'):
                    record['payment_projection']=audit
                from order_keys import demand_basis
                record['demand_basis'] = demand_basis(summaries.get('return'), summaries.get('operations'))
                if retained:
                    record.update(retained_receipt=reference,note=receipt_history.note(reference))
                if fulfilment:
                    signed = record.pop('signed_summary', None) or {}
                    facts = {s: doc['fulfilment'] for s, doc in summaries.items() if health.get(s) and doc and doc.get('fulfilment')}
                    if signed:
                        facts['signed'] = {'value': signed.get('amount'), 'skus': signed.get('positive'),
                                           'saved': head.get('saved'), 'version': head.get('child_revision', head['revision']),
                                           'unpriced': signed.get('unpriced', 0),
                                           'quantity': (facts.get('return') or {}).get('signed_quantity')}
                        if signed.get('calculated_amount') is not None:
                            facts['model'] = {'value': signed['calculated_amount'], 'skus': signed.get('calculated_positive')}
                    purchase = (facts.get('receipt') or {}).get('purchase')
                    if purchase:
                        facts['purchase'] = purchase
                    if retained:
                        facts.setdefault('purchase', {})['source'] = reference['number']
                    record['fulfilment_facts'] = facts
                search = ' '.join(str(record[k]) for k in ('day', 'store', 'name', 'warehouse', 'number')).lower()
                if track_platform:
                    payment=summaries['payment'] or {}
                    received={} if retained else (summaries['receipt'] or {})
                    record['platform_tracking']={'jst_numbers':payment.get('jst_numbers',[]),
                        'payment_basis':(payment.get('version'),payment.get('digest')),
                        'receipt_basis':(received.get('version'),received.get('digest')),
                        'purchase_issue':payment.get('purchase_issue',''),'purchase_issue_code':payment.get('purchase_issue_code',''),
                        'payment_positive':payment.get('positive',0),'receipt_saved':bool(summaries['receipt'])}
                    records.append(record)
                elif all(t in search for t in terms):records.append(record)
            progress({'done': n+1, 'total': len(selected)})
        if track_platform:
            order_tracking_refs.attach(path,db,records,cancel)
            if terms:records=[r for r in records if order_tracking_refs.matches(r,terms)]
        # All rows have now been materialized. Do not retain a SHARED lock
        # while opening a second reader to verify the latest signed heads:
        # a pending writer needs this snapshot released before either can run.
        db.rollback()
        if heads != repo.headers(order_kind=order_kind): raise wr.Conflict('签发修订在查询期间变化，请刷新')
        with closing(wr.read_connection(path, timeout=10)) as fresh:
            fresh.execute('BEGIN')
            now_managed=execution.managed(fresh,(h['oid'] for h in selected_parents))
            if now_managed != managed:
                raise wr.Conflict('仓单签发范围在查询期间变化，请刷新')
            if managed:
                oldest = [h for h in selected_parents if h['oid'] in managed]
                current_heads = execution.heads(fresh, oldest, include_material=order_kind!='normal_model',
                                                with_names=not fulfilment)
                if fulfilment:
                    fields = ('oid', 'warehouse', 'revision', 'digest', 'snapshot_digest', 'execution_epoch')
                    unchanged = [tuple(h[k] for k in fields) for h in current_heads] == [
                        tuple(h[k] for k in fields) for h in managed_heads]
                else:
                    unchanged = current_heads == managed_heads
                if not unchanged:
                    raise wr.Conflict('仓单签发范围在查询期间变化，请刷新')
        idx.commit()
    counts = {s: sum(r['status'] == s for r in records) for s in (*STATUSES,'待运营签发')}
    for i, r in enumerate(records): r['list_position'] = i
    if request.get('all_records'):return {'records':records,'counts':counts,'scope':len(records),**({'_basis_tokens':basis_tokens} if request.get('_with_tokens') else {})}
    kind = request.get('status', '')
    matched = [r for r in records if not kind or kind == '全部未完成' and r['next'] or kind == r['status']]
    page = min(max(0, int(request.get('page', 0))), max(0, (len(matched)-1)//50))
    return {'records': matched[page*50:(page+1)*50], 'count': len(matched), 'page': page, 'counts': counts, 'scope': len(records)}
