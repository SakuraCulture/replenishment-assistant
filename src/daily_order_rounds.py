"""Warehouse format v1 payment projections. The caller owns the payment transaction."""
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


def publish_payment(db,head,version,ref):
    """Advance a business fact and withdraw its dependent projections atomically."""
    if not daily(db,head):return False
    if not db.in_transaction:raise RuntimeError('仓单改版必须使用原业务事务')
    stage = 'payment'
    schema(db)
    oid,wh,revision=head['oid'],head['warehouse'],head['revision']
    old=current(db,head,stage)
    basis=scope_token(db,head,stage)
    sig=digest(ref)
    if old and old['revision']==revision and old['digest']==sig and old['ref'] is not None:
        return False
    downstream = ('purchase','receipt')
    db.execute("UPDATE warehouse_actions SET historical=1,sequence=sequence+1 WHERE oid=? AND warehouse=? AND platform='purchase' AND historical=0",(oid,wh))
    db.execute("UPDATE warehouse_decisions SET status='expired' WHERE oid=? AND warehouse=? AND platform='purchase' AND status='ready'",(oid,wh))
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
               (oid,wh,stage,revision,version,sig,basis,ref))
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
