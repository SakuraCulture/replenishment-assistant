"""Named parameter presets, explicit references and frozen adoption snapshots.

Only future defaults/plans are updated here. Jobs and signed orders are never
read or written. Old detached store configurations remain detached.
"""
import copy
import hashlib
import uuid
from contextlib import closing
import parameter_schema as schema
from work_repository import Conflict, dumps, loads, now

MODE = 'per_store_presets'
FOLLOW_DEFAULTS = '@follow_store_defaults'


def signature(config):
    return hashlib.sha256(dumps({k:v for k,v in config.items() if k!='category_profiles'}).encode()).hexdigest()


def bound(preset):
    p=copy.deepcopy(preset)
    p['default_binding']={'id':p['id'],'version':p['version'],'signature':signature(p['config'])}
    return p


def detach_if_changed(record):
    r=copy.deepcopy(record)
    if r is None:return None
    p=r['preset'];binding=p.get('default_binding')
    if binding and binding['signature']!=signature(p['config']):
        p.pop('default_binding',None)
    return r


def read(db):
    from store_defaults import decode
    presets=[{'id':i,'version':v,'name':n,'config':loads(c),'builtin':False,'archived':bool(a)}
             for i,v,n,c,a in db.execute('SELECT id,version,name,config,archived FROM presets ORDER BY id,version DESC')]
    stores={s:decode(loads(raw)) for s,raw in db.execute('SELECT code,data FROM stores')}
    exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replenishment_plans'").fetchone()
    plans=[loads(r[0]) for r in db.execute('SELECT payload FROM replenishment_plans ORDER BY created,id')] if exists else []
    from parameter_maintenance import mapping_for
    has_mapping=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='global_category_mapping'").fetchone()
    row=db.execute('SELECT payload FROM global_category_mapping WHERE id=1').fetchone() if has_mapping else None
    mapping=mapping_for(row,stores)
    data={'presets':presets,'stores':stores,'plans':plans,'mapping':{k:mapping[k] for k in ('mapping','conflict','current')}}
    data['token']=hashlib.sha256(dumps(data).encode()).hexdigest()
    return data


def snapshot(repo):
    with closing(repo.connect()) as db:
        db.execute('BEGIN');return read(db)


def latest(data):
    values={'standard':{'id':'standard','version':1,'name':'标准补货','config':schema.standard(),'builtin':True}}
    for p in data['presets']:
        if not p['archived'] and p['id'] not in values:values[p['id']]={k:copy.deepcopy(v) for k,v in p.items() if k!='archived'}
    return values

def visible(data):
    return {pid:p for pid,p in latest(data).items() if pid!='standard'}


def resolve(data,pid):
    if pid not in latest(data):raise ValueError('参数预案已删除或停用，请重新选择：'+str(pid))
    return copy.deepcopy(latest(data)[pid])


def references(data,pid):
    stores=[s for s,r in data['stores'].items() if r['preset'].get('default_binding',{}).get('id')==pid]
    plans=[(p,i) for p in data['plans'] if p.get('parameter_mode')==MODE for i in p['stores'] if i.get('preset_id')==pid]
    return stores,plans


def check(data,expected):
    if expected is not None and data['token']!=expected['token']:raise Conflict('参数预案、门店默认或补货预案已变化，请刷新后重新核对')

def check_scope(data,expected,*,presets=(),stores=(),references_of=(),plans=False):
    """CAS only actual inputs; reference-set additions are conflicts as well."""
    if expected is None:return
    def projection(value):
        selected=set(stores);refs=[];plan_ids=set()
        for pid in references_of:
            codes,links=references(value,pid);selected.update(codes)
            refs.append([pid,sorted(codes),sorted((p['id'],i['code']) for p,i in links)])
            plan_ids.update(p['id'] for p,_ in links)
        return {'presets':[p for p in value['presets'] if p['id'] in presets],
                'stores':{s:value['stores'].get(s) for s in sorted(selected)},'references':refs,
                'plans':[p for p in value['plans'] if plans and p['id'] in plan_ids]}
    if projection(data)!=projection(expected):raise Conflict('本次所选参数、门店或引用范围已变化，请刷新后重新核对')


def write_stores(db,before,after,action):
    from settings_history import record
    from store_defaults import encode
    for s,r in after.items():db.execute('INSERT INTO stores VALUES(?,?) ON CONFLICT(code) DO UPDATE SET data=excluded.data',(s,dumps(encode(r))))
    record(db,before,after,action)


def clear_defaults(repo,codes,expected):
    """Remove only selected saved parameter payloads, keeping independent settings."""
    from store_defaults import has_parameters,fallback_preset
    from storage_chunks import backup_before_write
    backup_before_write(repo.path,lambda _:None)
    with closing(repo.writer()) as db,db:
        db.execute('BEGIN IMMEDIATE');data=read(db);check_scope(data,expected,stores=codes)
        before={s:data['stores'][s] for s in codes if has_parameters(data['stores'].get(s))}
        if before:preserve_mapping(db,data)
        after=copy.deepcopy(before)
        for r in after.values():r['preset']=fallback_preset();r['saved']=now()
        write_stores(db,before,after,'删除门店默认参数')
    return after

def remove_store_configurations(repo,codes,expected):
    """Delete complete saved store records, including route-only legacy leftovers."""
    from storage_chunks import backup_before_write
    from settings_history import record
    backup_before_write(repo.path,lambda _:None)
    with closing(repo.writer()) as db,db:
        db.execute('BEGIN IMMEDIATE');data=read(db);check_scope(data,expected,stores=codes)
        before={s:data['stores'][s] for s in dict.fromkeys(codes) if s in data['stores']}
        if before:preserve_mapping(db,data)
        for s in before:db.execute('DELETE FROM stores WHERE code=?',(s,))
        record(db,before,{s:None for s in before},'删除整条门店配置')
    return list(before)

def preserve_mapping(db,data):
    """Legacy shared mapping may only live in saved configs; retain it separately."""
    from store_defaults import has_parameters
    exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='global_category_mapping'").fetchone()
    if exists and db.execute('SELECT 1 FROM global_category_mapping WHERE id=1').fetchone():return
    variants={dumps(r['preset']['config']['category_profiles']) for r in data['stores'].values() if has_parameters(r)}
    if len(variants)!=1:return  # Existing conflicts still require explicit mapping review.
    payload={'revision':1,'saved':now(),'mapping':loads(next(iter(variants)))}
    db.execute('CREATE TABLE IF NOT EXISTS global_category_mapping(id INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
    db.execute('INSERT INTO global_category_mapping VALUES(1,?)',(dumps(payload),))
    db.execute('CREATE TABLE IF NOT EXISTS global_category_mapping_events(id INTEGER PRIMARY KEY,at TEXT,before_value TEXT,after_value TEXT)')
    db.execute('INSERT INTO global_category_mapping_events(at,before_value,after_value) VALUES(?,?,?)',(now(),dumps(None),dumps(payload)))


def save(repo,name,config,pid=None,expected=None,*,unique_name=False):
    schema.validate(config);name=name.strip()
    if not name or len(name)>60:raise ValueError('方案名称须为1～60字')
    if pid=='standard':raise ValueError('系统默认参数不可修改，请复制另存')
    pid=pid or uuid.uuid4().hex
    with closing(repo.writer()) as db,db:
        db.execute('BEGIN IMMEDIATE');data=read(db);check_scope(data,expected,presets=[pid],references_of=[pid])
        if unique_name and any(p['name']==name for p in visible(data).values()):
            raise ValueError('已有同名公共方案，请另取名称')
        version=db.execute('SELECT COALESCE(MAX(version),0)+1 FROM presets WHERE id=?',(pid,)).fetchone()[0]
        p={'id':pid,'version':version,'name':name,'config':copy.deepcopy(config),'builtin':False}
        db.execute('INSERT INTO presets(id,version,name,config) VALUES(?,?,?,?)',(pid,version,name,dumps(config)))
        codes,_=references(data,pid);before={s:data['stores'][s] for s in codes};after=copy.deepcopy(before)
        for r in after.values():
            old_mapping=r['preset']['config']['category_profiles']
            r['preset']=bound(p);r['preset']['config']['category_profiles']=old_mapping;r['saved']=now()
        write_stores(db,before,after,'更新参数预案：'+name)
        from plan_parameters import verify_references
        verify_references(db,codes,[pid])
    return p


def assign(repo,codes,pid,expected):
    from store_parameter_import import base
    with closing(repo.writer()) as db,db:
        db.execute('BEGIN IMMEDIATE');data=read(db);check_scope(data,expected,presets=[pid],stores=codes);p=resolve(data,pid)
        before={s:data['stores'].get(s) for s in codes};after={}
        for s in codes:
            r=copy.deepcopy(before[s] or base());mapping=r['preset']['config']['category_profiles']
            r['preset']=bound(p);r['preset']['config']['category_profiles']=mapping;r['saved']=now();after[s]=r
        write_stores(db,before,after,'选择门店默认参数预案：'+p['name'])
        from plan_parameters import verify_references
        verify_references(db,codes)
    return after


def delete(repo,pid,replacement,expected):
    from replenishment_plans import Repository
    if pid=='standard':raise ValueError('系统默认参数不可删除')
    if replacement==pid:raise ValueError('替换预案不能是待删除预案')
    from storage_chunks import backup_before_write
    backup_before_write(repo.path,lambda _:None)
    with closing(repo.writer()) as db,db:
        db.execute('BEGIN IMMEDIATE');data=read(db);check_scope(data,expected,presets=[pid,replacement],references_of=[pid],plans=True);resolve(data,pid)
        codes,refs=references(data,pid)
        if (codes or refs) and not replacement:raise ValueError('预案仍被门店或补货预案使用，请选择替换预案')
        clearing=replacement==FOLLOW_DEFAULTS
        if clearing and codes:preserve_mapping(db,data)
        p=resolve(data,replacement) if replacement and not clearing else None
        before={s:data['stores'][s] for s in codes};after=copy.deepcopy(before)
        for r in after.values():
            if clearing:
                from store_defaults import fallback_preset
                r['preset']=fallback_preset();r['saved']=now()
            else:
                mapping=r['preset']['config']['category_profiles'];r['preset']=bound(p);r['preset']['config']['category_profiles']=mapping;r['saved']=now()
        write_stores(db,before,after,'删除参数预案并替换引用')
        for old in data['plans']:
            if not any(plan['id']==old['id'] for plan,_ in refs):continue
            new=copy.deepcopy(old)
            for item in new['stores']:
                if item.get('preset_id')==pid:item['preset_id']=None if clearing else replacement
            new['revision']+=1;new['updated']=now()
            db.execute('UPDATE replenishment_plans SET payload=? WHERE id=?',(dumps(new),new['id']))
            Repository.event(db,'替换已删除参数预案',old,new)
        from plan_parameters import verify_references,validate_sources
        verify_references(db,codes)
        changed=read(db)
        for revised in changed['plans']:
            if any(plan['id']==revised['id'] for plan,_ in refs) and any(i.get('plan_override') for i in revised['stores']):
                validate_sources(changed,revised,changed['mapping'])
        # Versions remain available to old snapshots/history, absent from choices.
        db.execute('UPDATE presets SET archived=1 WHERE id=?',(pid,))


def freeze(plan,repo,*,data=None):
    if plan.get('parameter_mode')!=MODE:return copy.deepcopy(plan)
    if '_resolved_presets' in plan:return copy.deepcopy(plan)
    data=snapshot(repo) if data is None else data;p=copy.deepcopy(plan);resolved={}
    from plan_parameters import effective,KEY
    for item in p['stores']:
        s=item['code'];pid=item.get('preset_id')
        value=effective(data,item)
        value['parameter_source']={'kind':'补货预案指定' if pid else '自动填写' if value.get('implicit_default') or s not in data['stores'] else '门店默认','plan_name':plan['name'],'store':s,
                                   'preset_id':value['id'],'preset_name':value['name'],'preset_version':value['version']}
        if item.get(KEY):
            value['parameter_source'][KEY]=copy.deepcopy(item[KEY])
            p['_plan_mapping']=copy.deepcopy(data['mapping'])
        resolved[s]=value
    p['_resolved_presets']=resolved
    return p
