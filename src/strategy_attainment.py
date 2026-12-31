"""Read-only stock observation. No purchasing, replenishment model, pricing or signing."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic
from uuid import uuid4
import zlib

from product_strategies import Repository, status, has_bounds, range_for, conflicted
from product_strategy_identity import unit_names
from product_strategy_impact import source_day
from product_stock_limits import stock_position
from runtime_support import Cancelled, checkpoint
from strategy_stock import fixed, evidence
from strategy_trial_store import signature, packed, read, save, folder
from work_repository import read_connection, today
from workbench_writer import transaction

import pack_limits as pack
OK, LOW, HIGH, UNKNOWN, ADAPTED = STATES = ('已达成','未达下限','超出上限','资料待核','箱规适配达成')
PACK_COLUMNS={'upper_mode':'上限方式','supply':'实际仓','pack_step':'出库量','pack_price':'基本售价','pack_value':'单箱货值',
              'previous_supply':'批准仓','previous_step':'批准出库量','previous_value':'批准单箱货值','pack_delta':'单箱货值差',
              'pack_change':'变化','pack_issue':'箱规依据','explained':'可解释超量','unexplained':'未解释超量','over_value':'超量货值','pack_rule':'规则版本号'}


def pack_info(f,old=None):
    old=old or {}
    step=fixed(f.get('step')) if not f.get('issue') else None
    price=fixed(f.get('price'))
    wh=f.get('wh')
    prev=fixed(old.get('pack_step'))
    prior=fixed(old.get('pack_price'))
    source=old.get('supply')
    value=step*price if step and price is not None else None
    before=prev*prior if prev and prior is not None else None
    change=('依据待核' if not step else '首次无基准' if not prev or not source else '换仓' if wh!=source
            else '开放拆零' if step==1 and prev>1 else '同仓换包装' if step!=prev else '无变化')
    return dict(pack_step=step,pack_price=price,supply=wh,pack_value=value,pack_change=change,
                previous_supply=source,previous_step=prev,previous_value=before,pack_rule=pack.VERSION,
                pack_issue=f.get('issue') or ('' if step else '实际仓或出库量待核'),
                pack_delta=value-before if value is not None and before is not None else None)
PARTIAL='未达成明细'
NO_TIME='当日资料，库存时点未知'
ZERO=Decimal(0)
ZONE=timezone(timedelta(hours=8))


def now():
    return datetime.now(ZONE).isoformat(timespec='seconds')


def bounds(policies,day):
    by=defaultdict(list)
    for p in policies:
        if status(p,day)=='生效中' and has_bounds(p):
            by[p['store'],p['sku']].append(p)
    result={}
    for (s,k),rules in sorted(by.items()):
        units=unit_names(r.get('unit') for r in rules)
        low,high=map(fixed,range_for(rules))
        reason='上下限冲突' if conflicted(low,high) else '策略单位冲突' if len(units)>1 else ''
        result[s,k]=dict(store=s,sku=k,product=rules[0]['product'],unit=next(iter(units),'SKU单位'),
                         low=low,high=high,rule_issue=reason,
                         rules=' / '.join(sorted(str(p['id'])+' V'+str(p['revision']) for p in rules)))
        selected,clash=pack.source(rules)
        result[s,k].update(upper_mode=selected,mode_conflict=clash)
        if rules[0].get('managed'):
            result[s,k]['_member']=rules[0]
    return result


def resolved(repo,day,catalog,current,targets,progress,cancel):
    from types import SimpleNamespace
    from strategy_sources import Sources
    from strategy_box import basis
    from strategy_plan import project
    members={key:r['_member'] for key,r in targets.items() if '_member' in r}
    if not targets or not members and (not catalog or all('pack_rule' in r for r in targets.values())):return targets
    result=targets.copy()
    merchant=local_identity(repo.path)[0]
    source=Sources(repo,SimpleNamespace(day=day,uid='holding-routes-'+day),
                   {s for s,k in targets},current,None,None)
    facts=basis(source,targets,catalog,progress,cancel) if catalog and day==today() else {}
    for pair in targets:
        result[pair]=dict(targets[pair],**pack_info(facts.get(pair,{}),members.get(pair)))
    for pair,entry in members.items():
        row=result[pair]
        row.pop('_member')
        f=facts.get(pair,{})
        try:
            if row['rule_issue']:raise ValueError(row['rule_issue'])
            if entry.get('merchant') and entry['merchant']!=merchant:
                raise ValueError('常态所属企业不符')
            if f.get('issue') or not f.get('step'):
                raise ValueError(f.get('issue') or '缺有效供货仓箱规，历史批次请看原快照')
            if len(unit_names([entry.get('unit'),f.get('unit')]))>1:raise ValueError('库存单位发生变化')
            tick=project(entry,day,f['step'])
            row.update(merchant=merchant, upper_mode=tick['upper_mode'],low=fixed(tick['minimum']),high=fixed(tick['maximum']))
        except ValueError as exc:
            row.update(low=None,high=None,rule_issue=str(exc))
    return result


def check(target,fact=None,error=''):
    f=fact or {}
    issue=target['rule_issue'] or error
    a,t=fixed(f.get('available')),fixed(f.get('transit'))
    if not issue:
        if not f:issue='本版资料缺该款，核实来源范围'
        elif len(unit_names([target['unit'],f.get('unit')]))>1:issue='策略与库存单位不符'
        elif a is None or t is None:issue=f.get('stock_issue') or ('缺可用库存' if a is None else '缺有效在途')
    flags=[]
    p=gap=over=None
    state=UNKNOWN
    explained=ZERO
    if target.get('mode_conflict'):flags.append('同值上限执行方式冲突，按严格上限')
    lo,hi=target['low'],target['high']
    if not issue:
        p=stock_position(dict(K=a,L=t))
        if lo is not None:gap=max(ZERO,lo-p) if lo>0 else ZERO
        if hi is not None:over=max(ZERO,p-hi)
        state=LOW if gap else HIGH if over else OK
        if over:
            explained=pack.attribution(target,f,p,over)
            if explained==over:state=ADAPTED
            else:flags.append('超量来源待核')
        if a<0:flags.append('负库存')
        if lo is not None and a<lo<=p:flags.append('依赖在途')
        if f.get('stock_issue'):flags.append(f['stock_issue'])
        if not f.get('inventory_only'):
            if f.get('sale') is None:flags.append('缺售价')
            if f.get('price') is None:flags.append('缺采购价')
            if not f.get('box'):flags.append('缺箱规')
        if f.get('denied'):flags.append('采购受限 · '+f['denied'])
    return dict(target,available=a,transit=t,position=p,gap=gap,over=over,state=state,
                issue=issue,flags='、'.join(flags),explained=explained if over is not None else None,
                unexplained=over-explained if over is not None else None,
                over_value=over*target['pack_price'] if over is not None and target.get('pack_price') is not None else None)


def rate(n,d):
    return str((Decimal(n)*100/d).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))+'%' if d else '—'


def metrics(items):
    counts=Counter()
    shops=set()
    shortage=excess=ZERO
    units=defaultdict(lambda:[ZERO,ZERO])
    for v in items:
        counts[v['state']]+=1
        shops.add(v['store'])
        for i,k in enumerate(('gap','over')):
            val=v[k]
            if val is not None:units[v['unit']][i]+=Decimal(val)
    total=sum(counts.values())
    known=total-counts[UNKNOWN]
    if len(units)==1:shortage,excess=next(iter(units.values()))
    else:shortage=excess=None
    return dict(total=total,shops=len(shops),known=known,met=counts[OK]+counts[ADAPTED],normal=counts[OK],adapted=counts[ADAPTED],low=counts[LOW],high=counts[HIGH],
                pending=counts[UNKNOWN],rate=rate(counts[OK]+counts[ADAPTED],known),coverage=rate(known,total),
                shortage=shortage,excess=excess,units=dict(units))


def local_identity(path):
    """Only inspect the currently adopted local binding. Never start a browser to display a page."""
    try:
        from operating_data.eligibility import local_authority
        from operating_data.audit import token
        authority=local_authority(path.parent)
        return authority.merchant,{s:token(authority.account,s,t) for s,t in authority.targets.items()}
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return '',{}


def stock_time(day,*values):
    # Only an actual inventory as-of timestamp. Not job.updated, receipt time or file mtime.
    times=set()
    for v in filter(None,values):
        try:
            dt=datetime.fromisoformat(str(v))
            if not dt.tzinfo or dt.astimezone(ZONE).date().isoformat()!=day:continue
            times.add(dt.astimezone(ZONE).isoformat())
        except ValueError:continue
    return next(iter(times)) if len(times)==1 else ''


def resolve(options,chosen=''):
    if not options:return None,'缺本日可核实的库存资料'
    if chosen:
        current=next((o for o in options if o['key']==chosen),None)
        return (current,'') if current else (None,'原依据失效，请重选')
    if any(not o.get('at') for o in options):
        return None,'库存观测时间待核，请核对来源后重选'
    if len({o['digest'] for o in options})==1:
        return max(options,key=lambda x:x['at']),''
    if all(o['at'] for o in options):
        stamp=max(o['at'] for o in options)
        newest=[o for o in options if o['at']==stamp]
        if len({o['digest'] for o in newest})==1:return newest[0],''
    return None,'同日依据冲突，请核对来源后重选'


def encode(data):
    return zlib.compress(packed(data),3)


def decode(data):
    return json.loads(zlib.decompress(data))


def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS stock_review_runs (id TEXT PRIMARY KEY,merchant TEXT,day TEXT,at TEXT,mode TEXT,scope BLOB,summary BLOB)')
    db.execute('CREATE TABLE IF NOT EXISTS stock_review_stores (id TEXT,store TEXT,data BLOB,PRIMARY KEY(id,store))')
    db.execute('CREATE TABLE IF NOT EXISTS stock_review_heads (merchant TEXT,day TEXT,store TEXT,id TEXT,PRIMARY KEY(merchant,day,store))')


def history(path,merchant,day):
    if not merchant:return []
    with closing(read_connection(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='stock_review_runs'").fetchone():return []
        return list(db.execute('SELECT id,at,mode,summary IS NOT NULL FROM stock_review_runs WHERE merchant=? AND day=? ORDER BY rowid DESC',(merchant,day)))


def heads(path,merchant,day):
    if not history(path,merchant,day):return {}
    with closing(read_connection(path)) as db:
        return {s:dict(decode(data),run=uid) for s,uid,data in db.execute(
            'SELECT h.store,h.id,r.data FROM stock_review_heads h JOIN stock_review_stores r ON h.id=r.id AND h.store=r.store WHERE h.merchant=? AND h.day=?',(merchant,day))}


def freeze_run(path,report,mode,scope):
    rid=uuid4().hex
    stores=set(scope)
    compressed=encode([x for x in report['rows'] if x['store'] in stores])
    with transaction(path,operation='product_holding.save') as db:
        schema(db)
        db.execute('INSERT INTO stock_review_runs VALUES(?,?,?,?,?,?,NULL)',
                   (rid,report['merchant'],report['day'],now(),mode,compressed))
        for s,item in scope.items():
            data=dict(item,state='待接续',message='尚未取得本轮回执，先查原记录',mapping=report['allowed'].get(s))
            db.execute('INSERT INTO stock_review_stores VALUES(?,?,?)',(rid,s,encode(data)))
            db.execute('INSERT OR REPLACE INTO stock_review_heads VALUES(?,?,?,?)',(report['merchant'],report['day'],s,rid))
    return rid


def record(path,rid,items):
    data=[(encode(item),rid,s) for s,item in items.items()]
    with transaction(path,operation='product_holding.save') as db:
        db.executemany('UPDATE stock_review_stores SET data=? WHERE id=? AND store=? AND EXISTS (SELECT 1 FROM stock_review_runs WHERE id=stock_review_stores.id AND summary IS NULL)',data)


def publish(path,rid,report):
    value=encode(dict(rows=report['rows'],updates=report['updates'],snapshot=report['snapshot'],stamp=report['stamp']))
    with transaction(path,operation='product_holding.save') as db:
        db.execute('UPDATE stock_review_runs SET summary=? WHERE id=? AND summary IS NULL',(value,rid))


def historical(path,day,rid,allowed,merchant):
    with closing(read_connection(path)) as db:
        item=db.execute('SELECT summary FROM stock_review_runs WHERE id=? AND day=? AND merchant=?',(rid,day,merchant)).fetchone()
    if not item or not item[0]:raise ValueError('原批次没有完整快照，先核对原记录')
    h=decode(item[0])
    if not all(row['store'] in allowed for row in h['rows']):raise ValueError('历史范围含未核验门店，请先核对当前绑定')
    for v in h['rows']:
        for key in ('low','high','available','transit','position','gap','over'):
            if v[key] is not None:v[key]=Decimal(str(v[key]))
    return dict(h,day=day,merchant=merchant,allowed=allowed,options={},frozen=True,run=rid)


def candidate(label,number,sha,stamp,facts,task='',command=''):
    basis=signature([(k,str(f.get('available')),str(f.get('transit')),f.get('unit'),f.get('stock_issue'))
                     for k,f in sorted(facts.items())])
    return dict(key=signature(number,sha),label=label,number=number,sha=sha,at=stamp,
                digest=basis,task=task,command=command,facts=facts)


def receipt_index(path,day,stores):
    from strategy_fetch import lookup
    index=lookup(path,day,stores)
    return {s:[(j,i) for j,i in v if i.get('state')=='SUCCEEDED'] for s,v in index.items()}


def current_inventory(repo,day,targets,current,catalog,cancel,merchant,allowed,wanted,progress):
    """Prefer immutable references. Cache facts only after checking the original on each reuse."""
    from strategy_inventory_proof import project_all,archive_day
    from strategy_archives import find
    from scheduled_snapshots import identity_for
    path=repo.path
    available=receipt_index(path,day,targets)
    archives=find(path,day,set(targets),cancel)
    result=defaultdict(list)
    errors={}
    for s,job,item,record,error in project_all(repo,day,targets,available,merchant,allowed,wanted,catalog,cancel,progress):
        if error:
            errors[s]='原件待核 · '+error[:125]
            continue
        facts,proof=record
        receipt=item['result']
        from operating_data.eligibility import observation
        stamp,_=observation(day,receipt)
        label='核验建议' if proof=='原表日期' else '核验建议 · '+proof
        result[s].append(candidate(label,job['id'],receipt['sha256'],stamp,facts,item.get('task_id',''),job['id']))
    for n,(s,skus) in enumerate(targets.items(),1):
        checkpoint(cancel)
        if not merchant or s not in allowed:
            errors[s]='请核对本机翱象企业和门店绑定'
            continue
        selected=wanted.get(s)
        progress(f'本地核实 {n}/{len(targets)} 店 · {s}')
        files=set()
        files.update(i['sha'] for i in result.get(s,()))
        # Do not let a second, less precise copy in a draft override a live
        # platform source or sidestep a rejected active version.
        if selected or s in errors:continue
        sources=list(archives.get(s,()))
        if s in current:sources.append(dict(label='当前日常',ref=identity_for(current,s),number='current',sha=''))
        for item in sources:
            checkpoint(cancel)
            try:
                val=item['ref']
                if archive_day(val,s) not in (None,day):continue
                raw=val if isinstance(val,dict) else val.read()
                if source_day(raw,s)!=day:continue
                audit=[f for f in raw.get('import_audit',{}).get('files',()) if s in f.get('verified_stores',{})]
                if audit and all(f.get('sha256') in files for f in audit):
                    continue
                from operating_data.eligibility import local_authority
                from operating_data.audit import token
                binding=raw.get('account_binding') or {}
                if token(binding)!=local_authority(path.parent).account:
                    errors.setdefault(s,'日常资料缺少本企业及账号的可核验来源')
                    continue
                facts=evidence(raw,s,skus,catalog,day,cancel)
                stamp=stock_time(day,raw.get('inventory_at'),*(f.get('inventory_at') for f in audit))
                result[s].append(candidate(item['label'],item['number'],item['sha'] or signature(facts),stamp,facts))
            except Cancelled:raise
            except Exception as e:errors[s]='日常资料待核 · '+str(e)[:100]
    return result,errors

def row_key(v):
    return v['store'],v['sku']


def store_scope(targets):
    by=defaultdict(set)
    for s,k in targets:by[s].add(k)
    return by


def rows_for(targets,choices,errors,states,previous=None):
    rows=[]
    for pair,item in targets.items():
        s,k=pair
        state=states.get(s,{})
        selected=choices.get(s) or {}
        reason=errors.get(s,'')
        fact=selected.get('facts',{}).get(k)
        row=check(item,fact,reason)
        old=(previous or {}).get(pair)
        row.update(source=selected.get('label',''),proof=selected.get('sha',''),at=selected.get('at') or (NO_TIME if selected else ''),
                   task=selected.get('task') or state.get('task',''),command=selected.get('command') or state.get('command',''),
                   prior=old.get('position') if old and row['state']==UNKNOWN else None)
        rows.append(row)
    return rows


def _stock_signature(merchant, day, rows, cancel):
    """Hash the same JSON array without encoding the full chain in one GIL hold."""
    if len(rows) <= 512:
        return signature(merchant, day, rows)
    # packed() uses compact JSON. Retain row order, array delimiters, None
    # and exact number/text encoding so already frozen IDs remain valid.
    digest = sha256(packed((merchant, day))[:-1] + b',[')
    for start in range(0, len(rows), 512):
        checkpoint(cancel)
        if start:
            digest.update(b',')
        digest.update(packed(rows[start:start+512])[1:-1])
    digest.update(b']]')
    return digest.hexdigest()


def load(repo,day,catalog,current,progress,cancel,*,snapshot='',frozen_rules=None,working=''):
    merchant,allowed=local_identity(repo.path)
    times=history(repo.path,merchant,day)
    if snapshot:
        return historical(repo.path,day,snapshot,allowed,merchant)
    progress('核对生效策略和库存依据')
    targets=frozen_rules if frozen_rules is not None else bounds(repo.list(as_of=day),day)
    targets=resolved(repo,day,catalog,current,targets,progress,cancel)
    by=store_scope(targets)
    states=heads(repo.path,merchant,day) if day==today() else {}
    wanted={s:v['command'] for s,v in states.items() if v.get('command') and v.get('state')=='已核实'}
    pending={s:i for s,i in states.items() if i.get('state')!='已核实'}
    unpublished={uid for uid,_,_,done in times if not done and uid!=working}
    for s,i in states.items():
        if i.get('run') in unpublished and i.get('state')=='已核实':
            pending[s]=dict(i,message='原件已核实，快照未提交，请沿原任务补回执')
    excluded={}
    if any(i.get('products') for i in states.values()):
        with closing(read_connection(repo.path)) as db:
            source={}
            for s,i in states.items():
                if not i.get('products') or s not in by:continue
                wanted.pop(s,None)
                uid=i['run']
                if uid not in source:
                    raw=db.execute('SELECT scope FROM stock_review_runs WHERE id=?',(uid,)).fetchone()
                    source[uid]={row_key(v):v for v in decode(raw[0])}
                for k in by[s]-set(i['products']):excluded[s,k]=source[uid].get((s,k))
    if day==today() and by:
        sources,problems=current_inventory(repo,day,by,current,catalog,cancel,merchant,allowed,wanted,progress)
    else:
        sources,problems={},dict.fromkeys(by,'非当日仅查已保存快照')
    choices={}
    errors={}
    options={}
    for s in by:
        opts=sources.get(s,[])
        options[s]=[{k:v for k,v in o.items() if k!='facts'} for o in opts]
        state=states.get(s,{})
        if s in pending:
            errors[s]=pending[s].get('message') or '本轮仍待查回'
            continue
        if s in problems and problems[s].startswith('原件待核'):
            errors[s]=problems[s]
            continue
        if state.get('mapping') and state['mapping']!=allowed.get(s):
            errors[s]='门店映射已变，请核对后主动更新'
            continue
        visible=[o for o in opts if not state.get('command') or o['command']==state['command']]
        chosen,reason=resolve(visible,state.get('chosen',''))
        if reason:errors[s]=problems.get(s,reason) if not opts else reason
        else:choices[s]=chosen
    prior={}
    if times and (errors or any(len(o['facts'])<len(by[s]) for s,o in choices.items())):
        missing=set(errors)|{s for s,o in choices.items() if len(o['facts'])<len(by[s])}
        for uid,_,_,ready in times:
            if not ready or not missing:continue
            try:prev=historical(repo.path,day,uid,allowed,merchant)
            except ValueError:continue
            for row in prev['rows']:
                if row['store'] in missing and row['state']!=UNKNOWN:prior[row_key(row)]=row
            missing-={s for s,k in prior}
    checkpoint(cancel)
    progress('汇总库存依据与待核原因')
    rows=rows_for(targets,choices,errors,states,prior)
    # AX returns a whole store file even for one selected SKU. A new file cannot advance
    # unselected items. Revalidate their former evidence independently.
    for idx,v in enumerate(rows):
        pair=row_key(v)
        if pair not in excluded:continue
        old=excluded[pair]
        s,k=pair
        previous=next((o for o in sources.get(s,()) if old and o['sha']==old.get('proof') and
                       o['command']==old.get('command') and old['state']!=UNKNOWN),None)
        retired='' if previous else (old or {}).get('issue') or '本款不在原更新范围，待核对'
        rows[idx]=rows_for({pair:targets[pair]},{s:previous},{s:retired},{})[0]
    return dict(day=day,merchant=merchant,allowed=allowed,rows=rows,options=options,
                stamp=now(),updates={s:v for s,v in states.items() if s in by},
                snapshot=_stock_signature(merchant,day,rows,cancel),frozen=False,run='')


def prepare(repo,report,mode,selected,progress,cancel,*,products=None):
    import strategy_fetch as fetch
    if report['frozen'] or report['day']!=today():raise ValueError('只能更新今天的资料，历史快照只读')
    if not selected:return {}
    info={}
    for v in report['rows']:
        s=v['store']
        if s not in selected or products and v['sku'] not in products:continue
        i=info.setdefault(s,dict(source=v.get('source'),total=0,known=0,missing=0,structural=0,reason=''))
        i['total']+=1
        if v['state']!=UNKNOWN:i['known']+=1
        elif v['rule_issue'] or '单位' in v['issue']:
            i['structural']+=1
        else:
            i['missing']+=1
            i['reason']=v['issue']
    force=mode!='仅补取缺失资料'
    stores=[s for s,i in info.items() if force or i['missing']]
    actions=fetch.plan(repo.path,report['day'],dict(coverage=info),stores,cancel,update=force)
    orig=fetch.lookup(repo.path,report['day'],stores)
    interrupted={uid for uid,_,_,done in history(repo.path,report['merchant'],report['day']) if not done}
    for s,i in actions.items():
        prev=report['updates'].get(s,{})
        if products:i['products']=sorted(products)
        i.update(total=info[s]['total'],missing=info[s]['missing'],mapping=report['allowed'].get(s))
        if not report['merchant'] or not i['mapping']:
            i.update(action=fetch.BLOCK,detail='检查翱象绑定和本店授权')
        elif (prev.get('state')!='已核实' or prev.get('run') in interrupted) and prev.get('command'):
            previous=next(((j,it) for j,it in orig.get(s,[]) if j['id']==prev['command']),None)
            if previous:
                j,it=previous
                action=fetch.LOCAL if it.get('state')=='SUCCEEDED' else fetch.PENDING
                if action!=fetch.LOCAL and j['state']=='PREPARED' and not j['record']:action=fetch.ISSUE
                i.update(action=action,command=j['id'],task=prev.get('task') or it.get('task_id') or '',detail='仅复核本店原编号，不重新导出')
            else:i.update(action=fetch.BLOCK,detail='原请求尚未查清，请核对取数记录')
        elif force and i['action']==fetch.BLOCK and i['detail']=='请先从本地资料选定依据' and not orig.get(s):
            i.update(action=fetch.NEW,detail='重新核对本日库存')
        if i['command']:
            job=next((j for j,it in orig.get(s,[]) if j['id']==i['command']),None)
            if not job or job['command']['account_binding']['merchant_code']!=report['merchant']:
                i.update(action=fetch.BLOCK,detail='原请求业务主体待核，请检查当前账号')
    return actions


class Observer:
    """Checkpoint only the active operation. Never synthesize or submit a new platform command."""
    def __init__(self,repo,rid,report,scope,catalog,cancel):
        self.repo,self.rid,self.report,self.scope=repo,rid,report,scope
        self.catalog,self.cancel,self.hashes=catalog,cancel,{}
        self.skus=store_scope(row_key(v) for v in report['rows'])

    def guard(self,config,active,jobs):
        checkpoint(self.cancel)
        if self.report['day']!=today():raise ValueError('已跨日，停止本日后续操作')
        merchant,allowed=local_identity(self.repo.path)
        binding=config.get('account_binding') or {}
        codes={i.get('buyerWarehouseCode') for i in config.get('targets',())}
        from operating_data.eligibility import local_authority
        from operating_data.audit import token
        if (token(binding)!=local_authority(self.repo.path.parent).account
                or not config.get('enabled') or not merchant or merchant!=self.report['merchant']
                or binding.get('merchant_code')!=merchant or any(s not in codes or allowed.get(s)!=i['mapping']
                                                                for s,i in self.scope.items())):
            raise ValueError('企业、目录或本店权限发生变化，请恢复原绑定后核对原请求')
        for cid in active:
            if jobs.get(cid)['command']['account_binding']!=binding:
                raise ValueError('原请求账号变化，先核对翱象登录与原任务')

    def capture(self,s,job,item):
        from strategy_inventory_proof import from_receipt
        from_receipt(self.repo,self.report['day'],s,self.skus[s],job,item,self.report['merchant'],
                     self.scope[s]['mapping'],self.catalog,self.cancel)

    def changed(self,items):
        dirty={}
        for s,v in items.items():
            h=signature(v)
            if self.hashes.get(s)!=h:
                dirty[s]=v
                self.hashes[s]=h
        if dirty:record(self.repo.path,self.rid,dirty)


def same_targets(targets,rows,scope):
    """Only the business basis of each displayed row belongs to this fence.

    Rows also carry inventory, observed time, and computed attainment. The
    current targets include execution mode, routed pack facts and ownership.
    A removed optional fact matters just as much as a changed one.
    """
    left={pair for pair in targets if pair[0] in scope}
    optional={'merchant',*pack_info({})}
    for row in rows:
        if not row.get('store') or not row.get('sku'):
            return False
        if row['store'] not in scope:
            continue
        pair=row_key(row)
        if pair not in left:
            return False
        left.remove(pair)
        current=targets[pair]
        if any(k not in row or row[k]!=v for k,v in current.items()):
            return False
        if any(k in row and k not in current for k in optional):
            return False
    return not left


def update(repo,report,mode,scope,manager,catalog,current,progress,cancel,*,preference=None):
    from catalog_write_lock import lock_file
    import strategy_fetch as fetch
    path=repo.path
    day=report['day']
    if not scope or report['frozen'] or day!=today():raise ValueError('仅办理本日已核对范围')
    with lock_file(path.parent/'strategy-stock-review.lock',cancel,timeout=0):
        merchant,allowed=local_identity(path)
        if not merchant or merchant!=report['merchant'] or any(not allowed.get(s) or allowed[s]!=v['mapping'] for s,v in scope.items()):
            raise ValueError('原企业或门店发生变化，未派发')
        if any(head!=report['updates'].get(s) for s,head in heads(path,merchant,day).items() if s in scope):
            raise ValueError('已有更新记录，请刷新本地显示并沿原任务核对')
        raw_target=bounds(repo.list(as_of=day),day)
        target=resolved(repo,day,catalog,current,raw_target,progress,cancel)
        if not same_targets(target,report['rows'],scope):
            raise ValueError('有效策略已变化，请先刷新本地显示')
        if not preference:
            checked=prepare(repo,report,mode,set(scope),progress,cancel,products=set(next(iter(scope.values())).get('products',())))
            if scope!=checked or any(i['action']==fetch.BLOCK for i in scope.values()):raise ValueError('原任务或可办理范围变化，请重新核对')
        checkpoint(cancel)
        expected=[v for v in report['rows'] if v['store'] in scope]
        # Re-open exactly the same operation when its last receipt was not painted.
        rid=None
        ids={report['updates'].get(s,{}).get('run') for s in scope}
        if len(ids)==1 and None not in ids and not preference and all(i['action']!=fetch.NEW for i in scope.values()):
            with closing(read_connection(path)) as db:
                ident=next(iter(ids))
                prior=db.execute('SELECT scope FROM stock_review_runs WHERE id=? AND summary IS NULL',(ident,)).fetchone()
                if prior:
                    then=decode(prior[0])
                    sig=lambda data: [(row_key(v),v['rules']) for v in data]
                    if sig(then)==sig(expected):rid=ident
        if not rid:rid=freeze_run(path,report,mode,scope)
        if preference:
            record(path,rid,scope)
        else:
            observer=Observer(repo,rid,report,scope,catalog,cancel)
            fetch.perform(path,folder(repo),'attainment-'+rid,day,scope,manager,progress,cancel,observer=observer)
        checkpoint(cancel)
        if (merchant,allowed)!=local_identity(path) or day!=today():raise ValueError('绑定或日期已变化，请查看原记录')
        # Freeze the selected policies, not the pre-download projection of the
        # warehouse. The new receipts supply evidence for that very projection.
        fresh=load(repo,day,catalog,current,progress,cancel,frozen_rules=raw_target,working=rid)
        publish(path,rid,fresh)
        fresh['run']=rid
        if raw_target!=bounds(repo.list(as_of=day),day):
            fresh=load(repo,day,catalog,current,progress,cancel)
            fresh['run']=rid
            fresh['changed']=True
        return fresh
