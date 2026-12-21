"""Reusable ordered store lists and owned parameter values, independent of jobs."""
import copy,json,sqlite3,uuid
from contextlib import closing
import parameter_schema as schema
import system_standard,restock_policy
from work_repository import Conflict,now,dumps
from workbench_writer import transaction

def complete(config):
    # Existing schema already requires all common fields; only explicitly optional
    # policy keys are expanded here. Never convert numeric values implicitly.
    value=copy.deepcopy(schema.validate(config))
    for wh,cycle in system_standard.standard()['warehouses'].items():value['warehouses'].setdefault(wh,cycle)
    value[restock_policy.KEY]=restock_policy.values(value)
    return value

def validate(value):
    from purchase_io import code
    if not isinstance(value,dict) or not str(value.get('name','')).strip():raise ValueError('请填写计划名称')
    if not value.get('stores'):raise ValueError('请至少选择一家门店')
    seen=set()
    for item in value['stores']:
        code(item['code'])
        if item['code'] in seen:raise ValueError('计划门店重复：'+item['code'])
        if not isinstance(item.get('name'),str) or not item['name'].strip():raise ValueError('计划门店名称不能为空')
        seen.add(item['code'])
        if 'plan_override' in item:
            from plan_parameters import paths
            if value.get('parameter_mode')!='per_store_presets':
                raise ValueError('旧模式须先核对并转为逐店计划')
            try:paths(item)
            except ValueError as exc:raise ValueError(item['code']+' · '+str(exc)) from exc
        if value.get('parameter_mode')=='per_store_presets' and item.get('preset_id') is not None and (not isinstance(item['preset_id'],str) or not item['preset_id']):raise ValueError('参数预案选择无效')
    if value.get('parameter_mode') not in (None,'per_store_presets'):raise ValueError('不支持的预案参数模式')
    schema.validate(value['config'])
    if 'parameter_fields' in value:
        import parameter_maintenance as pm
        allowed=set(pm.fields([value['config']])+pm.fields([value['config']],'common'))
        chosen=[tuple(f) for f in value['parameter_fields']]
        if len(chosen)!=len(set(chosen)) or set(chosen)-allowed:raise ValueError('预案包含不支持的参数范围')
    return value

class Repository:
    def __init__(self,path):self.path=path
    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replenishment_plans'").fetchone():return []
            return [validate(json.loads(row[0])) for row in db.execute('SELECT payload FROM replenishment_plans ORDER BY created,id')]
    def save(self,value,expected=None,*,progress=None,cancel=None):
        return self.save_batch([(value, expected)], progress=progress, cancel=cancel)[0]
    def save_batch(self, edits, *, expected_snapshot=None, progress=None, cancel=None, review=None):
        """Save reviewed plans and their audit events together."""
        from storage_chunks import backup_before_write
        from parameter_presets import MODE, check, read, resolve
        import plan_parameters as local
        from parameter_presets import write_stores
        if review:
            import hashlib
            if len(edits)!=1:raise ValueError('一份核对依据只能保存一份计划')
            fingerprint=hashlib.sha256(dumps([edits,{c:local.set_fields({},v) for c,v in review['updates'].items()}]).encode()).hexdigest()
        stamp = now()
        prepared = []
        for value, expected in edits:
            value = copy.deepcopy(value)
            value['config'] = complete(value['config'])
            validate(value)
            value.pop('_resolved_presets', None)
            value.pop('_plan_mapping', None)
            for item in value['stores']:
                if local.KEY in item:
                    item.update(local.set_fields(item,{}))
                    if not local.paths(item):item.pop(local.KEY,None)
            value = json.loads(dumps(value))  # Same JSON containers as subsequent reloads.
            value.update(id=expected['id'] if expected else uuid.uuid4().hex,
                         revision=expected['revision']+1 if expected else 1,
                         updated=stamp, created=expected['created'] if expected else stamp,
                         standard_version=system_standard.VERSION)
            prepared.append((value, expected))
        if not prepared:
            return []
        backup_before_write(self.path,cancel=cancel)
        # A concurrent reader may block COMMIT. Wait on the same transaction
        # so a new plan ID and its audit entry can never be replayed separately.
        with transaction(self.path,cancel,operation='replenishment_plan.save',progress=progress) as db:
            self.schema(db)
            if review:
                receipt=local.receipt(db,review['operation'])
                if receipt:
                    if fingerprint!=receipt['fingerprint']:raise Conflict('操作号已使用，请核对原保存记录')
                    return [receipt['result']]
            data = read(db) if review or expected_snapshot is not None or any(v.get('parameter_mode') == MODE for v, _ in prepared) else None
            check(data, expected_snapshot)
            if review:
                value,expected=prepared[0]
                local.check_inputs(review['snapshot'],data,value,expected)
                if review['links']!=local.schedules(self.path,(expected or {}).get('id')):
                    raise Conflict('定时引用已变化，请重新核对')
                if any(p['name']==value['name'] and p['id']!=value['id'] for p in data['plans']):
                    raise Conflict('计划名称已使用，请检查上次保存结果或更换名称')
                merged,before,after=local.preview(data,value,review['updates'])
                if after:
                    for record in after.values():record['saved']=stamp
                    write_stores(db,before,after,'补货计划联写已确认字段 · '+review['operation'])
                    local.verify_references(db,after,exclude=value['id'])
                    data=merged
            for value, expected in prepared:
                if value.get('parameter_mode') == MODE:
                    if any(local.KEY in item for item in value['stores']):
                        local.validate_sources(data,value,data['mapping'])
                    for item in value['stores']:
                        if item.get('preset_id'):
                            resolve(data, item['preset_id'])
                if expected is not None:
                    self.check(db, expected)
            for idx,(value,expected) in enumerate(prepared):
                if review and expected and all(value.get(k)==expected.get(k) for k in set(value)|set(expected)
                                              if k not in ('revision','updated','standard_version')):
                    prepared[idx]=(expected,expected)
                    local.register(db,review['operation'],expected,before,after,fingerprint)
                    continue
                db.execute('INSERT INTO replenishment_plans VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                           (value['id'], value['created'], dumps(value)))
                self.event(db, '保存' if expected_snapshot is None else '批量导入', expected, value)
                if review:
                    local.register(db,review['operation'],value,before,after,fingerprint)
        return [value for value, _ in prepared]
    def delete(self,expected,*,progress=None,cancel=None):
        from storage_chunks import backup_before_write
        backup_before_write(self.path,cancel=cancel)
        with transaction(self.path,cancel,operation='replenishment_plan.delete',progress=progress) as db:
            self.schema(db);self.check(db,expected)
            db.execute('DELETE FROM replenishment_plans WHERE id=?',(expected['id'],));self.event(db,'删除',expected,None)
    @staticmethod
    def schema(db):
        db.execute('CREATE TABLE IF NOT EXISTS replenishment_plans(id TEXT PRIMARY KEY,created TEXT NOT NULL,payload TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS replenishment_plan_events(id INTEGER PRIMARY KEY,at TEXT,action TEXT,before_value TEXT,after_value TEXT)')
    @staticmethod
    def check(db,expected):
        r=db.execute('SELECT payload FROM replenishment_plans WHERE id=?',(expected['id'],)).fetchone()
        if not r or json.loads(r[0])!=expected:raise Conflict('计划已被其他窗口更新或删除，请刷新后重新核对')
    @staticmethod
    def event(db,action,before,after):db.execute('INSERT INTO replenishment_plan_events(at,action,before_value,after_value) VALUES(?,?,?,?)',(now(),action,dumps(before),dumps(after)))

def preset(plan):
    validate(plan)
    return {'id':'plan:'+plan['id'],'name':plan['name'],'version':plan['revision'],'builtin':False,
            'config':copy.deepcopy(plan['config']),'base_config':copy.deepcopy(plan['config']),
            'plan_source':{k:copy.deepcopy(plan[k]) for k in ('id','name','revision','updated','standard_version')}}

def ordered(stores,plan):
    return {s:stores[s] for s in dict.fromkeys([*(i['code'] for i in plan['stores']),*stores]) if s in stores}

def available(host):
    from aoxiang_directory import load_for_settings
    data=load_for_settings(host.work_repository.path.parent)
    stores={i['code']:i['name'] for i in (data or {}).get('items',[])}
    stores.update({s:r.get('name') or s for s,r in host.work_repository.stores().items()})
    stores.update((host.loaded or {}).get('stores',{}));return stores

def apply(host,plan):
    """Explicit adoption only. Routes and budgets survive; no file fetching."""
    validate(plan)
    from parameter_presets import freeze
    plan=freeze(plan,host.work_repository)
    import parameter_maintenance as pm
    mapping=plan.get('_plan_mapping') or pm.mapping_snapshot(host.work_repository.path)
    if mapping['conflict']:raise ValueError('请先核对并保存全局分类映射，再采用预案')
    for s in host.store_widgets:
        if s in {i['code'] for i in plan['stores']}:
            from workbench_actions import plan_record
            plan_record(plan,{'preset':{**host.preset_for(s),'config':host.config_for(s)},'ui':{}},mapping,s)
    host.active_plan=copy.deepcopy(plan)
    if host.loaded:
        old={s:host.current_parameter_record(s) for s in host.store_widgets}
        host.loaded={**host.loaded,'stores':ordered(host.loaded['stores'],plan)}
        host._hydrating=True
        try:
            host.populate_stores();host.initializing=True
            for s,record in old.items():
                host.store_presets[s]=record['preset'];host.overrides[s]=copy.deepcopy(record['preset']['config']['warehouses']);host.set_store_ui(s,record['ui'])
            install(host,set(old),replace=True)
        finally:host.initializing=False;host._hydrating=False
        host.invalidate([i['code'] for i in plan['stores'] if i['code'] in old]);host.selection_changed()
    refresh(host);host.touch()

def install(host,previous,replace=False):
    plan=getattr(host,'active_plan',None)
    if not plan:return
    import parameter_maintenance as pm
    mapping=plan.get('_plan_mapping') or pm.mapping_snapshot(host.work_repository.path)
    if mapping['conflict']:host._mapping_error='请先在全局分类映射核对旧门店差异';return
    codes={i['code'] for i in plan['stores']}
    prepared={}
    try:
        for s in host.store_widgets:
            if s in codes and (replace or s not in previous):
                from workbench_actions import plan_record
                prepared[s]=plan_record(plan,{'preset':{**host.preset_for(s),'config':host.config_for(s)},'ui':{}},mapping,s)['preset']
    except ValueError as exc:host._mapping_error='预案参数待核对：'+str(exc);return
    for s in host.store_widgets:
        if s in codes and (replace or s not in previous):
            p=prepared[s]
            host.store_presets[s]=p;host.overrides[s]=copy.deepcopy(p['config']['warehouses'])
            host._store_parameter_origins.pop(s,None)
        if replace or s not in previous:host.store_widgets[s]['check'].setChecked(s in codes and not host.loaded['blocked'].get(s))
        host.refresh_parameter_label(s)

def refresh(host):
    if not hasattr(host,'plan_note'):return
    plan=getattr(host,'active_plan',None)
    if not plan:host.plan_note.setText('未采用补货计划；可直接导入本次文件。');return
    confirmed = (getattr(host, 'loaded', None) or {}).get('stores', {})
    missing=[i['name'] for i in plan['stores'] if i['code'] not in confirmed]
    saved=host.work_repository.stores();unset=[i['name'] for i in plan['stores'] if not (host.store_ui(i['code']) if i['code'] in host.store_widgets else saved.get(i['code'],{}).get('ui',{})).get('primary')]
    cycle='；'.join(w+f' 备货{v[0]:g}天/到货{v[1]:g}天' for w,v in plan['config']['warehouses'].items())
    if 'parameter_fields' in plan:cycle=f"采用 {len(plan['parameter_fields'])} 项勾选参数；其他保留各店原值"
    if plan.get('parameter_mode')=='per_store_presets':cycle='各店采用独立参数预案；本次已冻结，调整需重新采用'
    names='、'.join(i['name'] for i in plan['stores'][:6])+(' 等'+str(len(plan['stores']))+'店（悬停看完整顺序）' if len(plan['stores'])>6 else '')
    host.plan_note.setToolTip('\n'.join(f"{n+1}. {i['name']} · {i['code']}" for n,i in enumerate(plan['stores'])))
    host.plan_note.setText(f"计划：{plan['name']} · {len(plan['stores'])} 店 · {cycle}\n"+names+'\n'+
        ('缺少补货文件：'+'、'.join(missing) if missing else '原作业快照齐全，当前输入待检查' if host.input_dirty else '计划门店资料齐全')+('；供货关系待设：'+'、'.join(unset) if unset else ''))

def persist(path,value,expected=None,progress=lambda _:None,cancel=None):
    from runtime_support import checkpoint
    checkpoint(cancel);progress('备份并保存补货计划…')
    return Repository(path).save(value,expected,progress=progress,cancel=cancel)

def remove(path,value,progress=lambda _:None,cancel=None):
    from runtime_support import checkpoint
    checkpoint(cancel);progress('备份并删除所选计划，保留历史快照…')
    Repository(path).delete(value,progress=progress,cancel=cancel)
