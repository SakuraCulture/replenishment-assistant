"""Typed plan-local field changes. No controller or live platform dependencies."""
import copy
import math
from contextlib import closing
from pathlib import Path
import json

import parameter_maintenance as pm
import parameter_schema as schema
import store_parameter_import as spi
import parameter_presets as pp
from work_repository import dumps, loads, now, Conflict

KEY = 'plan_override'
INHERIT = '沿用门店'
COMMON = frozenset(schema.HELP) - set(spi.FIXED)


def paths(item):
    if KEY not in item:
        return {}
    raw = item[KEY]
    if (type(raw) != dict or set(raw) != {'schema', 'changes'} or type(raw['schema']) != int
            or raw['schema'] != 1 or type(raw['changes']) != list):
        raise ValueError('计划指定版本或格式不支持，请使用新版计划表')
    out = {}
    for change in raw['changes']:
        field = change.get('path') if type(change) == dict else None
        if type(field) != list or len(field) not in (2, 3) or type(field[1]) != str or not field[1].strip():
            raise ValueError('计划参数路径无效')
        kind, group, *tail = field
        key = tail[0] if tail else None
        valid = ((kind == 'parameters' and not tail and group in COMMON)
                 or (kind == 'warehouses' and type(key) == int and key in (0, 1))
                 or (kind == 'weight_profiles' and type(key) == str and key in spi.WEIGHTS)
                 or (kind == 'profile_parameters' and type(key) == str and key in schema.PROFILE_KEYS))
        if not valid:
            raise ValueError('计划不支持此字段 '+str(field))
        f = tuple(field)
        if f in out:
            raise ValueError('重复指定 '+pm.title(f))
        if change.get('op') == 'common' and kind == 'profile_parameters' and set(change) == {'path','op'}:
            out[f] = INHERIT
        elif change.get('op') == 'set' and set(change) == {'path','op','value'}:
            v = change['value']
            if type(v) not in (int,float) or not math.isfinite(v) or v < 0:
                raise ValueError(pm.title(f)+' 须填有限非负数')
            out[f] = v
        else:
            raise ValueError('设置方式无效 '+pm.title(f))
    return out


def set_fields(item, patch):
    fields = paths(item)
    for f, v in patch.items():
        if v is None:
            fields.pop(f, None)
        else:
            fields[f] = v
    item = copy.deepcopy(item)
    item.pop(KEY, None)
    if fields:
        item[KEY] = {'schema':1, 'changes':[
            dict(path=list(f), op='common') if v == INHERIT else dict(path=list(f), op='set', value=v)
            for f,v in sorted(fields.items())]}
        paths(item)
    return item


def who(item):
    return item['name']+' · '+item['code']


def describe(item):
    return '，'.join(pm.title(f)+' '+('沿用通用' if v == INHERIT else f'{v:g}') for f,v in paths(item).items())


def effective(data, item):
    code = item['code']
    pid = item.get('preset_id')
    try:
        preset = pp.resolve(data, pid) if pid else copy.deepcopy((data['stores'].get(code) or spi.base())['preset'])
        patch = paths(item)
        if patch:
            preset['config'] = apply_fields(preset['config'], patch)
        return preset
    except (KeyError,ValueError) as exc:
        raise ValueError(who(item)+' · '+str(exc)) from exc


def apply_fields(config, patch):
    allowed = set(pm.fields([config]) + pm.fields([config], 'common'))
    missing = patch.keys() - allowed
    if missing:
        raise ValueError('当前来源缺少仓或分类 · '+'、'.join(map(pm.title,sorted(missing))))
    return pm.patch(config, patch)


def validate_sources(data, plan, mapping=None):
    if plan.get('parameter_mode') != pp.MODE:
        return
    failures = []
    for item in plan['stores']:
        try:
            p = effective(data,item)
            if mapping is not None:
                pm.bind(p, mapping)
        except ValueError as e:
            failures.append(who(item)+' · '+str(e) if not str(e).startswith(who(item)) else str(e))
    if failures:
        raise ValueError('\n'.join(failures))


def verify_references(db, codes=(), presets=(), *, exclude=None):
    """Check changed bases before committing a replacement, including bound defaults."""
    data = pp.read(db)
    for plan in data['plans']:
        if plan['id']==exclude:continue
        for item in plan['stores']:
            if item.get(KEY) and (item.get('preset_id') in presets or
                    (not item.get('preset_id') and item['code'] in codes)):
                try:
                    pm.bind(effective(data,item),data['mapping'])
                except ValueError as e:
                    raise ValueError(plan['name']+' · '+str(e)) from e


def default_edits(data, updates):
    before, after = {}, {}
    for code, changes in updates.items():
        current = data['stores'].get(code)
        row = copy.deepcopy(current or spi.base())
        try:
            candidate = apply_fields(row['preset']['config'],changes)
            if current and row['preset']['config'] == candidate and not row['preset'].get('implicit_default'):
                continue
            row['preset']['config'] = candidate
            row['preset'].pop('implicit_default',None)
            row = pp.detach_if_changed(row)
            pm.bind(row['preset'],data['mapping'])
        except ValueError as e:
            raise ValueError(code+' · 长期默认 · '+str(e)) from e
        before[code], after[code] = current, row
    return before, after


def projection(data, codes, name, plan_id, ids):
    codes = set(codes)
    return dumps({
        'mapping':(data['mapping']['current'],data['mapping']['mapping'],data['mapping']['conflict']),
        'plans':sorted((p['id'],p) for p in data['plans'] if p['id']==plan_id or p['name']==name
            or any(s['code'] in codes for s in p['stores'])),
        'stores':{c:data['stores'].get(c) for c in sorted(codes)},
        'sources':[p for p in data['presets'] if p['id'] in ids]})


def check_inputs(original, data, value, previous):
    entries = value['stores']+(previous or {}).get('stores',[])
    args = ({s['code'] for s in entries},value['name'],(previous or {}).get('id'),{s.get('preset_id') for s in entries})
    if projection(original,*args) != projection(data,*args):
        raise Conflict('计划、门店默认、公共方案、引用或分类映射已更新。已保留输入，请核对新差异。')


def preview(data, value, changes):
    codes={s['code'] for s in value['stores']}
    if not changes.keys() <= codes:
        raise ValueError('长期调整包含计划外门店')
    before,after=default_edits(data,changes)
    merged={**data,'stores':{**data['stores'],**after}}
    validate_sources(merged,value,data['mapping'])
    return merged, before, after


def receipt(db, op):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='plan_save_receipts' AND type='table'").fetchone():
        return
    row=db.execute('SELECT payload FROM plan_save_receipts WHERE operation=?',(op,)).fetchone()
    return loads(row[0]) if row else None


def marker(path,op):
    return Path(path).parent/'plan-pending'/(op+'.json')


def pending(repo):
    """Reconcile the write/paint gap by operation number, never by resubmitting."""
    result=[]
    for file in marker(repo.path,'').parent.glob('*.json'):
        if not file.stem.isalnum():continue
        item=recover(repo,file.stem)
        text='未提交，请核对原计划后再操作'
        if item:
            p=item['result']
            text=f"{p['name']} 已保存 V{p['revision']:03d} · 长期默认 {len(item['defaults'])} 家"
        result.append((file.stem,text))
    return result


def recover(repo, op):
    with closing(repo.connect()) as db:
        return receipt(db, op)


def register(db, op, value, before, after, fingerprint):
    db.execute('CREATE TABLE IF NOT EXISTS plan_save_receipts(operation TEXT PRIMARY KEY,payload TEXT NOT NULL)')
    payload={'result':value, 'fingerprint':fingerprint,'at':now(), 'defaults':list(after)}
    db.execute('INSERT INTO plan_save_receipts VALUES(?,?)',(op,dumps(payload)))


def schedules(path, pid):
    from configuration_data import schedule_links
    return sorted(schedule_links(path).get(pid, ())) if pid else []


def show_value(config,f):
    try:
        value=pm.value(config,f)
        if f[0]=='profile_parameters' and value==INHERIT:
            return f"{config['parameters'][f[-1]]:g}（沿用通用）"
        return f'{value:g}' if isinstance(value,(int,float)) else str(value)
    except KeyError:return '未配置'


def source(data,item):
    pid=item.get('preset_id')
    if not pid:return '跟随门店默认'
    p=pp.resolve(data,pid)
    return p['name']+f" V{p['version']}" if pid!='standard' else '原有固定配置'


def differences(data, old, new, updates, links=()):
    """A single review for preview, member changes, conversion and commit."""
    rows=[]
    after,_,defaults=preview(data,new,updates)
    before={s['code']:(i,s) for i,s in enumerate((old or {}).get('stores',[]),1)}
    codes={s['code'] for s in new['stores']}
    for k,title in [('name','名称'),('note','备注')]:
        if (old or {}).get(k,'')!=new.get(k,''):
            rows.append(['计划','—',title,(old or {}).get(k) or '—',new.get(k) or '—','本计划'])
    for s,(idx,item) in before.items():
        if s not in codes:rows.append(['成员及顺序',who(item),'移出',str(idx),'—',describe(item) or '移出名单'])
    legacy=old and old.get('parameter_mode')!=pp.MODE
    for i,item in enumerate(new['stores'],1):
        s=item['code']
        pos,previous=before.get(s,(None,None))
        label=who(item)
        if pos!=i:rows.append(['成员及顺序',label,'调整顺序' if pos else '加入',str(pos or '—'),str(i),source(after,item)])
        if previous==item and not legacy and s not in defaults:continue
        prior=previous or {'name':item['name'],'code':s}
        prior_config=None
        try:
            original=effective(data,prior)['config']
            prior_config=pm.plan_config(old,original) if legacy else original
            origin='旧版勾选参数' if legacy else source(data,prior)
        except ValueError:
            origin='原来源已失效'
        current=effective(after,item)['config']
        if legacy or prior.get('preset_id')!=item.get('preset_id') or prior_config is None:
            rows.append(['参数来源',label,'基础方案',origin,source(after,item),
                         f'保留 {len(paths(item))} 项指定' if paths(item) else '后续采用取新来源'])
        old_fields,new_fields=paths(prior),paths(item)
        configs=[c for c in (prior_config,current) if c is not None]
        for f in pm.fields(configs)+pm.fields(configs,'common'):
            a=show_value(prior_config,f) if prior_config is not None else '待核'
            b=show_value(current,f)
            if a==b and old_fields.get(f)==new_fields.get(f):continue
            reason=('恢复跟随来源' if f in old_fields else '随基础来源')
            if f in new_fields:
                reason='沿用通用值' if new_fields[f]==INHERIT else ('当前数值不变，以后固定为 '+b if a==b else '本计划指定')
            rows.append(['计划字段',label,pm.title(f),a,b,reason])
        if prior_config and current.get('exception')!=prior_config.get('exception'):
            rows.append(['参数来源',label,'一箱例外',str(prior_config.get('exception')),str(current.get('exception')),'整套方案'])
        if s in defaults:
            base=(data['stores'].get(s) or spi.base())['preset']
            future=defaults[s]['preset']
            others='、'.join(p['name'] for p in data['plans'] if p['id']!=new.get('id') and
                p.get('parameter_mode')==pp.MODE and any(t['code']==s and not t.get('preset_id') for t in p['stores']))
            binding='解除原绑定' if base.get('default_binding') and not future.get('default_binding') else '保留原绑定状态'
            for f in updates[s]:
                rows.append(['长期默认',label,pm.title(f),show_value(base['config'],f),show_value(future['config'],f),
                             binding+' · 其他跟随计划 '+(others or '无')])
    if rows:
        for link in links:rows.append(['定时引用',link,'已冻结任务不变','保持原安排','新作业再取值','名单变化须重新核对'])
    return rows


def commit(path, value, previous, data, updates, op, links, progress=lambda _:None, cancel=None):
    from replenishment_plans import Repository
    from aoxiang_directory import atomic_json
    if not op.isalnum():raise ValueError('保存操作编号无效')
    file=marker(path,op)
    file.parent.mkdir(parents=True,exist_ok=True)
    atomic_json(file,{'operation':op,'at':now()})
    ctx=dict(snapshot=data, updates=updates, operation=op, links=links)
    return Repository(path).save_batch([(value,previous)],review=ctx,progress=progress,cancel=cancel)[0]
