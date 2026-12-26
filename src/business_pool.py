"""Frozen pre-policy classification for daily, routed store rows."""
from datetime import datetime, timedelta
import result_semantics as sem
from jst_allocation import ORDERABLE_STATES
from warehouse_routing import MATCHED

ACTIVE='在营'
IDLE='未经营'
TRANSIT='仅在途'
CHECK='资料待核'
BLOCKED='不具备资格'


def freeze(row, day):
    m=row['_meta']
    j,k,l,n=(row.get(key) for key in 'JKLN')
    pool=row['_business_pool']=dict(state=BLOCKED,group='范围外',basis='',flags=[],eligible=False)
    if row.get('_source')=='地采商品':
        pool.update(basis='本批地采')
        return
    reason=sem.exclusion_reason(row)
    if reason:
        pool.update(basis=reason)
        return
    if (m.get('match')!=MATCHED or row.get('_source')!='资料匹配' or
            str(row.get('S') or '').strip() not in ORDERABLE_STATES or
            m.get('warehouse_pending') or m.get('export_status')!='正常' or not m.get('admission')):
        reason='仓档或门店准入依据待核'
    elif m.get('blocking'):
        reason='、'.join(m['blocking'])
    elif not all(sem.numeric(v) for v in (k,j,l)) or min(j,l)<0 or (n not in (None,'') and (not sem.numeric(n) or n<0)):
        reason='销量、在途或缺货依据待核'
    if reason:
        pool.update(state=CHECK,group=CHECK,basis=reason)
        return
    flags=pool['flags']
    if k<0:flags.append('负库存')
    if (n or 0)>=30 and (k>0 or j>0):flags.append('缺货与现货或销量冲突')
    if not j and any(sem.numeric(row.get(key)) and row[key]>0 for key in ('H','I')):
        flags.append('日周销与月销不符')
    if n not in (None,'') and m.get('out_since') and day:
        try:
            gap=(datetime.fromisoformat(str(m['out_since'])).replace(tzinfo=None)+timedelta(days=n)
                 -datetime.fromisoformat(str(day)[:10])).total_seconds()
            if abs(gap)>=86400:flags.append('开始缺货时间与天数不符')
        except (ValueError,OverflowError):
            flags.append('缺货时间待核')
    pool['eligible']=True
    if k>0 or j>0 or (not l and n and 0<n<30):
        pool.update(state=ACTIVE,group='动销补货' if sem.numeric(row.get('AS')) and row['AS']>0 else '无需补货',
                    basis='在店有货' if k>0 else '近期有销量' if j>0 else '短期缺货')
    elif l>0:
        source=m.get('inbound_origin')
        pool.update(state=TRANSIT,group='待到货',basis=source if source in ('首铺','续补') else '在途来源未明，等待到货')
    else:
        src=m.get('new_product_source') or {}
        wh=m.get('warehouse_newness') or {}
        why=src.get('reason') or m.get('new_product_exclusion') or wh.get('excluded_reason','')
        stage=src.get('state')
        if not stage and wh:
            why=why or wh.get('screening_issue') or wh.get('issue','')
            if why and not wh.get('excluded_reason'):stage='待核'
        if not stage and wh:
            stage='排除' if why else '入选' if wh.get('new') else '未入选' if wh.get('new') is False else '待核'
        group={'入选':'本月新品','未入选':'往期新品','排除':'新品排除'}.get(stage,'新品归期待核')
        pool.update(state=IDLE,group=group,basis='长期缺货' if n and n>=30 else '无经营痕迹',
                    reintroduce=stage in ('入选','未入选') and not why,source_reason=why)
        if group=='往期新品' and n and n>=30 and not why:
            pool['previous_scope']=1


def prepare(row):
    pool=row.get('_business_pool')
    if not pool:
        return
    state=pool['state']
    floor=row.get('_must_sell') is True
    if state==IDLE and floor and '淘汰' in pool.get('source_reason',''):
        if '必采与淘汰冲突' not in pool['flags']:pool['flags'].append('必采与淘汰冲突')
    if state in (IDLE,TRANSIT) and sem.numeric(row.get('_candidate_qty')):
        # Keep AS (and its model trace) intact. Remove passive reactivation
        # before must-sell, explicit monthly fill, upper bounds and budgeting.
        pool['suppressed']=row['_candidate_qty']
        row.update(_candidate_qty=0,_candidate_amount=0)
        if not floor or state==TRANSIT:
            row.update(_execution_qty=0,_execution_amount=0)
        return state==TRANSIT
    return False


def lower_block(row):
    p=row.get('_business_pool')
    if p and p['state'] in (IDLE,TRANSIT,CHECK):
        return p['state']+'，本次不追加普通策略下限'
    return ''


def reentry_block(row):
    p=row.get('_business_pool') or {}
    if p.get('state')==TRANSIT:return '仅在途，等待到货，不能重复铺货'
    if p.get('state')==IDLE and not p['reintroduce']:
        return p.get('source_reason') or '新品资格不足，不能重新铺货'
    return ''


GROUPS={
    'active_model':'动销补货','active_zero':'在营无需补货','idle':'未经营',
    'idle_month':'未经营 · 本月新品','idle_previous':'未经营 · 往期新品',
    'idle_long':'未经营 · 长期缺货','reopen_ok':'可重新铺货','reopen_no':'限制重新铺货',
    'transit_only':'仅在途待到货','pool_forced':'未经营必采保障','retired_must':'必采与淘汰冲突',
    'floor_skipped':'未经营暂不执行下限','pool_warning':'经营依据异常'}


def flags(row):
    p=row.get('_business_pool')
    if not p:return set()
    result=set()
    if p['flags']:result.add('pool_warning')
    if p['state']==ACTIVE:
        result.add('active_model' if p['group']=='动销补货' else 'active_zero')
    if p['state']==TRANSIT:result.add('transit_only')
    if p['state']==IDLE:
        result.update(('idle','reopen_ok' if p['reintroduce'] else 'reopen_no'))
        if p['group']=='本月新品':result.add('idle_month')
        if p['group']=='往期新品':result.add('idle_previous')
        if p['basis']=='长期缺货':result.add('idle_long')
        if '必采与淘汰冲突' in p['flags']:result.add('retired_must')
        if row.get('_mandatory_holding',{}).get('added_quantity',0)>0:result.add('pool_forced')
        if row.get('_product_holding',{}).get('pool_skipped'):result.add('floor_skipped')
    return result


def guard(row, quantity, *, mode=None):
    p=row.get('_business_pool')
    if not p or quantity<=0:return
    current=sem.order_quantity(row)
    if p['state'] in (CHECK,BLOCKED):raise ValueError(p['basis'])
    if mode=='reintroduce' and not p.get('reintroduce'):
        raise ValueError('仅可选择未经营且允许重新铺货的商品')
    if sem.numeric(current) and quantity<=current:return
    if reason:=reentry_block(row):raise ValueError(reason)
    if p['state']==IDLE:
        if mode and mode not in ('reintroduce','new'):
            raise ValueError('未经营商品请勾选后用「重新铺货」，普通批量不自动带入')
        if (row.get('_product_limit') or {}).get('upper')==0:
            raise ValueError('最高持有量为0，暂停补货')


def detail(row):
    p=row['_business_pool']
    m=row['_meta']
    audit=row.get('_mandatory_holding',{})
    h=row.get('_product_holding',{})
    added=audit.get('added_quantity',0)
    money=added*row['V'] if sem.numeric(row.get('V')) else None
    return [('经营状态',p['state']),('基础商品池',p['group']),('资格与判据',p['basis']),
            ('缺货天数',row.get('N')),('开始缺货',m.get('out_since') or '未提供'),
            ('最近补货',m.get('last_replenished') or '未提供'),
            ('必采保障增加 / 货值（预算前）',f'{added:g} / {money:.2f}' if money is not None else '待核'),
            ('经营下限增加 / 货值',f"{h.get('arranged_extra',0):g} / {h.get('arranged_value',0):.2f}"),
            ('说明',' · '.join(filter(None, [*p['flags'],p.get('source_reason'),h.get('reason')])) or '—')]
