"""Warehouse format v1 allocation and payment projections in the caller's transaction."""
from hashlib import sha256
import json
import time

import work_repository as wr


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


def _remember_jst(db,head,key,basis,request_digest,details,status):
    oid,wh=head['oid'],head['warehouse']
    existing=db.execute("""SELECT action_id,oid,warehouse,basis_token FROM warehouse_actions
                         WHERE platform='jst' AND external_key=?""",(key,)).fetchone()
    if existing:
        if existing[1:]!=(oid,wh,basis):
            raise wr.Conflict('原聚水潭标识对应的仓单或分配已变化，请核对原单')
        return existing[0]
    action_id=digest(['jst',oid,wh,key])
    previous=db.execute("""SELECT action_id FROM warehouse_actions WHERE oid=? AND warehouse=? AND platform='jst'
                          ORDER BY rowid DESC LIMIT 1""",(oid,wh)).fetchone()
    number=db.execute("""SELECT count(*)+1 FROM warehouse_actions
                         WHERE oid=? AND warehouse=? AND platform='jst' AND basis_token=?""",(oid,wh,basis)).fetchone()[0]
    db.execute('INSERT INTO warehouse_actions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)',
               (action_id,oid,wh,'jst','order',basis,number,request_digest,status,0,key,
                previous[0] if previous else None,wr.dumps(details)))
    return action_id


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
            db.execute('INSERT OR IGNORE INTO warehouse_action_receipts VALUES(?,?,?,?,?)',
                       (action_id,'import',digest(receipt),wr.dumps(receipt),wr.now()))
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
    downstream=('jst','payment','purchase','receipt') if stage=='allocation' else ('purchase','receipt')
    for platform in (p for p in downstream if p in ('jst','purchase')):
        db.execute("UPDATE warehouse_actions SET historical=1,sequence=sequence+1 WHERE oid=? AND warehouse=? AND platform=? AND historical=0",(oid,wh,platform))
        db.execute("UPDATE warehouse_decisions SET status='expired' WHERE oid=? AND warehouse=? AND platform=? AND status='ready'",(oid,wh,platform))
    for sub in downstream:
        floor=0
        if sub in ('payment','receipt') and exists(db,'lifecycle_versions'):
            floor=db.execute('SELECT coalesce(max(version),0) FROM lifecycle_versions WHERE oid=? AND warehouse=? AND revision=? AND stage=?',
                             (oid,wh,revision,sub)).fetchone()[0]
        db.execute('''INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,0,NULL,NULL,NULL,1,?)
            ON CONFLICT(oid,warehouse,stage) DO UPDATE SET source_revision=excluded.source_revision, business_digest=NULL,
            basis_token=NULL,effective_ref=NULL,generation=generation+1,floor=excluded.floor''',(oid,wh,sub,revision,floor))
    db.execute('''INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,?,?,?,?,0,0)
        ON CONFLICT(oid,warehouse,stage) DO UPDATE SET source_revision=excluded.source_revision,stage_version=excluded.stage_version,
        business_digest=excluded.business_digest,basis_token=excluded.basis_token,effective_ref=excluded.effective_ref''',
               (oid,wh,stage,revision,version,digest(business),basis,ref))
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
    return _publish(db,head,'allocation',(old['version'] if old else 0)+1,business,plan['gid'])
