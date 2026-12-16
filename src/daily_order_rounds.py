"""Versioned warehouse stages and platform facts in the caller's transaction."""
from hashlib import sha256
import json
import time

import work_repository as wr


STAGES=('signed','return','operations','allocation','jst','payment','purchase','receipt')


def exists(db,table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is not None


def daily(db,head):
    if head.get('warehouse') not in ('山东仓','河北仓') or not exists(db,'normal_orders'):return False
    row=db.execute('SELECT kind FROM normal_orders WHERE oid=?',(head['oid'],)).fetchone()
    return bool(row and row[0]=='normal_model')


def digest(data):
    return sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def schema(db):
    for statement in (
        '''CREATE TABLE IF NOT EXISTS warehouse_stage_heads(oid TEXT,warehouse TEXT,stage TEXT,
           source_revision INTEGER,stage_version INTEGER NOT NULL,business_digest TEXT,basis_token TEXT,
           effective_ref TEXT,generation INTEGER NOT NULL,floor INTEGER NOT NULL,
           PRIMARY KEY(oid,warehouse,stage))''',
        '''CREATE TABLE IF NOT EXISTS warehouse_actions(action_id TEXT PRIMARY KEY,oid TEXT NOT NULL,
           warehouse TEXT NOT NULL,platform TEXT NOT NULL,kind TEXT NOT NULL,basis_token TEXT NOT NULL,
           action_no INTEGER NOT NULL,request_digest TEXT NOT NULL,status TEXT NOT NULL,sequence INTEGER NOT NULL,
           external_key TEXT NOT NULL,origin_ref TEXT,details TEXT NOT NULL,historical INTEGER NOT NULL,
           UNIQUE(oid,warehouse,platform,kind,basis_token,action_no),UNIQUE(platform,external_key))''',
        '''CREATE TABLE IF NOT EXISTS warehouse_action_receipts(action_id TEXT,receipt_key TEXT,digest TEXT NOT NULL,
           facts TEXT NOT NULL,received_at TEXT NOT NULL,PRIMARY KEY(action_id,receipt_key))''',
        '''CREATE TABLE IF NOT EXISTS warehouse_decisions(id INTEGER PRIMARY KEY,action_id TEXT,oid TEXT,
           warehouse TEXT,platform TEXT,basis_token TEXT,request_digest TEXT,originals TEXT,decision TEXT,
           used_ref TEXT,actor TEXT,system_actor TEXT,decided_at TEXT,evidence TEXT,status TEXT)''',
        'CREATE INDEX IF NOT EXISTS warehouse_decision_action ON warehouse_decisions(action_id,id)',
        '''CREATE TABLE IF NOT EXISTS warehouse_outbox(event_id TEXT PRIMARY KEY,oid TEXT,warehouse TEXT,
           stage TEXT,target TEXT,generation INTEGER,details TEXT,state TEXT,lease_token TEXT,lease_until TEXT)''',
        'CREATE INDEX IF NOT EXISTS warehouse_outbox_delivery ON warehouse_outbox(state,lease_until)',
        '''CREATE TABLE IF NOT EXISTS warehouse_old_payments(id INTEGER PRIMARY KEY,oid TEXT,warehouse TEXT,
           original TEXT,revision INTEGER,payment_version INTEGER,decision TEXT,actor TEXT,evidence TEXT,
           recorded_at TEXT,request_digest TEXT UNIQUE)''',
        '''CREATE TABLE IF NOT EXISTS daily_warehouse_routes(oid TEXT,warehouse TEXT,revision INTEGER,
           PRIMARY KEY(oid,warehouse,revision))''',
        '''CREATE TABLE IF NOT EXISTS warehouse_fact_uses(oid TEXT,warehouse TEXT,basis_token TEXT,kind TEXT,
           fact_id TEXT,external_key TEXT,quantity TEXT,amount TEXT,currency TEXT,evidence TEXT,
           PRIMARY KEY(oid,warehouse,basis_token,kind,fact_id))'''):
        db.execute(statement)


def current(db,head,stage):
    if not exists(db,'warehouse_stage_heads'):return None
    row=db.execute('''SELECT source_revision,stage_version,business_digest,basis_token,effective_ref,
                      generation,floor FROM warehouse_stage_heads WHERE oid=? AND warehouse=? AND stage=?''',
                   (head['oid'],head['warehouse'],stage)).fetchone()
    return dict(zip(('revision','version','digest','basis','ref','generation','floor'),row)) if row else None


def scope_token(db,head,stage):
    row=current(db,head,stage)
    return digest([head['oid'],head['warehouse'],head['revision'],stage,row['generation'] if row else 0])


def allocation_basis(db,head):
    if not exists(db,'warehouse_stage_heads') or not daily(db,head):
        return None
    return {stage:current(db,head,stage) for stage in ('return','operations','allocation')}


def clear_allocation(db, head, gid):
    if managed(db,head):
        db.execute("""UPDATE warehouse_stage_heads SET stage_version=0,business_digest=NULL,
                   basis_token=NULL,effective_ref=NULL,generation=generation+1
                   WHERE oid=? AND warehouse=? AND stage='allocation' AND source_revision=? AND effective_ref=?""",
                   (head['oid'],head['warehouse'],head['revision'],gid))


def managed(db,head):
    return exists(db,'warehouse_stage_heads') and daily(db,head)


def document_basis(db,head,*,receipt_payment_only=False):
    if not managed(db,head):
        return None
    rows = db.execute("""SELECT stage,source_revision,stage_version,business_digest,
                   basis_token,effective_ref,generation,floor FROM warehouse_stage_heads
                   WHERE oid=? AND warehouse=? ORDER BY stage""",(head['oid'],head['warehouse']))
    return [list(row) for row in rows if not receipt_payment_only or row[0] in ('payment','receipt')]


def _remember_jst(db,head,key,basis,request_digest,details,status):
    oid,wh=head['oid'],head['warehouse']
    existing=db.execute("""SELECT action_id,oid,warehouse,basis_token,request_digest,status,details,historical FROM warehouse_actions
                         WHERE platform='jst' AND external_key=?""",(key,)).fetchone()
    if existing:
        action_id,old_oid,old_wh,old_basis,old_digest,old_status,raw,historical=existing
        if (old_oid,old_wh,old_basis)!=(oid,wh,basis) or (old_digest!=request_digest and
                (historical or old_status not in ('PREPARED','PREVIEWED') or status!='PREPARED')):
            raise wr.Conflict('原聚水潭标识对应的仓单或分配已变化，请核对原单')
        saved=wr.loads(raw)
        merged={**saved,**{k:v for k,v in details.items() if v is not None or k not in saved}}
        if old_digest!=request_digest:
            db.execute("UPDATE warehouse_decisions SET status='expired' WHERE action_id=? AND status='ready'",(key,))
        if (request_digest,status,merged)!=(old_digest,old_status,saved):
            db.execute('UPDATE warehouse_actions SET request_digest=?,status=?,details=?,sequence=sequence+1 WHERE action_id=?',
                       (request_digest,status,wr.dumps(merged),action_id))
        return action_id
    action_id=digest(['jst',oid,wh,key])
    previous=db.execute("""SELECT action_id FROM warehouse_actions WHERE oid=? AND warehouse=? AND platform='jst'
                          ORDER BY rowid DESC LIMIT 1""",(oid,wh)).fetchone()
    number=db.execute("""SELECT count(*)+1 FROM warehouse_actions
                         WHERE oid=? AND warehouse=? AND platform='jst' AND basis_token=?""",(oid,wh,basis)).fetchone()[0]
    db.execute('INSERT INTO warehouse_actions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)',
               (action_id,oid,wh,'jst','order',basis,number,request_digest,status,0,key,
                previous[0] if previous else None,wr.dumps(details)))
    return action_id


def _jst_receipt(db,action_id,kind,facts):
    sig=digest(facts)
    original=db.execute('SELECT digest FROM warehouse_action_receipts WHERE action_id=? AND receipt_key=?',
                        (action_id,kind)).fetchone()
    if original and original[0]!=sig:
        kind+=':'+sig
    db.execute('INSERT OR IGNORE INTO warehouse_action_receipts VALUES(?,?,?,?,?)',
               (action_id,kind,sig,wr.dumps(facts),wr.now()))


def remember_jst(db,order,*,historical=False):
    spec=order['payload'];head=spec['head']
    if not managed(db,head):
        return None
    proof=order.get('proof') or {}
    info={'internal':order['internal'],'stage':order['stage'],'binding':proof.get('binding'),
          'shop':spec['shop']['name'],'stats':spec['stats'],'gid':order['gid'],'number':head['number'],
          'lines':spec.get('lines',[])}
    ident=_remember_jst(db,head,order['online'],order['gid'],order['file_sha'],info,order['stage'])
    if receipt:=proof.get('import_receipt'):
        _jst_receipt(db,ident,'import',receipt)
    if historical:
        db.execute('UPDATE warehouse_actions SET historical=1,sequence=sequence+1 WHERE action_id=? AND historical=0',(ident,))
    return ident


def require_jst_dispatch(db,order,*,reuse=False):
    head=order['payload']['head'];oid,wh=head['oid'],head['warehouse']
    from jst_manual_outcome import check_risk
    check_risk(db,head)
    if exists(db,'jst_cancellations') and db.execute(
            'SELECT 1 FROM jst_cancellations WHERE oid=? AND warehouse=? AND successor=?',
            (oid,wh,order['online'])).fetchone():
        from aoxiang_rebuild_guard import jst_redo_note
        jst_redo_note(db.execute('PRAGMA database_list').fetchone()[2],head)
    if not managed(db,head):
        return
    if exists(db,'daily_send_hold') and db.execute('SELECT 1 FROM daily_send_hold LIMIT 1').fetchone():
        raise wr.Conflict('资料正在回退核对，请沿原聚水潭单号查看回执')
    same=db.execute("""SELECT oid,warehouse,basis_token,request_digest,historical FROM warehouse_actions
                      WHERE platform='jst' AND external_key=?""",(order['online'],)).fetchone()
    if same and tuple(same)!=(oid,wh,order['gid'],order['file_sha'],0):
        raise wr.Conflict('聚水潭原件已改版，请从当前仓单打开')
    if reuse:
        return
    previous=db.execute("""SELECT external_key,status FROM warehouse_actions
        WHERE oid=? AND warehouse=? AND platform='jst' AND external_key!=?
          AND (historical=0 OR UPPER(status) NOT IN ('PREPARED','PREVIEWED','WITHDRAWN','FAILED_PRECHECK'))""",
                        (oid,wh,order['online'])).fetchall()
    for key,status in previous:
        if status=='CANCELLED' and exists(db,'jst_cancellations') and db.execute(
            'SELECT 1 FROM jst_cancellations WHERE online=? AND oid=? AND warehouse=? AND successor IS NOT NULL',
                (key,oid,wh)).fetchone():
            continue
        raise wr.Conflict('本仓存在需核对的原聚水潭订单，请沿原单确认处置后再提交')


def bind_jst(db,order,facts):
    ident=remember_jst(db,order)
    if not ident:
        return
    head=order['payload']['head'];key=order['online']
    _jst_receipt(db,ident,'lookup',facts)
    old=current(db,head,'jst')
    if old and old['revision']==head['revision'] and old['ref']==key:
        return
    db.execute('''INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,?,?,?,?,0,0)
        ON CONFLICT(oid,warehouse,stage) DO UPDATE SET source_revision=excluded.source_revision,
        stage_version=excluded.stage_version,business_digest=excluded.business_digest,
        basis_token=excluded.basis_token,effective_ref=excluded.effective_ref''',
               (head['oid'],head['warehouse'],'jst',head['revision'],(old['version'] if old else 0)+1,
                digest([key,order['internal']]),scope_token(db,head,'jst'),key))


def retain_jst_reply(db,order,*,proof=None,internal=None,status=None,stage=None):
    from jst_auto_order_store import HISTORY, read
    from jst_manual_outcome import late
    if late(db,order,proof,stage,internal):
        return order
    head=order['payload']['head']
    ident=remember_jst(db,order,historical=True)
    if not ident:
        return order
    saved_proof=dict(order.get('proof') or {})
    if proof and proof.get('import_receipt'):
        saved_proof['import_receipt']=proof['import_receipt']
        _jst_receipt(db,ident,'import',proof['import_receipt'])
    if internal:
        used=db.execute("""SELECT 1 FROM jst_auto_orders WHERE warehouse=? AND internal=?
                         UNION ALL SELECT 1 FROM """+HISTORY+""" WHERE warehouse=? AND internal=? AND online!=?""",
                        (head['warehouse'],internal,head['warehouse'],internal,order['online'])).fetchone()
        if used or order['internal'] not in (None,internal):
            raise wr.Conflict('原内部号归属冲突，请核对原聚水潭单')
        facts={'internal':internal,'status':status,'stage':stage}
        _jst_receipt(db,ident,'lookup',facts)
        raw=db.execute('SELECT details FROM warehouse_actions WHERE action_id=?',(ident,)).fetchone()[0]
        db.execute('UPDATE warehouse_actions SET status=?,details=?,sequence=sequence+1 WHERE action_id=?',
                   (stage,wr.dumps({**wr.loads(raw),**facts}),ident))
        db.execute('UPDATE '+HISTORY+' SET internal=?,platform_status=?,stage=? WHERE online=?',
                   (internal,status,stage,order['online']))
    if saved_proof!=order['proof']:
        db.execute('UPDATE '+HISTORY+' SET proof=? WHERE online=?',(wr.dumps(saved_proof),order['online']))
    return read(db,order['online'])


def _archive_jst(db,head):
    import jst_auto_order_store as orders
    import lifecycle_store
    from payment_references import reference_key

    original=orders.read_warehouse_order(db,head)
    if original:
        spec=original['payload']
        info={'internal':original['internal'],'stage':original['stage'],'binding':(original['proof'] or {}).get('binding'),
              'shop':spec['shop']['name'],'stats':spec['stats'],'gid':original['gid'],'number':spec['head']['number'],
              'lines':spec.get('lines',[])}
        if lifecycle_store.exists(db):
            pay=lifecycle_store.latest_version(db,spec['head'],'payment',effective=True)
            if pay and not lifecycle_store.decode(lifecycle_store.version_row(db,spec['head'],'payment',pay[0]))['payload'].get('pending'):
                info.update(payment_version=pay[0],payment_digest=pay[1],revision=spec['head']['revision'])
        action_id=_remember_jst(db,head,original['online'],original['gid'],original['file_sha'],info,original['stage'])
        receipt=(original['proof'] or {}).get('import_receipt')
        if receipt:
            _jst_receipt(db,action_id,'import',receipt)
        orders.preserve_cancellation_hold(db,original['online'])
        orders._archive(db,original)
    if not exists(db,'lifecycle_mappings'):
        return
    key=reference_key(head)
    row=db.execute("SELECT payload FROM lifecycle_mappings WHERE stage='payment' AND name=?",(key,)).fetchone()
    if not row:
        return
    registration=wr.loads(row[0])
    if registration.get('number') and (not original or registration['number']!=original['internal']):
        manual_key='internal:'+head['warehouse']+':'+registration['number']
        _remember_jst(db,head,manual_key,key,digest(registration),
                      {'internal':registration['number'],'unresolved':'缺少唯一原线上号及仓账号对应','number':head['number']},
                      'HISTORY_REVIEW')
    db.execute('INSERT OR IGNORE INTO warehouse_action_receipts VALUES(?,?,?,?,?)',
               ('jst-mapping:'+digest([head['oid'],head['warehouse'],key]),digest(registration),
                digest(registration),row[0],wr.now()))
    db.execute("DELETE FROM lifecycle_mappings WHERE stage='payment' AND name=? AND payload=?",(key,row[0]))


def _publish(db,head,stage,version,business,ref):
    oid,wh,revision=head['oid'],head['warehouse'],head['revision']
    basis=scope_token(db,head,stage)
    downstream=STAGES[STAGES.index(stage)+1:]
    for platform in (p for p in downstream if p in ('jst','purchase')):
        db.execute("UPDATE warehouse_actions SET historical=1,sequence=sequence+1 WHERE oid=? AND warehouse=? AND platform=? AND historical=0",(oid,wh,platform))
        db.execute("UPDATE warehouse_decisions SET status='expired' WHERE oid=? AND warehouse=? AND platform=? AND status='ready'",(oid,wh,platform))
    for sub in downstream:
        floor=0
        if sub in ('return','operations','payment','receipt') and exists(db,'lifecycle_versions'):
            floor=db.execute('SELECT coalesce(max(version),0) FROM lifecycle_versions WHERE oid=? AND warehouse=? AND revision=? AND stage=?',
                             (oid,wh,revision,sub)).fetchone()[0]
        db.execute('''INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,0,NULL,NULL,NULL,1,?)
            ON CONFLICT(oid,warehouse,stage) DO UPDATE SET source_revision=excluded.source_revision, business_digest=NULL,
            basis_token=NULL,effective_ref=NULL,generation=generation+1,floor=excluded.floor''',(oid,wh,sub,revision,floor))
    db.execute('''INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,?,?,?,?,0,0)
        ON CONFLICT(oid,warehouse,stage) DO UPDATE SET source_revision=excluded.source_revision,stage_version=excluded.stage_version,
        business_digest=excluded.business_digest,basis_token=excluded.basis_token,effective_ref=excluded.effective_ref''',
               (oid,wh,stage,revision,version,digest(business),basis,ref))
    if 'purchase' not in downstream:
        return True
    if exists(db,'purchase_dispatch_guards'):
        db.execute("""UPDATE purchase_dispatch_guards SET state='RETIRED',updated_at=? WHERE state='AUTHORIZED'
                   AND purchase_id IN (SELECT external_key FROM warehouse_actions WHERE oid=? AND warehouse=? AND platform='purchase' AND historical=1)""",
                   (wr.now(),oid,wh))
    generation=current(db,head,'purchase')['generation']
    event_id=digest([oid,wh,'purchase',generation])
    for target in ('workflow','component'):
        db.execute("INSERT OR IGNORE INTO warehouse_outbox VALUES(?,?,?,?,?,?,?,'pending',NULL,NULL)",
                   (event_id+':'+target,oid,wh,'purchase',target,generation,wr.dumps({'source':stage,'effective_ref':ref,'at':time.time()})))
    return True


def publish_payment(db,head,version,ref):
    if not daily(db,head):return False
    if not db.in_transaction:raise RuntimeError('仓单改版必须使用原业务事务')
    schema(db)
    old=current(db,head,'payment')
    if old and old['revision']==head['revision'] and old['digest']==digest(ref) and old['ref'] is not None:
        return False
    return _publish(db,head,'payment',version,ref,ref)


def protect_stock(db,head,reason):
    from jst_order_store import active, event
    if not (gid:=active(db,head)) or not daily(db,head):
        return
    if not db.in_transaction:
        raise RuntimeError('待交接库存须随新版需求一起保存')
    # jst_headers is a local projection. The sealed generations and detail
    # reservations are never edited. jst_active owns one slot per warehouse.
    changed = db.execute("""UPDATE jst_headers SET payload=json_set(payload,
        '$.hold_since',coalesce(json_extract(payload,'$.hold_since'),?),'$.hold_reason',?, '$.hold_token',lower(hex(randomblob(16))))
        WHERE gid=?""",(wr.now(),reason,gid)).rowcount
    if changed != 1:
        raise wr.Conflict('原分配摘要缺失，请核对原任务')
    event(db,head,'旧执行停止，原库存待交接',{'gid':gid,'reason':reason})


def hold(db,gid):
    if gid:
        row=db.execute('SELECT payload FROM jst_headers WHERE gid=?',(gid,)).fetchone()
        if row:
            header=wr.loads(row[0])
            if header.get('hold_since'):
                return header


def hold_note(header):
    from datetime import datetime
    start=header['hold_since']
    duration = ''
    try:
        minutes=max(0,int((datetime.fromisoformat(wr.now())-datetime.fromisoformat(start)).total_seconds()//60))
        duration=f'，已保护 {minutes//60} 小时 {minutes%60} 分'
    except (ValueError,TypeError):
        pass
    return (f"{header['hold_reason']}，原分配 {header['summary']['quantity']} 件待交接{duration}。"
            '核实新版需求后重新分配，确认前不释放。终止旧分配请核对原执行。')


def _suspend_allocation(db,head,reason):
    from jst_order_store import active, event, exists as has_allocations

    # A version change stops the right to submit, not the stock reservation.
    # Only discard unfinished work. The original batch membership is needed
    # for paid corrections and its reservations remain part of its stock.
    if exists(db,'jst_batch_members'):
        db.execute("""UPDATE jst_batch_members SET status='cancelled',message=?
                    WHERE oid=? AND warehouse=? AND status IN ('pending','failed')""",
                   (reason,head['oid'],head['warehouse']))
    if exists(db,'jst_tasks'):
        db.execute("""UPDATE jst_tasks SET status='cancelled',message=? WHERE status IN ('pending','prepared')
                      AND json_extract(head,'$.oid')=? AND json_extract(head,'$.warehouse')=?""",
                   (reason,head['oid'],head['warehouse']))
    if gid:=active(db,head):
        db.execute("""UPDATE jst_locks SET locked=0,at=?,reason=? WHERE oid=? AND warehouse=? AND gid=? AND locked=1""",
                   (wr.now(),reason,head['oid'],head['warehouse'],gid))
        protect_stock(db,head,reason)
        db.execute('UPDATE jst_warehouses SET serial=serial+1 WHERE warehouse=?',(head['warehouse'],))
    if gid or has_allocations(db):
        event(db,head,reason,{'previous_generation':gid})


def publish_document(db,head,stage,version,ref,*,previous_head=None):
    if stage=='payment':
        return publish_payment(db,head,version,ref)
    if not managed(db,head):
        return False
    if not db.in_transaction:
        raise RuntimeError('仓单改版必须使用原业务事务')
    reasons={'signed':'本仓签发已更新','return':'本仓门店回传已更新','operations':'本仓运营签发已更新'}
    if reason:=reasons.get(stage):
        _archive_jst(db,previous_head or head)
        _suspend_allocation(db,previous_head or head,reason)
        if previous_head or (stage in ('return','operations') and version>1):
            db.execute('INSERT OR IGNORE INTO daily_warehouse_routes VALUES(?,?,?)',
                       (head['oid'],head['warehouse'],head['revision']))
        if stage=='operations':
            from jst_order_store import record_allocation_round
            record_allocation_round(db,head,f'operations:{version}')
    return _publish(db,head,stage,version,ref,ref)


def publish_allocation(db,plan):
    if not db.in_transaction:raise RuntimeError('仓单改版必须使用原业务事务')
    head=plan['head']
    schema(db)
    old=current(db,head,'allocation')
    _archive_jst(db,head)
    if plan['old']:
        db.execute("""UPDATE jst_locks SET locked=0,at=?,reason='本仓库存分配已更新'
                      WHERE oid=? AND warehouse=? AND gid=? AND locked=1""",
                   (wr.now(),head['oid'],head['warehouse'],plan['old']))
    if exists(db,'jst_tasks'):
        db.execute("""UPDATE jst_tasks SET status='cancelled',message='本仓库存分配已更新'
                      WHERE status IN ('pending','prepared') AND json_extract(head,'$.oid')=?
                      AND json_extract(head,'$.warehouse')=?""",(head['oid'],head['warehouse']))
    columns=('sku','demand','quantity','price','step','amount','missing','issue')
    business={'dependencies':plan['basis']['dependencies'],
              'rows':sorted(([row.get(column) for column in columns] for row in plan['rows']),key=lambda row:row[0])}
    ref=plan['gid'] if plan['summary']['positive'] else None
    return _publish(db,head,'allocation',(old['version'] if old else 0)+1,business,ref)
