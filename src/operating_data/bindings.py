"""The order ledger commits its own receipt. Never hold two write locks.

Reserve the dated version set before calculation, then put the same
manifest proof beside the durable result in the EXISTING host transaction.
After loss of acknowledgement, only read the original receipt and reconcile.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import sqlite3

from .audit import checked_file,ReviewRequired,token
from .identity import Access
from .schema import RECEIPTS
from .storage import json_text,now


@dataclass(frozen=True)
class Intent:
    owner: str
    job: str
    revision: str
    purpose: str
    scope: str
    params_sha: str
    manifest: str

    @property
    def key(self):
        return self.job,self.revision,self.purpose,self.scope

    @property
    def id(self):
        return token(self.owner,*self.key)

    @property
    def digest(self):
        return token(self.id,self.params_sha,self.manifest)

    def receipt(self):
        return self.id,self.digest,*self.key

    @property
    def refs(self):
        return json.loads(self.manifest)

    @classmethod
    def from_row(cls,owner,row):
        intent=cls(owner,*(row[k] for k in ('job','revision','purpose','scope','params_sha','manifest')))
        if row['id']!=intent.id or row['digest']!=intent.digest:
            raise ReviewRequired('已冻结的采用清单或参数摘要不符')
        return intent


def check_refs(db,intent):
    rows=db.execute('SELECT dataset_id,ordinal,hold FROM ref WHERE binding_id=? ORDER BY ordinal',(intent.id,))
    stored=[tuple(r) for r in rows]
    expected=[(ref['dataset'],i,'业务冻结') for i,ref in enumerate(intent.refs)]
    if not expected or stored!=expected:
        raise ReviewRequired('采用清单与版本持有关系不完整，请恢复原资料')


def reserve(center,job,revision,purpose,scope,params,refs,*,validate=True):
    refs=list(refs)
    if not all(isinstance(k,str) and k.strip() for k in (job,revision,purpose,scope)):
        raise ReviewRequired('须明确原作业、修订、用途和店仓')
    if not refs or len({r['dataset'] for r in refs})!=len(refs):
        raise ReviewRequired('版本集为空或重复')
    for ref in refs:
        access=Access(**ref['access'])
        center.inspect_ref(ref,access,purpose)
        if validate:
            center.verify(ref,access,purpose)
    item=Intent(center.owner,job,revision,purpose,scope,token(params),json_text(refs))
    with center.writer('binding.reserve') as db:
        prior=db.execute('SELECT * FROM binding WHERE id=?',(item.id,)).fetchone()
        if prior:
            if Intent.from_row(center.owner,prior)!=item or prior['state']=='REVIEW':
                raise ReviewRequired('原作业已冻结其他依据或待核，只能沿原版继续或明确新建修订')
        else:
            from .eligibility import no_conflict
            for ref in refs:
                no_conflict(db,ref['event'])
                if not db.execute("SELECT 1 FROM dataset WHERE id=? AND state='READY' AND proof_sha=?",
                                  (ref['dataset'],ref['proof'])).fetchone():
                    raise ReviewRequired('登记采用前版本已变化')
            db.execute("""INSERT INTO binding VALUES(?,?,?,?,?,?,?,?,'RESERVED',?,NULL,NULL)""",
                       (item.id,*item.key,item.params_sha,item.manifest,item.digest,now()))
            db.executemany('INSERT INTO ref VALUES(?,?,?,?)',
                           ((item.id,r['dataset'],i,'业务冻结') for i,r in enumerate(refs)))
        check_refs(db,item)
    return item


def attach(db,item,operation):
    """Call in the host transaction. A stale caller must not redo business SQL."""
    if not db.in_transaction or not operation or not isinstance(operation,str):
        raise ReviewRequired('须在原业务写事务中登记采用回执')
    db.execute(RECEIPTS)
    if db.execute('SELECT 1 FROM odc_receipts WHERE binding_id=?',(item.id,)).fetchone():
        raise ReviewRequired('该作业已有业务回执，请读取原结果，不能重复办理')
    db.execute('INSERT INTO odc_receipts VALUES(?,?,?,?,?,?,?,?)',(*item.receipt(),operation,now()))


def receipt(db,item):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts' AND type='table'").fetchone():
        return None
    row=db.execute('SELECT * FROM odc_receipts WHERE binding_id=?',(item.id,)).fetchone()
    if row and (tuple(row)[:6]!=item.receipt() or not row[6]):
        raise ReviewRequired('主库回执与经营清单冲突，不得重办')
    return row[6] if row else None


def load(center,key,*,verify=True):
    with center.reader() as db:
        row=db.execute('SELECT * FROM binding WHERE id=?',(key,)).fetchone()
        if not row or row['state']=='REVIEW':
            raise ReviewRequired('找不到完整采用清单，不能改取最新资料')
        item=Intent.from_row(center.owner,row)
        check_refs(db,item)
    for ref in item.refs:
        access=Access(**ref['access'])
        if verify:
            center.verify(ref,access,item.purpose)
        else:
            center.inspect_ref(ref,access,item.purpose)
    return item


def reconcile(center,key,*,verify=True):
    item=load(center,key,verify=verify)
    uri=checked_file(center.root/'workbench.sqlite3').as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        op=receipt(db,item)
    with center.writer('binding.ack') as db:
        row=db.execute('SELECT * FROM binding WHERE id=?',(key,)).fetchone()
        if not row or Intent.from_row(center.owner,row)!=item or row['state']=='REVIEW':
            raise ReviewRequired('采用引用发生变化，请核对主库原操作号')
        check_refs(db,item)
        if row['state']=='APPLIED':
            if not op or op!=row['main_op']:
                raise ReviewRequired('已采用的业务回执缺失或冲突，请恢复主库')
        elif op:
            db.execute("UPDATE binding SET state='APPLIED',main_op=?,applied_at=? WHERE id=?",
                       (op,now(),key))
    if op and row['state'] != 'APPLIED':
        from .activity import record
        record('version_adopted',root=center.root,ref=key)
    return op


def pending(center,limit=100):
    with center.reader() as db:
        return [dict(r) for r in db.execute("""SELECT id,job,revision,purpose,scope,created_at
                FROM binding WHERE state='RESERVED' ORDER BY created_at LIMIT ?""",(limit,))]


def check_all(index,main,owner):
    """Check both directions on closed copies. A pending ack is recoverable."""
    index.row_factory=sqlite3.Row
    for row in index.execute('SELECT * FROM binding'):
        item=Intent.from_row(owner,row)
        check_refs(index,item)
        for ref in item.refs:
            if ref['owner']!=owner or not index.execute('''SELECT 1 FROM dataset WHERE id=? AND event_id=?
                    AND proof_sha=? AND state='READY' ''',(ref['dataset'],ref['event'],ref['proof'])).fetchone():
                raise ReviewRequired('已绑定的版本缺失或未通过校验')
        op=receipt(main,item)
        if row['state']=='APPLIED' and (not op or row['main_op']!=op):
            raise ReviewRequired('已确认的主库采用回执缺失或冲突')
    if main.execute("SELECT 1 FROM sqlite_schema WHERE name='odc_receipts'").fetchone():
        for key,h in main.execute("SELECT binding_id,digest FROM odc_receipts"):
            if not index.execute("SELECT 1 FROM binding WHERE id=? AND digest=?",(key,h)).fetchone():
                raise ReviewRequired("业务采用清单缺失或发生变化")
