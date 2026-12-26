"""Warehouse evidence and a local, read-only explanation of holding constraints."""
import sqlite3
from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING

from product_catalog import outbound_kind
from product_strategy_batch import warehouse_evidence
from product_strategies import active_range, pair_version, conflicted
from strategy_stock import fixed, group_rows
from runtime_support import checkpoint

UNKNOWN = '资料待核'
SMALL = '正上限不足一箱'
STOP = '主动停补'
CUT = '有候选减量'
CROSS = '双仓不同'
GAP = '下限保障受阻'
MULTI = '原规则重叠'
FILTERS = ('全部', SMALL, STOP, CUT, GAP, CROSS, MULTI, UNKNOWN, '单件', '箱规品', '小数步长', '空白按1')


def basis(source, selected, catalog, progress, cancel):
    by = defaultdict(set)
    for s,k in selected:
        by[s].add(k)
    source.collect(cancel)
    facts = {}
    for i,(s,keys) in enumerate(by.items(),1):
        checkpoint(cancel)
        progress(f'按本批供货仓核对 {i}/{len(by)} 店 · {s}')
        try:
            result=source.get(s) or {}
        except (OSError,ValueError,sqlite3.Error) as exc:
            # Reading one lazy source must not prevent checking the other
            # stores or returning to this store's original acquisition.
            reason='本店原依据待核 · '+str(exc)[:145]
            for k in keys:
                facts[s,k]=dict(issue=reason)
            continue
        groups=group_rows(result.get('rows',()),s,keys,cancel)
        why={}
        routes=warehouse_evidence(s,result,keys,catalog,cancel,why)
        for k,rows in groups.items():
            wh=routes.get(k)
            f=facts[s,k]={'issue':why.get((s,k),'')}
            if not wh:
                continue
            item=catalog.products[k]
            site=item.sites[wh]
            kind=outbound_kind(site)
            f.update(wh=wh,kind=kind,version=catalog.meta[wh]['revision'],unit=item.unit,
                     price=fixed(site.sale_price.amount),raw=site.raw.get('出库箱规'))
            if kind=='非法出库量' or site.raw.get('商品状态')=='禁用' or wh in catalog.errors:
                f['issue']='非法出库量' if kind=='非法出库量' else '仓档不可用'
                continue
            step=fixed(site.outbound)
            if step is None or any(fixed(r.get('BD'))!=step for r in rows):
                f['issue']='当批出库量与仓档不一致'
                continue
            issue=result.get('product_holding_identity',{}).get(k)
            # A validated route may be used to correct a former pack-based rule.
            # A missing identity, mixed routes or a different failure still blocks.
            if issue and not (len(rows)==1 and (rows[0].get('_strategy_origin') or {}).get('terms_issue')==issue):
                f['issue']='单位或商品身份待核'
                continue
            f['step']=step
            if len(rows)!=1:
                f['issue']='同款多行，待核对归属'
                continue
            row=rows[0]
            a,t=fixed(row.get('K')),fixed(row.get('L'))
            f.update(available=a,transit=t,position=a+t if a is not None and t is not None else None,
                     budget=row.get('_budget_gap'),planned=row.get('_execution_qty'))
            cap=row.get('_product_limit') or {}
            if cap and not cap.get('problem') and cap.get('policies'):
                f.update(versions=pair_version(cap['policies']),before=fixed(cap.get('candidate_before')),
                         after=fixed(cap.get('candidate')),cap_reason=cap.get('reason',''))
    for s,problem in source.problems.items():
        for k in by.get(s,()):
            facts.setdefault((s,k),dict(issue=problem))
    return facts


import pack_limits as pack

def evaluate(low, high, step, position, mode=None):
    """Explain the lower guarantee only. No candidate is invented from a ceiling."""
    low,high,step,position=map(fixed,(low,high,step,position))
    if position is None or not step or step<=0 or conflicted(low,high):
        return {}
    calc=pack.bounds(low,high,position,step,mode)
    out={}
    if high is not None:out['legal']=calc['legal']
    if low is not None:
        need=calc['guarantee']
        out.update(gap=calc['floor_gap'],guarantee=min(need,out.get('legal',need)))
    return out


def diagnose(entries, day, fact, item, *, merchant=None):
    from strategy_plan import project
    from product_strategy_identity import unit_names
    step,p=fact.get('step'),fact.get('position')
    flags=[]
    why=fact.get('issue','')
    if len(unit_names([fact.get('unit')]+[x.get('unit') for x in entries]))>1:
        why='策略与当批库存单位不同'
    managed=any(x.get('managed') for x in entries)
    if managed:
        if len(entries)!=1:why='存在多条生效归属'
        elif entries[0].get('merchant') and entries[0]['merchant']!=merchant:why='常态所属企业不符'
        elif not step:why=why or '未取得当批有效供货仓箱规，请核对批准时依据与本批资料'
        if not why:
            try:entries=[project(row,day,step) for row in entries]
            except ValueError as exc:why=str(exc)
    # Never show the once-approved conversion as the effective interval.
    pending=bool(managed and why)
    lo,hi=(None,None) if pending else tuple(map(fixed,active_range(entries,day)))
    if len(entries)>1:
        flags.append(MULTI)
    if item and len({site.outbound for site in item.sites.values() if site.outbound})>1:
        flags.append(CROSS)
    if hi==0:
        flags.append(STOP)
    if step and hi is not None and 0<hi<step:
        flags.append(SMALL)
    if conflicted(lo,hi):
        why='上下限冲突'
    state=UNKNOWN
    out={}
    if not why and p is not None and step:
        state=('未达下限' if lo is not None and p<lo else '超出上限' if hi is not None and p>hi
               else '未超上限' if lo is None else '区间内')
        out=evaluate(lo,hi,step,p,pack.source(entries)[0])
        if out.get('gap',0)>out.get('guarantee',0):
            flags.append(GAP)
        if (fact.get('versions')==pair_version(entries) and
                fact.get('before') is not None and fact.get('after') is not None):
            cut=max(Decimal(0),fact['before']-fact['after'])
            out.update(before=fact['before'],after=fact['after'],reduction=cut)
            if cut:
                flags.append(CUT)
                why=fact.get('cap_reason') or '上限裁剪'
    else:
        flags.append(UNKNOWN)
        why=why or ('未取得当批有效供货依据' if not step else '可用或有效在途待核')
    out.update(upper_mode=pack.source(entries)[0],low=lo,high=hi,state=state,why=why,flags=flags,limits_pending=pending)
    return out
