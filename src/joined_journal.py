"""Filters inside the original readable journal union. No writes or extra scope."""
from dataclasses import dataclass
from hashlib import sha256
import json

from joined_filter import Field, Plan, unpack, pack
from runtime_support import checkpoint

FIELDS=(
    Field('day','业务日期','date',column=0),
    Field('at','操作时间',column=1),
    Field('store','门店编码','code',column=2,hint='门店列显示签发时名称。用门店编码定位，导出保留编码。'),
    Field('warehouse','仓','enum',column=3,choices=('山东仓','河北仓')),
    Field('number','补货单号','code',column=4),
    Field('kind','环节','enum',column=5,choices=('签发','生命周期','聚水潭作业')),
    Field('action','动作',column=6),
    Field('revision','签发版本','number'),
    Field('detail','记录内容',hint='在原日志内容中匹配。需要技术字段可展开下方明细。'),
)


@dataclass(frozen=True)
class Journal:
    text: str
    criteria: dict
    reference: str
    signature: str = ''


def condition(text,plan,signature=''):
    return Journal(text,pack(plan.tree),plan.as_of.isoformat() if plan.as_of else '',signature)


def read(db,sql,params,request,page,cancel):
    """Digest export identities and values in the same snapshot as the page.

    The original page size is 50. Keep only the page, its predecessor (to clamp
    the last page) and counters. Never ship complete log payloads to the GUI.
    """
    from work_repository import loads
    plan=Plan(FIELDS,unpack(request.criteria),as_of=request.reference)
    test,args=plan.sql(db,{f.key:f.key for f in FIELDS}) if plan else ('1',())
    # Evaluate the predicate exactly once per record. Detail is not decoded
    # until a matched record is actually needed.
    stmt=f'SELECT log.*,({test}) AS matched FROM ({sql}) AS log ORDER BY at DESC,id DESC'
    start=max(page or 0,0)*50
    target=[]
    last=[]
    hits=pending=total=0
    digest=sha256()
    for record in db.execute(stmt,(*args,*params)):
        if total%128==0:checkpoint(cancel)
        total+=1
        eid,at,day,store,number,wh,group,action,raw,oid,revision,ok=record
        if ok is None:pending+=1
        if not ok:continue
        digest.update(json.dumps([eid,at,day,store,number,wh,group,action,oid,revision],
                                 ensure_ascii=False,separators=(',',':')).encode('utf8'))
        if page is None or hits<start+50:
            row=dict(id=eid,at=at,day=day,store=store,number=number,warehouse=wh,
                     group=group,action=action,detail=raw,oid=oid,revision=revision)
            if page is None or hits>=start:target.append(row)
            else:
                if hits%50==0:last=[]
                last.append(row)
        hits+=1
    checkpoint(cancel)
    token=digest.hexdigest()
    if request.signature and request.signature!=token:
        raise ValueError('批次日志已变化，请重新查询并核对后再导出。')
    if page is None:
        return target
    if not target and hits:target=last
    for row in target:row['detail']=loads(row['detail'])
    return dict(rows=target,count=hits,page=min(start//50,max(0,(hits-1)//50)),total=total,pending=pending,signature=token)
