"""Named, effective-dated store/SKU membership. One resolved interval feeds the legacy engine."""
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import product_strategies as rules
from product_strategy_identity import row_units, unit_names
from preissue import decimal, scalar
from runtime_support import checkpoint
from work_repository import Conflict, dumps, now
from workbench_writer import transaction

import pack_limits as pack
LOW,HIGH=SIDES=('minimum','maximum')
NEW,JOIN,REVISE,EDIT,FOLLOW,REMOVE,SEASON,END=OPS=(
    '新建常态','加入或转移','统一修订','独立调整','恢复跟随','移出常态','临时替代','提前结束临时')
FIXED,BOX,OFFSET='件','箱','触发预留'
DEFAULT='按日常模型'
LEGACY='沿用原规则'
STOP='本次涉及解除停补，请单独确认'
SCHEMA='''CREATE TABLE IF NOT EXISTS holding_actions(
    id TEXT PRIMARY KEY, stamp TEXT NOT NULL, digest TEXT NOT NULL, receipt TEXT NOT NULL)'''


def quantity(raw,unit=FIXED,extra=0):
    if unit not in (FIXED,BOX,OFFSET):
        raise ValueError('请选择库存单位或出库箱规')
    value=decimal(raw,'经营目标')
    offset=decimal(extra,'提前触发量')
    if not 0<=value<=2**53-1 or not 0<=offset<=2**53-1:
        raise ValueError('目标数量超出非负精确范围')
    if unit!=FIXED and value!=int(value):
        raise ValueError('按箱数量须为整数')
    if unit==OFFSET and (offset!=int(offset) or value!=1):
        raise ValueError('提前补须为整数触发量并预留一箱')
    if unit!=OFFSET and offset:
        raise ValueError('额外预留数量无效')
    return [scalar(value),unit,scalar(offset)]


def preset(mode,low='',high='',lu=FIXED,hu=FIXED):
    if mode=='售罄再补':
        return {LOW:quantity(1),HIGH:quantity(1,BOX)}
    if mode=='提前补一箱':
        limit=quantity(1,OFFSET,low)
        return {LOW:quantity(limit[2]+1),HIGH:limit}
    if mode=='保持一至两箱':
        return {LOW:quantity(1,BOX),HIGH:quantity(2,BOX)}
    if mode=='停止新增':
        return {LOW:None,HIGH:quantity(0)}
    patch={}
    for side,x,u in ((LOW,low,lu),(HIGH,high,hu)):
        if str(x).strip():
            patch[side]=None if x=='清除' else quantity(x,FIXED if mode=='严格件数' else u)
    return patch


def display(value):
    if not value:return '未设'
    n,u,x=value
    return f'{x}件＋1箱' if u==OFFSET else f'{n}{u}'


def convert(value,step):
    if value is None:return None
    n,u,x=quantity(*value)
    if u==FIXED:return n
    if step is None or decimal(step)<=0:raise ValueError('有效出库箱规待核')
    step=decimal(step)
    if u==OFFSET and (step!=int(step) or step<x+1):
        raise ValueError('本批步长不满足提前补一箱的整数触发条件，请复核区间')
    amount=step*n+x
    if amount>2**53-1:raise ValueError('折算数量超过可精确记录范围')
    return scalar(amount)


def current(plan,day):
    found=[x for x in plan.get('events',()) if x['start']<=day<=x['end']]
    if len(found)>1:raise ValueError('临时安排相交，请在按策略管理中核对')
    return found[0] if found else None


def execution_mode(plan,day):
    event=current(plan,day)
    if event and HIGH in event['terms']:
        return pack.mode(event.get('upper_mode'))
    if HIGH in plan['own']:
        return pack.mode(plan.get('own_mode'))
    return pack.mode(plan.get('base_mode'))


def target(plan,day,step):
    event=current(plan,day)
    source={}
    values={}
    for side in SIDES:
        v=plan['base'].get(side)
        origin=plan['label']
        if side in plan['own']:
            v=plan['own'][side]
            origin='独立调整'
        if event and side in event['terms']:
            v=event['terms'][side]
            origin=event['label']
        values[side]=convert(v,step)
        source[side]=origin+' · '+display(v)
    if not rules.has_bounds(values):
        raise ValueError('两侧均未指定，请明确移出或保留一侧')
    if rules.conflicted(values[LOW],values[HIGH]):
        raise ValueError(f"下限 {values[LOW]} 大于上限 {values[HIGH]}，请调整两侧或排除该组")
    if event and not event.get('release'):
        normal=plan['own'].get(HIGH,plan['base'].get(HIGH))
        if convert(normal,step)==0 and values[HIGH]!=0:raise ValueError(STOP)
    return dict(values,upper_mode=execution_mode(plan,day),origins=source,executing=event['label'] if event else plan['label'],
                temporary=event and [event['start'],event['end']])


def project(entry,day,step):
    plan=entry.get('managed')
    if not plan:return entry
    return dict(entry,**target(plan,day,step))


def trace(entry):
    plan=entry.get('managed')
    if not plan:return LEGACY
    origins=entry.get('origins',{})
    return (f"常态 {plan['label']} V{plan['version']} · 执行 {entry.get('executing',plan['label'])}"
            f" · {entry.get('upper_mode',pack.STRICT)} · 下限 {origins.get(LOW,'待核')} · 上限 {origins.get(HIGH,'待核')}"
            f" · {entry.get('supply','待核')} 出库 {entry.get('pack_step','待核')}")


def resolve_batch(result,frozen):
    """Operate on a private per-calculation copy. Never re-resolve a historical order."""
    active={k:v for k,v in frozen['items'].items() if any(p.get('managed') for p in v)}
    if not active:return
    found=defaultdict(list)
    for row in result['rows']:
        if row['E'] in active:found[row['E']].append(row)
    for sku,entries in active.items():
        if sku not in found:continue
        rows=found[sku]
        entry=entries[0]
        validated=False
        terms_issue=''
        try:
            if entry.get('merchant') and frozen.get('merchant')!=entry['merchant']:
                raise ValueError('企业身份不符，请核对原策略')
            if len(entries)!=1:raise ValueError('存在多条生效归属')
            units=unit_names([entry.get('unit')])
            steps=set()
            evidence=[]
            for row in rows:
                units.update(row_units(row))
                meta=row.get('_meta') or {}
                wh=row.get('AU')
                if (row.get('_source')!='资料匹配' or not wh or
                        (meta.get('routing') or {}).get('assigned')!=wh or not meta.get('product_revision')):
                    raise ValueError('当批供货仓、来源或版本待核')
                step=decimal(row.get('BD'),'实际出库量')
                if 'O' in row:
                    from quantity_contract import default_outbound_step
                    if decimal(default_outbound_step(row['O']))!=step:
                        raise ValueError('当批出库原值与有效步长不一致')
                if step<=0:raise ValueError('出库步长待核')
                steps.add(step)
                evidence.append([wh,meta['product_revision'],scalar(step)])
            if len(units)>1:raise ValueError('库存单位与策略不符')
            plan=entry['managed']
            event=current(plan,frozen['day'])
            terms={**plan['base'],**plan['own'],**(event['terms'] if event else {})}
            dynamic=any(t and t[1]!=FIXED for t in terms.values())
            if len(steps)>1 and dynamic:raise ValueError('同一店品有多种出库量，按箱换算待核')
            step=min(steps)
            validated=not result.get('product_holding_identity',{}).get(sku)
            resolved=project(entry,frozen['day'],step)
            resolved.update(supply='、'.join(dict.fromkeys(r[0] for r in evidence)),
                            route_evidence=evidence,pack_step=scalar(step) if len(steps)==1 else '分仓',
                            step_changed=entry.get('pack_step')!=scalar(step))
        except (ValueError,TypeError,ArithmeticError) as exc:
            # A zero execution guard for an unresolved managed interval must never
            # be reported as a business stop or written back to the live policy.
            issue='经营目标待核 · '+str(exc)
            resolved=dict(entry,minimum=None,maximum=0,resolution_issue=issue,executing='待核')
            if validated:terms_issue=issue
            result.setdefault('product_holding_identity',{}).setdefault(sku,issue)
        frozen['items'][sku]=[resolved]
        for row in rows:
            row['_strategy_origin']=dict(group=resolved['managed']['label'],gid=resolved['managed']['gid'],
                executing=resolved.get('executing','待核'),text=resolved.get('resolution_issue') or trace(resolved),
                id=resolved['id'],revision=resolved['revision'],terms_issue=terms_issue)


def groups(records,day):
    out={}
    for p in records:
        g=p.get('managed')
        if not g or rules.status(p,day)!='生效中':continue
        master={k:g[k] for k in ('gid','label','version','base')}
        master['base_mode']=pack.mode(g.get('base_mode'))
        main=out.setdefault(g['gid'],dict(master,members=set()))
        if any(main[k]!=v for k,v in master.items()):
            raise Conflict('同一常态策略存在多个有效版本，请核对来源')
        main['members'].add((p['store'],p['sku']))
    return out


def bounds(plan,day,step):
    t=target(plan,day,step)
    return t[LOW],t[HIGH]


def previous_bounds(record,day,step,row,*,normal=False):
    """A changed pack can invalidate the OLD target. Never borrow its valuation.
    A human correction must still honour a stop and pass every NEW interval.
    """
    plan=record['managed']
    if normal:plan=dict(plan,events=[])
    try:
        return bounds(plan,day,step)
    except ValueError as exc:
        recorded=record.get('pack_step')
        if recorded is None or decimal(recorded)==decimal(step):raise
        previous=bounds(plan,day,recorded)
        row['old_issue']=f"原出库 {recorded} 改为 {step}，原区间无法沿用 · {exc}"
        return None,0 if previous[1]==0 else None


def member(old, group, args, day, step):
    op=args['op']
    patch=args.get('terms',{})
    if set(patch)-set(SIDES):raise ValueError('未知目标字段')
    plan=deepcopy(old)
    prior=execution_mode(dict(old,events=[]),day) if old else pack.STRICT
    requested=args.get('upper_mode')
    if requested:pack.mode(requested)
    if op in (NEW,JOIN):
        if not old or old['gid']!=group['gid']:
            if old and 'keep' not in args:raise ValueError('请确认转移时保留或移除独立值')
            inherited=plan.get('own_mode',pack.STRICT) if plan and args.get('keep') else pack.STRICT
            plan=dict(group,own_mode=inherited,own=plan['own'] if plan and args.get('keep') else {},
                      events=plan['events'] if plan else [],joined=day,join_reason=args['reason'])
    elif not old:raise ValueError('请先确认常态归属')
    elif op==REVISE:
        if plan['gid']!=group['gid']:raise ValueError('不属于本次统一修订范围')
        plan.update(group)
        for side in args.get('reset',()):
            plan['own'].pop(side,None)
    elif op==EDIT:
        if not patch and not args.get('reset'):raise ValueError('请选择独立调整的字段')
        for side in args.get('reset',()):plan['own'].pop(side,None)
        if HIGH in patch:plan['own_mode']=requested or prior
        plan['own'].update(patch)
    elif op==FOLLOW:
        for side in args['reset']:plan['own'].pop(side,None)
    elif op==SEASON:
        label=args.get('label','').strip()
        if not label or len(label)>80:raise ValueError('请填写临时名称，最多80字')
        start,end=rules.end_date(args.get('start')),rules.end_date(args.get('end'))
        if not start or not end or not day<=start<=end or not rules.after_end(end):
            raise ValueError('临时起止须完整，开始不得早于今天，结束不得早于开始')
        if not patch:raise ValueError('临时至少替代一侧，请填写数量或选择经营方式')
        for event in plan['events']:
            if event['start']<=end and event['end']>=start:
                raise ValueError(f"期间交叉 · {event['label']} {event['start']} 至 {event['end']}，请拆期或排除")
        if set(patch)&set(plan['own']) and not args.get('replace_own'):
            raise ValueError('涉及独立值，请明确确认临时替代，或排除本组')
        stopped=convert(plan['own'].get(HIGH,plan['base'].get(HIGH)),step)==0
        plan['events'].append(dict(id=args['event_id'],label=label,start=start,end=end,terms=patch,upper_mode=requested or prior,
                reason=args['reason'],release=bool(stopped and args.get('release')),
                replace_own=bool(args.get('replace_own'))))
        plan['events'].sort(key=lambda e:e['start'])
    elif op==END:
        active=[x for x in plan['events'] if x['id']==args.get('event_id') and x['end']>=day]
        if len(active)!=1:raise ValueError('不在该临时安排的未结束名单内')
        plan['events'].remove(active[0])
    elif op==REMOVE:
        if any(x['end']>=day for x in plan['events']):raise ValueError('仍有临时安排，请先确认提前结束')
        return None
    else:raise ValueError('未知策略操作')
    if plan:
        if HIGH in args.get('specific',{}):plan['own_mode']=requested or prior
        plan['own'].update(args.get('specific',{}))
        if HIGH not in plan['own']:plan.pop('own_mode',None)
        target(dict(plan,events=[]),day,step)
        for e in plan['events']:
            if e['end']>=day:target(plan,max(day,e['start']),step)
    return plan


def patch_values(plan,day):
    return [*{**plan['base'],**plan['own']}.values(),*(v for e in plan['events'] if e['end']>=day for v in e['terms'].values())]


def stamp(v):
    import json
    return sha256(json.dumps(v,sort_keys=True,ensure_ascii=False,default=str,allow_nan=False).encode()).hexdigest()


def master(owners,args,pairs):
    op=args['op']
    gid=args.get('gid','')
    name=args.get('label','').strip()
    if op==NEW:
        if not any(args.get('terms',{}).values()):raise ValueError('新常态须至少设置一侧持有量')
        if not name or len(name)>80:raise ValueError('请填写新常态名称，最多80字')
        if not gid or gid in owners:raise Conflict('新归属身份已被使用，请重新预览')
        upper=args['terms'].get(HIGH)
        default=pack.STRICT if upper and upper[1]!=FIXED or args.get('one_box') else pack.FLEX
        return dict(gid=gid,label=name,version=1,base=args['terms'],base_mode=pack.mode(args.get('upper_mode') or default))
    if op not in (REVISE,JOIN):return {}
    g=owners.get(gid)
    if not g:raise Conflict('未找到当前有效的目标策略')
    new={k:g[k] for k in ('gid','version','base','label')}
    new['base_mode']=pack.mode(g.get('base_mode'))
    if op==REVISE:
        if g['members']!=set(pairs):
            raise Conflict('统一修订须核对该常态的全体成员，请按策略查看并勾选全部，或改用独立调整')
        base={**g['base'],**args.get('terms',{})}
        if not any(base.values()):raise ValueError('请保留至少一侧常态约束')
        if len(name)>80:raise ValueError('策略名称最多80字')
        selected=pack.mode(args.get('upper_mode') or new['base_mode']) if HIGH in args.get('terms',{}) else new['base_mode']
        if selected!=new['base_mode'] or base!=new['base'] or name and name!=new['label']:
            new.update(base=base,base_mode=selected,label=name or g['label'],version=g['version']+1)
    return new


def proof(fact):
    return {key:fact.get(key) for key in ('wh','version','raw','step','unit','position','available','transit','price','issue')}


def preview(ledger,pairs,opts,facts,day,products,*,changes=None,cancel=None):
    from strategy_box import evaluate
    from strategy_stock import money, fixed
    args=deepcopy(opts)
    op=args['op']
    if op not in OPS:raise ValueError('请选择办理方式')
    if not args.get('reason','').strip() or len(args['reason'])>200:raise ValueError('请填写本次经营原因（最多200字）')
    if not pairs or len(set(pairs))!=len(pairs):raise ValueError('请核对勾选范围，店品不得重复')
    if op==NEW:args.setdefault('gid',uuid4().hex)
    if op==SEASON:args.setdefault('event_id',uuid4().hex)
    group=master(groups((v for rows in ledger.values() for v in rows),day),args,pairs)
    out={}
    for pos,pair in enumerate(pairs):
        if pos%256==0:checkpoint(cancel)
        s,k=pair
        records=ledger.get(pair,())
        active=[v for v in records if v['enabled'] and rules.has_bounds(v) and rules.status(v,day)=='生效中']
        f=facts.get(pair) or {}
        step=f.get('step')
        local={**args,**(changes or {}).get(pair,{})}
        old=active[0].get('managed') if len(active)==1 else None
        item=products.get(k) or {}
        row=out[pair]=dict(pair=pair,versions=rules.pair_version(records),source=[v['id'] for v in active],
                was=old['label'] if old else LEGACY if active else DEFAULT,
                proof=proof(f),op=op,problem='',product=item.get('name') or k,unit=item.get('unit',''),
                requested=local.get('terms',{}),old=rules.active_range(active,day),line=local.get('line'))
        try:
            if local.get('skip'):
                row.update(op='排除',problem='保留当前安排')
                continue
            if any(x.get('retirement') for x in records):
                raise ValueError('已有预约退出，请核对并取消预约后再变更归属')
            if any(x['enabled'] and x['start']>day and rules.has_bounds(x) for x in records):
                raise ValueError('有未来生效安排，请先核对日期交接')
            if f.get('issue') or not f.get('wh') or not step or not f.get('version'):
                raise ValueError(f.get('issue') or '缺当批可核供货仓和有效出库量')
            if item.get('issue') or not item or not item.get('unit') or len(unit_names(
                    [x.get('unit') for x in active]+[item['unit'],f.get('unit')]))>1:
                raise ValueError('商品身份或库存单位待核')
            if local.get('error'):raise ValueError(local['error'])
            if 'owner' in local and (not old or local['owner']!=[old['gid'],old['version']]):
                raise ValueError('清单所属策略或原版本不符，请重新导出')
            if local.get('expected') is not None and local['expected']!=stamp(row['versions']):
                raise Conflict('来源版本已变化，请重新导出')
            if old and active[0].get('merchant') and active[0]['merchant']!=args.get('merchant'):
                raise ValueError('原归属企业不符，请核实企业绑定')
            if old:
                row['old']=previous_bounds(active[0],day,step,row)
            elif active:
                if not local.get('migrate') and (op not in (NEW,JOIN) or not local.get('adopt')):
                    raise ValueError('沿用原规则，须明确确认接管现有范围')
                if any(v['end'] is not None for v in active):
                    raise ValueError('旧临时或有限期规则尚未结束，请先核对期间')
                if len(active)>1 and not local.get('overlap'):
                    raise ValueError('原规则重叠，请逐项核对并确认接管')
            if local.get('one_box'):
                if not row['old'][1] or row['old'][1]>=step:
                    raise ValueError('本组不属于正上限不足一箱')
                local['terms']={HIGH:quantity(step if local.get('fixed') else 1,FIXED if local.get('fixed') else BOX)}
                if old:
                    local['op']=EDIT
                    row['op']=EDIT
                elif not active:raise ValueError('没有原策略')
            row['old_mode']=execution_mode(old,day) if old else pack.source(active)[0]
            selected_group=group
            if local.get('migrate'):
                if not local.get('adopt'):raise ValueError('请先确认接管原严格件数上限')
                if f.get('denied'):raise ValueError('商品受限，请单独核对')
                if len(active)!=1 or not row['old'][1] or row['old_mode']==pack.FLEX:
                    raise ValueError('仅可切换唯一且有效的正严格上限')
                if old and any(x['end']>=day for x in old['events']):
                    raise ValueError('临时或未来安排请先单独核对')
                if old:
                    term=old['own'].get(HIGH,old['base'].get(HIGH))
                    if not term or term[1]!=FIXED:raise ValueError('按箱目标保留原单位，请单独核对')
                    local.update(op=EDIT,terms={HIGH:term},upper_mode=pack.FLEX)
                    row['op']='切换独立上限'
                else:
                    local.update(op=NEW,terms={},upper_mode=pack.FLEX)
                    selected_group=dict(gid=uuid4().hex,label=active[0]['name'],version=1,
                        base={side:quantity(q) if q is not None else None for side,q in zip(SIDES,row['old'])},
                        base_mode=pack.FLEX)
                    row['op']='接管旧规则并转兼容'
            plan=member(old,selected_group,local,day,step)
            if local.get('one_box') and not old:
                if row['old'][0] is not None:plan['own'][LOW]=quantity(row['old'][0])
                if local.get('fixed'):plan['own'].update(local['terms'])
            row['reason']=local.get('row_reason') or local['reason']
            if len(row['reason'])>200:raise ValueError('经营原因过长')
            if plan:
                tick=target(plan,day,step)
                as_of=local['start'] if op==SEASON else day
                intended=target(plan,as_of,step)
                if old and as_of!=day:row['old']=previous_bounds(active[0],as_of,step,row)
                new=intended[LOW],intended[HIGH]
                row['execution']=intended
                row['periods']=[dict(label=x['label'],start=x['start'],end=x['end'],
                                    values=bounds(plan,max(day,x['start']),step),restore=rules.after_end(x['end']),
                                    following=bounds(plan,rules.after_end(x['end']),step))
                                for x in plan['events'] if x['end']>=day]
                normal=bounds(dict(plan,events=[]),day,step)
                row.update(tick=tick,normal=normal)
                if any(x and x[1]==OFFSET for x in patch_values(plan,day)) and op not in (REMOVE,END) and (
                        step!=int(step) or f.get('position') is None or f['position']<0 or f['position']!=int(f['position'])):
                    raise ValueError('提前补需要可核的非负整数库存位置，请改用自定义试算')
            else:
                new=(None,None)
                normal=new
            was=previous_bounds(active[0],day,step,row,normal=True) if old else row['old']
            if (was[1]==0 and normal[1]!=0 or row['old'][1]==0 and new[1]!=0) and not local.get('release'):
                raise ValueError(STOP)
            if op in (NEW,JOIN) and active and (not old or old['gid']!=group['gid']):
                row['op']='转移' if old else '接管旧策略'
                if old and not local.get('adopt'):raise ValueError('已有常态归属，请明确确认转移')
            if plan==old:row['op']='无变化'
            price=fixed(f.get('price'))
            cap=money(fixed(new[1]),price)
            before=None if row.get('old_issue') else money(fixed(row['old'][1]),price)
            row.update(plan=plan,new=new,estimate=cap,prior_value=before,
                       delta=cap-before if cap is not None and before is not None else None,
                       pack_value=money(step,price),relax=(was[1]==0 and normal[1]!=0 or row['old'][1]==0 and new[1]!=0),
                       trial=evaluate(*new,step,f.get('position'),row.get('execution',{}).get('upper_mode')),
                       prior_trial=evaluate(*row['old'],step,f.get('position'),row['old_mode']))
        except (ValueError,TypeError,ArithmeticError) as exc:
            row.update(problem=str(exc))
    return dict(rows=out,day=day,args=args,group=group,uid=uuid4().hex)


def key(row):
    return stamp([row['versions'],row['proof'],row['op'],row.get('plan'),row.get('new'),row['product'],row['unit'],row.get('reason'),row.get('line')])


def pending(review):
    return {p:r for p,r in review['rows'].items() if not r['problem'] and r['op']!='无变化'}


def save(repo,review,facts,operator,progress=lambda _:None,cancel=None):
    """Compare-and-swap the complete confirmed domain in the existing local writer."""
    actor=operator.strip()
    if not actor or len(actor)>60:raise ValueError('经办人应为1至60字')
    day,uid=review['day'],review['uid']
    prior=(date.fromisoformat(day)-timedelta(days=1)).isoformat()
    take=pending(review)
    if not take:raise ValueError('没有可保存的变更')
    opts=review['args']
    if opts['op']==REVISE and any(r['problem'] for r in review['rows'].values()):
        raise ValueError('统一修订有未决成员，请先处理。其他动作可单独办理')
    token=stamp([day,actor,opts,sorted((p,key(r)) for p,r in take.items())])
    saved=now()
    from store_history import require_strategy
    with transaction(repo.path,cancel,operation='product_holding.save',progress=progress) as db:
        db.execute(SCHEMA)
        existing=db.execute('SELECT digest,receipt FROM holding_actions WHERE id=?',(uid,)).fetchone()
        if existing:
            if existing[0]!=token:raise Conflict('同一操作编号的确认范围已变化')
            return rules.loads(existing[1])
        require_strategy(db,(s for (s,k),r in take.items() if r.get('plan')))
        from strategy_lifecycle import check_draft
        check_draft(db,'plan',uid)
        if opts.get('resumed_from'):
            check_draft(db,'plan',opts['resumed_from'])
        for statement in rules.SCHEMA:db.execute(statement)
        ledger=rules.grouped(rules.read(db,requests=[dict(store=s,sku=k) for s,k in take]))
        if opts['op'] in (JOIN,REVISE,NEW):
            cursor=db.execute(f"""SELECT payload FROM {rules.TABLE} WHERE enabled AND starts<=? AND
                (ends IS NULL OR ends>=?) AND json_extract(payload,'$.managed.gid')=?""",(day,day,opts['gid']))
            actual=groups((rules.loads(v) for v, in cursor),day)
            if master(actual,opts,review['rows'])!=review['group']:raise Conflict('常态版本变化，请重核全组')
        source=opts.get('source')
        if source:
            raw=review.get('original',b'')
            if sha256(raw).hexdigest()!=source['sha']:raise Conflict('调整原件发生变化')
            db.execute('''CREATE TABLE IF NOT EXISTS source_files(
                sha TEXT PRIMARY KEY,name TEXT NOT NULL,saved TEXT NOT NULL,content BLOB NOT NULL)''')
            db.execute('INSERT OR IGNORE INTO source_files VALUES(?,?,?,?)',(source['sha'],source['name'],saved,raw))
        changed=[]
        for i,(pair,r) in enumerate(take.items()):
            if not i%256:
                checkpoint(cancel)
                progress(f'写入并核对 {i}/{len(take)} 组')
            s,k=pair
            if rules.pair_version(ledger[pair])!=r['versions'] or proof(facts.get(pair,{}))!=r['proof']:
                raise Conflict(f'{s} / {k} 原策略、库存或仓档已变化，请返回重新核对')
            reason=r['reason']
            for before in ledger[pair]:
                if before['id'] not in r['source']:continue
                closing=dict(before,revision=before['revision']+1,operator=actor,saved=saved,
                             action='结束原归属',closed_by=uid,close_reason=reason)
                if before['start']==day:closing['enabled']=False
                else:closing['end']=prior
                rules.write_version(db,closing)
            ident=None
            if r['plan']:
                ident=uuid4().hex
                values=dict(store=s,sku=k,unit=r['unit'],product=r['product'],enabled=True,
                        name=r['plan']['label'],managed=r['plan'],reason=reason,start=day,end=None,
                        operator=actor,action=r['op'],saved=saved,created=saved,id=ident,revision=1,
                        merchant=opts.get('merchant',''),replaces=r['source'],confirmation=uid,supply=r['proof']['wh'],
                        pack_step=scalar(pack.number(r['proof']['step'])),pack_price=scalar(pack.number(r['proof']['price'])) if r['proof']['price'] is not None else None,catalog_version=r['proof']['version'],
                        source_line=r.get('line'),**r['tick'])
                if source:values['source']=dict(source,line=r['line'])
                rules.write_version(db,values)
            changed.append([s,k,r['source'],ident,r['op']])
        rules.guard_versions(db,[item[3] for item in changed if item[3]])
        receipt=dict(id=uid,day=day,actor=actor,action=opts,changed=changed,
            omitted=[[s,k,r['problem'] or r['op']] for (s,k),r in review['rows'].items() if (s,k) not in take])
        db.execute('INSERT INTO holding_actions VALUES(?,?,?,?)',(uid,saved,token,dumps(receipt)))
        checkpoint(cancel)
    return receipt


DRAFT='''CREATE TABLE IF NOT EXISTS holding_plan_review(
    id TEXT PRIMARY KEY, updated TEXT NOT NULL, merchant TEXT NOT NULL, label TEXT NOT NULL,
    draft BLOB NOT NULL, original BLOB)'''


def retain(repo,review,tenant,changes,actor,scope,progress,cancel):
    from strategy_job import pack
    entries=[]
    for pair,r in review['rows'].items():
        local=dict(changes.get(pair,{}))
        local.setdefault('expected',stamp(r['versions']))
        entries.append([*pair,local,scope.get(pair),stamp(r['proof'])])
    data=pack(dict(rows=entries,day=review['day'],args=review['args'],actor=actor))
    with transaction(repo.path,cancel,operation='product_holding.save',progress=progress) as db:
        db.execute(DRAFT)
        args=review['args']
        from strategy_lifecycle import check_draft
        check_draft(db,'plan',review['uid'])
        if args.get('resumed_from'):check_draft(db,'plan',args['resumed_from'])
        db.execute('INSERT INTO holding_plan_review VALUES(?,?,?,?,?,?)',(review['uid'],now(),tenant,
                   f"{args['op']} {args.get('label','')} · {len(entries)} 组",data,review.get('original')))


def history(repo,merchant,uid=None):
    from work_repository import read_connection
    from contextlib import closing
    from strategy_job import unpack
    with closing(read_connection(repo.path)) as db:
        tables={name for name, in db.execute('SELECT name FROM sqlite_schema WHERE type=?',('table',))}
        if 'holding_plan_review' not in tables:return []
        has_receipts='holding_actions' in tables
        join=' LEFT JOIN holding_actions a ON r.id=a.id ' if has_receipts else ' '
        extra='a.receipt' if uid else 'a.id'
        fields=('r.draft,r.original' if uid else 'r.id,r.updated,r.label')+','+(extra if has_receipts else 'NULL')
        sql='SELECT '+fields+' FROM holding_plan_review r'+join+'WHERE r.merchant=?'
        if uid:
            row=db.execute(sql+' AND r.id=?',(merchant,uid)).fetchone()
            if not row:raise Conflict('没有本企业的记录')
            return unpack(row[0]),row[1],rules.loads(row[2]) if row[2] else None
        return list(db.execute(sql+' ORDER BY r.updated DESC',(merchant,)))

