"""Independent warehouse execution over shared, immutable calculation evidence.

``revision`` remains the legacy source revision used by existing documents.
``child_revision`` is the warehouse issue sequence. They are never substituted.
Read-only legacy fallback does not upgrade or rewrite a user's database.
"""
from io_stages import timed
import hashlib
from contextlib import closing, nullcontext
from archive_orders import states as archive_states
import work_repository as wr
from order_keys import expected_current_revision
from jst_order_store import exists as jst_exists
import storage_chunks as chunks
from app_defaults import WAREHOUSES
from priority_list import CATALOG_SOURCE, scope_catalog_summary
from runtime_support import checkpoint


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='warehouse_execution_heads'").fetchone())


def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS warehouse_execution_heads(oid TEXT,warehouse TEXT,source_revision INTEGER NOT NULL,child_revision INTEGER NOT NULL,state TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(oid,warehouse))')
    db.execute('CREATE TABLE IF NOT EXISTS warehouse_execution_revisions(oid TEXT,warehouse TEXT,source_revision INTEGER,child_revision INTEGER NOT NULL,identity_digest TEXT NOT NULL,snapshot_digest TEXT NOT NULL,saved TEXT NOT NULL,payload BLOB NOT NULL,PRIMARY KEY(oid,warehouse,source_revision))')
    db.execute('CREATE TABLE IF NOT EXISTS warehouse_execution_retirements(oid TEXT,warehouse TEXT,operation_id TEXT NOT NULL,PRIMARY KEY(oid,warehouse))')


def has_parent(db, oid):
    return exists(db) and bool(db.execute('SELECT 1 FROM warehouse_execution_heads WHERE oid=?', (oid,)).fetchone())

def managed(db,oids):
    from query_scope import oid_batches
    if not exists(db):return set()
    return {oid for placeholders,values in oid_batches(oids) for oid, in db.execute('SELECT DISTINCT oid FROM warehouse_execution_heads WHERE oid IN ('+placeholders+')',values)}


def state(db, oid, warehouse):
    if not has_parent(db, oid):
        return None
    row = db.execute('SELECT source_revision,child_revision,state,epoch FROM warehouse_execution_heads WHERE oid=? AND warehouse=?', (oid,warehouse)).fetchone()
    return dict(zip(('source_revision','child_revision','state','epoch'),row)) if row else {'state':'not_participating','epoch':0}


def is_active(db, oid, warehouse):
    value = state(db,oid,warehouse)
    return value is None or value['state']=='active'


def project(payload, warehouse, *, rows=None):
    import archive_orders as archive
    from result_semantics import summarize
    result=payload['result']
    if rows is None:
        rows=[row for row in result['rows'] if archive.warehouse(row)==warehouse]
    selected={row['E'] for row in rows}
    scoped={**result,'rows':rows,'summary':summarize(rows)}
    if result.get('daily_policy'):
        scoped['effective_settings']=dict(result['effective_settings'])
        targets=[a for a in scoped['effective_settings'].pop('daily_policies')
                 if (a['sku'] in selected if a.get('auto_warehouse') else a['warehouse']==warehouse)]
        state=scoped.pop('daily_policy')
        if targets:
            scoped['effective_settings']['daily_policies']=targets
            scoped['daily_policy']={**state,'issues':[a for a in state['issues'] if a['warehouse']==warehouse]}
    if result.get('effective_settings',{}).get('holiday_scenes'):
        settings=scoped['effective_settings']=dict(scoped['effective_settings'])
        frozen=settings.pop('holiday_scenes')
        items={sku:rules for sku,rules in frozen['items'].items() if sku in selected}
        if items:settings['holiday_scenes']={**frozen,'items':items}
        count=sum(bool(r.get('_holiday_scene')) for r in rows)
        scoped.pop('holiday_scene',None)
        if count:scoped['holiday_scene']={'day':frozen['day'],'matched':count}
    if result.get('product_holding'):
        settings = scoped['effective_settings'] = dict(scoped['effective_settings'])
        frozen = settings.pop('product_holding')
        items = {sku: rules for sku, rules in frozen['items'].items() if sku in selected}
        scoped.pop('product_holding', None)
        scoped.pop('product_holding_identity', None)
        if items:
            settings['product_holding'] = {**frozen, 'items': items}
            scoped['product_holding'] = {'day': frozen['day'], 'unmatched': {}}
    for name in ('must_list_audit','allocation_audit'):
        if name in scoped:scoped[name]=[a for a in result[name] if not a.get('sku') or a['sku'] in selected]
    listing=result.get('must_list') or {}
    if listing.get('source')==CATALOG_SOURCE:
        audit=[a for a in result['must_list_audit'] if a['warehouse']==warehouse]
        scoped['must_list_audit']=audit
        scoped['must_list']=scope_catalog_summary(listing,{warehouse},rows,audit)
    if result.get('new_products'):
        scoped['new_products']={**result['new_products'],'selection':{k:v for k,v in result['new_products'].get('selection',{}).items() if k in selected}}
    if result.get('monthly_first_fill'):
        audit=result['monthly_first_fill'];scoped['monthly_first_fill']={**audit,'skipped':{k:v for k,v in audit.get('skipped',{}).items() if k in selected}}
        if 'selected' in audit:scoped['monthly_first_fill']['selected']=len(scoped.get('new_products',{}).get('selection',{}))
    if result.get('preissue'):
        state=result['preissue'];edits={k:v for k,v in state.get('edits',{}).items() if k in selected}
        refs={v.get('list_revision') for v in edits.values()}
        risks=[r for r in state.get('risks',[]) if (not r.get('sku') or r['sku'] in selected) and (not r.get('warehouse') or r['warehouse']==warehouse)]
        ids={r['id'] for r in risks}
        scoped['preissue']={**state,'edits':edits,'lists':{k:v for k,v in state.get('lists',{}).items() if k in refs},'risks':risks,'confirmed':[x for x in state.get('confirmed',[]) if x in ids]}
        if 'product_blocks' in state:
            scoped['preissue']['product_blocks']={sku:reason for sku,reason in state['product_blocks'].items() if sku in selected}
        # Budget/original_summary/source are shared calculation evidence. Do
        # not recalculate their values or imply each child owns the whole pot.
    projected={**payload,'result':scoped}
    if 'item_ids' in projected:
        projected['item_ids']={key:value for key,value in payload['item_ids'].items() if key in selected}
    return projected


def warehouses(payload):
    import archive_orders
    from result_semantics import signed_groups
    found={archive_orders.warehouse(row) for values in signed_groups(payload['result'],payload.get('new_focus')).values() for row in values}
    return [w for w in (*WAREHOUSES,archive_orders.LEGACY) if w in found]


def _digest(payload):
    import normal_orders
    return normal_orders.fingerprint_owned(payload['result'],payload.get('new_focus'))


def _store_snapshot(db,oid,warehouse,source_revision,child_revision,identity_digest,saved,payload,progress,cancel,prepared=None,checked_digest=None,checked_rows=()):
    if prepared is None:
        projected=project(payload,warehouse);digest=_digest(projected)
        encoded=chunks.prepare(projected,chunks.known(db),progress,binding=digest)
    else:
        encoded=prepared;digest=checked_digest
        if encoded.binding!=digest:raise wr.Conflict('预编码仓单与当前内容不一致，请重新核对')
    db.execute('INSERT OR IGNORE INTO warehouse_execution_revisions VALUES(?,?,?,?,?,?,?,?)',
        (oid,warehouse,source_revision,child_revision,identity_digest,digest,saved,chunks.put(db,encoded,cancel=cancel,checked_rows=checked_rows)))
    return digest


def prepare_parent(db,oid,store,progress=lambda _:None,cancel=None):
    """Prepare legacy history off the writer, retaining its exact CAS evidence."""
    if has_parent(db,oid):return None
    row=db.execute('SELECT current FROM normal_orders WHERE oid=?',(oid,)).fetchone()
    if not row:raise wr.Conflict('来源订单已删除，请刷新')
    current=row[0];latest={};counts={};sources=[];snapshots=[]
    for revision,digest,saved,blob in db.execute('SELECT revision,digest,saved,payload FROM normal_revisions WHERE oid=? ORDER BY revision',(oid,)):
        checkpoint(cancel);sources.append((revision,digest,saved,hashlib.sha256(blob).digest()))
        payload=chunks.load(blob,db,binding=digest,progress=progress)
        if _digest(payload)!=digest:raise ValueError('原签发快照校验失败')
        for warehouse in warehouses(payload):
            counts[warehouse]=counts.get(warehouse,0)+1
            projected=project(payload,warehouse);child_digest=_digest(projected)
            encoded=chunks.prepare(projected,progress=progress,binding=child_digest,store=store)
            snapshots.append((warehouse,revision,counts[warehouse],digest,child_digest,saved,encoded))
            if revision==current:latest[warehouse]=(revision,counts[warehouse])
        del payload
    return current,sources,snapshots,latest


def ensure_parent(db,oid,progress=lambda _:None,cancel=None,*,prepared=None):
    """Convert one legacy parent's complete history inside its caller's transaction."""
    if has_parent(db,oid):return
    if prepared is not None:
        current,sources,snapshots,latest=prepared
        actual=db.execute('SELECT current FROM normal_orders WHERE oid=?',(oid,)).fetchone()
        history=[(r,d,s,hashlib.sha256(b).digest()) for r,d,s,b in db.execute('SELECT revision,digest,saved,payload FROM normal_revisions WHERE oid=? ORDER BY revision',(oid,))]
        if actual!=(current,) or history!=sources:raise wr.Conflict('原签发历史已变化，请重新核对')
        schema(db)
        for warehouse,revision,child_revision,digest,child_digest,saved,encoded in snapshots:
            checkpoint(cancel)
            db.execute('INSERT OR IGNORE INTO warehouse_execution_revisions VALUES(?,?,?,?,?,?,?,?)',
                (oid,warehouse,revision,child_revision,digest,child_digest,saved,chunks.put(db,encoded,cancel=cancel)))
        for warehouse,(revision,child_revision) in latest.items():
            db.execute("INSERT INTO warehouse_execution_heads VALUES(?,?,?,?,'active',0)",(oid,warehouse,revision,child_revision))
        return
    row=db.execute('SELECT current FROM normal_orders WHERE oid=?',(oid,)).fetchone()
    if row is None:raise wr.Conflict('来源订单已删除，请刷新')
    schema(db);current=row[0];latest={};counts={}
    for revision,digest,saved,blob in db.execute('SELECT revision,digest,saved,payload FROM normal_revisions WHERE oid=? ORDER BY revision',(oid,)):
        checkpoint(cancel);payload=chunks.load(blob,db,binding=digest,progress=progress)
        if _digest(payload)!=digest:raise ValueError('原签发快照校验失败')
        for warehouse in warehouses(payload):
            counts[warehouse]=counts.get(warehouse,0)+1
            _store_snapshot(db,oid,warehouse,revision,counts[warehouse],digest,saved,payload,progress,cancel)
            if revision==current:latest[warehouse]=(revision,counts[warehouse])
    for warehouse,(revision,child_revision) in latest.items():
        db.execute("INSERT INTO warehouse_execution_heads VALUES(?,?,?,?,'active',0)",(oid,warehouse,revision,child_revision))


@timed
def publish(db,oid,source_revision,identity_digest,saved,payload,selected,progress=lambda _:None,cancel=None,*,prepared=None,checked_rows=(),verified_size=None):
    """Publish only the explicitly selected children; leave other heads exact."""
    from daily_order_rounds import managed, publish_document
    schema(db)
    if not selected or len(selected)!=len(set(selected)) or any(w not in warehouses(payload) for w in selected):
        raise ValueError('请选择该计算方案中有效且不重复的执行仓')
    result=[]
    for warehouse in selected:
        checkpoint(cancel);old=state(db,oid,warehouse)
        if old and old['state']=='deleted':raise wr.Conflict('该仓单已永久删除；不能由旧草稿或默认勾选恢复，请新建本仓业务任务')
        previous=db.execute('SELECT snapshot_digest FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',(oid,warehouse,old['source_revision'])).fetchone() if old and old['state']=='active' else None
        projected=project(payload,warehouse)
        if verified_size is None:
            snapshot_digest = _digest(projected)
        else:
            from normal_orders import fingerprint_owned
            snapshot_digest = fingerprint_owned(projected['result'], projected.get('new_focus'),
                                                verified_size=verified_size)
        if previous and previous[0]==snapshot_digest:
            continue
        if old and old['state']=='active':
            from lifecycle_store import has_formal_document
            for stage, title, page in (('receipt', '正式实收', '收货核对'), ('payment', '正式付款', '付款核对')):
                if has_formal_document(db, oid, warehouse, stage):
                    raise wr.Conflict(f'{warehouse}的仓单已有{title}。请在订单跟踪进入「{page}」沿原单更正，或补导原签发单。')
            if jst_exists(db) and db.execute('SELECT 1 FROM jst_active WHERE oid=? AND warehouse=?',(oid,warehouse)).fetchone():
                raise wr.Conflict('所选仓已有聚水潭生成记录，请通过该仓原单更正；另一仓不受影响：'+warehouse)
        child_revision=(old.get('child_revision',0) if old else 0)+1
        if prepared is not None and warehouse not in prepared:raise wr.Conflict('预编码仓单已失效，请重新核对')
        _store_snapshot(db,oid,warehouse,source_revision,child_revision,identity_digest,saved,payload,progress,cancel,
                        prepared=prepared.get(warehouse) if prepared is not None else None,checked_digest=snapshot_digest,checked_rows=checked_rows)
        db.execute("INSERT INTO warehouse_execution_heads VALUES(?,?,?,?,'active',0) ON CONFLICT(oid,warehouse) DO UPDATE SET source_revision=excluded.source_revision,child_revision=excluded.child_revision,state='active'",(oid,warehouse,source_revision,child_revision))
        if managed(db,{'oid':oid,'warehouse':warehouse}):
            source=db.execute('SELECT store,number,day FROM normal_orders WHERE oid=?',(oid,)).fetchone()
            parent=dict(zip(('store','number','day'),source),oid=oid)
            head=_head(parent,warehouse,source_revision,identity_digest,saved,child_revision,snapshot_digest)
            prior=None
            if old and old['state']=='active':
                old_rev=old['source_revision']
                prior_digest=db.execute('''SELECT identity_digest FROM warehouse_execution_revisions
                                         WHERE oid=? AND warehouse=? AND source_revision=?''',(oid,warehouse,old_rev)).fetchone()[0]
                prior=_head(parent,warehouse,old_rev,prior_digest,saved)
            publish_document(db,head,'signed',child_revision,snapshot_digest,previous_head=prior)
        result.append(warehouse)
    return result


def needs_publish(db,oid,source_digest,selected):
    if not has_parent(db,oid):return False
    for warehouse in selected:
        current=state(db,oid,warehouse)
        if not current or current['state']!='active':return True
        row=db.execute('SELECT identity_digest FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',(oid,warehouse,current['source_revision'])).fetchone()
        if not row or row[0]!=source_digest:return True
    return False


def _head(parent,warehouse,revision,digest,saved,child_revision=None,snapshot_digest=None,epoch=0):
    from warehouse_orders import child_number
    import archive_orders
    return {**{k:v for k,v in parent.items() if k not in ('current','warehouse_heads','payload')},'parent_number':parent['number'],'number':child_number(parent['number'],warehouse) if warehouse in WAREHOUSES else archive_orders.number(parent['number'],warehouse),
        'warehouse':warehouse,'revision':revision,'current_revision':revision,'source_parent_revision':revision,
        'digest':digest,'saved':saved,'child_revision':child_revision or revision,'snapshot_digest':snapshot_digest,'execution_epoch':epoch}


def heads(db,parent_headers=None,*,history=False,with_names=True,include_material=False,with_summary=False):
    selected=None if parent_headers is None else {h['oid'] for h in parent_headers}
    sql="SELECT oid,day,store,number,current,kind FROM normal_orders WHERE kind IN ('normal_model','material','policy','opening')" if include_material else "SELECT oid,day,store,number,current,kind FROM normal_orders WHERE kind='normal_model'"
    args=()
    if selected is not None:
        sql+=' AND oid IN (SELECT value FROM json_each(?))';args=(wr.dumps(sorted(selected)),)
    parents=[dict(zip(('oid','day','store','number','current'),r[:5]), **({'kind':r[5]} if r[5] in ('material','policy','opening') else {}))
             for r in db.execute(sql+' ORDER BY day DESC,store',args)]
    result=[]
    for parent in parents:
        oid=parent['oid']
        if has_parent(db,oid):
            for warehouse,current,child,state_value,epoch in db.execute('SELECT warehouse,source_revision,child_revision,state,epoch FROM warehouse_execution_heads WHERE oid=?',(oid,)):
                if state_value!='active':continue
                sql='SELECT source_revision,identity_digest,saved,child_revision,snapshot_digest'+(',payload' if with_names or with_summary else '')+' FROM warehouse_execution_revisions WHERE oid=? AND warehouse=?'+('' if history else ' AND source_revision=?')+' ORDER BY source_revision DESC'
                for revision,digest,saved,seq,snapshot_digest,*payload in db.execute(sql,(oid,warehouse) if history else (oid,warehouse,current)):
                    h=_head(parent,warehouse,revision,digest,saved,seq,snapshot_digest,epoch);h['current_revision']=current
                    if with_names or with_summary:
                        fields = ([('result', 'store_name')] if with_names else []) + ([('result', 'summary')] if with_summary else [])
                        stored = chunks.load(payload[0], db, paths=fields, binding=snapshot_digest)
                        if with_names:
                            h['name'] = stored.get(('result', 'store_name'), parent['store'])
                        if with_summary:
                            h['signed_summary'] = stored.get(('result', 'summary')) or {}
                    result.append(h)
        else:
            sql='SELECT revision,digest,saved,payload FROM normal_revisions WHERE oid=?'+('' if history else ' AND revision=?')+' ORDER BY revision DESC'
            for revision,digest,saved,blob in db.execute(sql,(oid,) if history else (oid,parent['current'])):
                paths=[('result','rows'),('new_focus',)]
                if with_names:paths.append(('result','store_name'))
                payload=chunks.load(blob,db,paths=paths,binding=digest)
                value={'result':{'rows':payload[('result','rows')]},'new_focus':payload.get(('new_focus',))}
                for warehouse in warehouses(value):
                    h=_head(parent,warehouse,revision,digest,saved);h['current_revision']=parent['current']
                    if with_names:h['name']=payload.get(('result','store_name'),parent['store'])
                    result.append(h)
    rank={w:i for i,w in enumerate(WAREHOUSES)}
    return sorted(result,key=lambda h:(h['day'],h['store'],-rank.get(h['warehouse'],99),h['revision']),reverse=True)


def validate(db,head):
    import deletion_barrier,archive_orders
    try:deletion_barrier.require(db,head['oid'])
    except deletion_barrier.SourceDeleted as exc:raise wr.Conflict(str(exc)) from exc
    warehouse=head.get('warehouse')
    if not warehouse:raise ValueError('请选择具体仓单')
    archive_orders.require_active(db,head['oid'],warehouse)
    if has_parent(db,head['oid']):
        current=state(db,head['oid'],warehouse)
        if not current or current['state']!='active':raise deletion_barrier.SourceDeleted('来源仓单已删除或本轮未参与，旧任务不能恢复')
        row=db.execute('SELECT identity_digest FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',(head['oid'],warehouse,head['revision'])).fetchone()
        if not row or row[0]!=head['digest'] or current['source_revision']!=expected_current_revision(head):raise wr.Conflict('该仓签发版本已变化，请刷新核对；另一仓不受影响')
        if head.get('execution_epoch',current['epoch'])!=current['epoch']:raise wr.Conflict('该仓数据代次变化，请刷新')
    else:
        row=db.execute('SELECT o.current,r.digest FROM normal_orders o JOIN normal_revisions r ON o.oid=r.oid WHERE o.oid=? AND r.revision=?',(head['oid'],head['revision'])).fetchone()
        if not row or row!=(expected_current_revision(head),head['digest']):raise wr.Conflict('签发修订已更新，请重新读取并核对关联')


def validate_visibility(db, h):
    """Validate the source signing identity and selected archive visibility."""
    validate(db, h)
    token = archive_states(db, oid=h['oid'], warehouse=h['warehouse']).get((h['oid'],h['warehouse']),{}).get('token',0)
    if token != h.get('visibility_token', 0):
        raise wr.Conflict('归档可见性已变化，请重新核对')
    return token


def active_snapshot_source(db, head):
    """Resolve the exact active warehouse revision before verifying the manifest."""
    if not is_active(db,head['oid'],head['warehouse']):
        raise wr.Conflict('来源仓单已删除或未参与')
    row = db.execute('SELECT identity_digest,snapshot_digest,saved,payload FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',
                     (head['oid'],head['warehouse'],head['revision'])).fetchone()
    if not row or row[0]!=head['digest']:
        raise wr.Conflict('仓单原签发依据已变化，请刷新')
    return row


def restore_snapshot(db, blob, digest, progress, *, exporting=False):
    bounded=False
    if exporting:
        from adaptive_resources import Budget
        resources=Budget()
        bounded=not resources.restore_fits(chunks.require_manifest(blob)['size'])
        progress('导出快照资源自适应：'+('逐块读取' if bounded else '完整解析')+'；'+resources.description())
    proof = []
    payload=chunks.load(blob,db,binding=digest,progress=progress,bounded=bounded,verified_business=proof)
    if not proof and _digest(payload)!=digest:
        raise ValueError('仓单业务快照校验失败')
    return payload


@timed
def get_order(repository,head,view=None,progress=lambda _:None,*,db=None,export_io=False,fields=None):
    warehouse=head.get('warehouse')
    if warehouse:
        with (closing(repository.work.connect()) if db is None else nullcontext(db)) as db:
            if has_parent(db,head['oid']):
                _, digest, saved, blob = active_snapshot_source(db,head)
                if fields is not None:
                    payload=chunks.load_fields(blob,db,fields,binding=digest,progress=progress)
                else:
                    payload=restore_snapshot(db,blob,digest,progress,exporting=view=='export' or export_io)
                return {**head,'number':head.get('parent_number') or db.execute('SELECT number FROM normal_orders WHERE oid=?',(head['oid'],)).fetchone()[0],
                        'saved':saved,'payload':payload,'snapshot_digest':digest}
    order=repository.get(head['day'],head['store'],head['revision'],view=view,progress=progress,**({'export_io':True} if export_io else {}))
    if not order or order['digest']!=head['digest']:raise wr.Conflict('原签发依据已变化，请刷新')
    return {**order,**({'warehouse':warehouse} if warehouse else {})}


def retire(db,oid,warehouse,operation):
    schema(db)
    db.execute('INSERT OR REPLACE INTO warehouse_execution_retirements VALUES(?,?,?)',(oid,warehouse,operation))
    db.execute("UPDATE warehouse_execution_heads SET state='deleted',epoch=epoch+1 WHERE oid=? AND warehouse=?",(oid,warehouse))
    db.execute('DELETE FROM warehouse_execution_revisions WHERE oid=? AND warehouse=?',(oid,warehouse))
