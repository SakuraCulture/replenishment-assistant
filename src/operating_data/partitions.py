"""Append-only monthly archives. Sealing never moves or discards adopted data.

A seal fixes a cohort of verified versions. Late arrivals retain their
original business month and their own identity, without rewriting the cohort.
Host receipts remain in the original databases.
"""
from __future__ import annotations

from datetime import datetime
import json

from runtime_support import checkpoint
from .audit import ReviewRequired,token
from .identity import Access
from .receipts import SHANGHAI
from .storage import json_text,now


SEAL="""CREATE TABLE IF NOT EXISTS month_seal(
    month TEXT PRIMARY KEY REFERENCES partition(month), partition_id TEXT NOT NULL,
    versions TEXT NOT NULL, digest TEXT NOT NULL, sealed_at TEXT NOT NULL)"""


def _triggers():
    for table in ('content','sheet','field','source_block','source_row'):
        for action in ('UPDATE','DELETE','INSERT'):
            if table=='content':
                if action=='INSERT':
                    condition='NEW.complete!=0 OR EXISTS(SELECT 1 FROM content WHERE id=NEW.id OR seq=NEW.seq)'
                else:
                    condition='OLD.complete=1'
            else:
                record=['OLD.content'] if action=='DELETE' else ['NEW.content']
                if action=='UPDATE':
                    record.append('OLD.content')
                condition='EXISTS(SELECT 1 FROM content WHERE seq IN ('+','.join(record)+') AND complete=1)'
            name='odc_guard_'+table+'_'+action.lower()
            yield name,(f'CREATE TRIGGER {name} BEFORE {action} ON {table} WHEN {condition} '
                        "BEGIN SELECT RAISE(ABORT,'sealed operating content'); END")


def _guards(db,install=False):
    for key,statement in _triggers():
        row=db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",(key,)).fetchone()
        if not row and install:
            db.execute(statement)
        elif not row or row[0]!=statement:
            raise ReviewRequired('封存月份的写保护记录缺失或发生变化，请恢复')


def _versions(db,month):
    return [list(r) for r in db.execute(
        'SELECT id,content_id,state,proof_sha FROM dataset WHERE month=? ORDER BY id',(month,))]


def check(db,month,part,state,owner,*,detail=None):
    if state not in ('OPEN','SEALED'):
        raise ReviewRequired('月库初始化未结束，不能发布完整备份')
    row=None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='month_seal'").fetchone():
        row=db.execute('SELECT partition_id,versions,digest,sealed_at FROM month_seal WHERE month=?',(month,)).fetchone()
    if state=='OPEN' and not row:
        return None
    if not row or row[0]!=part or state!='SEALED' or row[2]!=token(owner,month,part,row[1],row[3]):
        raise ReviewRequired('经营月份的原封存依据不完整，请恢复')
    cohort=json.loads(row[1])
    current={r[0]:r for r in _versions(db,month)}
    if not cohort or any(current.get(v[0])!=v for v in cohort):
        raise ReviewRequired('封存月份的历史版本或校验凭据有变化')
    if detail is not None:
        _guards(detail)
    return dict(month=month,seal=row[2],at=row[3],sealed=len(cohort),late=len(current)-len(cohort))


def seal(center,month,progress=lambda _:None,cancel=None):
    if month>=datetime.now(SHANGHAI).strftime('%Y-%m'):
        raise ReviewRequired('只能封存已经结束的业务月')
    loc=center.locate(month)
    with center.reader() as db:
        versions=_versions(db,month)
        if not versions or any(v[2] not in ('READY','REVIEW') or not v[3] for v in versions):
            raise ReviewRequired('月份为空或仍有未完成的资料，请先处理原采集')
        events={r['id']:Access.from_row(r) for r in db.execute('''SELECT d.id,e.platform,e.account,e.scope,e.purpose
            FROM dataset d JOIN intake_event e ON d.event_id=e.id WHERE d.month=?''',(month,))}
    done=set()
    for i,(ds,cid,_,_) in enumerate(versions,1):
        checkpoint(cancel)
        if ds not in events:
            raise ReviewRequired('待封存的原始采集登记缺失')
        progress(f'核验 {month} 的版本 {i}/{len(versions)}')
        access=events[ds]
        ref=center.by_id(ds,access,review=True)
        with center.open(ref,access,review=True) as reader:
            if cid not in done:
                reader.verify(cancel)
                done.add(cid)
    with center.month_writer(loc,'archive.guard',cancel) as db:
        if db.execute("SELECT 1 FROM content WHERE complete=0 LIMIT 1").fetchone():
            raise ReviewRequired('月库含未完成的写入，未封存')
        _guards(db,install=True)
    with center.writer('archive.seal',cancel) as db:
        row=db.execute('SELECT partition_id,state FROM partition WHERE month=?',(month,)).fetchone()
        if not row or row[0]!=loc[1] or versions!=_versions(db,month):
            raise ReviewRequired('核验期间新增或变更了版本，请重新核验')
        saved=check(db,month,*row,center.owner)
        if saved:
            return saved
        db.execute(SEAL)
        text=json_text(versions)
        stamp=now()
        db.execute('INSERT INTO month_seal VALUES(?,?,?,?,?)',
                   (month,loc[1],text,token(center.owner,month,loc[1],text,stamp),stamp))
        db.execute("UPDATE partition SET state='SEALED' WHERE month=? AND state='OPEN'",(month,))
        return check(db,month,loc[1],'SEALED',center.owner)


def inventory(center):
    rows=[]
    for p in center.partitions():
        m=p['month']
        try:
            loc=center.locate(m)
            with center.reader() as db,center.month_reader(loc) as monthly:
                summary=check(db,m,loc[1],p['state'],center.owner,detail=monthly) or {}
                n,r=db.execute("SELECT count(*),coalesce(sum(nrows),0) FROM dataset WHERE month=?",(m,)).fetchone()
            rows.append((m,'已封存' if summary else '接收入库',n,r,summary.get('late',''),
                         loc[0].stat().st_size,summary.get('at',''),p['partition_id']))
        except (OSError,ValueError,ReviewRequired):
            rows.append((m,'待恢复','','','','','请核实目录、分区与封存依据',p['partition_id']))
    return rows
