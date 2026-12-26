"""Read-only, one observation per effective store/SKU, with explicit denominators."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from runtime_support import checkpoint
from work_repository import read_connection

UNKNOWN='待核'
YES,NO='是','否'
AXES=('按策略','按门店','按商品')
MEASURES=('配置店品','匹配','仓可供','允许入店','在营','未经营','限制重铺','仅在途','经营待核',
          '经营覆盖率','在营下限达成','在营下限可核','在营下限达成率','下限待核','仅上限',
          '有上限','超上限','箱规适配','自动量符合上限','自动量超限','上限执行待核','已核增量款','已核下限增量货值',
          '无资格','匹配待核','供货待核','准入待核','有下限未核增量')
DETAIL=('门店','门店编码','商品','商品编码','策略来源','来源标识','策略及版本','匹配','仓可供','允许入店',
        '实际仓','经营状态','基础池','限制重铺','下限','上限','库存位置','在营下限','库存达成','自动上限执行',
        '自动下限增量货值','计算依据','说明','库存时点')


def batches(path,needed,cancel):
    from strategy_lifecycle import SOURCE,ARCHIVE,tables,binding,unpack
    tenant=binding(path)
    found={}
    if not needed:return found
    def assign(pair,label):
        if pair in needed:
            found[pair]=label if found.get(pair,label)==label else ''
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        names=tables(db)
        if SOURCE in names:
            for uid,raw in db.execute(f'SELECT id,rows FROM {SOURCE} WHERE tenant=?',(tenant,)):
                checkpoint(cancel)
                for ident,rev in unpack(raw):assign((ident,rev),'保存批次 '+uid)
        if ARCHIVE in names:
            for uid,raw in db.execute(f'SELECT token,details FROM {ARCHIVE}'):
                checkpoint(cancel)
                data=unpack(raw)
                if data.get('tenant',tenant)==tenant:
                    for v in data.get('saved',()):assign((v[1],v[2]),'作业批次 '+uid)
    return found


def identity(p):
    return p['id'],p['revision']


def origin(rules,index):
    names={}
    for p in rules:
        plan=p.get('managed') or {}
        if plan.get('gid'):
            key='常态 '+plan['gid']
            label=plan['label']
        else:
            key=index.get(identity(p))
            if not key and p.get('life_batch'):key='变更批次 '+p['life_batch']
            if not key and p.get('confirmation'):key='确认批次 '+p['confirmation']
            if not key:key='独立记录 '+p['id']
            label=key.split()[0]+' · '+key.split()[-1][:10]
        names[key]=label
    keys=sorted(names)
    prefix='组合 · ' if len(keys)>1 else ''
    return ' + '.join(keys),prefix+' / '.join(names[k] for k in keys)


@dataclass(frozen=True,slots=True)
class Line:
    store:str
    sku:str
    shop:str
    product:str
    source:str
    label:str
    ids:str
    matched:str
    supply:str
    admit:str
    wh:str
    state:str
    pool:str
    limited:str
    low:object
    high:object
    position:object
    floor:str
    stock:str
    cap:str
    amount:object
    basis:str
    note:str
    stamp:str

    def detail(self):
        return (self.shop,self.store,self.product,self.sku,self.label,self.source,self.ids,
                self.matched,self.supply,self.admit,self.wh,self.state,self.pool,self.limited,
                self.low,self.high,self.position,self.floor,self.stock,self.cap,self.amount,
                self.basis,self.note,self.stamp)


def line(pair,rules,d,index,shop,x=None,basis='',same=False):
    from warehouse_routing import MATCHED
    from jst_allocation import ORDERABLE_STATES
    from result_semantics import order_quantity,numeric
    key,label=origin(rules,index)
    ids=' / '.join(sorted(f"{v['id']} V{v['revision']}" for v in rules))
    state=matched=supply=admit=pool=UNKNOWN
    lo,hi,pos=d.get('low'),d.get('high'),d.get('position')
    stock=d.get('state') or UNKNOWN
    cap='—' if hi is None else UNKNOWN
    wh=limited=floor='—'
    notes=[d.get('rule_issue') or d.get('issue') or '']
    amount=None
    if x is not None:
        m=x.get('_meta') or {}
        p=x.get('_business_pool') or {}
        wh=x.get('AU') or UNKNOWN
        matched=YES if m.get('match')==MATCHED else NO if x.get('_source')=='地采商品' else UNKNOWN
        if wh=='地采' or x.get('S')=='禁用' or m.get('execution_exclusions'):supply=NO
        elif matched==YES and x.get('S') in ORDERABLE_STATES and not m.get('warehouse_pending') and not m.get('blocking'):
            supply=YES
        a=m.get('admission')
        if a and a.get('reasons') or m.get('export_status') in ('禁采','停采'):admit=NO
        elif a and m.get('export_status')=='正常':admit=YES
        state=p.get('state') or UNKNOWN
        pool=p.get('group') or UNKNOWN
        if state=='未经营':limited=NO if p.get('reintroduce') else YES
        notes.extend((p.get('basis',''),p.get('source_reason',''),'、'.join(p.get('flags',[]))))
        if (same and not d.get('rule_issue') and not (x.get('_strategy_origin') or {}).get('terms_issue')
                and (not d.get('supply') or d['supply']==wh)
                and (not d.get('pack_step') or d['pack_step']==x.get('BD'))):
            h=x.get('_product_holding') or {}
            if lo is not None and h.get('minimum')==lo and numeric(h.get('arranged_value')) and not (h.get('reason') and '待核' in h['reason']):
                amount=Decimal(str(h['arranged_value']))
            c=x.get('_product_limit') or {}
            q=(x.get('_preissue') or {}).get('automatic_quantity') if x.get('_preissue') else order_quantity(x) if x.get('_source') else None
            if hi is not None and c.get('upper')==hi and not c.get('problem') and numeric(c.get('legal')) and numeric(q):
                cap='符合' if q<=c['legal'] else '超限'
        else:notes.append('计算版本或规则待核，不归入自动执行及增量')
    else:notes.append(basis or '缺同日日常计算依据')
    if state=='在营' and lo is not None and lo>0:
        floor=UNKNOWN if pos is None or d.get('rule_issue') else '达成' if pos>=lo else '未达'
    return Line(*pair,shop,rules[0]['product'],key,label,ids,matched,supply,admit,wh,state,pool,
                limited,lo,hi,pos,floor,stock,cap,amount,basis,' · '.join(filter(None,notes)),d.get('at',''))


def rate(n,d):
    return f'{n/d:.2%}' if d else '—'


def summarize(items):
    matched=supply=admit=active=idle=limited=transit=passed=known=pending=upper=only=over=adapted=ok=bad=priced=0
    total=Decimal(0)
    blocked=um=us=ua=unpriced=0
    for x in items:
        blocked+=x.state=='不具备资格'
        um+=x.matched==UNKNOWN
        us+=x.supply==UNKNOWN
        ua+=x.admit==UNKNOWN
        unpriced+=x.low is not None and x.amount is None
        matched+=x.matched==YES
        supply+=x.supply==YES
        admit+=x.admit==YES
        active+=x.state=='在营'
        idle+=x.state=='未经营'
        limited+=x.limited==YES
        transit+=x.state=='仅在途'
        passed+=x.floor=='达成'
        known+=x.floor in ('达成','未达')
        pending+=x.floor==UNKNOWN
        only+=x.high is not None and x.low is None
        upper+=x.high is not None
        over+=x.stock=='超出上限'
        adapted+=x.stock=='箱规适配达成'
        ok+=x.cap=='符合'
        bad+=x.cap=='超限'
        if x.amount is not None:
            total+=x.amount
            priced+=1
    unknown=len(items)-active-idle-transit-blocked
    return (len(items),matched,supply,admit,active,idle,limited,transit,unknown,rate(active,active+idle),
            passed,known,rate(passed,known),pending,only,upper,over,adapted,ok,bad,upper-ok-bad,
            priced,total if priced else None,blocked,um,us,ua,unpriced)


def group(lines,axis):
    groups=defaultdict(list)
    for x in lines:
        groups[(x.source,x.store,x.sku)[axis]].append(x)
    result={}
    for k,items in groups.items():
        x=items[0]
        result[k]=((x.label,x.shop,x.product)[axis],k,*summarize(items))
    return dict(groups),result


def observations(s,day,merchant,current,sources,items,data,cancel):
    from scheduled_snapshots import identity_for
    from product_strategy_impact import source_day
    from runtime_support import Cancelled
    if not merchant:return {},{},'本机企业或门店归属待核'
    if s in current:
        ref=identity_for(current,s)
        label='当前日常'
    else:
        wanted={data[s,k].get('proof') for k in items}
        match=[v for v in sources if v['sha'] and v['sha'] in wanted]
        if len(match)==1:sources=match
        if len(sources)!=1:return {},{},'同日多批，需打开对应日常结果' if sources else '无同日日常计算'
        ref=sources[0]['ref']
        label=sources[0]['label']+' '+str(sources[0]['number'])
    try:
        result=ref if isinstance(ref,dict) else ref.read()
        cfg=result.get('effective_settings') or {}
        scope=cfg.get('product_holding') or {}
        verified=source_day(result,s)
        dates={v for v in (verified,cfg.get('warehouse_new_day'),scope.get('day'),(cfg.get('admission') or {}).get('day')) if v}
        owners={v for v in ((result.get('account_binding') or {}).get('merchant_code'),scope.get('merchant')) if v}
        if not owners:
            files=[v for v in result.get('import_audit',{}).get('files',()) if s in v.get('verified_stores',{})]
            if files and all(v.get('merchant_code')==merchant for v in files):owners.add(merchant)
        if result.get('store')!=s or dates!={day} or owners!={merchant}:
            return {},{},'计算门店、企业或业务日期未核实'
        found={}
        for i,x in enumerate(result['rows']):
            if i%1000==0:checkpoint(cancel)
            k=x['E']
            if k in items:
                found[k]=x if k not in found and x.get('B')==s else None
        return found,scope.get('items',{}),label+' '+str(result.get('created',''))
    except Cancelled:raise
    except (KeyError,TypeError,ValueError,RuntimeError,OSError,AttributeError) as exc:
        return {},{},'计算依据读取待核 · '+str(exc)[:80]


def collect(path,day,lookup,data,stores,current,progress,cancel):
    from strategy_archives import find
    from strategy_attainment import local_identity
    merchant,allowed=local_identity(path)
    by=defaultdict(dict)
    missing=set()
    for (s,k),rules in lookup.items():
        by[s][k]=rules
        missing.update(identity(p) for p in rules if not p.get('managed'))
    progress('核对原策略与保存批次')
    index=batches(path,missing,cancel)
    sources=find(path,day,set(by)-set(current),cancel)
    result=[]
    for i,(s,items) in enumerate(by.items(),1):
        checkpoint(cancel)
        progress(f'核对经营依据 · {i}/{len(by)} 店')
        rows,frozen,label=observations(s,day,merchant if s in allowed else '',current,sources.get(s,[]),items,data,cancel)
        shop=stores.get(s,{}).get('name') or s
        for k,rules in items.items():
            if len(result)%500==0:checkpoint(cancel)
            same=sorted(map(identity,rules))==sorted(map(identity,frozen.get(k,())))
            basis=label if k not in rows or rows[k] else '同店商品明细重复或门店不符'
            if rows and k not in rows:basis+=' · 无此商品'
            x=rows.get(k)
            if any(p.get('merchant') and p['merchant']!=merchant for p in rules):
                x,basis=None,'策略所属企业待核'
            result.append(line((s,k),rules,data[s,k],index,shop,x,basis,same))
    return result


def export(path,day,axis,lines,progress,cancel):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from pathlib import Path
    from uuid import uuid4
    from os import replace
    target=Path(path)
    tmp=target.with_name('.'+uuid4().hex+'.xlsx')
    book=Workbook(write_only=True)
    def put(sheet,values):
        def cell(v):
            if v is None:return '—'
            if not isinstance(v,str):return v
            c=WriteOnlyCell(sheet,value=v)
            c.data_type='s'
            return c
        sheet.append([cell(v) for v in values])
    try:
        summary=book.create_sheet(AXES[axis])
        summary.freeze_panes='C2'
        put(summary,('分组','标识',*MEASURES))
        _,totals=group(lines,axis)
        for values in totals.values():put(summary,values)
        details=book.create_sheet('店品明细')
        details.freeze_panes='C2'
        put(details,DETAIL)
        for i,x in enumerate(lines):
            if i%500==0:
                checkpoint(cancel)
                progress(f'导出 {i:,}/{len(lines):,}')
            put(details,x.detail())
        notes=book.create_sheet('范围')
        put(notes,('业务日',day,'店品数',len(lines)))
        put(notes,('经营覆盖率','在营 ÷ (在营 + 未经营)，仅在途、受限无资格与未知不进分母'))
        put(notes,('在营下限达成率','在营且有正下限、库存已核的达成店品 ÷ 该可核范围'))
        put(notes,('增量','计算冻结版本一致的自动下限安排货值。未含人工调整，不是实际采购额'))
        put(notes,('归属','同一店品多来源用组合单列，不拆分重复计数'))
        checkpoint(cancel)
        book.save(tmp)
        checkpoint(cancel)
        replace(tmp,target)
    finally:
        for sheet in book:
            if not sheet.closed:sheet.close()
        book.close()
        tmp.unlink(missing_ok=True)
    return len(lines)
