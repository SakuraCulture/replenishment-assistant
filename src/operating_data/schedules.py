"""Keep each scheduled export and calculated store tied to its own input.

Portable descriptors live in the existing value chunks. The run record and the
main receipts change in the same SQLite transaction. An earlier successful
export cannot be replaced by retrying another store in the same run.
"""
from __future__ import annotations

from .audit import ReviewRequired,token
from .publication import Publication,evidence,verify_receipt


def extend(previous,value):
    if not previous:
        return value
    if (previous.get('command_id')!=value.get('command_id')
            or previous.get('request')!=value.get('request')):
        raise ReviewRequired('本轮已有原采集号和范围，请沿原任务继续')
    def group(data):
        by_code={}
        for f in data['files']:
            by_code.setdefault(f['warehouse_code'],[]).append(f)
        return by_code
    known=group(previous)
    current=group(value)
    # Some legacy platform bridges can report only the freshly completed
    # stores. Keep all prior successes even in that case.
    merged=[]
    for key in dict.fromkeys([*known,*current]):
        prior=known.get(key)
        rows=current.get(key)
        if prior and rows:
            def identity(values):
                return [[f.get(n) for n in ('index','warehouse_code','sha256','task_id','run_id','account_binding')]
                        for f in values]
            if identity(prior)!=identity(rows):
                raise ReviewRequired(key+' 原任务、门店或文件摘要已变化，未替换已采用资料')
            for old,new in zip(prior,rows,strict=True):
                a,b=old.get('operating'),new.get('operating')
                if a and a['mode']=='active' and a!=b:
                    raise ReviewRequired(key+' 原版本待核，不能换用其他来源')
        merged.extend(prior or rows)
    if all(type(f.get('index')) is int for f in merged):
        merged.sort(key=lambda f:f['index'])
    return {**value,'files':merged,
            'omitted':[f for f in value.get('omitted',[]) if f['warehouse_code'] not in known]}


def sources(name,value):
    if name=='sales':
        if not any(f.get('operating') for f in value['files']):
            return []
        from .readers import paths_for
        paths_for(value,use='scheduled')
        return [f['operating'] for f in value['files'] if f.get('operating',{}).get('mode')=='active']
    if name.startswith('catalog:'):
        return evidence({'catalogs':{name.split(':',1)[1]:value}})
    if name.startswith(('input:','result:')):
        scope=name.split(':',1)[1]
        items=evidence(value)
        if any(c['ref']['access']['platform']=='ax' and c['ref']['access']['scope']!=scope
               for c in items):
            raise ReviewRequired('本店定时计算结果混入其他门店资料')
        return items
    return []


def plan(repo,rid,name,value,digest):
    if name!='sales' and not name.startswith(('catalog:','input:','result:')):
        return None
    proof=sources(name,value)
    if not proof:
        return None
    run=repo.get(rid)
    prior=run.get('operating',{}).get(name)
    if prior:
        if prior['sha']==digest:
            check(repo,run,{name})
            return None
        if name!='sales':
            raise ReviewRequired('本次门店或仓已有不同版本，不能替换当时依据')
    if any(x['use']!='scheduled' for x in proof):
        raise ReviewRequired('该版本尚未明确授权定时任务采用')
    if name=='sales':
        linked=run['external'].get('ax')
        if (linked and value.get('command_id')!=linked or
                any(x['ref']['day']!=run['day'] for x in proof)):
            raise ReviewRequired('定时任务采集号或业务日不符')
    mark=Publication(repo.path)
    scope=name.split(':',1)[1] if ':' in name else '建议清单'
    rev=name if name!='sales' else 'sales:'+digest
    mark.reserve('scheduled:'+rid,rev,scope,digest,proof)
    return mark


def attach(mark,db,run,name,digest):
    pinned=run.get('operating',{})
    prior=pinned.get(name)
    if not mark:
        if prior:
            if digest!=prior['sha']:
                raise ReviewRequired('原定时版本引用丢失，未覆盖')
            return False
        if name.startswith('result:') and 'input:'+name.split(':',1)[1] in pinned:
            raise ReviewRequired('缺少本店计算依据，不得写入完成状态')
        if name.startswith('input:'):
            code=name.split(':',1)[1]
            if code in pinned.get('sales',{}).get('store_sources',{}):
                raise ReviewRequired('缺少本店定时门店资料采用凭据')
        return False
    if prior and name!='sales':
        raise ReviewRequired('其他窗口已采用原版本，请重新打开')
    refs=[r for i,_ in mark.entries for r in i.refs]
    records=sorted(r['dataset'] for r in refs)
    stores={r['access']['scope']:r['dataset'] for r in refs if r['access']['platform']=='ax'}
    if len(stores)!=sum(r['access']['platform']=='ax' for r in refs):
        raise ReviewRequired('本店定时建议版本不唯一')
    if name.startswith('input:'):
        code=name.split(':',1)[1]
        if stores.get(code)!=pinned.get('sales',{}).get('store_sources',{}).get(code):
            raise ReviewRequired('门店输入与定时采集版本不一致')
        for ref in refs:
            if ref['access']['platform']=='jst':
                catalog=pinned.get('catalog:'+ref['access']['scope'])
                if not catalog or catalog['datasets']!=[ref['dataset']]:
                    raise ReviewRequired('原仓版本与计算输入不一致')
    if name=='sales' and prior and not set(prior['datasets'])<=set(records):
        raise ReviewRequired('已核验成功的门店版本不可移除或更换')
    if name.startswith('result:'):
        base=pinned.get('input:'+name.split(':',1)[1])
        if not base or records!=base['datasets']:
            raise ReviewRequired('本店实际计算依据与已保存输入不一致')
    mark.attach(db)
    run.setdefault('operating',{})[name]=dict(sha=digest,datasets=records,store_sources=stores,
              receipt=[[i.id,i.digest] for i,_ in mark.entries])
    return True


def check(repo,run,names=None):
    entries=run.get('operating',{})
    if not entries:
        if getattr(repo,'path',None) and repo.path.name=='workbench.sqlite3':
            with repo.db() as db:
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='odc_receipts'").fetchone()
                        and db.execute('SELECT 1 FROM odc_receipts WHERE job=? LIMIT 1',
                                       ('scheduled:'+run['id'],)).fetchone()):
                    raise ReviewRequired('定时业务已提交但引用索引缺失，须恢复原记录')
        return
    from .store import Center
    from .identity import Access
    center=Center(repo.path.parent)
    checked=set()
    digests=repo.digests(run['id'])
    for name,item in entries.items():
        if names is not None and name not in names:
            continue
        if digests.get(name)!=item['sha'] or not item['receipt']:
            raise ReviewRequired('定时采用清单与原作业快照不一致，请先恢复原版')
        ids=[]
        stores={}
        for key,expected in item['receipt']:
            intent=verify_receipt(repo.path,key)
            rev=name if name!='sales' else 'sales:'+item['sha']
            if (intent.digest!=expected or intent.params_sha!=token(item['sha'])
                    or intent.job!='scheduled:'+run['id'] or intent.revision!=rev):
                raise ReviewRequired('原业务清单归属或摘要有误，不能改用新资料')
            for ref in intent.refs:
                ids.append(ref['dataset'])
                a=Access(**ref['access'])
                if a.platform=='ax':
                    stores[a.scope]=ref['dataset']
                if ref['dataset'] not in checked:
                    center.verify(ref,a,'scheduled')
                    checked.add(ref['dataset'])
        if sorted(ids)!=item['datasets'] or stores!=item['store_sources']:
            raise ReviewRequired('定时作业采用版本有变，请先核对原任务')
